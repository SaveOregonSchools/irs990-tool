"""Verify archived IRS paid-grant examples and backfill filed payee fields in a staging database."""
import argparse
import hashlib
import math
from collections import Counter
from contextlib import closing
from itertools import groupby
from pathlib import Path
import sqlite3
import time
from xml.etree import ElementTree as ET

import common
import grant_ai_assist_v1 as enhanced
import grant_filed_payees as payees
import grant_review_evidence as evidence
import rebuild_irs990_slim_clean as loader
from risk_source_identity import rotate_risk_source_revision
from scan_xml_sources import resolve_relative_path
from stage_grant_update import check_space, sqlite_stamp


APPROVED = {
    "filed_person_field_only": payees.PERSON_TAGS,
    "no_filed_identity_field": (payees.NO_NAME,),
}
NONIDENTITY_GROUP_FIELDS = frozenset("""
    USAddress USAddressGrp ForeignAddress ForeignAddressGrp RecipientUSAddress RecipientForeignAddress
    USAddressLine1 ForeignAddressLine1 Amount Amt CashGrantAmt CashGrant NonCashAssistanceAmt NonCashAssistance
    NonCashAssistanceDesc NonCashAssistanceType NonCashAssistanceTyp ValuationMethodUsedDesc ValuationMethodUsed
    PurposeOfGrantTxt PurposeOfGrant GrantOrContributionPurposeTxt GrantOrContributionPurpose GrantOrContriPurpose
    Purpose RecipientRelationshipTxt RecipientRelationship FoundationStatusOfRecipientCd FoundationStatusOfRecipient
    FoundationStatusOfRecipientTxt IRCSectionDesc IRCSection IRCSectionTxt AmountOfCashGrant AmountOfNonCashAssistance
    GrantOrContributionAmt GrantOrContributionAmount Relationship RelationshipTxt PurposeOfGrantOrContribution
    RecipientFoundationStatusTxt RecipientFoundationStatusCd RecipientFoundationStatus
""".split())
SELECT_EVIDENCE = """
    SELECT e.grant_id,e.filing_id,e.xml_ordinal,e.raw_sha256,e.source_field,e.filed_label,
           e.group_name,e.assessment,e.other_fields,f.xml_relative,f.sha256
    FROM evidence e LEFT JOIN files f ON f.filing_id=e.filing_id
    WHERE e.assessment IN (?,?) ORDER BY e.filing_id,e.grant_id
"""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def checked_changes(conn, root, filing_id, records, has_columns):
    rel, expected = records[0]["xml_relative"], records[0]["sha256"]
    require(rel and expected, f"Missing filed source receipt for {filing_id}")
    xml = resolve_relative_path(root, rel)
    original = conn.execute("SELECT source_file FROM returns WHERE filing_id=?", (filing_id,)).fetchone()
    recorded = str(original["source_file"] or "").replace("\\", "/") if original else ""
    portable = rel.replace("\\", "/")
    require(recorded == portable or recorded.endswith("/" + portable), f"Filed path differs for {filing_id}")
    require(xml.stem == filing_id and xml.is_file(), f"Missing filed XML for {filing_id}")
    data = xml.read_bytes()
    require(hashlib.sha256(data).hexdigest() == expected, f"Filed XML digest differs for {filing_id}")
    tree = ET.fromstring(data)
    header = loader.header_extract(tree, xml)
    require(header and header.get("filing_id") == filing_id, f"Filed XML identity differs for {filing_id}")
    groups = loader.find_groups(tree, loader.GROUP_TAGS["grants"])

    raw = list(conn.execute("SELECT * FROM grants WHERE filing_id=? ORDER BY id", (filing_id,)))
    installed_hashes = [evidence.raw_digest(row) for row in raw]
    extracted = loader.extract_paid_grants(groups, header)
    extracted_hashes = [evidence.raw_digest(row) for row in extracted]
    ordered = installed_hashes == extracted_hashes
    installed_counts = Counter(installed_hashes) if not ordered else {}
    extracted_counts = Counter(extracted_hashes) if not ordered else {}
    positions = {row["id"]: i for i, row in enumerate(raw)}
    ordinals = {row["filed_payee_ordinal"]: i for i, row in enumerate(extracted) if row.get("filed_payee_ordinal")}
    seen = set()
    changes = []
    for item in records:
        gid, ordinal = item["grant_id"], item["xml_ordinal"]
        require(type(ordinal) is int and ordinal in ordinals and ordinal not in seen and gid in positions,
                f"Grant ID or paid-group ordinal differs for {filing_id}, grant {gid}")
        seen.add(ordinal)
        i, j = positions[gid], ordinals[ordinal]
        expected_raw = item["raw_sha256"]
        require(installed_hashes[i] == expected_raw == extracted_hashes[j],
                f"Source grant attributes differ for {filing_id}, grant {gid}")
        aligned = i == j if ordered else installed_counts[expected_raw] == extracted_counts[expected_raw] == 1
        require(aligned, f"Ambiguous original paid grant in {filing_id}, grant {gid}")
        source = extracted[j]
        other = [loader.local(child.tag) for child in groups[ordinal - 1]
                 if loader.local(child.tag) not in NONIDENTITY_GROUP_FIELDS and any(s.strip() for s in child.itertext())]
        allowed = [item["source_field"]] if item["source_field"] in payees.PERSON_TAGS else []
        require(other == allowed, f"Unclassified or conflicting filed payee fields for {filing_id}, grant {gid}")
        values = tuple(source.get(col) for col in payees.COLUMNS)
        attested = (item["source_field"], item["filed_label"], item["group_name"], ordinal)
        require(values == attested and item["source_field"] in APPROVED[item["assessment"]] and not item["other_fields"]
                and not any(str(source.get(col) or "").strip() for col in ("recipient_ein", "business_name_line1_txt", "business_name_line2_txt")),
                f"Source-confirmed payee fields differ for {filing_id}, grant {gid}")
        existing = tuple(raw[i][col] for col in payees.COLUMNS) if has_columns else (None,) * len(payees.COLUMNS)
        if existing == values:
            continue
        require(all(value is None for value in existing), f"Existing filed payee evidence conflicts for grant {gid}")
        changes.append((*values, gid))
    return changes


def run(db, prior_db, manifest, xml_root, *, execute=False, min_free_gib=200):
    require(math.isfinite(min_free_gib) and min_free_gib >= 0, "The free space reserve must be finite and nonnegative.")
    db, prior_db, manifest, xml_root = (Path(p).expanduser().resolve(strict=True) for p in (db, prior_db, manifest, xml_root))
    require(xml_root.is_dir(), "The local XML root must be a directory.")
    require(not db.samefile(manifest), "Grant data and evidence must be distinct files.")
    if execute:
        protected = [str(p) for p in (prior_db, common.DB_PATH, common.GRANT_WORK_DB_PATH, manifest)]
        for path in enhanced._database_and_companion_paths(str(db)):
            enhanced._reject_database_output_path(Path(path), protected)
    stamp = sqlite_stamp(manifest)
    require(len(stamp) == 1, "Use a checkpointed evidence database.")
    mode = "rw" if execute else "ro"
    counts = Counter()
    checked_at = 0.0
    with closing(sqlite3.connect(db.as_uri() + "?mode=" + mode, uri=True)) as conn, closing(
            sqlite3.connect(manifest.as_uri() + "?mode=ro", uri=True)) as src:
        conn.row_factory = src.row_factory = sqlite3.Row
        src.execute("PRAGMA trusted_schema=OFF")
        src.execute("PRAGMA query_only=ON")
        src.execute("BEGIN")
        for table, key in (("evidence", "grant_id"), ("files", "filing_id")):
            actual = [r["name"] for r in src.execute(f"PRAGMA table_info({table})") if r["pk"]]
            require(actual == [key], f"Evidence ledger requires a unique {table}.{key}")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE" if execute else "BEGIN")
        has_columns = payees.available(conn)
        initialized = False
        if execute:
            check_space([db.parent], min_free_gib)
        counts["outside_approved_assessments"] = src.execute(
            "SELECT count(*) FROM evidence WHERE assessment IS NULL OR assessment NOT IN (?,?)", tuple(APPROVED)).fetchone()[0]
        cursor = src.execute(SELECT_EVIDENCE, tuple(APPROVED))
        for filing_id, rows in groupby(cursor, lambda row: row["filing_id"]):
            if execute and time.monotonic() >= checked_at:
                check_space([db.parent], min_free_gib)
                checked_at = time.monotonic() + 2
            items = list(rows)
            changes = checked_changes(conn, xml_root, filing_id, items, has_columns)
            if execute:
                if not initialized:
                    if not has_columns:
                        for name, kind in payees.SCHEMA:
                            conn.execute(f"ALTER TABLE grants ADD COLUMN {name} {kind}")
                        conn.execute("CREATE INDEX IF NOT EXISTS idx_grants_filed_payee ON grants(id) WHERE filed_payee_source IS NOT NULL")
                        has_columns = True
                    conn.execute("""CREATE TABLE IF NOT EXISTS grant_filed_payee_source (
                        filing_id TEXT NOT NULL,xml_sha256 TEXT NOT NULL,relative_path TEXT NOT NULL,
                        PRIMARY KEY(filing_id,xml_sha256,relative_path)) WITHOUT ROWID""")
                    initialized = True
                conn.executemany("""UPDATE grants SET filed_payee_source=?,recipient_person_nm=?,filed_payee_group=?,
                                    filed_payee_ordinal=? WHERE id=?""", changes)
                conn.execute("INSERT OR IGNORE INTO grant_filed_payee_source VALUES(?,?,?)",
                             (filing_id, items[0]["sha256"], items[0]["xml_relative"]))
            counts["verified_files"] += 1
            counts["verified_grants"] += len(items)
            counts["already_present"] += len(items) - len(changes)
            counts["new_evidence_rows"] += len(changes)
        require(stamp == sqlite_stamp(manifest), "The filed payee evidence ledger changed during verification.")
        if execute:
            if counts["new_evidence_rows"]:
                rotate_risk_source_revision(conn)
            check_space([db.parent], min_free_gib)
            conn.commit()
    return dict(counts)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("db", "prior-db", "evidence-db", "xml-root"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--min-free-gib", type=float, default=200)
    p.add_argument("--execute", action="store_true", help="Apply source-confirmed sparse fields to staging")
    a = p.parse_args(argv)
    result = run(a.db, a.prior_db, a.evidence_db, a.xml_root, execute=a.execute, min_free_gib=a.min_free_gib)
    print(("Applied" if a.execute else "Verified") + " filed payee evidence.", result, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
