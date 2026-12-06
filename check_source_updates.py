"""Run scheduled source discovery and retain each provider's observations locally."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime, timezone
from http.client import HTTPException
import json
import math
from pathlib import Path
import sqlite3

import check_irs_filing_index as filings
import check_reference_updates as references
import common
import grant_ai_assist_v1 as grants
from stage_grant_update import check_space


HISTORY_ID = 0x55504348
FAMILIES = ("eo_bmf", "screening", "fac", "olms")
SOURCE_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error, HTTPException, csv.Error)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, fromfile_prefix_chars="@")
    for flag in ("state-dir", "db-dir", "screening-cache", "bmf-dir", "olms-zips"):
        parser.add_argument("--" + flag, type=Path, required=True)
    for flag in ("irs-ledger", "inventory-db", "screening-db", "fac-db", "olms-db", "fac-revision", "olms-receipts"):
        parser.add_argument("--" + flag, type=Path)
    parser.add_argument("--db", type=Path, default=common.DB_PATH)
    parser.add_argument("--xml-root", type=Path, action="append", default=[])
    parser.add_argument("--since-year", type=int, help="First annual IRS index to check through the current UTC year. Defaults to the previous year.")
    parser.add_argument("--min-free-gib", type=float, default=200)
    return parser.parse_args(argv)


def filing_status(result):
    counts = result["supported_objects"]
    change = result["change"] or {}
    if (change.get("removed") or change.get("changed") or counts.get("loaded_metadata_conflict")
            or counts.get("multiple_local_copies_review") or counts.get("inventory_record_only")):
        return "needs_review"
    if counts.get("unlocated") or counts.get("extracted_on_disk"):
        return "pending"
    return "checked"


def reference_status(assets):
    observed = {item["status"] for item in assets}
    if not observed or observed == {"unavailable"}:
        return "unavailable"
    if "unavailable" in observed:
        return "partial"
    if "inconclusive" in observed:
        return "needs_review"
    if observed & {"changed", "not_in_release"}:
        return "pending"
    if observed != {"unchanged"}:
        raise ValueError(f"Unrecognized source outcomes {sorted(observed)}")
    return "checked"


def discover(args):
    last_year = datetime.now(timezone.utc).year
    first_year = args.since_year if args.since_year is not None else last_year - 1
    if not 2000 <= first_year <= last_year or not math.isfinite(args.min_free_gib) or args.min_free_gib < 0:
        raise ValueError("Invalid discovery year or disk reserve.")
    directory = args.state_dir.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    history = directory / "source-checks.sqlite"
    lockfile = directory / ".source-check.lock"
    index = (args.irs_ledger or directory / "irs-filing-index.sqlite").resolve()
    outputs = (history, lockfile, index)
    protected = [common.DB_PATH, common.GRANT_WORK_DB_PATH, args.db, args.inventory_db,
                 args.screening_db or args.db_dir / "screening_data.db", args.fac_db or args.db_dir / "fac_audits.db",
                 args.olms_db or args.db_dir / "olms.db", args.fac_revision]
    for position, output in enumerate(outputs):
        others = [p for p in protected if p is not None] + list(outputs[:position] + outputs[position + 1:])
        for target in grants._database_and_companion_paths(str(output)):
            grants._reject_database_output_path(Path(target), others)
    check_space([directory, index.parent], args.min_free_gib)
    if lockfile.exists() and lockfile.stat().st_size:
        raise ValueError("Unexpected contents in the discovery lock file.")
    # SQLite releases this separate lock if the process stops. Each completed
    # provider observation can therefore commit immediately to the history.
    with closing(sqlite3.connect(lockfile, timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with closing(filings.ledger_connection(history, [index, lockfile, *protected],
                     application_id=HISTORY_ID, label="automatic update history")) as conn:
            conn.execute(f"PRAGMA application_id={HISTORY_ID}")
            conn.execute("""CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, started_at TEXT NOT NULL,
                finished_at TEXT, status TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS observations(run_id INTEGER NOT NULL, source TEXT NOT NULL,
                checked_at TEXT NOT NULL, status TEXT NOT NULL, details_json TEXT NOT NULL,
                PRIMARY KEY(run_id,source), FOREIGN KEY(run_id) REFERENCES runs(id))""")
            conn.execute("CREATE INDEX IF NOT EXISTS observations_source ON observations(source,run_id)")
            conn.execute("UPDATE runs SET status='interrupted' WHERE status='running'")
            run_id = conn.execute("INSERT INTO runs(started_at,status) VALUES (?,'running')", (filings.now(),)).lastrowid
            conn.commit()
            statuses = {}

            def record(source, status, details):
                check_space([directory, index.parent], args.min_free_gib)
                conn.execute("INSERT INTO observations VALUES (?,?,?,?,?)",
                             (run_id, source, filings.now(), status, json.dumps(details, sort_keys=True)))
                conn.commit()
                statuses[source] = status

            try:
                for year in range(first_year, last_year + 1):
                    try:
                        result = filings.check(args.db, None, index, year, remote=True, inventory=args.inventory_db,
                            root=next(iter(args.xml_root), None), extra_roots=args.xml_root[1:], min_free_gib=args.min_free_gib)
                        status = filing_status(result)
                    except SOURCE_ERRORS as exc:
                        status, result = "unavailable", dict(error_type=type(exc).__name__, detail=str(exc))
                    record(f"irs_xml_{year}", status, result)
                try:
                    report = references.scan(args.db_dir, args.screening_cache, args.bmf_dir, args.olms_zips,
                        screening_db=args.screening_db, fac_db=args.fac_db, olms_db=args.olms_db,
                        fac_revision=args.fac_revision, olms_receipts=args.olms_receipts)
                except SOURCE_ERRORS as exc:
                    for family in FAMILIES:
                        record(family, "unavailable", dict(error_type=type(exc).__name__, detail=str(exc)))
                else:
                    groups = defaultdict(list)
                    for item in report["assets"]:
                        source = item.get("source_group", item["family"])
                        if source not in FAMILIES:
                            raise ValueError(f"Unknown bulk source {source} for {item['family']}")
                        groups[source].append(item)
                    installed = dict(eo_bmf=args.bmf_dir, screening=args.screening_db or args.db_dir / "screening_data.db",
                                     fac=args.fac_db or args.db_dir / "fac_audits.db", olms=args.olms_db or args.db_dir / "olms.db")
                    for family in FAMILIES:
                        items = groups[family]
                        record(family, reference_status(items), dict(checked_at=report["checked_at"], assets=items,
                               installed=str(installed[family].resolve()), counts=dict(Counter(item["status"] for item in items))))
                outcome = "partial" if any(s in ("unavailable", "partial") for s in statuses.values()) else "complete"
            except BaseException:
                conn.execute("UPDATE runs SET status='interrupted',finished_at=? WHERE id=?", (filings.now(), run_id))
                conn.commit()
                raise
            conn.execute("UPDATE runs SET status=?,finished_at=? WHERE id=?", (outcome, filings.now(), run_id))
            conn.commit()
    return dict(run_id=run_id, history=str(history), irs_ledger=str(index), status=outcome, sources=statuses)


def main():
    result = discover(arguments())
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
