"""Reconcile evidence, keep control labels separate, and publish a staging-only overlay."""

import json
import sqlite3
import time
from contextlib import closing

import grant_evidence_cases as cases
import grant_evidence_disclosures as disclosures
import grant_evidence_followup as followup
import grant_evidence_keys as keys
import grant_evidence_match as matching
import grant_evidence_xml as xml
from release_bundle import require, utc, write
from stage_grant_evidence import bind_check, space

COLUMNS = """p.*,s.place,s.label AS key_name,s.masked,a.proposed,a.support"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS checks(
    id INTEGER PRIMARY KEY, masked INTEGER NOT NULL, reason TEXT NOT NULL,
    suggested TEXT NOT NULL, cleared INTEGER NOT NULL, evidence TEXT NOT NULL,
    CHECK (masked IN (0,1) AND cleared IN (0,1)));
CREATE TABLE IF NOT EXISTS receipt (key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE IF NOT EXISTS self_disclosure(
    id INTEGER PRIMARY KEY, category TEXT, filing TEXT, ordinal INTEGER, raw_sha TEXT, xml_sha TEXT);
-- Start with the few thousand proof checks. Without a fixed join order,
-- SQLite can scan the entire payment projection to total a small overlay.
DROP VIEW IF EXISTS staged_grant_links;
CREATE VIEW staged_grant_links AS
SELECT c.id AS grant_id,p.filing,p.amount,p.label,p.donor,p.yr,
       c.suggested AS recipient_ein,a.reason AS method,c.evidence
FROM checks c CROSS JOIN payment p ON p.id=c.id CROSS JOIN assessment a ON a.id=c.id
WHERE c.masked=0 AND c.cleared=1 AND p.live='' AND p.reported=''
  AND p.source='deterministic' AND p.status='unresolved' AND p.method='none'
  AND p.donor<>c.suggested AND a.proposed=c.suggested AND length(c.suggested)=9
  AND EXISTS(SELECT 1 FROM receipt WHERE key='completed');
DROP VIEW IF EXISTS staged_grant_review;
CREATE VIEW staged_grant_review AS
SELECT r.id AS grant_id,r.reason,p.amount,p.yr,p.label,p.filing,p.donor,p.reported,p.live,
       p.live_name,p.source,t.ein AS competing_ein,t.witness
  FROM risk r CROSS JOIN payment p USING(id)
  LEFT JOIN contrary_report t ON t.id=r.id AND t.reason=r.reason
UNION ALL
SELECT c.id,c.reason,p.amount,p.yr,p.label,p.filing,p.donor,p.reported,p.live,p.live_name,
       p.source,c.suggested,NULL FROM checks c CROSS JOIN payment p USING(id)
 WHERE c.masked=0 AND c.cleared=0 AND EXISTS(SELECT 1 FROM receipt WHERE key='completed');
"""


def related_label(label, other):
    """A similarly named foundation, chapter or operating body may share a mailbox."""
    a, b = set(label.split()), set(other.split())
    roles = keys.TYPE_WORDS | {
        "SUPPORT",
        "SUPPORTING",
        "ORGANIZATION",
        "PARTNERS",
        "GUILD",
        "FUNDRAISING",
    }
    if not (a ^ b) & roles:
        return False

    # Word breaks often differ between the grant and a related legal name.
    def stem(name):
        return "".join(w for w in name.split() if w not in roles and w not in {"OF", "AND", "THE"})

    if len(stem(label)) >= 5 and stem(label) == stem(other):
        return True
    noise = {
        "OF",
        "AND",
        "THE",
        "IN",
        "TO",
        "FOR",
        "AT",
        "A",
        "ON",
        "BY",
        "UNITED",
        "NATIONAL",
        "AMERICAN",
    }
    core = (a & b) - noise
    distinct = core - roles
    return bool(
        core
        and (
            a <= b
            or b <= a
            or len(distinct) >= 2
            or (distinct and len(core) >= 2 and (a | b) & matching.INSTITUTION)
        )
    )


def guard_reason(p, outcome, lookup, *, withheld=frozenset(), ignore_donors=False):
    if disclosures.category(p["label"]):
        return "disclosure_in_name_field"
    eid = outcome.ein
    if keys.valid_ein(eid) != eid or not eid or eid == keys.valid_ein(p["donor"]):
        return "self_or_invalid_ein"
    place, label = p["place"], p["key_name"]
    for r in lookup.profiles(place):
        if r.ein == eid or not r.ein:
            continue
        if r.year and abs(r.year - p["yr"]) > 2:
            continue
        if matching.legal_relation(label, r.label) in matching.SUPPORT or related_label(label, r.label):
            return "shared_affiliate"
    # Historical changes of payee may reflect a merger or sponsorship.
    if not ignore_donors and any(
        w.ein != eid and w.donor != p["donor"] and w.donor not in withheld and w.canonical
        for w in lookup.witnesses(place, label)
    ):
        return "contrary_history"
    if outcome.reason == "second_office":
        addr = lookup.db.execute(
            "SELECT place FROM profile WHERE place<>'' AND substr(place,1,7)=? "
            "AND label=? AND ein=? AND yr=? AND kind='return' LIMIT 1",
            (place[:7], label, eid, p["yr"]),
        ).fetchone()
        if not addr or len(lookup.profiles(addr[0])) > matching.MAX_BLOCK:
            return "official_address_ambiguous"
        for other in lookup.profiles(addr[0]):
            if (
                other.ein
                and other.ein != eid
                and (
                    related_label(label, other.label)
                    or matching.legal_relation(label, other.label) in matching.SUPPORT
                )
            ):
                return "shared_affiliate"
    if not outcome.donors or outcome.reason == "second_office":
        from grant_ai_assist_v1 import normalize_name

        duplicate = lookup.db.execute(
            """SELECT 1 FROM work.org_identity WHERE name_norm=?
            AND source IN ('returns_org_name','bmf_name') AND ein<>? AND ein<>''
            AND ((source='bmf_name' AND status='01') OR tax_year BETWEEN ? AND ?) LIMIT 1""",
            (normalize_name(p["label"]), eid, p["yr"] - 1, p["yr"] + 1),
        ).fetchone()
        if duplicate:
            return "same_legal_name_elsewhere"
    return ""


def group_conflict(db, gid, ein):
    # Check the *other* payments grouped by the legacy signature. The new
    # process never upgrades siblings just because one payment passed.
    return (
        db.execute(
            """SELECT 1 FROM work.grant_recipient_signature_grant me
       JOIN work.grant_recipient_signature_grant sib ON sib.signature_hash=me.signature_hash
       JOIN payment p ON p.id=sib.grant_id
       LEFT JOIN assessment a ON a.id=p.id
       WHERE me.grant_id=? AND (p.live<>'' AND p.live<>?
           OR (p.reported='' AND a.proposed<>'' AND a.proposed<>?)) LIMIT 1""",
            (gid, ein, ein),
        ).fetchone()
        is not None
    )


def evidence_requests(rows):
    ids, filings, eins = set(), set(), set()
    for p in rows:
        support = json.loads(p["support"])
        ids.add(p["id"])
        ids.update(support["donors"])
        filings.update(support["returns"])
        if support["register"]:
            eins.add(support["ein"])
    return ids, filings, eins


def evidence_for(db, cache, p, v, register):
    def fact(fid):
        row = cache.execute("SELECT facts FROM xml_checks WHERE filing=?", (fid,)).fetchone()
        return json.loads(row[0]) if row else {}

    recipient = [fact(fid) for fid in v.returns]
    payments = []
    cur = db.cursor()
    cur.row_factory = sqlite3.Row
    for gid in (p["id"], *v.donors):
        payment = cur.execute("SELECT * FROM payment WHERE id=?", (gid,)).fetchone()
        payments.append((payment, fact(payment["filing"])))
    bmf = register.get(v.ein, []) if v.register else []
    reason = xml.confirm(p, v, recipient, payments, bmf)
    audit = dict(
        method=v.reason,
        relation=v.relation,
        grants=[
            dict(
                grant_id=x["id"],
                filing=x["filing"],
                sha256=f.get("sha256"),
                ordinal_and_raw_hash=f.get("payments", {}).get(str(x["id"])),
            )
            for x, f in payments
        ],
        returns=[
            dict(filing=fid, legal=f.get("legal"), sha256=f.get("sha256"), year=f.get("year"))
            for fid, f in zip(v.returns, recipient)
        ],
        register=bmf,
    )
    return reason, json.dumps(audit, sort_keys=True, separators=(",", ":"))


def checkpoints(db):
    return {
        k: dict(last_id=x, done=bool(d), seconds=t)
        for k, x, d, t in db.execute("SELECT * FROM checkpoint")
    }


def verify(a, db, root, snapshot):
    started = time.monotonic()
    guard = lambda: space(root, a.min_free_gib)
    guard()
    require(
        bool(a.xml_root and a.xml_root.is_dir() and a.bmf_dir and a.bmf_dir.is_dir()),
        "Verification requires both --xml-root and --bmf-dir",
    )
    require(1 <= a.workers <= 8, "Choose 1 through 8 verification workers")
    db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nDELETE FROM receipt;\nCOMMIT;")
    cur = db.cursor()
    cur.row_factory = sqlite3.Row
    rows = list(
        cur.execute(f"""SELECT {COLUMNS} FROM assessment a JOIN subject s USING(id)
        JOIN payment p USING(id) WHERE a.proposed<>'' ORDER BY a.id""")
    )
    ids, filings, eins = evidence_requests(rows)
    notices = disclosures.self_notices(db)
    ids.update(notices)
    register = xml.register_records(a.bmf_dir, eins, guard)
    print(
        utc(),
        "proof requests",
        len(rows),
        "cases",
        len(ids),
        "payments",
        len(filings),
        "returns",
        flush=True,
    )
    lookup = matching.Lookup(db)
    decisions = []
    path = root / "originals.sqlite"
    require(
        not path.is_symlink()
        and not any(path.exists() and path.samefile(x) for x in (a.db, a.work_db)),
        "Invalid proof cache location",
    )
    with closing(sqlite3.connect(path)) as cache:
        cache.execute(
            "CREATE TABLE IF NOT EXISTS xml_checks(filing TEXT PRIMARY KEY,facts TEXT) WITHOUT ROWID"
        )
        cache.execute("CREATE TABLE IF NOT EXISTS parser(sha TEXT PRIMARY KEY)")
        from grant_evidence_index import modules_hash

        parser = modules_hash(xml, xml.loader, keys)
        if not cache.execute("SELECT 1 FROM parser WHERE sha=?", (parser,)).fetchone():
            cache.execute("DELETE FROM xml_checks")
            cache.execute("DELETE FROM parser")
            cache.execute("INSERT INTO parser VALUES (?)", (parser,))
            cache.commit()
        files = xml.originals(
            cache, a.db.resolve(), a.xml_root.resolve(), ids, filings, a.workers, guard
        )
        proofs = list(disclosures.proofs(cache, notices))
        for i, p in enumerate(rows):
            if i % 200 == 0:
                guard()
            v = matching.Outcome(**json.loads(p["support"]))
            require(v.ein == p["proposed"], "Inconsistent proposal")
            reason, audit = evidence_for(db, cache, p, v, register)
            reason = reason or guard_reason(p, v, lookup)
            if not p["masked"]:
                reason = reason or cases.preexisting(db, p)
                if not reason and group_conflict(db, p["id"], v.ein):
                    reason = "signature_disagreement"
            decisions.append(
                (p["id"], p["masked"], reason or "verified", v.ein, int(not reason), audit)
            )
    require(bind_check(a) == snapshot, "Source state changed during verification")
    guard()
    import sys

    code = modules_hash(xml, sys.modules[__name__], matching, followup, cases, keys, disclosures)
    with db:
        db.execute("DELETE FROM risk WHERE reason='self_disclosure'")
        db.execute("DELETE FROM self_disclosure")
        db.executemany("INSERT INTO self_disclosure VALUES(?,?,?,?,?,?)", proofs)
        db.execute("INSERT INTO risk SELECT id,'self_disclosure' FROM self_disclosure")
        db.execute("DELETE FROM checks")
        db.executemany("INSERT INTO checks VALUES(?,?,?,?,?,?)", decisions)
        db.execute("INSERT INTO receipt VALUES ('logic',?)", (code,))
        db.execute("INSERT INTO receipt VALUES ('completed',?)", (utc(),))
        actual = db.execute("SELECT count(*) FROM staged_grant_links").fetchone()[0]
        require(actual == sum(t[4] for t in decisions if not t[1]), "Unexpected overlay row count")
    groups = [
        list(row)
        for row in db.execute("""SELECT c.masked,c.reason,a.reason,count(*),sum(p.amount),
        sum(CASE WHEN c.masked THEN valid_ein(p.reported)=c.suggested END)
        FROM checks c JOIN payment p USING(id) JOIN assessment a USING(id) GROUP BY 1,2,3 ORDER BY 1,2,3""")
    ]
    totals = db.execute("""SELECT count(*),sum(amount),count(DISTINCT recipient_ein),
         count(DISTINCT m.signature_hash) FROM staged_grant_links s
         JOIN work.grant_recipient_signature_grant m ON m.grant_id=s.grant_id""").fetchone()
    require(actual == totals[0], "Unexpected signature multiplicity")
    result = dict(
        checked=utc(),
        logic=code,
        parser=parser,
        seconds=time.monotonic() - started,
        source_files=files,
        payment_requests=len(ids),
        self_notices=len(proofs),
        self_notices_verified=sum(item[3] is not None for item in proofs),
        return_requests=len(filings),
        by_check=groups,
        links=totals[0],
        dollars=totals[1] or 0,
        recipients=totals[2],
        signatures=totals[3],
        checkpoints=checkpoints(db),
        free_bytes=guard(),
        ai=False,
        writes_to_sources=0,
    )
    write(root / "verification.json", result)
    risks = [
        dict(reason=k, grants=n, dollars=v)
        for k, n, v in db.execute(
            "SELECT reason,count(*),sum(p.amount) FROM risk JOIN payment p USING(id) GROUP BY reason"
        )
    ]
    write(root / "review.json", dict(checked=utc(), risks=risks, overlap=True, ai=False))
    print("Verified additional staging links", totals, flush=True)
