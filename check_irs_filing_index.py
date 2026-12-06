"""Compare an IRS annual index with the loaded database and locally extracted XML."""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sqlite3
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import common
from download_irs990_xml import OBJECT_ID_RE, XML_FILENAME_RE, compatible_tls_context
from rebuild_irs990_slim_clean import PREFLIGHT_SUPPORTED_RETURN_TYPES
from stage_grant_update import check_space


APP_ID = 0x49525349
MAX_INDEX_BYTES = 256 * 1024 ** 2
MEMBER_COLUMNS = "object_id,batch,form,ein,metadata_sha256"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ledger_connection(path, protected, *, application_id=APP_ID, label="IRS filing discovery ledger"):
    path = path.resolve()
    for item in protected:
        if not item:
            continue
        item = item.resolve()
        for candidate in (item, Path(str(item) + "-wal"), Path(str(item) + "-shm"), Path(str(item) + "-journal")):
            if path == candidate or (path.exists() and candidate.exists() and path.samefile(candidate)):
                raise ValueError("The discovery ledger must be separate from every input.")
    if path.exists() and path.stat().st_size:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as check:
            if check.execute("PRAGMA application_id").fetchone()[0] != application_id:
                raise ValueError(f"The destination is not an {label}.")
    conn = sqlite3.connect(path, timeout=5, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def schema(conn):
    conn.execute(f"PRAGMA application_id={APP_ID}")
    conn.execute("""CREATE TABLE IF NOT EXISTS assets (source TEXT PRIMARY KEY, sha256 TEXT NOT NULL,
        bytes INTEGER NOT NULL, etag TEXT, last_modified TEXT, obtained_at TEXT NOT NULL, skipped_rows INTEGER NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS members (source TEXT NOT NULL, object_id TEXT NOT NULL, batch TEXT NOT NULL,
        form TEXT NOT NULL, ein TEXT NOT NULL, metadata_sha256 TEXT NOT NULL, PRIMARY KEY(source,object_id,batch)) WITHOUT ROWID""")
    conn.execute("""CREATE TABLE IF NOT EXISTS checks (id INTEGER PRIMARY KEY, checked_at TEXT NOT NULL,
        source TEXT NOT NULL, summary_json TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY, started_at TEXT NOT NULL,
        finished_at TEXT, source TEXT NOT NULL, status TEXT NOT NULL, error TEXT, check_id INTEGER)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS member_changes (attempt_id INTEGER NOT NULL, object_id TEXT NOT NULL,
        batch TEXT NOT NULL, change_kind TEXT NOT NULL, previous_sha256 TEXT, current_sha256 TEXT,
        PRIMARY KEY(attempt_id,object_id,batch,change_kind)) WITHOUT ROWID""")
    conn.execute("""CREATE TABLE IF NOT EXISTS open_objects (source TEXT NOT NULL, object_id TEXT NOT NULL,
        status TEXT NOT NULL, PRIMARY KEY(source,object_id)) WITHOUT ROWID""")


class IndexReader(io.RawIOBase):
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.size = 0

    def readable(self):
        return True

    def readinto(self, buf):
        chunk = self.stream.read(len(buf))
        self.size += len(chunk)
        if self.size > MAX_INDEX_BYTES:
            raise ValueError("Annual IRS index exceeds the metadata size limit.")
        self.digest.update(chunk)
        buf[:len(chunk)] = chunk
        return len(chunk)


def read_members(conn, stream, monitor):
    conn.execute("""CREATE TEMP TABLE incoming(object_id TEXT,batch TEXT,form TEXT,ein TEXT,metadata_sha256 TEXT,
        PRIMARY KEY(object_id,batch)) WITHOUT ROWID""")
    raw = IndexReader(stream)
    skipped = 0
    with io.TextIOWrapper(io.BufferedReader(raw), encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh, strict=True)
        required = {"RETURN_TYPE", "EIN", "OBJECT_ID"}
        if not required.issubset(reader.fieldnames or ()) or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("Unrecognized annual index header.")
        for i, row in enumerate(reader):
            if i % 20000 == 0:
                monitor()
            if None in row or any(v is None for v in row.values()):
                raise ValueError(f"Incomplete annual index row at line {reader.line_num}.")
            oid = row["OBJECT_ID"].strip()
            if not oid:
                skipped += 1
                continue
            match = OBJECT_ID_RE.fullmatch(oid)
            if not match:
                raise ValueError(f"Invalid IRS object ID at line {reader.line_num}.")
            oid = match["object_id"]
            batch = (row.get("XML_BATCH_ID") or "").strip()
            form = row["RETURN_TYPE"].strip().upper()
            ein = row["EIN"].strip().replace("-", "")
            digest = hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            result = conn.execute("INSERT OR IGNORE INTO incoming VALUES (?,?,?,?,?)", (oid,batch,form,ein,digest))
            if not result.rowcount:
                previous = conn.execute("SELECT metadata_sha256 FROM incoming WHERE object_id=? AND batch=?", (oid,batch)).fetchone()[0]
                if previous != digest:
                    raise ValueError(f"Conflicting rows for IRS object {oid} in batch {batch}.")
    if not conn.execute("SELECT 1 FROM incoming LIMIT 1").fetchone():
        raise ValueError("Annual index contains no filing object IDs.")
    return raw.digest.hexdigest(), raw.size, skipped


def request_index(url, method, headers=None):
    request = Request(url, method=method, headers={"Accept-Encoding": "identity", **(headers or {})})
    response = urlopen(request, timeout=40, context=compatible_tls_context())
    if response.geturl() != url:
        response.close()
        raise ValueError("IRS index redirected away from the requested annual CSV.")
    return response


def inspect_asset(conn, stack, index, year, remote, monitor, attempt):
    url = f"https://apps.irs.gov/pub/epostcard/990/xml/{year}/index_{year}.csv"
    head = {}
    stream = None
    if remote:
        with request_index(url, "HEAD") as response:
            head = {k:response.headers.get(k) for k in ("ETag","Last-Modified","Content-Length")}
        previous = conn.execute("SELECT * FROM assets WHERE source=?", (url,)).fetchone()
        headers = {}
        if previous and previous["etag"]:
            headers["If-None-Match"] = previous["etag"]
        elif previous and previous["last_modified"]:
            headers["If-Modified-Since"] = previous["last_modified"]
        same_size = index and (not head["Content-Length"] or int(head["Content-Length"]) == index.stat().st_size)
        if (previous and previous["etag"] and not previous["etag"].startswith("W/") and previous["etag"] == head["ETag"]
                and head["Content-Length"] and int(head["Content-Length"]) == previous["bytes"]):
            return url, "recorded_provider_index", head, dict(previous), None
        if not previous and same_size:
            mode = "local_index_remote_equivalence_unverified"
        else:
            if head["Content-Length"] and int(head["Content-Length"]) > MAX_INDEX_BYTES:
                raise ValueError("Advertised index is larger than the metadata limit.")
            try:
                stream = stack.enter_context(request_index(url, "GET", headers))
            except HTTPError as exc:
                if exc.code != 304 or previous is None or not headers:
                    raise
                exc.close()
                if ((head["Content-Length"] and int(head["Content-Length"]) != previous["bytes"]) or
                        (head["ETag"] and previous["etag"] and head["ETag"] != previous["etag"])):
                    raise ValueError("Provider returned contradictory index validators.")
                return url, "recorded_provider_index", head, dict(previous), None
            source, mode = url, "read_provider_index"
            if (head["ETag"] and stream.headers.get("ETag") and head["ETag"] != stream.headers.get("ETag")):
                raise ValueError("The provider index changed between the header check and transfer.")
            head = {k:stream.headers.get(k) or head.get(k) for k in head}
    else:
        mode = "read_local_index"
    if stream is None:
        source = index.resolve().as_uri()
        stream = stack.enter_context(index.open("rb"))
    sha, size, skipped = read_members(conn, stream, monitor)
    if source == url and head["Content-Length"] and size != int(head["Content-Length"]):
        raise ValueError("Incomplete annual provider index transfer.")
    meta = dict(sha256=sha, bytes=size, skipped_rows=skipped, obtained_at=now(),
                etag=head.get("ETag") if source == url else None,
                last_modified=head.get("Last-Modified") if source == url else None)
    old = conn.execute("SELECT sha256 FROM assets WHERE source=?", (source,)).fetchone()
    removed = conn.execute("""SELECT count(*) FROM members m WHERE source=?
        AND NOT EXISTS (SELECT 1 FROM incoming n WHERE n.object_id=m.object_id AND n.batch=m.batch)""", (source,)).fetchone()[0]
    changed = conn.execute("""SELECT count(*) FROM incoming n JOIN members m USING(object_id,batch)
        WHERE m.source=? AND m.metadata_sha256<>n.metadata_sha256""", (source,)).fetchone()[0]
    added = conn.execute("""SELECT count(*) FROM incoming n WHERE NOT EXISTS (
        SELECT 1 FROM members m WHERE m.source=? AND m.object_id=n.object_id AND m.batch=n.batch)""", (source,)).fetchone()[0]
    if not old or old[0] != sha:
        if old:
            conn.execute("""INSERT INTO member_changes
                SELECT ?,n.object_id,n.batch,CASE WHEN m.object_id IS NULL THEN 'added' ELSE 'changed' END,m.metadata_sha256,n.metadata_sha256
                FROM incoming n LEFT JOIN members m ON m.source=? AND m.object_id=n.object_id AND m.batch=n.batch
                WHERE m.object_id IS NULL OR m.metadata_sha256<>n.metadata_sha256""", (attempt,source))
            conn.execute("""INSERT INTO member_changes SELECT ?,m.object_id,m.batch,'removed',m.metadata_sha256,NULL
                FROM members m WHERE m.source=? AND NOT EXISTS(SELECT 1 FROM incoming n WHERE n.object_id=m.object_id AND n.batch=m.batch)""",
                         (attempt,source))
        conn.execute("DELETE FROM members WHERE source=?", (source,))
        conn.execute(f"INSERT INTO members SELECT ?,{MEMBER_COLUMNS} FROM incoming", (source,))
    conn.execute("""INSERT INTO assets VALUES (:source,:sha256,:bytes,:etag,:last_modified,:obtained_at,:skipped_rows)
        ON CONFLICT(source) DO UPDATE SET sha256=excluded.sha256,bytes=excluded.bytes,etag=excluded.etag,
        last_modified=excluded.last_modified,obtained_at=CASE WHEN assets.sha256=excluded.sha256 THEN assets.obtained_at ELSE excluded.obtained_at END,
        skipped_rows=excluded.skipped_rows""", {"source":source, **meta})
    stored = dict(conn.execute("SELECT * FROM assets WHERE source=?", (source,)).fetchone())
    return source, mode, head, stored, dict(previous_sha256=old[0] if old else None, added=added, changed=changed, removed=removed)


def compare_coverage(conn, source, inventory, roots, monitor):
    filters = ",".join("?" for _ in PREFLIGHT_SUPPORTED_RETURN_TYPES)
    forms = sorted(PREFLIGHT_SUPPORTED_RETURN_TYPES)
    # The filing_id range uses the normal BINARY index even for legacy mixed-case suffixes.
    rows = conn.execute(f"""SELECT m.object_id,m.form,m.ein,r.filing_id,r.ein loaded_ein,r.return_type
        FROM members m LEFT JOIN current_release.returns r ON r.filing_id>=m.object_id AND r.filing_id<m.object_id||char(127)
          AND lower(r.filing_id) IN (m.object_id,m.object_id||'_public',m.object_id||'_private')
        WHERE m.source=? AND m.form IN ({filters})""", (source, *forms))
    status = {}
    for oid, form, ein, filing, loaded_ein, rtype in rows:
        if filing and ((loaded_ein and ein and loaded_ein != ein) or form != (rtype or "").upper()):
            status[oid] = "loaded_metadata_conflict"
        elif filing and status.get(oid) != "loaded_metadata_conflict":
            status[oid] = "loaded"
        else:
            status.setdefault(oid, "unlocated")
    wanted = {oid for oid, tag in status.items() if tag == "unlocated"}
    if inventory and wanted:
        result = conn.execute(f"""SELECT DISTINCT m.object_id FROM members m CROSS JOIN inventory.source_files f ON f.object_id=m.object_id
            WHERE m.source=? AND m.form IN ({filters})""", (source, *forms))
        for (oid,) in result:
            if oid in wanted:
                status[oid] = "inventory_record_only"
    if roots and wanted:
        def fail(error):
            raise error
        seen = set()
        for root in roots:
            for folder, _, names in os.walk(root, onerror=fail, followlinks=False):
                monitor()
                for name in names:
                    match = XML_FILENAME_RE.fullmatch(name)
                    if match and match["object_id"] in wanted:
                        oid = match["object_id"]
                        status[oid] = "multiple_local_copies_review" if oid in seen else "extracted_on_disk"
                        seen.add(oid)
    conn.execute("DELETE FROM open_objects WHERE source=?", (source,))
    conn.executemany("INSERT INTO open_objects VALUES (?,?,?)",
                     ((source,oid,tag) for oid,tag in status.items() if tag != "loaded"))
    batches = defaultdict(Counter)
    for oid, batch, form in conn.execute("SELECT object_id,batch,form FROM members WHERE source=?", (source,)):
        batches[batch or "(unassigned)"][status[oid] if form in forms else "outside_supported_forms"] += 1
    return dict(sorted(batches.items())), dict(Counter(status.values()))


def check(db, index, ledger, year, remote=False, inventory=None, root=None, min_free_gib=200, *, extra_roots=()):
    if not math.isfinite(min_free_gib) or min_free_gib < 0 or not (2000 <= year <= 9999):
        raise ValueError("Invalid reserve or index year.")
    if not remote and index is None:
        raise ValueError("Supply a local index or request the provider's annual CSV.")
    for file in (db,index,inventory):
        if file and not file.is_file():
            raise FileNotFoundError(file)
    locations = {p.resolve() for p in (root, *extra_roots) if p is not None}
    for location in locations:
        if not location.is_dir():
            raise NotADirectoryError(location)
    # Count a file once when the selected archive and staging paths overlap.
    roots = sorted(p for p in locations if locations.isdisjoint(p.parents))
    def monitor():
        check_space([ledger.parent],min_free_gib)
    monitor()
    with ExitStack() as stack:
        conn = stack.enter_context(closing(ledger_connection(ledger,[db,index,inventory,common.DB_PATH,common.GRANT_WORK_DB_PATH])))
        conn.execute("ATTACH DATABASE ? AS current_release", (db.resolve().as_uri()+"?mode=ro",))
        if inventory:
            conn.execute("ATTACH DATABASE ? AS inventory", (inventory.resolve().as_uri()+"?mode=ro",))
        schema(conn)
        intended = f"IRS annual index {year}" if remote else index.resolve().as_uri()
        attempt = conn.execute("INSERT INTO attempts(started_at,source,status) VALUES (?,?,'started')", (now(),intended)).lastrowid
        conn.commit()
        try:
            # Serialize refreshes while reading the attached sources in a single snapshot.
            conn.execute("UPDATE attempts SET status='in_progress' WHERE id=?", (attempt,))
            source, mode, headers, meta, delta = inspect_asset(conn,stack,index,year,remote,monitor,attempt)
            batches, counts = compare_coverage(conn,source,inventory,roots,monitor)
            result = dict(checked_at=now(), source=source, index_status=mode, sha256=meta["sha256"], index_bytes=meta["bytes"],
                          index_first_verified_at=meta["obtained_at"], index_transfer_bytes=meta["bytes"] if mode=="read_provider_index" else 0,
                          rows_without_object_id=meta["skipped_rows"], remote_headers=headers, change=delta,
                          supported_objects=counts, batches=batches, database=str(db.resolve()),
                          inventory_database=str(inventory.resolve()) if inventory else None,
                          scanned_extracted_root=str(root.resolve()) if root else None,
                          scanned_extracted_roots=[str(p) for p in roots], archive_downloads=0)
            check_id = conn.execute("INSERT INTO checks(checked_at,source,summary_json) VALUES (?,?,?)",
                                    (result["checked_at"],source,json.dumps(result,sort_keys=True))).lastrowid
            conn.execute("UPDATE attempts SET finished_at=?,status='complete',check_id=? WHERE id=?", (now(),check_id,attempt))
            monitor()
            conn.commit()
            return result
        except Exception as exc:
            conn.rollback()
            conn.execute("UPDATE attempts SET finished_at=?,status='failed',error=? WHERE id=?", (now(),str(exc),attempt))
            conn.commit()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=common.DB_PATH)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--index", type=Path, help="An already obtained annual IRS index CSV")
    parser.add_argument("--check-remote", action="store_true", help="Check the annual provider CSV. Never opens a filing ZIP.")
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--inventory-db", type=Path)
    parser.add_argument("--xml-root", type=Path, action="append", default=[], help="Extracted XML directory, repeat for a separate staging tree")
    parser.add_argument("--min-free-gib", type=float, default=200)
    a = parser.parse_args()
    print(json.dumps(check(a.db,a.index,a.ledger,a.year,a.check_remote,a.inventory_db,
                           next(iter(a.xml_root),None),a.min_free_gib,extra_roots=a.xml_root[1:]),indent=2))


if __name__ == "__main__":
    main()
