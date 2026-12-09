"""Check the installed BMF, screening, FAC and OLMS sources without acquiring bulk files."""

import argparse
import hashlib
import json
import re
import sqlite3
import zipfile
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, HTTPSHandler, Request, build_opener

from build_screening_sidecar import (
    GROUP_FILE_KEYS,
    PUBLIC_FILES,
    _active_group_directory,
)
from download_irs990_xml import compatible_tls_context
from fac_bulk import CURRENT_DOWNLOAD_URLS, HISTORIC_SHA1_URL
from grant_ai_assist_v1 import BMF_FILES
from plan_grant_update import file_digest

OLMS = "https://olmsapps.dol.gov/olpdr/"
PROBE = 64 * 1024


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def readonly(path):
    c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def probe(open_url, url, path, size, sha=None, validators=None, *, zipped=False, headers=None):
    """A matching short prefix alone cannot prove that a large asset is unchanged."""
    request = {"Accept-Encoding": "identity", "Range": f"bytes=0-{PROBE - 1}", **(headers or {})}
    validators = validators or {}
    if validators.get("etag"):
        request["If-None-Match"] = validators["etag"]
    elif validators.get("last_modified"):
        request["If-Modified-Since"] = validators["last_modified"]
    try:
        response = open_url(Request(url, headers=request), timeout=30)
    except HTTPError as exc:
        if exc.code != 304 or not ({"If-Modified-Since", "If-None-Match"} & request.keys()):
            raise
        exc.close()
        if (
            validators.get("etag")
            and exc.headers
            and exc.headers.get("ETag") not in (None, validators["etag"])
        ):
            raise ValueError("Provider returned contradictory validators")
        return dict(status="unchanged", basis="provider_validated_acquisition", body_bytes_read=0)
    with response:
        if (
            response.status not in (200, 206)
            or response.headers.get("Content-Encoding", "identity").lower() != "identity"
        ):
            raise ValueError("Unexpected source response or content encoding")
        total = response.headers.get("Content-Length")
        total = int(total) if total and total.isdecimal() else None
        if response.status == 206:
            span = re.fullmatch(r"bytes 0-([0-9]+)/([0-9]+)", response.headers.get("Content-Range", ""))
            if (
                not span
                or int(span[1]) >= int(span[2])
                or int(span[1]) >= PROBE
                or (total is not None and total != int(span[1]) + 1)
            ):
                raise ValueError("Invalid provider prefix range")
            total = int(span[2])
        sample = response.read(PROBE if response.status == 206 else PROBE + 1)
        if response.status == 206 and len(sample) != int(span[1]) + 1:
            raise ValueError("Incomplete provider prefix range")
        if response.status == 200 and total is not None and len(sample) != min(total, PROBE + 1):
            raise ValueError("Incomplete source response")
        if (
            not sample
            or (zipped and not sample.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")))
            or sample.lstrip().lower().startswith((b"<!doctype html", b"<html", b'{"error"'))
            or "text/html" in response.headers.get("Content-Type", "").lower()
        ):
            raise ValueError("Provider returned an unexpected representation")
        result = dict(
            provider_bytes=total,
            body_bytes_read=len(sample),
            etag=response.headers.get("ETag"),
            last_modified=response.headers.get("Last-Modified"),
        )
    etag = validators.get("etag")
    same_strong_tag = bool(etag and not etag.startswith("W/") and etag == result["etag"])
    if total is not None and size is not None and size != total:
        if same_strong_tag:
            raise ValueError("Provider changed the byte length under the same strong ETag")
        return {**result, "status": "changed", "basis": "different_byte_length"}
    complete = (
        len(sample) == total if total is not None else response.status == 200 and len(sample) < PROBE + 1
    )
    if complete and sha:
        same = hashlib.sha256(sample).hexdigest() == sha
        if not same and same_strong_tag:
            raise ValueError("Provider changed the body under the same strong ETag")
        return {**result, "status": "unchanged" if same else "changed", "basis": "complete_sha256"}
    if path and path.is_file():
        with path.open("rb") as f:
            local_prefix = f.read(len(sample))
        if local_prefix != sample and (not sha or file_digest(path) == sha):
            if same_strong_tag:
                raise ValueError("Provider changed the verified prefix under the same strong ETag")
            return {
                **result,
                "status": "changed",
                "basis": "different_verified_prefix" if sha else "different_local_prefix",
            }
        if (
            complete
            and local_prefix == sample
            and path.stat().st_size == len(sample)
            and (not sha or file_digest(path) == sha)
        ):
            return {**result, "status": "unchanged", "basis": "complete_local_bytes"}
    if same_strong_tag and total is not None and size == total:
        return {**result, "status": "unchanged", "basis": "matching_strong_etag_and_length"}
    return {**result, "status": "inconclusive", "basis": "matching_prefix_or_incomplete_comparison"}


def check_bmf(bmf, inspect):
    group = {}
    acquired = None
    receipt = bmf / "manifest.json"
    if receipt.is_file():
        manifest = json.loads(receipt.read_bytes())
        group = {r["name"]: r for r in manifest["files"]}
        if len(group) != len(manifest["files"]) or set(group) != set(BMF_FILES):
            raise ValueError("Incomplete BMF acquisition manifest")
        acquired = manifest["acquired_at"]
    for name in sorted(BMF_FILES):
        path = bmf / name
        url = "https://www.irs.gov/pub/irs-soi/" + name
        size = path.stat().st_size if path.is_file() else None
        saved = group.get(name, {})
        if saved and (
            saved["url"] != url or saved["bytes"] != size or saved["sha256"] != file_digest(path)
        ):
            raise ValueError(f"BMF acquisition receipt differs from {name}")
        expected = saved.get("expected", {})
        inspect(
            "eo_bmf",
            name,
            url,
            path,
            size,
            acquired,
            saved.get("sha256"),
            {"etag": expected.get("ETag"), "last_modified": expected.get("Last-Modified")},
        )
    return []


def check_screening(root, screening_cache, inspect, database=None):
    filenames = {PUBLIC_FILES[k][1]: group for group, keys in GROUP_FILE_KEYS.items() for k in keys}
    seen = set()
    with closing(readonly(database or root / "screening_data.db")) as c:
        for row in c.execute(
            "SELECT dataset_key,components_json FROM screening_dataset ORDER BY dataset_key"
        ):
            for asset in json.loads(row["components_json"]):
                filename = asset["file_name"]
                url = asset["source_url"]
                if (url, filename) not in PUBLIC_FILES.values():
                    raise ValueError("Unrecognized screening source receipt")
                seen.add(filename)
                path = _active_group_directory(screening_cache, filenames[filename]) / filename
                meta_path = path.with_name(filename + ".metadata.json")
                meta = json.loads(meta_path.read_bytes()) if meta_path.is_file() else {}
                validators = (
                    meta if meta.get("sha256") == asset["sha256"] and meta.get("source_url") == url else {}
                )
                inspect(
                    row["dataset_key"],
                    filename,
                    url,
                    path,
                    asset["size_bytes"],
                    asset["retrieved_at"],
                    asset["sha256"],
                    validators,
                    zipped=filename.endswith(".zip"),
                )
    return [
        dict(family="screening", asset=name, source_url=url, status="not_in_release")
        for url, name in PUBLIC_FILES.values()
        if name not in seen
    ]


def check_fac(root, inspect, opener, database=None, revision_file=None):
    revisions = json.loads(revision_file.read_bytes())["files"] if revision_file else {}
    with closing(readonly(database or root / "fac_audits.db")) as c:
        for url in CURRENT_DOWNLOAD_URLS:
            row = c.execute(
                "SELECT * FROM fac_source_files WHERE source_url=? AND source_era='current'", (url,)
            ).fetchone()
            name = url.rsplit("/", 1)[-1]
            revision = revisions.get(name, {})
            validators = {}
            if (
                revision
                and row
                and revision["source_url"] == url
                and revision["sha256"] == row["sha256"]
                and revision["bytes"] == row["size_bytes"]
            ):
                validators = {
                    "etag": '"' + revision["provider_etag"].strip('"') + '"',
                    "last_modified": revision.get("provider_last_modified"),
                }
            inspect(
                "fac_current",
                name,
                url,
                Path(row["source_path"]) if row else None,
                row["size_bytes"] if row else None,
                row["imported_at_utc"] if row else None,
                row["sha256"] if row else None,
                validators,
            )
        archived = c.execute("""SELECT DISTINCT archive_sha1 FROM fac_source_files
            WHERE source_era='historic' AND official_sha1_verified=1 AND archive_sha1 IS NOT NULL""").fetchall()
        historical = dict(family="fac_historic", asset="census-1998-2015.zip", source_url=HISTORIC_SHA1_URL)
        try:
            with opener.open(HISTORIC_SHA1_URL, timeout=30) as r:
                body = r.read(4097)
            matches = set(re.findall(rb"\b[0-9a-fA-F]{40}\b", body))
            if len(body) > 4096 or len(matches) != 1 or len(archived) != 1:
                raise ValueError("Missing or inconsistent FAC archive checksum")
            sha1 = next(iter(matches)).decode().lower()
            historical.update(
                status="unchanged" if sha1 == archived[0][0].lower() else "changed",
                basis="official_archive_sha1",
                provider_sha1=sha1,
                installed_sha1=archived[0][0],
                body_bytes_read=len(body),
            )
        except (OSError, ValueError) as exc:
            historical.update(
                status="unavailable", error_type=type(exc).__name__, http_status=getattr(exc, "code", None)
            )
        return [historical]


def olms_archive(year, zip_path, receipts, imported):
    receipt_path = receipts / (year + ".json") if receipts else None
    if receipt_path and receipt_path.is_file():
        saved = json.loads(receipt_path.read_bytes())
        members = {n: h for n, h in saved["members"].items() if n.lower().endswith(".txt")}
        if (
            saved["source"] != OLMS
            or saved["year"] != int(year)
            or members != imported
            or not re.fullmatch(r"[0-9a-f]{64}", saved["archive_sha256"])
            or saved["zip_bytes"] <= 0
        ):
            raise ValueError("Annual acquisition receipt differs from the installed DOL import")
        local = zip_path if zip_path.is_file() and zip_path.stat().st_size == saved["zip_bytes"] else None
        return local, saved["zip_bytes"], saved["archive_sha256"]
    if not zip_path.is_file():
        return None, None, None
    with zipfile.ZipFile(zip_path) as archive:
        files = [i for i in archive.infolist() if i.filename.lower().endswith(".txt")]
        if len(files) != len(imported) or {i.filename for i in files} != imported.keys():
            raise ValueError("Annual archive membership differs from the installed DOL import")
        for item in files:
            with archive.open(item) as src:
                digest = hashlib.sha256()
                for chunk in iter(lambda: src.read(1024**2), b""):
                    digest.update(chunk)
            if digest.hexdigest() != imported[item.filename]:
                raise ValueError("Annual archive contents differ from the installed DOL import")
    return zip_path, zip_path.stat().st_size, file_digest(zip_path)


def check_olms(root, olms_zips, inspect, opener, database=None, receipts=None):
    # Use the public yearly-download form and the filenames it supplies for this session.
    with closing(readonly(database or root / "olms.db")) as c:
        years = {
            year: (run, at)
            for year, run, at in c.execute("""SELECT y.source_year,r.import_run_id,r.completed_at
            FROM import_years y JOIN import_runs r USING(import_run_id)
            WHERE r.status LIKE 'COMPLETED%' ORDER BY r.import_run_id""")
        }
        installed = defaultdict(dict)
        for year, run, data, data_sha, meta, meta_sha in c.execute("""SELECT source_year,import_run_id,
                data_filename,data_sha256,meta_filename,meta_sha256 FROM import_sources"""):
            if year in years and run == years[year][0]:
                installed[year].update({data: data_sha, meta: meta_sha})
    with opener.open(OLMS, timeout=30) as r:
        r.read(1024)
    with opener.open(
        Request(OLMS + "GetYearlyDownlaodFilenamesServlet", data=b"", headers={"Referer": OLMS}), timeout=30
    ) as r:
        body = r.read(65537)
    if len(body) > 65536:
        raise ValueError("OLMS annual catalog exceeds the metadata limit")
    listing = json.loads(body)
    names = listing["filenames"]
    choices = dict(zip(names, listing["encriptedFilenames"], strict=True))
    if not choices or len(names) != len(choices) or any(not re.fullmatch(r"[0-9]{4}", y) for y in choices):
        raise ValueError("Unrecognized OLMS annual catalog")
    notes = []
    for year in sorted(choices):
        if int(year) not in years:
            notes.append(dict(family="olms", asset=year, source_url=OLMS, status="not_in_release"))
            continue
        try:
            path, size, sha = olms_archive(
                year, olms_zips / (year + ".zip"), receipts, installed[int(year)]
            )
        except (OSError, zipfile.BadZipFile, ValueError, KeyError, TypeError) as exc:
            notes.append(
                dict(family="olms", asset=year, source_url=OLMS, status="unavailable", detail=str(exc))
            )
            continue
        fetch = OLMS + "GetYearlyFileServlet?" + urlencode({"report": choices[year]})
        inspect(
            "olms",
            year,
            OLMS,
            path,
            size,
            years[int(year)][1],
            sha,
            fetch=fetch,
            zipped=True,
            headers={"Referer": OLMS},
        )
    notes.extend(
        dict(family="olms", asset=year, source_url=OLMS, status="unavailable", basis="absent_from_catalog")
        for year in sorted(set(map(str, years)) - choices.keys())
    )
    return notes


def scan(
    root,
    screening_cache,
    bmf,
    olms_zips,
    *,
    screening_db=None,
    fac_db=None,
    olms_db=None,
    fac_revision=None,
    olms_receipts=None,
):
    opener = build_opener(HTTPCookieProcessor(CookieJar()), HTTPSHandler(context=compatible_tls_context()))
    results = []

    def inspect(
        family,
        key,
        source,
        path,
        size,
        obtained=None,
        sha=None,
        validators=None,
        *,
        fetch=None,
        zipped=False,
        headers=None,
    ):
        item = dict(
            family=family,
            asset=key,
            source_url=source,
            installed_source_bytes=size,
            installed_sha256=sha,
            local_file=str(path) if path else None,
            imported_or_retrieved_at=obtained,
        )
        try:
            item.update(
                probe(
                    opener.open,
                    fetch or source,
                    path,
                    size,
                    sha,
                    validators,
                    zipped=zipped,
                    headers=headers,
                )
            )
        except (OSError, ValueError) as exc:
            item.update(
                status="unavailable", error_type=type(exc).__name__, http_status=getattr(exc, "code", None)
            )
        results.append(item)

    for family, check, args in (
        ("eo_bmf", check_bmf, (bmf, inspect)),
        ("screening", check_screening, (root, screening_cache, inspect, screening_db)),
        ("fac", check_fac, (root, inspect, opener, fac_db, fac_revision)),
        ("olms", check_olms, (root, olms_zips, inspect, opener, olms_db, olms_receipts)),
    ):
        first = len(results)
        try:
            results.extend(check(*args))
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError) as exc:
            results.append(
                dict(
                    family=family,
                    asset="release_inventory",
                    status="unavailable",
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
            )
        # Keep both the bulk source and its finer dataset (e.g. FAC historic
        # or OFAC SDN) for consumers that schedule one job per sidecar.
        for item in results[first:]:
            item["source_group"] = family
    groups = defaultdict(Counter)
    for item in results:
        groups[item["family"]][item["status"]] += 1
    return dict(checked_at=utc(), assets=results, group_counts={k: dict(v) for k, v in groups.items()})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for flag in ("db-dir", "screening-cache", "bmf-dir", "olms-zips", "report-dir"):
        p.add_argument("--" + flag, required=True, type=Path)
    for flag in ("screening-db", "fac-db", "olms-db", "fac-revision", "olms-receipts"):
        p.add_argument("--" + flag, type=Path)
    args = p.parse_args()
    report = scan(
        args.db_dir,
        args.screening_cache,
        args.bmf_dir,
        args.olms_zips,
        screening_db=args.screening_db,
        fac_db=args.fac_db,
        olms_db=args.olms_db,
        fac_revision=args.fac_revision,
        olms_receipts=args.olms_receipts,
    )
    args.report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = args.report_dir / f"reference-check-{stamp}.json"
    with path.open("x", encoding="utf8") as f:
        json.dump(report, f, indent=2)
    print(json.dumps(dict(report=str(path), group_counts=report["group_counts"]), indent=2))


if __name__ == "__main__":
    main()
