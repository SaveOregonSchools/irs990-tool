"""Check proposals against an additional donor or tax year, without changing any decision."""

import json
import sqlite3
from contextlib import closing

import grant_evidence_xml as xml
from grant_evidence_followup import address_change
from grant_evidence_keys import name_key, site, valid_ein
from grant_review_evidence import raw_digest
from release_bundle import load, require, utc, write
from stage_grant_evidence import bind_check, space

# Start with the small set of verified proposals and sealed positive sources.
LINKS = """
SELECT p.*,c.suggested,c.evidence FROM staged_grant_links s
JOIN checks c ON c.id=s.grant_id JOIN payment p ON p.id=s.grant_id
"""


def same_building(left, right):
    return bool(
        left
        and right
        and (left == right or address_change(left, right) in ("unit_style", "unit_omitted"))
    )


def extra_sources(db, payment, ein, grant_ids, filings):
    """Find at most one unused canonical report and one extra return per payment."""
    place = site(*(payment[k] for k in ("street", "line2", "city", "state", "zip")))
    label = name_key(payment["label"])
    year = payment["yr"]
    excluded = {payment["donor"]}
    for gid in grant_ids:
        excluded.add(db.execute("SELECT donor FROM payment WHERE id=?", (gid,)).fetchone()[0])
    other = None
    for gid, donor, yr, fid in db.execute(
        """
        SELECT w.id,w.donor,w.yr,p.filing FROM witness w JOIN payment p ON p.id=w.id
        WHERE w.place<>'' AND w.place=? AND w.label=? AND w.ein=? AND w.canonical=1
          AND w.yr BETWEEN ? AND ? AND w.donor<>'' AND w.donor<>w.ein
        ORDER BY abs(w.yr-?),w.id""",
        (place, label, ein, year - 2, year + 2, year),
    ):
        if donor not in excluded and fid not in filings:
            other = dict(id=gid, donor=donor, filing=fid, year=yr)
            break
    repeat = None
    for fid, yr, legal, *address in db.execute(
        """
        SELECT r.filing_id,c.tax_year,coalesce(f.legal_name,r.org_name),r.us_address_line1,
               r.us_address_line2,r.city,r.state,r.zip
        FROM source.canonical_by_ein_year c JOIN source.returns r ON r.filing_id=c.filing_id AND r.ein=c.ein
        LEFT JOIN source.grant_filer_name_source f ON f.filing_id=r.filing_id AND f.ein=r.ein
        WHERE c.ein=? AND c.tax_year BETWEEN ? AND ?
        ORDER BY abs(c.tax_year-?),c.tax_year,r.filing_id""",
        (ein, year - 3, year + 3, year),
    ):
        if fid not in filings and name_key(legal) == label and same_building(place, site(*address)):
            repeat = dict(filing=fid, year=yr)
            break
    return dict(
        id=payment["id"],
        ein=ein,
        place=place,
        label=label,
        donor=other,
        legal=repeat,
        amount=payment["amount"],
    )


def verify_extra(db, cache, row):
    """An absent or changed proof cannot raise the level of corroboration."""
    cur = db.cursor()
    cur.row_factory = sqlite3.Row
    for key in ("donor", "legal"):
        item = row[key]
        if not item:
            continue
        found = cache.execute(
            "SELECT facts FROM xml_checks WHERE filing=?", (item["filing"],)
        ).fetchone()
        fact = json.loads(found[0]) if found else {}
        if not fact.get("sha256") or fact.get("year") != item["year"]:
            row[key] = None
            continue
        if key == "donor":
            raw = cur.execute("SELECT * FROM source.grants WHERE id=?", (item["id"],)).fetchone()
            proof = fact.get("payments", {}).get(str(item["id"]))
            if (
                not proof
                or not raw
                or raw["filing_id"] != item["filing"]
                or proof[1] != raw_digest(raw)
                or fact["ein"] != item["donor"]
                or valid_ein(raw["recipient_ein"]) != row["ein"]
                or name_key(
                    " ".join(
                        raw[k] or "" for k in ("business_name_line1_txt", "business_name_line2_txt")
                    )
                )
                != row["label"]
                or site(
                    *(
                        raw[k]
                        for k in (
                            "us_address_line1_txt",
                            "us_address_line2_txt",
                            "us_city_nm",
                            "us_state_abbreviation_cd",
                            "us_zip_cd",
                        )
                    )
                )
                != row["place"]
            ):
                row[key] = None
                continue
            item["ordinal"] = proof[0]
        elif (
            fact["ein"] != row["ein"]
            or name_key(fact["legal"]) != row["label"]
            or not same_building(row["place"], fact["place"])
        ):
            row[key] = None
            continue
        item.update(name=fact["legal"], sha=fact["sha256"], path=fact["path"])


def check(db, rows, a, guard):
    ids = {v["donor"]["id"] for v in rows if v["donor"]}
    fids = {v["legal"]["filing"] for v in rows if v["legal"]}
    with closing(sqlite3.connect(":memory:")) as cache:
        cache.execute("CREATE TABLE xml_checks(filing TEXT PRIMARY KEY,facts TEXT) WITHOUT ROWID")
        files = xml.originals(cache, a.db.resolve(), a.xml_root.resolve(), ids, fids, a.workers, guard)
        for item in rows:
            verify_extra(db, cache, item)
    totals = {}
    for item in rows:
        group = (
            "extra_donor"
            if item["donor"]
            else "extra_return_only"
            if item["legal"]
            else "original_checks_only"
        )
        bucket = totals.setdefault(group, dict(grants=0, dollars=0))
        bucket["grants"] += 1
        bucket["dollars"] += item["amount"] or 0
    return dict(
        checked=utc(), files=files, totals=totals, items={str(r["id"]): r for r in rows}, ai=False
    )


def run(a, db, root, snapshot):
    require(
        a.xml_root and a.xml_root.is_dir() and 1 <= a.workers <= 8,
        "Set the XML root and 1 through 8 workers",
    )
    receipt = dict(db.execute("SELECT * FROM receipt"))
    verified = load(root / "verification.json")
    require(
        receipt.get("completed") and receipt.get("logic") == verified["logic"],
        "Verification incomplete",
    )

    def guard():
        return space(root, a.min_free_gib)

    guard()
    rows = []
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    for r in cursor.execute(LINKS):
        proof = json.loads(r["evidence"])
        files = {q["filing"] for q in proof["grants"] + proof["returns"]}
        ids = {q["grant_id"] for q in proof["grants"]}
        rows.append(extra_sources(db, r, r["suggested"], ids, files))
    require(
        len(rows) == verified["links"] and sum(r["amount"] or 0 for r in rows) == verified["dollars"],
        "Proposals differ from verification",
    )
    result = check(db, rows, a, guard)
    require(bind_check(a) == snapshot, "Input changed during corroboration")
    result.update(receipt=receipt)
    write(root / "corroboration.json", result)
    print("Additional documentary support", result["totals"], flush=True)
