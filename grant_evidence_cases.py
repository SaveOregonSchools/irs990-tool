"""Review and classify payments without changing a production decision or signature."""

import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

import grant_evidence_match as matching
from grant_reported_ein import valid_ein
from grant_evidence_index import INDEXES, modules_hash, register, version
from release_bundle import require, utc, write
from stage_grant_evidence import advance, checkpoint, space

SCHEMA = """
CREATE TABLE IF NOT EXISTS assessment(
    id INTEGER PRIMARY KEY, reason TEXT NOT NULL, proposed TEXT NOT NULL,
    support TEXT, leads TEXT);
CREATE TABLE IF NOT EXISTS prior_hold(sig TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS alias_warning(ein TEXT,label TEXT,legal TEXT,
    PRIMARY KEY(ein,label,legal)) WITHOUT ROWID;
"""

HOLD_TABLES = (
    "grant_recipient_ein_exclusion",
    "grant_recipient_ein_exclusion_history",
    "grant_first_pass_ein_exclusion_history",
    "grant_review_quarantined_original",
    "grant_review_waiting_for_original_candidates",
    "grant_recipient_filed_review",
    "grant_review_source_proof",
    "grant_review_example_recovery",
)


def prepare(db):
    for table in HOLD_TABLES:
        db.execute(f"INSERT OR IGNORE INTO prior_hold SELECT signature_hash FROM source.{table}")
    db.execute("""INSERT OR IGNORE INTO alias_warning
        SELECT ein,label_key(display_name),label_key(legal_name) FROM work.org_identity
        WHERE source='bmf_sort_name' AND display_name<>'' AND legal_name<>''
        AND label_key(display_name)<>label_key(legal_name)""")
    db.commit()


def preexisting(db, row):
    gid = row["id"]
    if (
        row["live"]
        or valid_ein(row["reported"])
        or row["source"] != "deterministic"
        or row["status"] != "unresolved"
        or row["method"] != "none"
    ):
        return "protected_payment"
    if not db.execute(
        """SELECT 1 FROM source.canonical_by_ein_year
                          WHERE filing_id=? AND ein=? AND tax_year=?""",
        (row["filing"], row["donor"], row["yr"]),
    ).fetchone():
        return "noncanonical_payment"
    if db.execute(
        "SELECT 1 FROM source.grant_recipient_filed_review_history WHERE grant_id=? LIMIT 1", (gid,)
    ).fetchone():
        return "prior_review"
    if db.execute(
        """SELECT 1 FROM source.grant_recipient_resolved base
            LEFT JOIN source.grant_recipient_ai_applied applied USING(grant_id)
            LEFT JOIN source.grant_recipient_nonspecific_label n ON n.label=base.recipient_reported_name
              AND (n.donor_name='' OR n.donor_name=base.grantor_name)
            WHERE base.grant_id=? AND (n.label IS NOT NULL OR coalesce(base.resolved_ein,'')<>''
              OR applied.grant_id IS NOT NULL) LIMIT 1""",
        (gid,),
    ).fetchone():
        return "protected_payment"
    entries = db.execute(
        "SELECT signature_hash FROM work.grant_recipient_signature_grant WHERE grant_id=? LIMIT 2",
        (gid,),
    ).fetchall()
    if len(entries) != 1:
        return "signature_not_unique"
    sig = entries[0][0]
    if db.execute("SELECT 1 FROM prior_hold WHERE sig=?", (sig,)).fetchone():
        return "prior_review"
    if db.execute(
        "SELECT 1 FROM source.grant_recipient_ai_decision WHERE signature_hash=?", (sig,)
    ).fetchone():
        return "prior_decision"
    return ""


def rival(db, place, label, year, ein):
    # A near-date same-name filer at another unit, or another registered
    # legal entity in the ZIP, is a counterexample to a unique identity.
    return (
        db.execute(
            """SELECT 1 FROM profile WHERE place<>'' AND substr(place,1,7)=?
       AND label=? AND ein<>? AND ein<>'' AND (kind='bmf_name'
          OR (kind IN ('return','continuation') AND yr BETWEEN ? AND ?)) LIMIT 1""",
            (place[:7], label, ein, year - 2, year + 2),
        ).fetchone()
        is not None
    )


def assess_row(db, lookup, p, *, withheld=frozenset(), blind=False):
    place, label = p["place"], p["key_name"]
    outcome = lookup.evaluate(p, place, label, withheld=withheld)
    if outcome.ein:
        if rival(db, place, label, p["yr"], outcome.ein):
            return matching.Outcome("competing_nearby_ein", leads=outcome.leads)
        if not blind:
            hold = preexisting(db, p)
            if hold:
                return matching.Outcome(hold, leads=outcome.leads)
    return outcome


def audit_aliases(db, root, reserve):
    start, done, elapsed = checkpoint(db, "linked_aliases")
    if done:
        return
    end = checkpoint(db, "payments")[0]
    for low in range(start + 1, end + 1, 100000):
        space(root, reserve)
        tick = time.monotonic()
        high = min(low + 99999, end)
        db.execute(
            """INSERT OR IGNORE INTO risk
            SELECT p.id,'alias_legal_name_differs' FROM payment p
            JOIN alias_warning a ON a.ein=p.live AND a.label=label_key(p.label)
            WHERE p.id BETWEEN ? AND ? AND p.live<>'' AND p.reported=''
              AND p.source NOT LIKE 'filed_%' AND a.legal<>a.label""",
            (low, high),
        )
        elapsed += time.monotonic() - tick
        advance(db, "linked_aliases", high, high == end, elapsed)


def summarize(db):
    return [
        dict(
            test="masked" if masked else "open",
            reason=reason,
            grants=n,
            dollars=value,
            selected=selected,
            agree=agree if masked else None,
        )
        for masked, reason, n, value, selected, agree in db.execute("""
            SELECT s.masked,a.reason,count(*),sum(p.amount),sum(a.proposed<>''),
                   sum(a.proposed<>'' AND a.proposed=valid_ein(p.reported))
            FROM assessment a JOIN subject s USING(id) JOIN payment p USING(id)
            GROUP BY s.masked,a.reason ORDER BY s.masked,a.reason""")
    ]


def run(db, root, reserve):
    require(all(checkpoint(db, name)[1] for name in INDEXES), "Build indexes first")
    db.executescript(SCHEMA)
    register(db)
    version(db, "match", modules_hash(matching, sys.modules[__name__]))
    start, done, elapsed = checkpoint(db, "cases")
    if not done:
        if not start:
            prepare(db)
        lookup = matching.Lookup(db)
        end = checkpoint(db, "payments")[0]
        count = Counter()
        for low in range(start + 1, end + 1, 100000):
            space(root, reserve)
            high = min(low + 99999, end)
            tick = time.monotonic()
            cur = db.cursor()
            cur.row_factory = sqlite3.Row
            rows = cur.execute(
                """SELECT p.id,p.donor,p.yr,p.name1,p.name2,p.label,
                 p.live,p.reported,p.source,p.method,p.status,p.filing,s.place,s.label AS key_name,s.masked
                 FROM subject s JOIN payment p ON p.id=s.id
                 WHERE s.id BETWEEN ? AND ? ORDER BY s.id""",
                (low, high),
            )
            batch = []
            for row in rows:
                outcome = assess_row(db, lookup, row, blind=bool(row["masked"]))
                batch.append(
                    (
                        row["id"],
                        outcome.reason,
                        outcome.ein,
                        outcome.evidence() if outcome.ein else None,
                        ",".join(outcome.leads) or None,
                    )
                )
                count["seen"] += 1
                if outcome.ein:
                    count["controls" if row["masked"] else "pending_xml"] += 1
                if not row["masked"] and outcome.reason in (
                    "conflicting_donors",
                    "competing_eins",
                    "competing_nearby_ein",
                    "self_candidate",
                    "related_organization",
                    "alias_only",
                    "intermediary",
                ):
                    db.execute("INSERT OR IGNORE INTO risk VALUES (?,?)", (row["id"], outcome.reason))
            db.executemany("INSERT INTO assessment VALUES (?,?,?,?,?)", batch)
            elapsed += time.monotonic() - tick
            advance(db, "cases", high, high == end, elapsed)
            if low == start + 1 or high == end or high % 1000000 == 0:
                print(
                    utc(),
                    "screened through",
                    high,
                    dict(count),
                    round(elapsed, 1),
                    "seconds",
                    flush=True,
                )
        if not end:
            advance(db, "cases", 0, True, elapsed)
    audit_aliases(db, root, reserve)
    require(
        db.execute("SELECT count(*) FROM subject").fetchone()
        == db.execute("SELECT count(*) FROM assessment").fetchone(),
        "Unscored subjects remain",
    )
    report = summarize(db)
    write(
        Path(root) / "screening.json",
        dict(
            checked=utc(),
            outcomes=report,
            risks=[
                list(v)
                for v in db.execute(
                    "SELECT reason,count(*),sum(p.amount) FROM risk JOIN payment p USING(id) GROUP BY reason"
                )
            ],
        ),
    )
    print("Screened", sum(x["grants"] for x in report), "payments", flush=True)
