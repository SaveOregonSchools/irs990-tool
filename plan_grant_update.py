"""Preview the matching impact of a local IRS XML append or EO BMF replacement."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import itertools
import json
from pathlib import Path
import sqlite3

import common
from grant_filer_names import TABLE as FILER_NAMES, matching_names
from grant_candidate_reuse import LookupChanges, add_identity
import grant_ai_assist_v1 as enhanced
import grant_review_evidence as evidence
import grant_nonspecific_recipients as nonspecific
import rebuild_irs990_slim_clean as loader
import resolve_grant_recipients as resolver
from grant_resolver_updates import (
    TABLE as RESOLVER_CHECKPOINT, grant_hits, filed_policy_changed, filed_conflict_ids,
    policy_upgrades, filed_policy_ids, national_policy_ids,
)


def file_digest(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bmf_groups(path):
    """Compare the regional publisher files in EIN order using bounded memory."""
    previous = ""
    for ein, rows in itertools.groupby(enhanced.iter_bmf_dicts(path), key=lambda r: enhanced.digits9(r["EIN"])):
        if not ein or ein < previous:
            raise ValueError(f"{path.name} has an invalid EIN or is out of EIN order")
        previous = ein
        yield ein, [tuple(enhanced.clean_text(row.get(k)) for k in
                          ("NAME", "SORT_NAME", "STREET", "CITY", "STATE", "ZIP")) for row in rows]


def compare_bmf(old_dir, new_dir, changes):
    report = {}
    for filename in enhanced.BMF_FILES:
        old_path, new_path = old_dir / filename, new_dir / filename
        old_hash, new_hash = file_digest(old_path), file_digest(new_path)
        changed_eins = 0
        if old_hash != new_hash:
            old, new = iter(bmf_groups(old_path)), iter(bmf_groups(new_path))
            left, right = next(old, None), next(new, None)
            while left is not None or right is not None:
                ein = min(item[0] for item in (left, right) if item is not None)
                before, after = [], []
                if left is not None and left[0] == ein:
                    before = left[1]
                    left = next(old, None)
                if right is not None and right[0] == ein:
                    after = right[1]
                    right = next(new, None)
                if before != after:
                    changed_eins += 1
                    for name, alias, street, city, state, zipcode in before + after:
                        if name:
                            add_identity(changes, enhanced, ein, (name, alias), street, city, state, zipcode)
        report[filename] = {"before_sha256": old_hash, "after_sha256": new_hash,
                            "changed_matching_eins": changed_eins}
    return report


def xml_inputs(conn, xml_dirs, coverage):
    for path in xml_dirs:
        if not path.is_dir():
            raise ValueError(f"XML directory does not exist: {path}")
    files, xml = loader.select_xml_files(xml_dirs, True, conn)
    coverage.update(xml)
    for filename in files:
        filing = loader.extract_file(filename)
        if "error" in filing:
            raise ValueError(filing["error"])
        yield filing["header"], len(filing["grants"])


def staged_inputs(conn, path, coverage):
    """Read the loader's raw grant counts and filed names in a single snapshot."""
    path = Path(path).resolve(strict=True)
    if any(row[2] and path.samefile(row[2]) for row in conn.execute("PRAGMA database_list")):
        raise ValueError("The extracted filing database must be separate from the installed pair.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as data:
        data.row_factory = sqlite3.Row
        data.execute("PRAGMA query_only=ON")
        data.execute("BEGIN")
        if not data.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (FILER_NAMES,)).fetchone():
            raise ValueError("The extracted database lacks filed-name provenance. Use the local XML directories.")
        pending = {}
        for (filing_id,) in data.execute("SELECT filing_id FROM returns"):
            object_id = loader.object_id_from_filing_id(filing_id)
            if not object_id or object_id in pending:
                raise ValueError(f"Missing or duplicate filing object ID in the extracted database: {filing_id!r}")
            pending[object_id] = filing_id
        total = len(pending)
        grant_counts = dict(data.execute("SELECT filing_id,count(*) FROM grants GROUP BY filing_id"))
        if not grant_counts.keys() <= set(pending.values()):
            raise ValueError("The extracted database contains grants without a parent filing.")
        if pending:
            for (existing,) in conn.execute("SELECT filing_id FROM main.returns"):
                pending.pop(loader.object_id_from_filing_id(existing), None)
                if not pending:
                    break
        remaining = set(pending.values())
        coverage.update(total=total, selected=len(remaining), skipped_existing=total-len(remaining), skipped_duplicate_input=0)
        if not remaining:
            return
        for row in data.execute(f"""SELECT r.filing_id,r.ein,r.tax_year,r.org_name,r.dba_name,r.us_address_line1,r.city,r.state,r.zip,
                    f.legal_name,f.dba_name AS filed_dba FROM returns r
                    LEFT JOIN {FILER_NAMES} f ON f.filing_id=r.filing_id AND f.ein=r.ein"""):
            if row["filing_id"] in remaining:
                header = dict(row)
                if row["legal_name"] is not None:
                    header["grant_matching_names"] = (row["legal_name"], row["filed_dba"])
                yield header, grant_counts.get(row["filing_id"], 0)


def historical_filed_name_changes(conn, first, second):
    """Include installed filed names that the previous matching pass has not used."""
    counts = {"first_pass_filings": 0, "candidate_identity_filings": 0}
    tables = {r[0] for r in conn.execute("SELECT name FROM main.sqlite_schema WHERE type='table'")}
    if FILER_NAMES not in tables:
        return counts
    checkpoint = None
    if RESOLVER_CHECKPOINT in tables:
        checkpoint = conn.execute(f"SELECT policy FROM main.{RESOLVER_CHECKPOINT} WHERE id=1").fetchone()
    legacy = checkpoint is None or json.loads(checkpoint[0])[0] == "nonfuzzy_v1"
    has_identities = conn.execute("SELECT 1 FROM work.sqlite_schema WHERE type='table' AND name='org_identity'").fetchone()
    for row in conn.execute(f"""
        SELECT r.filing_id,r.ein,r.org_name,r.dba_name,f.legal_name,f.dba_name AS filed_dba,
               r.us_address_line1,r.city,r.state,r.zip FROM main.{FILER_NAMES} f
        CROSS JOIN main.returns r ON r.filing_id=f.filing_id AND r.ein=f.ein
        WHERE trim(coalesce(r.ein,''))<>'' AND trim(coalesce(r.org_name,''))<>''"""):
        old = (row["org_name"], row["dba_name"])
        new = (row["legal_name"], row["filed_dba"])
        location = (row["us_address_line1"], row["city"], row["state"], row["zip"])
        if legacy and old != new:
            counts["first_pass_filings"] += 1
            add_identity(first, resolver, row["ein"], old + new, *location)
        legal, alias = map(enhanced.clean_text, new)
        expected = set()
        if enhanced.normalize_name(legal):
            expected.add(("returns_org_name", legal, ""))
        if enhanced.normalize_name(alias) and not nonspecific.reason(alias, legal) and enhanced.normalize_name(alias) != enhanced.normalize_name(legal):
            expected.add(("returns_dba_name", legal, alias))
        stored = set()
        if has_identities:
            stored = {tuple(r) for r in conn.execute("""
                SELECT source,legal_name,coalesce(alias_name,'') FROM work.org_identity
                WHERE ein=? AND filing_id=? AND source IN ('returns_org_name','returns_dba_name')
                """, (enhanced.digits9(row["ein"]), row["filing_id"]))}
        if stored != expected:
            counts["candidate_identity_filings"] += 1
            names = [name for _, base, dba in stored | expected for name in (base, dba)]
            add_identity(second, enhanced, row["ein"], names, *location)
    return counts


def plan(conn, xml_dirs=(), bmf_before=None, bmf_after=None, *, staged_filings_db=None):
    if bool(bmf_before) != bool(bmf_after):
        raise ValueError("Supply both the installed and proposed BMF directories.")
    if xml_dirs and staged_filings_db is not None:
        raise ValueError("Choose one filing input for the preview.")
    first, second = LookupChanges(), LookupChanges()
    filed_names = historical_filed_name_changes(conn, first, second)
    canonical_filings = set()
    new_grants = 0
    xml = {}
    inputs = staged_inputs(conn, staged_filings_db, xml) if staged_filings_db is not None else xml_inputs(conn, xml_dirs, xml)
    for h, grant_count in inputs:
        names = matching_names(h)
        if resolver.clean_text(h["org_name"]):
            for keys, matcher in ((first, resolver), (second, enhanced)):
                add_identity(keys, matcher, h["ein"], names, h["us_address_line1"],
                             h["city"], h["state"], h["zip"])
        canonical_filings.update(row[0] for row in conn.execute(
            "SELECT filing_id FROM canonical_by_ein_year WHERE ein=? AND tax_year=?", (h["ein"], h["tax_year"])
        ))
        new_grants += grant_count
    bmf = compare_bmf(bmf_before, bmf_after, second) if bmf_before else {}

    # Check every previously resolved status, including strong matches. A new
    # identity can destroy uniqueness. The guided first pass has fuzzy disabled.
    tables = {r[0] for r in conn.execute("SELECT name FROM main.sqlite_schema WHERE type='table'")}
    policy_grants = set()
    upgrade_eins = False
    if RESOLVER_CHECKPOINT in tables and resolver.RESOLVED_TABLE in tables:
        checkpoint = conn.execute(f"SELECT policy FROM main.{RESOLVER_CHECKPOINT} WHERE id=1").fetchone()
        prior_version = json.loads(checkpoint[0])[0] if checkpoint else nonspecific.POLICY
        upgrade_filed, upgrade_self, upgrade_eins, upgrade_names = policy_upgrades(prior_version)
        if prior_version != nonspecific.POLICY:
            policy_grants.update(national_policy_ids(conn))
        if upgrade_filed:
            policy_grants.update(filed_policy_ids(conn, self_links=upgrade_self))
        if upgrade_eins:
            policy_grants.update(filed_conflict_ids(conn))
        if upgrade_names:
            policy_grants.update(nonspecific.reviewed_ids(conn, since=prior_version))
            # Removing a documentary pointer from a filer's aliases can affect older grants at its address.
            lookup_sql = resolver.org_input_sql(conn)
            for row in conn.execute(f"SELECT * FROM ({lookup_sql}) q WHERE q.dba_name IS NOT NULL AND q.dba_name<>''"):
                if nonspecific.reason(row["dba_name"], row["org_name"], since=prior_version):
                    names = (row["org_name"], row["dba_name"])
                    location = row["us_address_line1"], row["city"], row["state"], row["zip"]
                    add_identity(first, resolver, row["ein"], names, *location)
                    add_identity(second, enhanced, row["ein"], names, *location)
        if checkpoint and json.loads(checkpoint[0])[0] in ("nonfuzzy_v1", "nonfuzzy_v2_filed_names"):
            policy_grants.update(r[0] for r in conn.execute(f"""SELECT grant_id FROM main.{resolver.RESOLVED_TABLE}
                WHERE match_status IN ('conflicting_ein_match','possible_bad_ein_corrected')"""))
            if evidence.FIRST_PASS_HISTORY in tables:
                policy_grants.update(r[0] for r in conn.execute(f"SELECT DISTINCT grant_id FROM main.{evidence.FIRST_PASS_HISTORY}"))
    old_grants = len(policy_grants)
    if first.eins or canonical_filings or upgrade_eins:
        sql = f"SELECT g.id AS grant_id,g.filing_id,{resolver.RECIPIENT_LOOKUP_COLUMNS} FROM main.grants g"
        if upgrade_eins:
            sql = f"""SELECT g.id AS grant_id,g.filing_id,coalesce(g.filer_ein,r.ein) AS grantor_ein,
                     {resolver.RECIPIENT_LOOKUP_COLUMNS}
                     FROM main.grants g LEFT JOIN main.returns r ON r.filing_id=g.filing_id"""
        for row in conn.execute(sql):
            if row["grant_id"] not in policy_grants and (
                    row["filing_id"] in canonical_filings or (first.eins and grant_hits(first, row))
                    or (upgrade_eins and filed_policy_changed(row))):
                old_grants += 1

    counts = Counter()
    if second.eins:
        for row in conn.execute("""
            SELECT signature_hash, reported_ein, recipient_name_norm, street_norm, city, state, zip5,
                   candidate_generation_phase, candidate_count
            FROM work.grant_recipient_signature
        """):
            if second.affects_signature(row):
                counts["signatures"] += 1
                if row["candidate_count"] == 0:
                    counts["previously_empty"] += 1
                decision = conn.execute("SELECT model FROM grant_recipient_ai_decision WHERE signature_hash=?",
                                        (row["signature_hash"],)).fetchone()
                if decision is not None:
                    counts["rule_decisions" if (decision[0] or "").startswith("rule:") else "nonrule_decisions"] += 1
    return {"xml": xml, "new_grant_rows": new_grants, "bmf_regions": bmf, "historical_filed_name_changes": filed_names,
            "prior_policy_grants_to_recheck": len(policy_grants), "historical_first_pass_grants_to_check": old_grants,
            "existing_signatures_with_changed_identity_keys": counts["signatures"],
            "previously_empty_among_these": counts["previously_empty"],
            "rule_decisions_among_these": counts["rule_decisions"],
            "nonrule_decisions_among_these": counts["nonrule_decisions"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=common.DB_PATH)
    parser.add_argument("--work-db", type=Path, default=common.GRANT_WORK_DB_PATH)
    filings = parser.add_mutually_exclusive_group()
    filings.add_argument("--xml-dir", type=Path, action="append", default=[])
    filings.add_argument("--staged-filings-db", type=Path, help="Read proposed filings from a separate, locally extracted database")
    parser.add_argument("--bmf-before", type=Path)
    parser.add_argument("--bmf-after", type=Path)
    args = parser.parse_args(argv)
    if not (args.xml_dir or args.staged_filings_db or args.bmf_after):
        parser.error("Specify local filings or a BMF before/after pair.")
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("ATTACH DATABASE ? AS work", (args.work_db.resolve().as_uri() + "?mode=ro",))
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        conn.execute("SELECT (SELECT count(*) FROM main.sqlite_schema), (SELECT count(*) FROM work.sqlite_schema)")
        result = plan(conn, args.xml_dir, args.bmf_before, args.bmf_after, staged_filings_db=args.staged_filings_db)
        if args.staged_filings_db:
            result["staged_filings_db"] = str(args.staged_filings_db.resolve())
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
