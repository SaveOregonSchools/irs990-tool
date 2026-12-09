"""Watch the older IRS index files already in the local archive without fetching them again."""

from contextlib import closing
from pathlib import Path

import check_irs_filing_index as index
import check_reference_updates as reference
import check_source_updates as sources
from release_bundle import digest, load, require, ro, write


def check_year(year, baseline, cfg, main, opener):
    url = f"https://apps.irs.gov/pub/epostcard/990/xml/{year}/index_{year}.csv"
    local = Path(baseline["file"]).resolve(strict=True)
    require(baseline["url"] == url and baseline["sha256"] == digest(local), "Retained IRS index changed")
    roots = [Path(p) for p in cfg["xml_roots"]]
    ledger = Path(cfg["irs_ledger"])
    with closing(ro(ledger)) as db:
        known = db.execute("SELECT 1 FROM assets WHERE source=?", (url,)).fetchone()
    if not known:
        with index.request_index(url, "HEAD") as response:
            headers = {k: response.headers.get(k) for k in ("ETag", "Last-Modified", "Content-Length")}
        saved = baseline["headers"]
        length = headers["Content-Length"]
        current_size = int(length) if length and length.isdecimal() else None
        detail = dict(
            source=url,
            local_file=str(local),
            local_sha256=baseline["sha256"],
            remote_headers=headers,
            change=None,
            batches={},
            archive_downloads=0,
        )
        if current_size == local.stat().st_size:
            validators = [k for k in ("ETag", "Last-Modified") if saved.get(k)]
            if validators and all(headers.get(k) == saved[k] for k in validators):
                # These are publisher validators observed alongside a retained file. They are not its checksum.
                return dict(
                    status="checked",
                    detail=dict(
                        detail, basis="provider_metadata_stable_since_baseline", index_transfer_bytes=0
                    ),
                )
        if current_size is None or current_size == local.stat().st_size:
            result = reference.probe(opener.open, url, local, local.stat().st_size, baseline["sha256"])
            if result["status"] != "changed":
                return dict(
                    status="needs_review",
                    detail=dict(
                        detail, historical_issue="changed_or_missing_index_validator", comparison=result
                    ),
                )
    options = dict(
        inventory=Path(cfg["inventory_db"]),
        root=roots[0],
        extra_roots=roots[1:],
        min_free_gib=cfg["min_free_gib"],
    )
    comparison_file = Path(cfg["state_dir"]) / "discovery" / f"first-historic-comparison-{year}.json"
    if not comparison_file.exists():
        index.check(main, local, ledger, year, remote=False, **options)
    latest = index.check(main, None, ledger, year, remote=True, **options)
    if not comparison_file.exists():
        # Compare the old local membership with the new authoritative edition. The first remote download
        # alone has no earlier remote version against which to identify revisions and withdrawals.
        with closing(ro(ledger)) as db:

            def delta(old, new):
                return db.execute(
                    """SELECT count(*) FROM members m LEFT JOIN members n
                    ON n.source=? AND n.object_id=m.object_id AND n.batch=m.batch
                    WHERE m.source=? AND n.object_id IS NULL""",
                    (new, old),
                ).fetchone()[0]

            changed = db.execute(
                """SELECT count(*) FROM members m JOIN members n ON n.source=? AND n.object_id=m.object_id
                AND n.batch=m.batch WHERE m.source=? AND m.metadata_sha256<>n.metadata_sha256""",
                (url, local.as_uri()),
            ).fetchone()[0]
            latest["change"] = dict(
                added=delta(url, local.as_uri()),
                removed=delta(local.as_uri(), url),
                changed=changed,
                previous_sha256=baseline["sha256"],
            )
        write(comparison_file, dict(sha256=latest["sha256"], change=latest["change"]))
    else:
        first = load(comparison_file)
        if first["sha256"] == latest["sha256"] and not latest.get("change"):
            latest["change"] = first["change"]
    return dict(status=sources.filing_status(latest), detail=latest)


def observe(cfg, main, opener):
    result = {}
    for number, baseline in load(cfg["historical_index_baseline"])["files"].items():
        year = int(number)
        if year >= cfg["since_year"]:
            continue
        try:
            observation = check_year(year, baseline, cfg, main, opener)
        except sources.SOURCE_ERRORS as exc:
            observation = dict(
                status="unavailable", detail=dict(detail=str(exc), error_type=type(exc).__name__)
            )
        result[f"irs_xml_{year}"] = observation
    return result
