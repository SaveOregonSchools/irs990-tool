"""Seal the read-only release files and rehearse selection in isolated app processes."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ENV = {
    "main": "IRS_DB_PATH",
    "grants": "IRS_GRANT_WORK_DB_PATH",
    "graph": "IRS_RISK_NETWORK_DB_PATH",
    "fac": "FAC_DB_PATH",
    "olms": "OLMS_DB_PATH",
    "screening": "IRS_SCREENING_DB_PATH",
}
FIELD_ENV = {"grant_review": "IRS_GRANT_REVIEW_DB_PATH", "base_graph": "IRS_BASE_GRAPH_DB_PATH"}


def utc():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    return Path(path).read_text(encoding="utf-8-sig")


def load(path):
    return json.loads(read(path))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf8") as f:
            json.dump(value, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def stamp(path):
    path = Path(path).resolve(strict=True)
    for suffix in ("-wal", "-journal"):
        other = Path(str(path) + suffix)
        require(not other.exists() or other.stat().st_size == 0, f"Uncheckpointed database: {path}")
    st = path.stat()
    with path.open("rb") as source:
        header = source.read(100)
    require(header.startswith(b"SQLite format 3\0"), f"Invalid SQLite header: {path}")
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, hashlib.sha256(header).hexdigest()]


def ro(path):
    return sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro", uri=True)


def check_paths(paths):
    require(set(paths) in (set(ENV), set(ENV) | set(FIELD_ENV)), "Incomplete release database set")
    identities = [stamp(paths[key])[:2] for key in paths]
    require(len(set(map(tuple, identities))) == len(paths), "Release database paths overlap")


def artifacts(spec, cache=None):
    paths = {k: Path(v).resolve(strict=True) for k, v in spec.items()}
    check_paths(paths)
    result = {}
    for key, path in paths.items():
        before = stamp(path)
        known = (cache or {}).get(key, {})
        sha = known.get("sha256") if known.get("path") == str(path) and known.get("stamp") == before else None
        if not sha:
            sha = digest(path)
        require(stamp(path) == before, f"Database changed during verification: {path}")
        result[key] = dict(path=str(path), size=before[2], sha256=sha, stamp=before)
    return result


def content_hash(manifest):
    fields = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def seal(paths, receipts, inputs, *, cache=None, parent=None, notes=None):
    from queries import _risk_network as graph

    files = artifacts(paths, cache)
    settings = {ENV["graph"]: str(paths["graph"])}
    if "grant_review" in paths:
        settings.update({v: str(paths[k]) for k, v in FIELD_ENV.items()})
    require(
        graph.available(str(paths["main"]), settings),
        "Risk network belongs to a different main release",
    )
    evidence = {
        name: dict(path=str(Path(p).resolve(strict=True)), sha256=digest(p)) for name, p in receipts.items()
    }
    identity = hashlib.sha256(
        json.dumps({k: v["sha256"] for k, v in files.items()}, sort_keys=True).encode()
    ).hexdigest()
    manifest = dict(
        version=1,
        release_id=identity,
        parent=parent,
        created=utc(),
        files=files,
        receipts=evidence,
        inputs=inputs,
        notes=notes or {},
        status="sealed",
    )
    manifest["manifest_sha256"] = content_hash(manifest)
    return manifest


def verify(manifest, *, mapping=None, full=False, receipt_mapping=None):
    require(manifest.get("status") == "sealed" and manifest.get("version") == 1, "Invalid release manifest")
    require(manifest.get("manifest_sha256") == content_hash(manifest), "Release manifest content changed")
    receipts = manifest["receipts"]
    require(
        receipt_mapping is None or set(receipt_mapping) == set(receipts), "Specify every receipt location"
    )
    for key, record in receipts.items():
        path = receipt_mapping[key] if receipt_mapping is not None else record["path"]
        require(digest(path) == record["sha256"], f"Release receipt changed: {path}")
    expected = manifest["files"]
    paths = mapping if mapping is not None else {k: v["path"] for k, v in expected.items()}
    results = artifacts(paths, None if full else expected)
    require(
        all(
            v["sha256"] == expected[k]["sha256"] and v["size"] == expected[k]["size"]
            for k, v in results.items()
        ),
        "One or more database digests differ from the sealed release",
    )
    identity = hashlib.sha256(
        json.dumps({k: v["sha256"] for k, v in results.items()}, sort_keys=True).encode()
    ).hexdigest()
    require(identity == manifest["release_id"], "Release identifier does not match its files")
    return results


def verify_dashboard_counts(conn):
    if "grant_review" in {row[1] for row in conn.execute("PRAGMA database_list")}:
        totals = conn.execute("SELECT grants,linked FROM grant_review.summary").fetchone()
        visible = dict(conn.execute("""SELECT metric,count FROM app_data_stats
            WHERE (section='raw_grants' AND metric='total_grants')
               OR (section='grant_match_summary' AND metric='enhanced_grant_outcomes' AND bucket='enhanced_match')"""))
        require(totals and visible.get("total_grants") == totals[0]
                and visible.get("enhanced_grant_outcomes") == totals[1],
                "Reviewed dashboard counts differ from the verified payment release")
        filings = conn.execute("SELECT count(*) FROM returns").fetchone()[0]
        cached = conn.execute("SELECT count FROM app_data_stats WHERE section='filings' AND metric='total_filings'").fetchone()
        require(cached and cached[0] == filings, "Dashboard filing count differs from selected release")
        return dict(filings=filings, grants=totals[0])
    raw = dict(
        filings=conn.execute("SELECT count(*) FROM returns").fetchone()[0],
        grants=conn.execute("SELECT count(*) FROM grants").fetchone()[0],
    )
    cached = dict(
        conn.execute("""SELECT 'filings',count FROM app_data_stats WHERE section='filings' AND metric='total_filings'
                     UNION ALL SELECT 'grants',count FROM app_data_stats WHERE section='final_view' AND metric='total_rows'""")
    )
    require(raw == cached, "Dashboard filing or grant counts differ from the selected release")
    return raw


def verify_probe_access(default_app, client):
    """A rehearsal must exercise the User boundary without opening the deployed app."""
    require(default_app.test_client().get("/").status_code == 503,
            "Unconfigured web access was not closed")
    mount = {"SCRIPT_NAME": "/irs990"}
    home = client.get("/", environ_overrides=mount)
    require(home.status_code == 200 and b'href="/irs990/query/ngo_grants_out"' in home.data,
            "Missing mounted User research links")
    for url in ("/data-import", "/data-import/directories"):
        require(client.get(url).status_code == 403, "User could access import tools")
    require(client.post("/refresh").status_code == 403, "User could refresh plugins")
    page = client.get("/query/ngo_grants_out", environ_overrides=mount)
    require(page.status_code == 200 and b'action="/irs990/select"' in page.data
            and f'name="csrf_token" value="{client.csrf}"'.encode() in page.data,
            "Mounted grant form missing or invalid")
    form = {"qkey": "ngo_grants_out"}
    require(client.post("/select", data={**form, "csrf_token": "invalid"}).status_code == 403,
            "Bad CSRF token accepted")
    selected = client.post("/select", data=form, environ_overrides=mount)
    require(selected.status_code == 303 and selected.location == "/irs990/query/ngo_grants_out",
            "User could not submit the mounted form")


def probe(grant_ids):
    import app
    from access.probe import isolated_application
    import common
    import fac_bulk
    from queries import _risk_network as graph
    from queries import _risk_screening as screening
    from queries import ngo_grants_out

    configured = dict(
        main=common.DB_PATH,
        grants=common.GRANT_WORK_DB_PATH,
        olms=common.OLMS_DB_PATH,
        fac=fac_bulk.DEFAULT_FAC_DB_PATH,
        graph=graph.risk_network_path(),
        screening=screening.default_screening_db_path(),
    )
    require(
        all(Path(os.environ[ENV[k]]).resolve() == v.resolve() for k, v in configured.items()),
        "The app selected a different database set",
    )
    with (
        closing(common.connect_ro()) as c,
        closing(graph.connect_readonly(configured["graph"]) if os.getenv(FIELD_ENV["grant_review"])
                else ro(configured["graph"])) as g,
        isolated_application(app.create_app) as verification,
        verification.test_client() as client,
    ):
        verify_probe_access(app.app, client)
        require(common.attach_grant_work_ro(c), "Cannot attach grant workspace")
        require(graph.available(), "The app rejected the selected graph")
        import release_statistics
        sources = release_statistics.configured()
        # Run heavy counts once per new database, before the dashboard is requested.
        release_statistics.prepare({k: p for k, p in sources.items() if k in ENV or k in FIELD_ENV})
        require(client.get("/stats").status_code == 200, "Dashboard statistics route failed")
        _, stats, _, stats_error = app._read_stats_cache()
        require(stats and not stats_error, "Dashboard statistics unavailable")
        dashboard_counts = verify_dashboard_counts(c)
        facts = []
        for gid in grant_ids:
            fact = c.execute(
                """SELECT filing_id, grantor_ein, tax_year, final_resolved_ein, total_amount
                                FROM grant_recipient_resolved_plus_ai_v1 WHERE grant_id=?""",
                (gid,),
            ).fetchone()
            require(fact, f"Missing witness grant {gid}")
            filing, donor, year, recipient, amount = fact
            form = dict(
                qkey="ngo_grants_out",
                ein_list=donor,
                min_year=str(year),
                max_year=str(year),
                use_resolved_grants="on",
                _limit="1600",
            )
            page = client.post("/query/ngo_grants_out", data=form)
            export = client.post("/export", data=form)
            require(
                page.status_code == export.status_code == 200 and f">{gid}<".encode() in page.data
                and page.request.method == "GET" and [r.status_code for r in page.history] == [303],
                f"Grant {gid} missing from dashboard",
            )
            data = export.get_data()
            rows = csv.DictReader(io.StringIO(data.decode("utf-8-sig")))
            require(rows.fieldnames == ngo_grants_out.headers_for_form(form), "Incorrect grant CSV headers")
            witness = [r for r in rows if r["grant_id"] == str(gid)]
            require(
                len(witness) == 1
                and witness[0]["recipient_ein"] == (recipient or "")
                and witness[0]["filing_id"] == filing,
                f"CSV disagrees with grant {gid}",
            )
            edges = list(
                g.execute(
                    """SELECT target_ein,amount,is_scored FROM risk_network_edge
                    WHERE filing_id=? AND edge_type='grant_paid' AND provenance_row_id=?""",
                    (filing, str(gid)),
                )
            )
            require(all(r[1] == amount for r in edges), f"Graph amount differs for {gid}")
            canonical = c.execute(
                "SELECT 1 FROM canonical_by_ein_year WHERE filing_id=?", (filing,)
            ).fetchone()
            if canonical and recipient:
                require(any(e[0] == recipient for e in edges), f"Graph did not return recipient for {gid}")
            if not recipient:
                require(all(not e[2] for e in edges), f"Unidentified recipient scored for {gid}")
            facts.append(
                dict(
                    grant=gid,
                    filing=filing,
                    ein=recipient or "",
                    amount=amount,
                    graph=[tuple(e) for e in edges],
                    csv_sha256=hashlib.sha256(data).hexdigest(),
                )
            )
        olms_page = client.post("/query/olms_import_audit", data={"year": "2026", "_limit": "5"})
        require(
            olms_page.status_code == 200 and b"data_" in olms_page.data,
            "OLMS audit query did not return sources",
        )
    with closing(ro(configured["fac"])) as c:
        rid, ein = c.execute("""SELECT report_id,auditee_ein FROM fac_reports WHERE length(auditee_ein)=9
                                AND source_era='current' ORDER BY audit_year DESC LIMIT 1""").fetchone()
        fac = fac_bulk.lookup_fac_by_ein(ein, max_findings=1, max_awards=1, max_text_rows=1)
        require(fac.get("reports"), "FAC app lookup did not find a known auditee")
        fac_counts = json.loads(
            c.execute("SELECT value FROM fac_metadata WHERE key='coverage_json'").fetchone()[0]
        )
    with closing(ro(configured["screening"])) as c:
        ein = c.execute(
            "SELECT ein FROM screening_entity WHERE dataset_key='irs_pub78' AND ein IS NOT NULL LIMIT 1"
        ).fetchone()[0]
        response = screening.lookup_irs_status(ein, limit=1)
        require(
            response.get("results") and len(response.get("coverage", [])) == 2, "IRS screening lookup failed"
        )
        sources = list(
            c.execute("SELECT dataset_key,record_count,content_sha256 FROM screening_dataset ORDER BY 1")
        )
    with closing(common.connect_olms_ro()) as c:
        unions = c.execute("SELECT count(*) FROM v_accepted_irs_matches").fetchone()[0]
    return dict(
        grants=facts,
        stats_rows=len(stats),
        dashboard_counts=dashboard_counts,
        fac_coverage=fac_counts,
        screening=sources,
        accepted_unions=unions,
    )


def isolated_probe(manifest, grant_ids):
    return probe_verified_paths(verify(manifest), grant_ids)


def _probe_environment(paths):
    # Do not inherit a web mode, identity service credentials, API tokens,
    # PYTHONPATH or unrelated release paths. Keep the monthly XML inputs.
    keep = {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "HOME", "USERPROFILE", "APPDATA",
        "LOCALAPPDATA", "LANG", "LC_ALL", "TMP", "TEMP", "TMPDIR", "SQLITE_TMPDIR",
        "IRS_XML_ROOT", "IRS_XML_INVENTORY_PATH", "IRS_XML_ACQUISITION_ROOT", "OLMS_DATA_ROOT",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(PYTHON_DOTENV_DISABLED="1", PYTHONDONTWRITEBYTECODE="1")
    names = {**ENV, **FIELD_ENV}
    require(set(paths) in (set(ENV), set(names)), "Incomplete release database set")
    env.update({names[k]: v["path"] for k, v in paths.items()})
    return env


def probe_verified_paths(paths, grant_ids):
    env = _probe_environment(paths)
    cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "_probe", *map(str, grant_ids)]
    run = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=900)
    require(not run.returncode, "Application rehearsal failed: " + run.stderr[-1400:])
    return json.loads(run.stdout.splitlines()[-1])


def rehearse(prior, candidate, grant_ids):
    before = isolated_probe(prior, grant_ids)
    staged = isolated_probe(candidate, grant_ids)
    after = isolated_probe(prior, grant_ids)
    require(before == after, "Rollback did not restore the prior application results")
    verify(candidate)
    return dict(
        verified=True,
        checked=utc(),
        order=["prior", "candidate", "prior"],
        prior_id=prior["release_id"],
        candidate_id=candidate["release_id"],
        rollback_equal=True,
        prior=before,
        candidate=staged,
        production_writes=0,
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["_probe"]:
        print(json.dumps(probe([int(i) for i in sys.argv[2:]])))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("manifest", type=Path)
        parser.add_argument(
            "--paths", type=Path, help="Optional JSON mapping of every database key to its destination path"
        )
        parser.add_argument(
            "--receipt-paths", type=Path, help="Optional JSON mapping of receipt names to destination paths"
        )
        parser.add_argument(
            "--show-settings", action="store_true", help="Print all verified application path settings"
        )
        parser.add_argument(
            "--full",
            action="store_true",
            help="Read and hash every file, including previously verified local files",
        )
        parser.add_argument(
            "--app-probe", action="store_true", help="Open the verified paths in a fresh app process"
        )
        parser.add_argument("--rehearse-from", type=Path)
        parser.add_argument("--grant", action="append", type=int)
        parser.add_argument("--report", type=Path)
        args = parser.parse_args()
        bundle = load(args.manifest)
        paths = load(args.paths) if args.paths else None
        checked = verify(
            bundle,
            mapping=paths,
            full=args.full,
            receipt_mapping=load(args.receipt_paths) if args.receipt_paths else None,
        )
        if args.show_settings:
            for key in checked:
                variable = {**ENV, **FIELD_ENV}[key]
                print(f"{variable}={checked[key]['path']}")
        if args.app_probe:
            require(
                args.grant and args.report and not args.rehearse_from,
                "An app probe needs witness grants and its own report",
            )
            write(args.report, probe_verified_paths(checked, args.grant))
        if args.rehearse_from:
            require(
                not paths and args.grant and args.report,
                "Rehearsal needs local manifests, witness grants and a report",
            )
            write(args.report, rehearse(load(args.rehearse_from), bundle, args.grant))
        print("Verified release", bundle["release_id"])
