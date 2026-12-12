"""Stage changed public reference datasets from a sealed release and source observations."""

from __future__ import annotations

import csv
import errno
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import zipfile
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request

import build_screening_sidecar as screening
import check_reference_updates as checks
import fac_bulk
import fac_revision_sources
import olms
from release_bundle import digest, load, require, ro, utc, write

CHANGED = {"changed", "not_in_release"}


def link(source, target):
    source = Path(source).resolve(strict=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        require(
            target.samefile(source) or digest(target) == digest(source), f"Existing file differs: {target}"
        )
    else:
        try:
            os.link(source, target)
        except OSError as exc:
            if exc.errno not in {errno.EXDEV, errno.EACCES, errno.EPERM, errno.ENOTSUP}:
                raise
            # Different filesystems cannot share a hard link. Copy this source asset locally once.
            part = target.with_name(target.name + "." + uuid.uuid4().hex + ".part")
            try:
                shutil.copyfile(source, part)
                require(digest(part) == digest(source), f"Local source copy differs: {source}")
                os.replace(part, target)
            finally:
                part.unlink(missing_ok=True)


def bmf_snapshot(rows, base, cache, opener):
    """Pin all four provider versions together. Reuse an acquired revision across attempts."""
    base = Path(base)
    previous = load(base / "manifest.json")
    old = {r["name"]: r for r in previous["files"]}
    require(
        {r["asset"] for r in rows} == set(checks.BMF_FILES) == set(old) and len(rows) == 4,
        "Incomplete BMF observation",
    )
    values = sorted((r["asset"], r.get("etag") or "", r.get("last_modified") or "") for r in rows)
    require(all(etag or date for _, etag, date in values), "Missing BMF provider revision")
    label = hashlib.sha256(json.dumps(values).encode()).hexdigest()[:24]
    dest = Path(cache) / label
    manifest = dest / "manifest.json"
    if manifest.exists():
        receipt = load(manifest)
        require(
            receipt["validators"] == list(map(list, values))
            and len(receipt["files"]) == 4
            and all(digest(dest / r["name"]) == r["sha256"] for r in receipt["files"]),
            "BMF cache mismatch",
        )
        return dest

    dest.mkdir(parents=True, exist_ok=True)
    files = []
    for r in sorted(rows, key=lambda a: a["asset"]):
        name = r["asset"]
        url = "https://www.irs.gov/pub/irs-soi/" + name
        require(
            r["source_url"] == url and r["status"] in CHANGED | {"unchanged", "inconclusive"},
            f"Invalid BMF source for {name}",
        )
        target = dest / name
        headers = {"Accept-Encoding": "identity"}
        for local, request in (("etag", "If-Match"), ("last_modified", "If-Unmodified-Since")):
            if r.get(local):
                headers[request] = r[local]
        if r["status"] == "unchanged":
            require(digest(base / name) == old[name]["sha256"], f"Original BMF hash mismatch: {name}")
            link(base / name, target)
        else:
            part = target.with_suffix(".part")
            try:
                with (
                    opener.open(Request(url, headers=headers), timeout=75) as response,
                    part.open("wb") as out,
                ):
                    require(
                        response.status == 200
                        and response.geturl().startswith("https://www.irs.gov/")
                        and all(
                            not r.get(k) or response.headers.get(h) == r[k]
                            for k, h in (("etag", "ETag"), ("last_modified", "Last-Modified"))
                        ),
                        "BMF changed during download",
                    )
                    for block in iter(lambda: response.read(1024 * 1024), b""):
                        out.write(block)
                        require(out.tell() < 512 * 1024**2, "BMF region exceeded acquisition limit")
                    if response.headers.get("Content-Length"):
                        require(
                            out.tell() == int(response.headers["Content-Length"]), "Incomplete BMF download"
                        )
                os.replace(part, target)
            finally:
                part.unlink(missing_ok=True)
        with target.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            header = next(reader)
            require(header == old[name]["header"], f"BMF columns changed: {name}")
            count = 0
            for row in reader:
                require(
                    len(row) == len(header) and re.fullmatch(r"[0-9]{9}", row[0]), f"Malformed row in {name}"
                )
                count += 1
        require(count > 0, f"Empty BMF region {name}")
        files.append(
            dict(
                name=name,
                url=url,
                bytes=target.stat().st_size,
                rows=count,
                header=header,
                sha256=digest(target),
                expected={"ETag": r.get("etag"), "Last-Modified": r.get("last_modified")},
            )
        )
    for row in rows:
        with opener.open(
            Request(row["source_url"], method="HEAD", headers={"Accept-Encoding": "identity"}), timeout=35
        ) as r:
            require(
                all(
                    not row.get(k) or r.headers.get(h) == row[k]
                    for k, h in (("etag", "ETag"), ("last_modified", "Last-Modified"))
                ),
                "BMF group changed during acquisition",
            )
    write(
        manifest,
        dict(
            source=previous["source"],
            acquired_at=utc(),
            validators=values,
            files=files,
            records=sum(r["rows"] for r in files),
        ),
    )
    return dest


def stage_screening(rows, previous_cache, dest, target):
    groups = {key: group for group, keys in screening.GROUP_FILE_KEYS.items() for key in keys}
    names = {screening.PUBLIC_FILES[key][1]: group for key, group in groups.items()}
    changed = sorted({names[r["asset"]] for r in rows if r["status"] in CHANGED})
    require(changed, "No evidence of a screening source change")
    for group in set(groups.values()):
        name = group + ".current.json"
        manifest = load(previous_cache / name)
        folder = screening._active_group_directory(previous_cache, group)
        for source in folder.iterdir():
            if source.is_file():
                link(source, dest / manifest["relative_directory"] / source.name)
        # Group manifests are movable pointers. Each release has its own copy.
        if not (dest / name).exists():
            write(dest / name, manifest)
    for group in changed:
        marker = dest / (group + ".acquired.json")
        if marker.exists():
            require(
                load(marker)["manifest_sha256"] == digest(dest / (group + ".current.json")),
                "Screening cache changed during resume",
            )
        else:
            obtained = screening.download_groups(dest, [group], True)
            for key, asset in obtained.items():
                observed = next(r for r in rows if r["asset"] == screening.PUBLIC_FILES[key][1])
                if observed.get("provider_bytes") is not None:
                    require(
                        asset.path.stat().st_size == observed["provider_bytes"],
                        "Screening source changed after discovery",
                    )
                metadata = load(asset.path.with_name(asset.path.name + ".metadata.json"))
                for name in ("etag", "last_modified"):
                    if observed.get(name) and metadata.get(name):
                        require(
                            observed[name] == metadata[name], "Screening revision changed during acquisition"
                        )
            write(marker, dict(manifest_sha256=digest(dest / (group + ".current.json"))))
    inputs = screening.inputs_from_cache(dest, tuple(screening.GROUP_FILE_KEYS), {})
    if not target.exists():
        screening.build_screening_sidecar(target, inputs)
    with closing(ro(target)) as db:
        counts = list(
            db.execute("SELECT dataset_key,record_count,content_sha256 FROM screening_dataset ORDER BY 1")
        )
        by_name = {
            row["file_name"]: row["sha256"]
            for (components,) in db.execute("SELECT components_json FROM screening_dataset")
            for row in json.loads(components)
        }
        for key, group in groups.items():
            filename = screening.PUBLIC_FILES[key][1]
            source_file = screening._active_group_directory(dest, group) / filename
            require(by_name.get(filename) == digest(source_file), f"Screening import differs from {filename}")
    require(len(counts) == 5 and all(n and h for _, n, h in counts), "Incomplete screening build")
    return dict(refreshed=changed, datasets=counts)


def stage_fac(rows, parent, dest, target):
    prior = load(parent["fac_revision"])
    (history,) = [r for r in rows if r["family"] == "fac_historic"]
    archive = Path(parent["fac_historic"])
    if history["status"] == "changed":
        # The native downloader verifies the official SHA-1 and validates the archive before import.
        location = dest / history["provider_sha1"]
        fac_bulk.download_official_fac_sources(location, include_historic=True)
        archive = location / "historic" / "census-1998-2015.zip"
    with archive.open("rb") as f:
        require(
            hashlib.file_digest(f, "sha1").hexdigest() == history["provider_sha1"],
            "FAC archive checksum mismatch",
        )
    result = {}
    for row in rows:
        if row["family"] != "fac_current":
            continue
        name = row["asset"]
        if row["status"] == "unchanged":
            ref = prior["files"][name]
            require(digest(ref["file"]) == row["installed_sha256"] == ref["sha256"], "FAC cache mismatch")
            result[name] = ref
        else:
            result[name] = fac_revision_sources.acquire(row, dest / "current")
    require(len(result) == len(fac_bulk.CURRENT_DOWNLOAD_URLS), "Incomplete FAC source group")
    if not target.exists():
        fac_bulk.build_fac_database(
            [Path(v["file"]) for v in result.values()] + [archive], target, source_as_of_date=utc()[:10]
        )
    with closing(fac_bulk.connect_fac_readonly(target)) as db:
        actual = dict(
            db.execute("SELECT logical_table||'.csv',sha256 FROM fac_source_files WHERE source_era='current'")
        )
        require(actual == {k: v["sha256"] for k, v in result.items()}, "FAC import hash mismatch")
        require(
            db.execute(
                "SELECT min(official_sha1_verified),count(*) FROM fac_source_files WHERE source_era='historic'"
            ).fetchone()[0]
            == 1,
            "FAC historical import failed verification",
        )
        coverage = json.loads(
            db.execute("SELECT value FROM fac_metadata WHERE key='coverage_json'").fetchone()[0]
        )
    revised = dest / "fac-sources.json"
    write(revised, dict(verified=True, checked=utc(), files=result, historic=str(archive)))
    return dict(coverage=coverage, revision=str(revised), historic=str(archive))


def same_olms_filings(retained, raw):
    """Compare complete records, including duplicates and fields with embedded newlines."""
    columns = olms.parse_metadata(retained.with_name("lm_data_meta.txt"))
    _, encoding = olms._file_hash_and_encoding(retained)

    def records(stream):
        counts = Counter()
        for row in olms.iter_logical_records(stream, columns):
            if not row.result.ok:
                return None
            counts[row.raw] += 1
        return counts

    try:
        with (
            retained.open(encoding=encoding, newline="") as before,
            io.TextIOWrapper(io.BytesIO(raw), encoding=encoding, newline="") as after,
        ):
            if before.readline().rstrip("\r\n") != after.readline().rstrip("\r\n"):
                return False
            previous = records(before)
            return previous is not None and previous == records(after)
    except UnicodeDecodeError:
        return False


def olms_years(rows, parent, dest, opener):
    """Pin annual DOL members, reusing acquired members and ignoring archive ordering."""
    previous = Path(parent["olms_receipts"])
    root = Path(parent["olms_inputs"])
    receipts, inputs = dest / "years", dest / "input"
    with opener.open(checks.OLMS, timeout=40) as response:
        response.read(1024)
    with opener.open(
        Request(
            checks.OLMS + "GetYearlyDownlaodFilenamesServlet", data=b"", headers={"Referer": checks.OLMS}
        ),
        timeout=40,
    ) as response:
        listing = json.loads(response.read(65536))
    tokens = dict(zip(listing["filenames"], listing["encriptedFilenames"], strict=True))
    require(set(tokens) == {r["asset"] for r in rows}, "OLMS year catalog changed during acquisition")
    for row in rows:
        year = row["asset"]
        require(re.fullmatch(r"[0-9]{4}", year), "Invalid DOL year")
        old = load(previous / (year + ".json")) if (previous / (year + ".json")).exists() else {}
        old_members = old.get("members", {})
        saved = receipts / (year + ".json")
        if saved.exists():
            require(
                all(digest(inputs / year / n) == h for n, h in load(saved)["members"].items()),
                "DOL acquisition cache mismatch",
            )
            continue
        rec = old
        if row["status"] in CHANGED:
            url = checks.OLMS + "GetYearlyFileServlet?" + urlencode({"report": tokens[year]})
            with opener.open(Request(url, headers={"Referer": checks.OLMS}), timeout=90) as response:
                size = int(response.headers["Content-Length"])
                require(response.status == 200 and 0 < size < 256 * 1024**2, "Unexpected DOL package size")
                if row.get("provider_bytes") is not None:
                    require(size == row["provider_bytes"], "DOL changed the selected year during acquisition")
                data = response.read(size + 1)
                require(len(data) == size, "Incomplete DOL annual archive")
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                members = z.infolist()
                require(
                    0 < len(members) < 256
                    and len({m.filename.casefold() for m in members}) == len(members)
                    and sum(m.file_size for m in members) < 1024**3,
                    "Invalid annual archive",
                )
                hashes = {}
                for m in members:
                    name = m.filename
                    require(
                        re.fullmatch(r"[a-zA-Z0-9_ .-]+\.(?:txt|rtf)", name, re.I), "Unexpected DOL member"
                    )
                    with z.open(m) as stream:
                        hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
                # Keep the original input and its source line numbers when only the filing order changed.
                filing = f"lm_data_data_{year}.txt"
                changed = {
                    n for n in hashes.keys() | old_members.keys() if hashes.get(n) != old_members.get(n)
                }
                repacked = {}
                if (
                    changed == {filing}
                    and filing in hashes
                    and filing in old_members
                    and "lm_data_meta.txt" in hashes
                    and same_olms_filings(root / year / filing, z.read(filing))
                ):
                    repacked[filing] = hashes[filing]
                    hashes[filing] = old_members[filing]
                for name, sha in hashes.items():
                    if old_members.get(name) == sha:
                        continue
                    path = inputs / year / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if path.exists():
                        require(digest(path) == sha, "Conflicting DOL resume input")
                    else:
                        with z.open(name) as source, path.open("xb") as output:
                            shutil.copyfileobj(source, output)
            rec = dict(
                year=int(year),
                source=checks.OLMS,
                obtained_at=utc(),
                members=hashes,
                equivalent_provider_members=repacked,
                zip_bytes=size,
                archive_sha256=hashlib.sha256(data).hexdigest(),
            )
        require(rec, "Missing prior OLMS source evidence")
        for name, h in rec["members"].items():
            if old_members.get(name) == h:
                require(digest(root / year / name) == h, f"Invalid retained DOL member {year}/{name}")
                link(root / year / name, inputs / year / name)
        write(saved, rec)

    def imported_members(path):
        return (
            {n: h for n, h in load(path)["members"].items() if n.lower().endswith(".txt")}
            if path.is_file()
            else {}
        )

    changed_years = [
        p.stem
        for p in sorted(receipts.glob("*.json"))
        if imported_members(p) != imported_members(previous / p.name)
    ]
    return inputs, receipts, changed_years


def stage_olms(main, prior_db, inputs, target, *, refresh, grant_work_path=None):
    options = {
        k: Path(inputs[k]) for k in ("scope_overrides", "irs_match_overrides", "payer_address_reviews")
    }
    if refresh:
        summary = olms.build_database(Path(inputs["olms_inputs"]), target, irs_db_path=main,
                                      grant_work_path=grant_work_path, **options)
    else:
        # Only IRS identities changed. The raw DOL input tables and review decisions already exist.
        private = target.with_suffix(".crosswalk")
        olms._copy_database(Path(prior_db), private)
        with closing(sqlite3.connect(private)) as db:
            olms.build_irs_matches(db, main, options["irs_match_overrides"], grant_work_path=grant_work_path)
            date = db.execute("SELECT value FROM olms_meta WHERE key='data_as_of'").fetchone()[0]
            olms.build_stats_cache(db, date)
            db.commit()
        os.replace(private, target)
        summary = dict(mode="irs_crosswalk_only")
    with closing(ro(target)) as db:
        audits = list(
            db.execute(
                "SELECT status,conflicting_duplicates,orphan_rows FROM import_runs ORDER BY import_run_id DESC LIMIT 1"
            )
        )
        require(
            audits and audits[0][0].startswith("COMPLETED") and audits[0][1:] == (0, 0),
            "DOL source audit requires review",
        )
        require(db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "DOL sidecar failed quick_check")
    return summary
