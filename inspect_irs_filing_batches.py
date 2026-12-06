"""Inspect IRS ZIP member lists and compare them to the annual index and local holdings."""

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path, PurePosixPath

from check_irs_filing_index import APP_ID, request_index
from download_irs990_xml import XML_FILENAME_RE
from plan_grant_update import file_digest
from rebuild_irs990_slim_clean import PREFLIGHT_SUPPORTED_RETURN_TYPES

BATCH_RE = re.compile(r"((?:19|20)[0-9]{2})_TEOS_XML_(?:0[1-9]|1[0-2])[A-Z]")


class RemoteDirectory:
    """Seekable bounded range reads for zipfile's central-directory lookup."""

    def __init__(self, url):
        self.url = url
        self.position = 0
        self.transferred = 0
        with request_index(url, "GET", {"Range": "bytes=0-0"}) as response:
            match = re.fullmatch(r"bytes 0-0/([0-9]+)", response.headers.get("Content-Range", ""))
            if response.status != 206 or not match:
                raise ValueError("Provider does not support bounded ZIP inspection.")
            self.size = int(match[1])
            self.etag = response.headers.get("ETag")
            self.modified = response.headers.get("Last-Modified")
            if len(response.read(2)) != 1:
                raise ValueError("Invalid ZIP range response.")
            self.transferred += 1
        if self.etag and not self.etag.startswith("W/"):
            self.condition = {"If-Match": self.etag}
        elif self.modified:
            self.condition = {"If-Unmodified-Since": self.modified}
        else:
            raise ValueError("Provider did not identify a stable ZIP revision.")

    def tell(self):
        return self.position

    def seekable(self):
        return True

    def seek(self, offset, whence=io.SEEK_SET):
        self.position = (0, self.position, self.size)[whence] + offset
        if self.position < 0:
            raise OSError("Seek before start of ZIP")
        return self.position

    def read(self, size=-1):
        start = self.position
        stop = self.size if size < 0 else min(self.size, start + size)
        if stop <= start:
            return b""
        if stop - start > 64 * 1024**2 or self.transferred + stop - start > 128 * 1024**2:
            raise ValueError("ZIP directory exceeds the metadata read limit.")
        headers = {**self.condition, "Range": f"bytes={start}-{stop - 1}"}
        with request_index(self.url, "GET", headers) as response:
            if (
                response.status != 206
                or response.headers.get("Content-Range") != f"bytes {start}-{stop - 1}/{self.size}"
                or (self.etag and response.headers.get("ETag") != self.etag)
                or (self.modified and response.headers.get("Last-Modified") != self.modified)
            ):
                raise ValueError("ZIP range or provider revision changed during inspection.")
            chunk = response.read(stop - start + 1)
            if len(chunk) != stop - start:
                raise ValueError("Incomplete ZIP directory range.")
        self.position = stop
        self.transferred += len(chunk)
        return chunk


def catalog(archive):
    files = {}
    for item in archive.infolist():
        if item.is_dir():
            continue
        path = PurePosixPath(item.filename)
        if path.is_absolute() or ".." in path.parts or "\\" in item.filename or ":" in item.filename:
            raise ValueError(f"Unexpected archive path {item.filename!r}.")
        if path.suffix.lower() != ".xml":
            continue
        name = XML_FILENAME_RE.fullmatch(path.name)
        if not name or item.flag_bits & 1 or (item.external_attr >> 28) == 10:
            raise ValueError(f"Unrecognized XML member {item.filename!r}.")
        oid = name["object_id"]
        if oid in files:
            raise ValueError(f"Multiple archive members claim object {oid}.")
        files[oid] = item
    if not files:
        raise ValueError("The ZIP has no recognized filing members.")
    return files


def catalog_digest(files):
    digest = hashlib.sha256()
    for oid, item in sorted(files.items()):
        row = (oid, item.filename, item.CRC, item.file_size, item.compress_size)
        digest.update(json.dumps(row, separators=(",", ":")).encode() + b"\n")
    return digest.hexdigest()


def local_state(ledger, db, inventory, roots, batches, archive_root=None):
    """Confirm every batch member against current files and both read-only databases."""
    if not roots or not all(p.is_dir() for p in roots):
        raise ValueError("Provide the existing extracted XML root(s).")
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True)) as c:
        if c.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
            raise ValueError("Select a verified IRS discovery ledger.")
        c.execute("ATTACH DATABASE ? AS published", (db.resolve().as_uri() + "?mode=ro",))
        c.execute("ATTACH DATABASE ? AS inventory", (inventory.resolve().as_uri() + "?mode=ro",))
        c.execute("BEGIN")
        result = {}
        for batch in batches:
            code = BATCH_RE.fullmatch(batch)
            if not code:
                raise ValueError(f"Unrecognized IRS monthly ZIP identifier {batch!r}.")
            url = f"https://apps.irs.gov/pub/epostcard/990/xml/{code[1]}"
            index = f"{url}/index_{code[1]}.csv"
            posted = c.execute("SELECT sha256 FROM assets WHERE source=?", (index,)).fetchone()
            if not posted:
                raise ValueError(f"Check the IRS provider index for {code[1]} first.")
            members, held = {}, set()
            fingerprint = hashlib.sha256()
            for oid, form, ein, metadata, known in c.execute(
                """SELECT m.object_id,m.form,m.ein,m.metadata_sha256,
                EXISTS (SELECT 1 FROM published.returns r WHERE r.filing_id>=m.object_id AND r.filing_id<m.object_id||char(127)
                        AND lower(r.filing_id) IN (m.object_id,m.object_id||'_public',m.object_id||'_private'))
                OR EXISTS (SELECT 1 FROM inventory.source_files i WHERE i.object_id=m.object_id)
                OR EXISTS (SELECT 1 FROM open_objects o WHERE o.source=m.source AND o.object_id=m.object_id AND o.status<>'unlocated')
                FROM members m WHERE m.source=? AND m.batch=? ORDER BY m.object_id""",
                (index, batch),
            ):
                members[oid] = (form, ein)
                fingerprint.update(f"{oid} {metadata}\n".encode())
                if known:
                    held.add(oid)
            result[batch] = dict(
                index=index,
                index_sha256=posted[0],
                members_sha256=fingerprint.hexdigest(),
                url=f"{url}/{batch}.zip",
                members=members,
                held=held,
                local_archives=[],
            )
    by_id = {}
    for batch, item in result.items():
        for oid in item["members"]:
            by_id.setdefault(oid, []).append(batch)
    if by_id:

        def fail(error):
            raise error

        zip_names = {(name + ".zip").lower(): name for name in batches}
        zip_paths = set()
        scan_roots = {Path(p).resolve(strict=True) for p in roots}
        if archive_root is not None:
            scan_roots.add(Path(archive_root).resolve(strict=True))
        for root in sorted(scan_roots):
            if any(parent in scan_roots for parent in root.parents):
                continue
            for folder, _, names in os.walk(root, onerror=fail, followlinks=False):
                for name in names:
                    if name.lower().endswith(".zip"):
                        path = Path(folder) / name
                        zip_paths.add(path)
                        if name.lower() in zip_names:
                            result[zip_names[name.lower()]]["local_archives"].append(path)
                    match = XML_FILENAME_RE.fullmatch(name)
                    if match:
                        for batch in by_id.get(match["object_id"], ()):
                            result[batch]["held"].add(match["object_id"])
        missing = {
            b
            for b, s in result.items()
            if any(
                oid not in s["held"] and f in PREFLIGHT_SUPPORTED_RETURN_TYPES
                for oid, (f, _) in s["members"].items()
            )
        }
        # Renamed or mixed archives can contain indexed XML with no extracted copy.
        if missing:
            for path in sorted(zip_paths):
                with zipfile.ZipFile(path) as archive:
                    ids = set()
                    for info in archive.infolist():
                        match = XML_FILENAME_RE.fullmatch(PurePosixPath(info.filename).name)
                        if match and not info.is_dir():
                            ids.add(match["object_id"])
                for batch in missing:
                    s = result[batch]
                    if ids == s["members"].keys():
                        if path not in s["local_archives"]:
                            s["local_archives"].append(path)
                    elif overlap := ids & s["members"].keys():
                        s.setdefault("mixed_archives", []).append(str(path))
                        s.setdefault("archived_members", set()).update(overlap)
    return result


def inspect_batch(batch, state, archive_dir):
    members, held = state["members"], state["held"]
    wanted = {oid for oid, (form, _) in members.items() if form in PREFLIGHT_SUPPORTED_RETURN_TYPES} - held
    direct = archive_dir / (batch + ".zip")
    local_paths = sorted({p.resolve() for p in [direct, *state.get("local_archives", ())] if p.is_file()})
    local = local_paths[0] if local_paths else direct
    report = dict(
        batch=batch,
        url=state["url"],
        index=state["index"],
        index_sha256=state["index_sha256"],
        index_members=len(members),
        already_obtained=len(held),
        missing_supported=len(wanted),
        metadata_transfer_bytes=0,
    )
    if not members:
        return {**report, "status": "index_batch_mapping_required"}
    if not wanted:
        return {**report, "status": "already_covered"}
    if state.get("archived_members") and not local_paths:
        return {
            **report,
            "status": "partly_archived",
            "archived_members": len(state["archived_members"]),
            "mixed_archives": state["mixed_archives"],
        }
    if len(local_paths) > 1 and len({file_digest(p) for p in local_paths}) > 1:
        return {
            **report,
            "status": "conflicting_local_archives",
            "local_archives": list(map(str, local_paths)),
        }
    source = local if local.is_file() else RemoteDirectory(state["url"])
    with zipfile.ZipFile(source) as archive:
        files = catalog(archive)
    if isinstance(source, RemoteDirectory):
        report.update(
            metadata_transfer_bytes=source.transferred,
            bytes=source.size,
            etag=source.etag,
            last_modified=source.modified,
        )
    else:
        report.update(bytes=local.stat().st_size, local_archive=str(local.resolve()))
    foreign = files.keys() - members.keys()
    absent = members.keys() - files.keys()
    report.update(
        archive_xml_members=len(files),
        archive_catalog_sha256=catalog_digest(files),
        unexpected_members=len(foreign),
        index_members_absent=len(absent),
        unexpected_sample=sorted(foreign)[:8],
        absent_sample=sorted(absent)[:8],
        expanded_supported_bytes=sum(files[oid].file_size for oid in wanted & files.keys()),
    )
    if foreign or absent:
        status = "review_archive_membership"
    elif local.is_file():
        status = "use_local_archive"
    elif held:
        status = "partly_obtained"
    else:
        status = "new_batch"
    return {**report, "status": status}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("ledger", "db", "inventory-db", "archive-dir"):
        p.add_argument("--" + name, required=True, type=Path)
    p.add_argument("--xml-root", required=True, type=Path, action="append")
    p.add_argument("--batch", required=True, action="append")
    args = p.parse_args()
    if not args.archive_dir.is_dir():
        p.error("The existing local ZIP directory is required.")
    states = local_state(
        args.ledger, args.db, args.inventory_db, args.xml_root, args.batch, args.archive_dir
    )
    print(json.dumps([inspect_batch(b, s, args.archive_dir) for b, s in states.items()], indent=2))


if __name__ == "__main__":
    main()
