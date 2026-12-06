"""Acquire verified new IRS monthly filings in a separate staging directory."""

import argparse
import hashlib
import json
import math
import os
import shutil
import sqlite3
import tempfile
import zipfile
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path, PurePosixPath

from check_irs_filing_index import now, request_index
from inspect_irs_filing_batches import (
    catalog,
    catalog_digest,
    inspect_batch,
    local_state,
)
from plan_grant_update import file_digest
from rebuild_irs990_slim_clean import PREFLIGHT_SUPPORTED_RETURN_TYPES, preflight_file
from stage_grant_update import check_space

RECEIPT_ID = 0x49525358
CHUNK = 1024**2


def receipt(path):
    if path.exists() and path.stat().st_size:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as c:
            if c.execute("PRAGMA application_id").fetchone()[0] != RECEIPT_ID:
                raise ValueError(f"Unrecognized acquisition receipt {path}.")
    c = sqlite3.connect(path, timeout=1)
    c.row_factory = sqlite3.Row
    c.execute(f"PRAGMA application_id={RECEIPT_ID}")
    c.execute("CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY,value TEXT NOT NULL)")
    c.execute("""CREATE TABLE IF NOT EXISTS files (object_id TEXT PRIMARY KEY, archive_member TEXT NOT NULL,
        xml_sha256 TEXT NOT NULL, xml_bytes INTEGER NOT NULL, crc32 INTEGER NOT NULL, extracted_at TEXT NOT NULL,
        disposition TEXT, preflight_json TEXT)""")
    c.commit()
    return c


def store(c, name, value):
    c.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (name, json.dumps(value, sort_keys=True)))


def meta(c):
    return {k: json.loads(v) for k, v in c.execute("SELECT name,value FROM metadata")}


def download(report, path, reserve):
    """Resume a revision-bound temporary ZIP. A full response to a resume never replaces it."""
    size = report["bytes"]
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError(f"Unexpected partial download path {path}.")
    start = path.stat().st_size if path.exists() else 0
    if start > size:
        raise ValueError(f"The partial ZIP exceeds the recorded size: {path}.")
    if start == size:
        return 0
    etag = report.get("etag")
    if etag and not etag.startswith("W/"):
        condition = {"If-Match": etag}
    elif report.get("last_modified"):
        condition = {"If-Unmodified-Since": report["last_modified"]}
    else:
        raise ValueError("A publisher revision is required before acquiring an archive.")
    if start:
        condition["Range"] = f"bytes={start}-"
    with request_index(report["url"], "GET", condition) as response:
        if (
            response.status != (206 if start else 200)
            or (start and response.headers.get("Content-Range") != f"bytes {start}-{size - 1}/{size}")
            or (etag and response.headers.get("ETag") != etag)
            or (
                report.get("last_modified")
                and response.headers.get("Last-Modified") != report["last_modified"]
            )
        ):
            raise ValueError("The IRS ZIP response differs from the inspected revision.")
        with path.open("ab" if path.exists() else "xb") as f:
            remaining = size - start
            while remaining:
                check_space([path.parent], reserve)
                chunk = response.read(min(CHUNK, remaining))
                if not chunk:
                    raise ValueError(f"Incomplete ZIP download; retained {path} for retry.")
                f.write(chunk)
                remaining -= len(chunk)
            if response.read(1):
                raise ValueError("The IRS ZIP exceeds its advertised size.")
    return size - start


def checked_file(path, size, expected):
    if (
        not path.is_file()
        or path.is_symlink()
        or path.stat().st_size != size
        or file_digest(path) != expected
    ):
        raise ValueError(f"Staged XML differs from its acquisition receipt: {path}")


def write_member(archive, item, path, scratch):
    """Keep the original filing name and never overwrite an independent file."""
    block = hashlib.sha256()
    temp = None
    try:
        with (
            tempfile.NamedTemporaryFile(dir=scratch, prefix="xml-", delete=False) as dest,
            archive.open(item) as src,
        ):
            temp = Path(dest.name)
            while chunk := src.read(CHUNK):
                block.update(chunk)
                dest.write(chunk)
        sha = block.hexdigest()
        if temp.stat().st_size != item.file_size:
            raise ValueError(f"Incorrect expanded size for {item.filename}")
        try:
            if os.name == "nt":
                temp.rename(path)
            else:
                os.link(temp, path)
        except FileExistsError:
            checked_file(path, item.file_size, sha)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return sha


def preflight(c, folder, members, workers, reserve):
    """Run the app's real extractor; its warnings and rejected rows stay in the receipt."""
    pool = ProcessPoolExecutor(max_workers=workers) if workers > 1 else nullcontext()
    with pool as executor:
        while batch := c.execute(
            "SELECT object_id,archive_member FROM files WHERE disposition IS NULL LIMIT 250"
        ).fetchall():
            check_space([folder], reserve)
            paths = [str(folder / PurePosixPath(r["archive_member"]).name) for r in batch]
            checks = (
                executor.map(preflight_file, paths, chunksize=12)
                if executor
                else map(preflight_file, paths)
            )
            for r, audit in zip(batch, checks, strict=True):
                form, ein = members[r["object_id"]]
                if (
                    audit["status"] != "ok"
                    or audit["ein"] != ein
                    or audit["return_type"] != form
                    or form not in audit["recognized_forms"]
                ):
                    disposition = "review"
                else:
                    disposition = "preflight_with_caveats" if audit["caveats"] else "preflight_ok"
                c.execute(
                    "UPDATE files SET disposition=?,preflight_json=? WHERE object_id=?",
                    (disposition, json.dumps(audit, sort_keys=True), r["object_id"]),
                )
            c.commit()


def stage_batch(batch, state, archive_dir, out, workers, reserve):
    folder = out / batch
    scratch = out / ".acquisition" / batch
    folder.mkdir(parents=True, exist_ok=True)
    scratch.mkdir(parents=True, exist_ok=True)
    if folder.resolve() != folder or scratch.resolve() != scratch:
        raise ValueError("Staging paths must stay inside the selected directory.")
    partial = scratch / "publisher.zip.part"
    with (
        closing(sqlite3.connect(scratch / "acquire.lock", timeout=1)) as lock,
        closing(receipt(scratch / "receipt.sqlite")) as c,
    ):
        lock.execute("BEGIN EXCLUSIVE")
        saved = meta(c)
        if saved and saved.get("members_sha256") != state["members_sha256"]:
            raise ValueError(
                f"The indexed members changed since staging {batch}; reconcile the prior acquisition receipt."
            )
        existing = {}
        for r in c.execute("SELECT * FROM files"):
            oid = r["object_id"]
            checked_file(folder / PurePosixPath(r["archive_member"]).name, r["xml_bytes"], r["xml_sha256"])
            existing[oid] = r
        if "completed_at" in saved:
            if len(existing) != saved["file_count"]:
                raise ValueError("Incomplete acquisition receipt.")
            if partial.exists() and saved.get("temporary_zip_sha256") == file_digest(partial):
                partial.unlink()
            return {**saved, "status": "previously_staged", "archive_transfer_bytes_this_run": 0}
        report = saved.get("inspection") or inspect_batch(batch, state, archive_dir)
        if (
            "inspection" in saved
            and "local_archive" not in report
            and (state.get("local_archives") or state.get("archived_members"))
            and (not partial.exists() or partial.stat().st_size < report["bytes"])
        ):
            current_archive = inspect_batch(batch, state, archive_dir)
            if current_archive["status"] != "use_local_archive":
                return current_archive
            if current_archive["archive_catalog_sha256"] != report["archive_catalog_sha256"]:
                raise ValueError(
                    "The newly located local ZIP differs from the inspected provider revision."
                )
            report = current_archive
            store(c, "inspection", report)
            c.commit()
        if report["status"] not in {"new_batch", "use_local_archive"}:
            return report
        members = state["members"]
        current = {
            oid for oid, (form, _) in members.items() if form in PREFLIGHT_SUPPORTED_RETURN_TYPES
        } - state["held"]
        # If interrupted after renaming a validated XML, the original verified ZIP can
        # recover its receipt. All such local files still undergo a content comparison.
        local_files = {p.name for p in folder.iterdir() if p.is_file()}
        archive = Path(report["local_archive"]) if "local_archive" in report else partial
        if "inspection" not in saved:
            for key, val in (
                ("batch", batch),
                ("index_sha256", state["index_sha256"]),
                ("members_sha256", state["members_sha256"]),
                ("inspection", report),
                ("started_at", now()),
            ):
                store(c, key, val)
            c.commit()
        check_space([out], reserve)
        remaining_zip = (
            max(0, report["bytes"] - (partial.stat().st_size if partial.exists() else 0))
            if archive == partial
            else 0
        )
        remaining_xml = max(
            0, report["expanded_supported_bytes"] - sum(r["xml_bytes"] for r in existing.values())
        )
        if shutil.disk_usage(out).free < (reserve + 5) * 1024**3 + remaining_zip + remaining_xml:
            raise ValueError(f"Insufficient free space for the expected ZIP and XML in {batch}.")
        transferred = 0
        if archive == partial:
            if state["held"] and (not partial.exists() or partial.stat().st_size < report["bytes"]):
                return {**report, "status": "partly_obtained", "archive_transfer_bytes_this_run": 0}
            transferred = download(report, partial, reserve)
        sha = file_digest(archive)
        if saved.get("archive_sha256") and sha != saved["archive_sha256"]:
            raise ValueError("The archive differs from the recorded acquisition.")
        store(c, "archive_sha256", sha)
        c.commit()
        with zipfile.ZipFile(archive) as z:
            files = catalog(z)
            if files.keys() != members.keys() or catalog_digest(files) != report["archive_catalog_sha256"]:
                raise ValueError(
                    f"Actual ZIP membership or content manifest differs from the inspected archive for {batch}."
                )
            for oid, item in files.items():
                if oid in existing or members[oid][0] not in PREFLIGHT_SUPPORTED_RETURN_TYPES:
                    continue
                filename = PurePosixPath(item.filename).name
                if oid not in current and filename not in local_files:
                    continue
                check_space([out], reserve)
                digest = write_member(z, item, folder / filename, scratch)
                c.execute(
                    "INSERT INTO files VALUES (?,?,?,?,?,?,NULL,NULL)",
                    (oid, item.filename, digest, item.file_size, item.CRC, now()),
                )
                existing[oid] = None
                if len(existing) % 250 == 0:
                    c.commit()
        c.commit()
        if current - existing.keys():
            raise ValueError("Some missing filings did not reach staging.")
        preflight(c, folder, members, workers, reserve)
        totals = dict(c.execute("SELECT disposition,count(*) FROM files GROUP BY disposition"))
        if None in totals or sum(totals.values()) != len(existing):
            raise ValueError("Incomplete filing preflight.")
        for key, value in (
            ("completed_at", now()),
            ("file_count", len(existing)),
            ("preflight_totals", totals),
            ("temporary_zip_sha256", sha if archive == partial else None),
        ):
            store(c, key, value)
        c.commit()
        if archive == partial:
            partial.unlink()
        return {**meta(c), "status": "staged", "archive_transfer_bytes_this_run": transferred}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("ledger", "db", "inventory-db", "archive-dir", "staging-root"):
        p.add_argument("--" + key, type=Path, required=True)
    p.add_argument("--xml-root", type=Path, action="append", required=True)
    p.add_argument("--batch", action="append", required=True)
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--min-free-gib", type=float, default=200)
    p.add_argument(
        "--execute",
        action="store_true",
        help="Acquire and validate separate staged XML files. Default inspects coverage.",
    )
    args = p.parse_args()
    if not 1 <= args.workers <= 16 or not math.isfinite(args.min_free_gib) or args.min_free_gib < 0:
        p.error("Invalid worker count or disk reserve.")
    root = args.staging_root.resolve()
    for source in (args.archive_dir, *args.xml_root):
        source = source.resolve(strict=True)
        if not source.is_dir() or root == source or root in source.parents or source in root.parents:
            p.error("Staging must be separate from the installed archive and extracted XML directories.")
    roots = [*args.xml_root, *([root] if root.is_dir() else [])]
    states = local_state(args.ledger, args.db, args.inventory_db, roots, args.batch, args.archive_dir)
    for batch, state in states.items():
        result = (
            stage_batch(batch, state, args.archive_dir, root, args.workers, args.min_free_gib)
            if args.execute
            else inspect_batch(batch, state, args.archive_dir)
        )
        print(json.dumps(result, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
