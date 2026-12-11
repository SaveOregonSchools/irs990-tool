"""Second pass for independently repeated, dated payment addresses and existing link risks."""

import re
import sqlite3
import sys
import time
from functools import lru_cache

from grant_evidence_cases import preexisting, rival
from grant_evidence_index import modules_hash, register, version
from grant_evidence_keys import name_key, site, valid_ein
from grant_evidence_match import Lookup, Outcome, legal_relation
from release_bundle import require, utc
from stage_grant_evidence import advance, checkpoint, space

UNIT = re.compile(r" (?:STE|APT|UNIT|NO|RM|FL|BLDG) ([A-Z0-9]+)$")


def address_change(left, right):
    """Never use a different unit, ZIP or city as a corroborating address."""
    if not left or not right or left == right or left.rsplit("|", 1)[0] != right.rsplit("|", 1)[0]:
        return ""
    a, b = left.rsplit("|", 1)[1], right.rsplit("|", 1)[1]
    first, second = UNIT.search(a), UNIT.search(b)
    if UNIT.sub("", a) == UNIT.sub("", b):
        if first and second:
            if first[1] != second[1] or {first[0].split()[0], second[0].split()[0]} - {
                "NO",
                "STE",
                "UNIT",
            }:
                return ""
            return "unit_style"
        return "unit_omitted"
    # Two mailboxes or two street numbers are not evidence of one another.
    if a.startswith("PO BOX ") != b.startswith("PO BOX "):
        return "mailbox"
    return ""


def separate_offices(left, right):
    """A different numbered street address, never a conflicting suite or PO box."""
    if not left or not right or left.rsplit("|", 1)[0] != right.rsplit("|", 1)[0]:
        return False
    a, b = (x.rsplit("|", 1)[1].split() for x in (left, right))
    return (
        len(a) > 1
        and len(b) > 1
        and a[0].isdigit()
        and b[0].isdigit()
        and a[0] != b[0]
        and not (UNIT.search(" ".join(a)) and UNIT.search(" ".join(b)))
    )


def votes(witnesses, donor, year, withheld=frozenset()):
    """One vote per independent EIN. At least one must be contemporaneous."""
    reports = set()
    independent = {}
    for w in witnesses:
        if w.donor == donor or w.donor in withheld or not w.year or abs(w.year - year) > 2:
            continue
        reports.add(w.ein)
        if not w.canonical or not w.donor or w.donor == w.ein or abs(w.year - year) > 1:
            continue
        r = (abs(w.year - year), w.grant_id)
        if w.donor not in independent or r < independent[w.donor]:
            independent[w.donor] = r
    if len(reports) != 1 or donor in reports or len(independent) < 2:
        return "", ()
    order = sorted(independent.values())
    if order[0][0]:
        return "", ()
    return next(iter(reports)), tuple(v[1] for v in order)


class Followup:
    def __init__(self, db):
        self.db = db
        self.lookup = Lookup(db)
        self.filings = lru_cache(maxsize=32768)(self._filings)

    def _filings(self, ein, year):
        return self.db.execute(
            """SELECT r.filing_id,coalesce(f.legal_name,r.org_name),
            r.us_address_line1,r.us_address_line2,r.city,r.state,r.zip
            FROM source.canonical_by_ein_year c JOIN source.returns r ON r.filing_id=c.filing_id AND r.ein=c.ein
            LEFT JOIN source.grant_filer_name_source f ON f.filing_id=r.filing_id AND f.ein=r.ein
            WHERE c.ein=? AND c.tax_year=? ORDER BY r.filing_id""",
            (ein, year),
        ).fetchall()

    def propose(self, p, *, blind=False, withheld=frozenset()):
        place, label, year = p["place"], p["key_name"], p["yr"]
        donor = valid_ein(p["donor"])
        if not place or not year or not donor:
            return None
        witnesses = self.lookup.witnesses(place, label)
        if len(witnesses) > 256:
            return None
        ein, ids = votes(witnesses, donor, year, withheld)
        if not ein or rival(self.db, place, label, year, ein):
            return None
        filings = self.filings(ein, year)
        if len(filings) != 1:
            return None
        fid, official, *fields = filings[0]
        if legal_relation(label, name_key(official)) != "exact":
            return None
        official_site = site(*fields)
        kind = address_change(place, official_site)
        if not kind and len(ids) >= 3 and separate_offices(place, official_site):
            dated = self.second_office(ein, year, label, official_site, ids, witnesses)
            if dated and (blind or not preexisting(self.db, p)):
                return Outcome(
                    "second_office", ein, (fid, dated[0]), dated[1], (), "separate_streets", (ein,)
                )
        if not kind or (kind == "mailbox" and len(ids) < 3):
            return None
        if not blind and preexisting(self.db, p):
            return None
        return Outcome(
            "dated_delivery", ein, (fid,), ids[: 3 if kind == "mailbox" else 2], (), kind, (ein,)
        )

    def second_office(self, ein, year, label, official_site, ids, witnesses):
        # Repeated independent reports at this exact delivery point across
        # two tax years, plus two recipient returns at one stable legal address.
        dates = {w.grant_id: w.year for w in witnesses}
        other = next((gid for gid in ids if dates[gid] != year), None)
        if other is None:
            return None
        chosen = tuple(dict.fromkeys((ids[0], other, *ids)))[:3]
        adjacent = self.filings(ein, dates[other])
        if len(adjacent) != 1:
            return None
        fid, name, *fields = adjacent[0]
        if name_key(name) != label or site(*fields) != official_site:
            return None
        return fid, chosen


def run(db, root, reserve):
    register(db)
    require(checkpoint(db, "cases")[1], "Complete the first pass before checking alternate addresses")
    version(db, "delivery", modules_hash(sys.modules[__name__]))
    start, done, elapsed = checkpoint(db, "delivery")
    if done:
        return
    end = checkpoint(db, "payments")[0]
    check = Followup(db)
    for low in range(start + 1, end + 1, 200000):
        high = min(end, low + 199999)
        space(root, reserve)
        tick = time.monotonic()
        cur = db.cursor()
        cur.row_factory = sqlite3.Row
        changes = []
        for p in cur.execute(
            """SELECT p.*,s.label AS key_name,s.place,s.masked
           FROM assessment a JOIN payment p ON p.id=a.id JOIN subject s ON s.id=a.id
           WHERE a.id BETWEEN ? AND ? AND a.reason='donor_without_legal_support'""",
            (low, high),
        ):
            v = check.propose(p, blind=bool(p["masked"]))
            if v:
                changes.append((v.reason, v.ein, v.evidence(), p["id"]))
        db.executemany(
            "UPDATE assessment SET reason=?,proposed=?,support=? WHERE id=? AND proposed=''", changes
        )
        elapsed += time.monotonic() - tick
        advance(db, "delivery", high, high == end, elapsed)
        if high % 2000000 == 0 or high == end:
            print(utc(), "delivery addresses through", high, round(elapsed, 1), "seconds", flush=True)


def disagreements(db, root, reserve):
    """Flag a contrary direct filing for an existing inferential link. Never replace it."""
    start, done, elapsed = checkpoint(db, "linked_donors")
    if done:
        return
    end = checkpoint(db, "payments")[0]
    db.execute("""CREATE TABLE IF NOT EXISTS contrary_report(
        id INTEGER,ein TEXT,witness INTEGER,reason TEXT,PRIMARY KEY(id,ein,reason)) WITHOUT ROWID""")
    for low in range(start + 1, end + 1, 100000):
        high = min(end, low + 99999)
        space(root, reserve)
        tick = time.monotonic()
        db.execute(
            """INSERT INTO contrary_report
            SELECT p.id,w.ein,min(w.id),
              CASE WHEN p.reported<>'' THEN 'reported_identity_conflict'
                   WHEN abs(w.yr-p.yr)>2 THEN 'historical_donor_ein'
                   ELSE 'contrary_donor_ein' END AS issue
            FROM payment p CROSS JOIN witness w
            WHERE p.id BETWEEN ? AND ? AND p.live<>'' AND p.label<>''
              AND p.source NOT LIKE 'filed_%' AND (
                (p.reported='' AND (p.method LIKE 'address_%'
                  OR p.source IN ('ai_assisted','reported_ein_rule','reported_ein_identity_lookup')))
                OR (p.reported<>'' AND p.status='ein_exact' AND p.label<>p.live_name
                  AND label_key(p.label)<>label_key(p.live_name)))
              AND w.place<>'' AND w.place=site(p.street,p.line2,p.city,p.state,p.zip)
              AND w.label=label_key(p.label) AND w.yr BETWEEN p.yr-5 AND p.yr+5
              AND w.ein<>p.live AND w.donor<>p.donor AND w.donor<>w.ein AND w.donor<>''
              AND w.ein<>p.donor AND (p.reported='' OR (w.canonical=1 AND abs(w.yr-p.yr)<=1))
              GROUP BY p.id,w.ein,issue""",
            (low, high),
        )
        db.execute(
            """INSERT OR IGNORE INTO risk SELECT id,reason
            FROM contrary_report WHERE id BETWEEN ? AND ?""",
            (low, high),
        )
        elapsed += time.monotonic() - tick
        advance(db, "linked_donors", high, high == end, elapsed)
        if high % 3000000 == 0 or high == end:
            print(utc(), "existing links through", high, round(elapsed, 1), "seconds", flush=True)
