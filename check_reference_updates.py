"""Check the installed BMF, screening, FAC and OLMS sources without acquiring bulk files."""

import argparse
import hashlib
import json
import re
import sqlite3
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
    if total is not None and size is not None and size != total:
        return {**result, "status": "changed", "basis": "different_byte_length"}
    complete = (
        len(sample) == total if total is not None else response.status == 200 and len(sample) < PROBE + 1
    )
    if complete and sha:
        same = hashlib.sha256(sample).hexdigest() == sha
        return {**result, "status": "unchanged" if same else "changed", "basis": "complete_sha256"}
    if path and path.is_file():
        with path.open("rb") as f:
            local_prefix = f.read(len(sample))
        if local_prefix != sample and (not sha or file_digest(path) == sha):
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
    return {**result, "status": "inconclusive", "basis": "matching_prefix_or_incomplete_comparison"}


def check_bmf(bmf, inspect):
    for name in sorted(BMF_FILES):
        path = bmf / name
        inspect(
            "eo_bmf",
            name,
            "https://www.irs.gov/pub/irs-soi/" + name,
            path,
            path.stat().st_size if path.is_file() else None,
        )


def check_screening(root, screening_cache, inspect):
    filenames = {PUBLIC_FILES[k][1]: group for group, keys in GROUP_FILE_KEYS.items() for k in keys}
    seen = set()
    with closing(readonly(root / "screening_data.db")) as c:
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


def check_fac(root, inspect, opener):
    with closing(readonly(root / "fac_audits.db")) as c:
        for url in CURRENT_DOWNLOAD_URLS:
            row = c.execute(
                "SELECT * FROM fac_source_files WHERE source_url=? AND source_era='current'", (url,)
            ).fetchone()
            inspect(
                "fac_current",
                url.rsplit("/", 1)[-1],
                url,
                Path(row["source_path"]) if row else None,
                row["size_bytes"] if row else None,
                row["imported_at_utc"] if row else None,
                row["sha256"] if row else None,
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


def check_olms(root, olms_zips, inspect, opener):
    # Use the public yearly-download form and the filenames it supplies for this session.
    with closing(readonly(root / "olms.db")) as c:
        years = dict(
            c.execute("""SELECT s.source_year,max(r.completed_at) FROM import_sources s JOIN import_runs r USING(import_run_id)
                     WHERE r.status LIKE 'COMPLETED%' GROUP BY s.source_year""")
        )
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
        path = olms_zips / (year + ".zip")
        fetch = OLMS + "GetYearlyFileServlet?" + urlencode({"report": choices[year]})
        inspect(
            "olms",
            year,
            OLMS,
            path,
            path.stat().st_size if path.is_file() else None,
            years[int(year)],
            fetch=fetch,
            zipped=True,
            headers={"Referer": OLMS},
        )
    notes.extend(
        dict(family="olms", asset=year, source_url=OLMS, status="unavailable", basis="absent_from_catalog")
        for year in sorted(set(map(str, years)) - choices.keys())
    )
    return notes


def scan(root, screening_cache, bmf, olms_zips):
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

    check_bmf(bmf, inspect)
    for family, check, args in (
        ("screening", check_screening, (root, screening_cache, inspect)),
        ("fac", check_fac, (root, inspect, opener)),
        ("olms", check_olms, (root, olms_zips, inspect, opener)),
    ):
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
    groups = defaultdict(Counter)
    for item in results:
        groups[item["family"]][item["status"]] += 1
    return dict(checked_at=utc(), assets=results, group_counts={k: dict(v) for k, v in groups.items()})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for flag in ("db-dir", "screening-cache", "bmf-dir", "olms-zips", "report-dir"):
        p.add_argument("--" + flag, required=True, type=Path)
    args = p.parse_args()
    report = scan(args.db_dir, args.screening_cache, args.bmf_dir, args.olms_zips)
    args.report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = args.report_dir / f"reference-check-{stamp}.json"
    with path.open("x", encoding="utf8") as f:
        json.dump(report, f, indent=2)
    print(json.dumps(dict(report=str(path), group_counts=report["group_counts"]), indent=2))


if __name__ == "__main__":
    main()
