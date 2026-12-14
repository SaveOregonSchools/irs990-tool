"""Rebuild only Schedule R from archived public returns, without writing to the main database."""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid
from xml.etree import ElementTree as ET

from common import DB_PATH, configured_xml_root
from rebuild_irs990_slim_clean import bounded_ordered_executor_map
from release_bundle import require, ro, stamp
from schedule_r import GROUPS, VIEW_SQL, attach_history, create_table, extract, history_path


def parse_schedule(fid, ein, year, period, digest, data):
    doc = ET.fromstring(data)
    header = doc.find("./{*}ReturnHeader")
    require(header is not None, f"{fid}: missing return header")
    actual = tuple(header.findtext(path) for path in
                   ("{*}Filer/{*}EIN", "{*}TaxYr", "{*}TaxPeriodEndDt", "{*}ReturnTypeCd"))
    require(actual == (ein, str(year), period, "990"), f"{fid}: return header differs from database")
    rows = extract(doc, fid)
    return fid, digest, {
        g.table: [tuple(row.get(c) for c in ("filing_id", *g.columns)) for row in rows[g.table]]
        for g in GROUPS if rows[g.table]
    }


def read_source(job):
    root, fid, source, ein, year, period = job
    path = Path(source)
    if not path.is_absolute():
        path = root / path
    # Acquired files may have moved from a staging folder into their archived batch.
    if not path.is_relative_to(root) or not path.exists():
        path = root / path.parent.name / path.name
    path = path.resolve(strict=True)
    require(root in path.parents and path.name == fid + ".xml", f"{fid}: invalid XML path")
    data = path.read_bytes()
    if b"IRS990ScheduleR" not in data and b"\x00" not in data[:200]:
        return None
    return parse_schedule(fid, ein, year, period, hashlib.sha256(data).hexdigest(), data)


def initialize(db):
    for g in GROUPS:
        db.execute(create_table(g))
    db.execute(VIEW_SQL)
    db.execute("""CREATE TABLE sources(filing_id TEXT PRIMARY KEY, xml_sha256 TEXT NOT NULL,
                entries INTEGER NOT NULL) WITHOUT ROWID""")
    db.execute("CREATE TABLE completion(version INTEGER, source TEXT, scanned INTEGER, counts TEXT)")


def write_rows(db, results):
    statements = {}
    for g in GROUPS:
        columns = ("filing_id", *g.columns)
        statements[g.table] = (f"INSERT INTO {g.table} ({','.join(columns)}) "
                               f"VALUES ({','.join('?' for _ in columns)})")
    counts = Counter()
    for result in results:
        if result is None:
            continue
        fid, digest, rows = result
        db.execute("INSERT INTO sources VALUES (?,?,?)", (fid, digest, sum(map(len, rows.values()))))
        for table, entries in rows.items():
            db.executemany(statements[table], entries)
            counts[table] += len(entries)
    return counts


def verify(db, main, source_stamp, scanned):
    """Refuse to lose a filing or collapse repeated entries, even on noncanonical returns."""
    db.execute("ATTACH ? AS original", (main.as_uri() + "?mode=ro",))
    expected = db.execute("SELECT count(*) FROM original.returns WHERE return_type='990'").fetchone()[0]
    require(scanned == expected, f"Checked {scanned} of {expected} full returns")
    counts = {}
    for g in GROUPS:
        table = g.table
        db.execute(f"CREATE INDEX IF NOT EXISTS idx_{g.tag} ON {table}(filing_id)")
        loss = db.execute(f"""SELECT filing_id FROM original.{table} o GROUP BY filing_id
            HAVING count(*) > (SELECT count(*) FROM main.{table} n WHERE n.filing_id=o.filing_id)
            LIMIT 1""").fetchone()
        require(not loss, f"Missing archived entries in {table}: {loss}")
        counts[g.tag] = db.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0]
    require(sum(counts.values()) == db.execute("SELECT coalesce(sum(entries),0) FROM sources").fetchone()[0],
            "Schedule R source and table counts disagree")
    require(db.execute("PRAGMA main.quick_check").fetchall() == [("ok",)], "Invalid Schedule R database")
    require(stamp(main) == source_stamp, "Source database changed during backfill")
    db.execute("INSERT INTO completion VALUES(1,?,?,?)",
               (json.dumps(source_stamp), scanned, json.dumps(counts, sort_keys=True)))
    db.commit()
    return counts


def build(main, root, workers, output):
    main, root = Path(main).resolve(strict=True), Path(root).resolve(strict=True)
    source_stamp = stamp(main)
    output = Path(output).resolve()
    require(not output.exists(), f"Refusing to replace {output}")
    temp = output.with_name(output.name + "." + uuid.uuid4().hex + ".building")
    temp.touch(exist_ok=False)
    with closing(ro(main)) as original, closing(sqlite3.connect(temp, uri=True)) as db:
        initialize(db)
        jobs = ((root, *row) for row in original.execute(
            """SELECT filing_id,source_file,ein,tax_year,period_end FROM returns NOT INDEXED
               WHERE return_type='990' ORDER BY rowid"""))
        with ProcessPoolExecutor(max_workers=workers) as pool:
            results = bounded_ordered_executor_map(
                pool, read_source, jobs, chunksize=64, max_pending_batches=3 * workers)
            scanned = 0

            def progress():
                nonlocal scanned
                for scanned, result in enumerate(results, 1):
                    if scanned % 25000 == 0:
                        db.commit()
                        print(f"Checked {scanned:,} returns", flush=True)
                    yield result

            write_rows(db, progress())
        counts = verify(db, main, source_stamp, scanned)
    require(not output.exists(), f"Refusing to replace {output}")
    temp.rename(output)
    return counts


def advance(previous, main, roots):
    """Carry an existing verified backfill into an append-only monthly release."""
    previous, main = Path(previous).resolve(), Path(main).resolve()
    target = history_path(main)
    if not history_path(previous).exists():
        return None
    if target.exists():
        # A restarted monthly stage can reuse only the exact completed pair.
        with closing(ro(main)) as db:
            require(attach_history(db, main), "Missing staged Schedule R history")
        return target
    source_stamp = stamp(main)
    roots = [Path(p).resolve() for p in roots]
    temp = target.with_name(target.name + "." + uuid.uuid4().hex + ".building")
    temp.touch(exist_ok=False)
    with closing(ro(previous)) as prior, closing(sqlite3.connect(temp, uri=True)) as db:
        require(attach_history(prior, previous), "Prior Schedule R history is missing")
        prior.backup(db, name="schedule_history")
        scanned = db.execute("SELECT scanned FROM completion").fetchone()[0]
        db.execute("DELETE FROM completion")
        prior.execute("ATTACH ? AS candidate", (main.as_uri() + "?mode=ro",))
        # A monthly copy retains all old returns. Refuse a rebuild, removal
        # or substitution instead of reusing unrelated archival rows.
        changed = prior.execute("""SELECT p.filing_id FROM main.returns p NOT INDEXED
            LEFT JOIN candidate.returns n ON n.rowid=p.rowid
            WHERE p.return_type='990' AND (p.filing_id IS NOT n.filing_id OR p.ein IS NOT n.ein
                OR p.tax_year IS NOT n.tax_year OR p.period_end IS NOT n.period_end
                OR p.return_type IS NOT n.return_type OR p.source_file IS NOT n.source_file) LIMIT 1""").fetchone()
        require(not changed, f"Prior filing changed during monthly append: {changed}")
        incoming = prior.execute("""SELECT n.filing_id,n.source_file,n.ein,n.tax_year,n.period_end
            FROM candidate.returns n NOT INDEXED LEFT JOIN main.returns p ON p.rowid=n.rowid
            WHERE n.return_type='990' AND p.rowid IS NULL""")
        for fid, path, ein, year, period in incoming:
            root = next((r for r in roots if Path(path).is_relative_to(r)), None)
            require(root is not None, f"{fid}: new filing outside archive")
            write_rows(db, [read_source((root, fid, path, ein, year, period))])
            scanned += 1
        verify(db, main, source_stamp, scanned)
    temp.rename(target)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--xml-root", type=Path, default=configured_xml_root())
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--output", type=Path, help="Default: <main database>.schedule-r.db")
    args = parser.parse_args()
    if not args.xml_root or args.workers < 1:
        parser.error("Provide an archive root and a positive worker count")
    print(json.dumps(build(args.db, args.xml_root, args.workers, args.output or history_path(args.db)), indent=2))
