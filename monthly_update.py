"""Run a single calendar month's discovery, staging, verification and rollback rehearsal."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

import check_reference_updates as references
import check_source_updates as discovery
import monthly_filings as filings
import monthly_historical_indexes
import monthly_reference as reference
import release_bundle as bundle
import stage_grant_update as matching
import update_risk_network as graph
from release_bundle import digest, load, require, ro, utc, write
from risk_network_changes import GIB, Reserve
from schedule_r import history_path

FINISHED = {"verified", "verified_with_holds", "current", "current_with_holds"}


def checked_config(path):
    cfg = load(path)
    require(cfg.get("ai_provider", "ollama") in ("ollama", "codex"), "Invalid grant AI provider")
    require(cfg.get("ai_mode", "review") in ("review", "apply"), "Invalid AI decision mode")
    if cfg.get("ai_enabled") is True and cfg.get("ai_provider") == "codex":
        import grant_codex
        grant_codex.options(cfg.get("ai_groups_per_request", 5), cfg.get("ai_workers", 2),
                            cfg.get("ai_credit_budget"), cfg.get("ai_reasoning_effort", "low"))
    require(
        isinstance(cfg.get("ai_enabled"), bool)
        and isinstance(cfg.get("workers"), int)
        and 1 <= cfg["workers"] <= 32,
        "Invalid AI switch or XML worker count",
    )
    for field, floor in (("min_free_gib", 50), ("ai_min_total_amount", 0)):
        value = cfg[field]
        require(
            isinstance(value, (float, int)) and math.isfinite(value) and value >= floor, f"Invalid {field}"
        )
    require(Path(cfg["state_dir"]).is_absolute(), "Supply an absolute monthly staging directory")
    if cfg.get("build_root"):
        require(Path(cfg["build_root"]).is_absolute(), "Supply an absolute build volume")
    if cfg.get("field_review"):
        require(Path(cfg["field_review"]).is_absolute(), "Supply an absolute field review receipt")
        require(not cfg["ai_enabled"], "Reviewed monthly builds run offline. Use a separate supervised AI run.")
    return cfg


def observations(cfg, parent, directory):
    paths = {k: v["path"] for k, v in parent["files"].items()}
    base = parent["inputs"]
    argv = [
        "--state-dir",
        directory / "discovery",
        "--db-dir",
        Path(paths["main"]).parent,
        "--db",
        paths["main"],
        "--screening-db",
        paths["screening"],
        "--fac-db",
        paths["fac"],
        "--olms-db",
        paths["olms"],
        "--bmf-dir",
        base["bmf_dir"],
        "--fac-revision",
        base["fac_revision"],
        "--screening-cache",
        base["screening_cache"],
        "--olms-receipts",
        base["olms_receipts"],
        "--olms-zips",
        cfg["olms_zips"],
        "--irs-ledger",
        cfg["irs_ledger"],
        "--inventory-db",
        cfg["inventory_db"],
        "--min-free-gib",
        cfg["min_free_gib"],
        "--since-year",
        cfg["since_year"],
    ]
    for root in cfg["xml_roots"]:
        argv.extend(["--xml-root", root])
    result = discovery.discover(discovery.arguments(list(map(str, argv))))
    with closing(ro(result["history"])) as c:
        sources = {
            s: dict(status=t, detail=json.loads(d))
            for s, t, d in c.execute(
                "SELECT source,status,details_json FROM observations WHERE run_id=?", (result["run_id"],)
            )
        }
    if cfg.get("historical_index_baseline"):
        sources.update(monthly_historical_indexes.observe(cfg, Path(paths["main"]), _opener()))
    return dict(parent=parent["release_id"], run=result, sources=sources, checked=utc())


def plan(sources, previous_holds=(), resolved=()):
    held, batches, groups = [], [], {}
    require(
        set(discovery.FAMILIES) <= set(sources) and any(s.startswith("irs_xml_") for s in sources),
        "Incomplete discovery observations",
    )
    for name, record in sorted(sources.items()):
        detail = record["detail"]
        status = record["status"]
        if status in {"unavailable", "partial"}:
            held.append(dict(source=name, reason=status, detail=detail.get("detail") or detail.get("counts")))
            continue
        if name.startswith("irs_xml_"):
            if detail.get("historical_issue"):
                held.append(dict(source=name, reason=detail["historical_issue"]))
                continue
            delta = detail.get("change") or {}
            unresolved = {
                h["id"]: h for h in previous_holds if h["source"] == name and h["id"] not in resolved
            }
            if delta.get("changed") or delta.get("removed"):
                token = hashlib.sha256(
                    json.dumps([name, detail.get("sha256"), delta], sort_keys=True).encode()
                ).hexdigest()
                if token not in resolved:
                    unresolved[token] = dict(
                        id=token, source=name, reason="existing_index_entries_changed", change=delta
                    )
            if unresolved:
                held.extend(unresolved.values())
                continue
            for batch, counts in detail["batches"].items():
                open_states = {
                    k: v for k, v in counts.items() if k not in {"loaded", "outside_supported_forms"} and v
                }
                if not open_states:
                    continue
                if filings.inspect.BATCH_RE.fullmatch(batch) and set(open_states) <= {
                    "unlocated",
                    "extracted_on_disk",
                }:
                    batches.append(batch)
                else:
                    held.append(
                        dict(
                            source=name, batch=batch, reason="index_evidence_needs_review", counts=open_states
                        )
                    )
        else:
            rows = detail["assets"]
            changes = [r for r in rows if r["status"] in reference.CHANGED]
            if changes:
                groups[name] = rows
            for row in rows:
                if row["status"] == "inconclusive":
                    held.append(
                        dict(source=name, asset=row["asset"], reason=row.get("basis", "inconclusive"))
                    )
    return dict(batches=sorted(set(batches)), groups=groups, holds=held)


def _opener():
    return references.build_opener(
        references.HTTPCookieProcessor(references.CookieJar()),
        references.HTTPSHandler(context=references.compatible_tls_context()),
    )


def check_review_pair(paths, payment, network):
    """Reject a stale receipt before a first installation or a resumed graph update."""
    from monthly_grant_fields import VERSION
    source = bundle.stamp(paths["main"])
    index = bundle.stamp(paths["grant_review"])
    require(payment.get("verified") and payment.get("ai_enabled") is False
            and payment["version"] == VERSION and payment["source"] == source
            and payment["stamp"] == index, "Wrong field release")
    inputs = network["inputs"]
    require(network.get("verified") and network.get("ai") is False
            and network["stage"] == bundle.stamp(paths["graph"])
            and inputs["source_stamp"] == source and inputs["payment_stamp"] == index
            and inputs["graph_stamp"] == bundle.stamp(paths["base_graph"]),
            "Mismatched reviewed graph")
    require(network["verified_grants"] == network["grants"]
            and network["grants"] + network["unrepresented"] == network["payments"]
            and [network[key] for key in ("payments", "linked", "dollars", "linked_dollars")]
            == payment["totals"], "Graph and reviewed grant totals differ")


def stage(cfg, parent, todo, directory, observation_path):
    paths = {k: Path(v["path"]) for k, v in parent["files"].items()}
    prior = paths.copy()
    reviewed = "grant_review" in prior
    require(not reviewed or cfg.get("field_review"), "Cannot discard the grant field review on refresh")
    if reviewed or cfg.get("field_review"):
        require(not cfg["ai_enabled"], "Reviewed monthly staging must run with AI off")
    inputs = parent["inputs"].copy()
    receipts = {"discovery": observation_path}
    reserve = Reserve(directory, cfg["min_free_gib"])
    for name in ("bmf_cache", "acquisition_root"):
        where = Path(cfg[name])
        where.mkdir(exist_ok=True, parents=True)
        reserve.directories.add(where.resolve())
    reserve.check()
    groups = todo["groups"]

    def step(name, action):
        path = directory / (name + ".json")
        receipts[name] = path
        if not path.exists():
            result = action()
            write(path, result)
        return load(path)

    def target(key):
        path = directory / (key + ".db")
        require(
            path.resolve() == path and not any(path.exists() and path.samefile(p) for p in prior.values()),
            f"Unsafe staged output {path}",
        )
        paths[key] = path
        return path

    if "eo_bmf" in groups:

        def acquire_bmf():
            folder = reference.bmf_snapshot(groups["eo_bmf"], inputs["bmf_dir"], cfg["bmf_cache"], _opener())
            manifest = folder / "manifest.json"
            return dict(directory=str(folder), sha256=digest(manifest))

        report = step("bmf", acquire_bmf)
        require(
            digest(Path(report["directory"]) / "manifest.json") == report["sha256"], "Changed BMF manifest"
        )
        inputs["bmf_dir"] = report["directory"]
        receipts["bmf_inputs"] = Path(inputs["bmf_dir"]) / "manifest.json"
    acquired = step(
        "acquisition",
        lambda: filings.acquisition(todo["batches"], prior["main"], cfg, cfg["min_free_gib"], directory),
    )
    todo["holds"].extend(acquired["holds"])
    if cfg.get("field_review") and not reviewed:
        seed = load(cfg["field_review"])
        receipts["field_seed"] = Path(cfg["field_review"])
        for key in ("projection", "network"):
            receipt = Path(seed[key])
            require(digest(receipt) == seed[key + "_sha256"], "Changed field release receipt")
            receipts["field_" + key] = receipt
        projection = load(seed["projection"])
        paths["grant_review"] = Path(projection["path"])
        paths["base_graph"] = paths["graph"]
        paths["graph"] = Path(seed["graph"])
        check_review_pair(paths, projection, load(seed["network"]))
        prior = paths.copy()
        reviewed = True
    if acquired["filings"] or "eo_bmf" in groups:
        target("main")
        target("grants")
        appended = step(
            "append",
            lambda: filings.append(
                paths["main"], prior["main"], acquired["receipts"], cfg, directory, reserve
            ),
        )
        require(appended["filings"] == acquired["filings"], "Incomplete IRS append")
        if reviewed:
            import monthly_field_rules
            prepared = step("field-inputs", lambda: monthly_field_rules.install(
                paths["main"], prior["main"], prior["grant_review"], inputs["bmf_dir"], directory,
                cfg["min_free_gib"]))
            require(prepared.get("verified"), "Unverified grant field corrections")

        def grants():
            code = matching.main(filings.grant_args(prior, paths, inputs, cfg, directory))
            state = load(directory / "matching" / "run-state.json")
            require(code == 0 and state.get("verified"), "Grant matching failed certification")
            return dict(
                verified=True, completed_seconds=state["completed_seconds"], ai_enabled=cfg["ai_enabled"]
            )

        step("grant-update", grants)
        receipts["grant_verification"] = directory / "matching" / "run-state.json"
        inputs["prior_review_audit"] = str(directory / "matching" / "reviews.csv")
        if reviewed:
            import grant_national_guard
            import monthly_grant_fields
            target("grant_review")
            payment_release = step("field-index", lambda: monthly_grant_fields.advance(
                paths["main"], prior["main"], prior["grant_review"], paths["grant_review"],
                inputs["bmf_dir"], cfg["min_free_gib"]))
            require(payment_release["stamp"] == bundle.stamp(paths["grant_review"])
                    and payment_release["source"] == bundle.stamp(paths["main"]), "Invalid reviewed payment index")
            require(payment_release.get("national", {}).get("version") == grant_national_guard.VERSION,
                    "Monthly grant projection lacks current national safeguards")
        raw_graph = "base_graph" if reviewed else "graph"
        target(raw_graph)
        step(
            "graph-update",
            lambda: graph.update(
                prior["main"], paths["main"], prior[raw_graph], paths[raw_graph], min_free_gib=cfg["min_free_gib"]
            ),
        )
        receipts["graph_verification"] = Path(str(paths[raw_graph]) + ".receipt.json")
        require(load(receipts["graph_verification"]).get("verified"), "Graph verification failed")
        if reviewed:
            from risk_review_network import build_review_network
            paths["graph"] = directory / "review-network" / "risk_network.db"
            result = step("reviewed-graph", lambda: build_review_network(
                paths["main"], paths["base_graph"], paths["grant_review"], paths["graph"],
                min_free_gib=cfg["min_free_gib"]))
            check_review_pair(paths, payment_release, result)
    if "screening" in groups:
        target("screening")
        dest = directory / "screening-cache"
        step(
            "screening-update",
            lambda: reference.stage_screening(
                groups["screening"], Path(inputs["screening_cache"]), dest, paths["screening"]
            ),
        )
        inputs["screening_cache"] = str(dest)
    if "fac" in groups:
        target("fac")
        report = step(
            "fac-update",
            lambda: reference.stage_fac(groups["fac"], inputs, directory / "fac-inputs", paths["fac"]),
        )
        inputs.update(fac_revision=report["revision"], fac_historic=report["historic"])
        receipts["fac_inputs"] = Path(report["revision"])
    raw_years = []
    if "olms" in groups:

        def dol_sources():
            root, years, changed = reference.olms_years(
                groups["olms"], inputs, directory / "dol-inputs", _opener()
            )
            return dict(olms_inputs=str(root), olms_receipts=str(years), changed_years=changed)

        dol = step("dol-sources", dol_sources)
        inputs.update(olms_inputs=dol["olms_inputs"], olms_receipts=dol["olms_receipts"])
        raw_years = dol["changed_years"]
        for file in Path(dol["olms_receipts"]).glob("*.json"):
            receipts["dol_" + file.stem] = file
    if raw_years or acquired["filings"]:
        target("olms")
        step(
            "olms-update",
            lambda: reference.stage_olms(
                paths["main"], prior["olms"], inputs, paths["olms"], refresh=bool(raw_years),
                grant_work_path=paths["grants"]
            ),
        )
    # Keep corrected history paired with the exact, finalized main file.
    # The original grant and network inputs remain sealed independently.
    if history_path(prior["main"]).is_file():
        from backfill_schedule_r import advance
        if not history_path(paths["main"]).exists():
            reserve.check(history_path(prior["main"]).stat().st_size)
        receipts["schedule_r"] = advance(
            prior["main"], paths["main"], [cfg["acquisition_root"], *cfg["xml_roots"]])
    reserve.check()
    candidate = bundle.seal(
        paths,
        receipts,
        inputs,
        cache=parent["files"],
        parent=parent["release_id"],
        notes={"holds": todo["holds"]},
    )
    rehearsal = bundle.rehearse(parent, candidate, cfg["witness_grants"])
    write(directory / "app-rehearsal.json", rehearsal)
    write(directory / "candidate.json", candidate)
    return candidate


def space_estimate(directory, parent, todo, min_free_gib, seed_path=None):
    components = set(todo["groups"]) & {"fac", "olms", "screening"}
    if "eo_bmf" in todo["groups"] or todo["batches"]:
        components.update(("main", "grants", "graph"))
        if "grant_review" in parent["files"]:
            components.update(("grant_review","base_graph"))
    if todo["batches"]:
        components.add("olms")
    sizes = {name: parent["files"][name]["size"] for name in sorted(components)}
    if "main" in sizes:
        history = history_path(parent["files"]["main"]["path"])
        if history.is_file():
            sizes["schedule_r"] = history.stat().st_size
    if seed_path and "graph" in sizes and "grant_review" not in sizes:
        # New IRS data may arrive during the first installation. The parent's
        # graph is then the base, and both reviewed outputs need space too.
        seed = load(seed_path)
        sizes["base_graph"] = sizes["graph"]
        sizes["graph"] = Path(seed["graph"]).stat().st_size
        sizes["grant_review"] = Path(load(seed["projection"])["path"]).stat().st_size
    # A resumed run already owns the space used by its private database files.
    remaining = sum(sizes.values())
    for name, size in sizes.items():
        output = (directory / "review-network" / "risk_network.db"
                  if name == "graph" and "base_graph" in sizes else directory / (name + ".db"))
        if name == "schedule_r":
            output = history_path(directory / "main.db")
        if output.is_file() and not output.is_symlink() and output.stat().st_nlink == 1:
            remaining -= min(size, output.stat().st_size)
    free = shutil.disk_usage(directory).free
    required = remaining + int(min_free_gib * GIB) + Reserve.BUFFER
    return dict(
        directory=str(directory),
        free_bytes=free,
        prior_size_of_changed_databases=sum(sizes.values()),
        components=sizes,
        remaining_database_bytes=remaining,
        required_free_bytes=required,
        shortfall_bytes=max(0, required - free),
    )


def run(cfg, *, month, resume=False, discover=observations, build=stage):
    require(
        len(month) == 7 and datetime.strptime(month, "%Y-%m").strftime("%Y-%m") == month,
        "Invalid calendar month",
    )
    root = Path(cfg["state_dir"]).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "monthly.lock", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        directory = root / month
        directory.mkdir(exist_ok=True)
        statefile = directory / "run.json"
        head = root / "staging-head.json"
        if statefile.exists():
            state = load(statefile)
            if state["status"] in FINISHED:
                if state.get("candidate"):
                    current = load(head) if head.exists() else {}
                    if not current or current.get("manifest") == state["base"]:
                        write(head, dict(manifest=state["candidate"], release_id=state["release_id"]))
                return state
            require(
                resume, "This month's attempt has already started. Inspect its receipt and explicitly resume."
            )
        else:
            base = load(head)["manifest"] if head.exists() else cfg["initial_manifest"]
            parent = load(base)
            state = dict(
                month=month,
                status="started",
                started=utc(),
                parent=parent["release_id"],
                base=str(base),
                settings_sha256=hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest(),
            )
            write(statefile, state)
        try:
            parent = load(state["base"])
            require(parent["release_id"] == state["parent"], "Monthly parent changed")
            require(
                hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
                == state["settings_sha256"],
                "Monthly settings changed after staging began",
            )
            if head.exists():
                require(
                    load(head)["manifest"] == state["base"],
                    "A newer staged release already advanced the monthly base",
                )
            bundle.verify(parent)
            observed = directory / "observations.json"
            if not observed.exists():
                write(observed, discover(cfg, parent, root))
            data = load(observed)
            require(data["parent"] == state["parent"], "Discovery belongs to another release")
            pending = root / "xml-correction-holds.json"
            prior_holds = load(pending) if pending.exists() else []
            resolved = cfg.get("resolved_xml_holds", [])
            todo = plan(data["sources"], prior_holds, resolved)
            corrections = {
                h["id"]: h for h in [*prior_holds, *todo["holds"]] if "id" in h and h["id"] not in resolved
            }
            write(pending, list(corrections.values()))
            state.update(holds=todo["holds"], batches=todo["batches"], changed_sources=sorted(todo["groups"]))
            write(statefile, state)
            initial_review = cfg.get("field_review") and "grant_review" not in parent["files"]
            if todo["groups"] or todo["batches"] or initial_review:
                build_dir = Path(cfg.get("build_root", root)).resolve() / month
                build_dir.mkdir(parents=True, exist_ok=True)
                estimate = space_estimate(build_dir, parent, todo, cfg["min_free_gib"],
                                          cfg.get("field_review") if initial_review else None)
                state["space_estimate"] = estimate
                if estimate["shortfall_bytes"]:
                    state.update(status="paused_for_space", last_attempt=utc())
                    write(statefile, state)
                    return state
                state.update(status="building")
                write(statefile, state)
                candidate = build(cfg, parent, todo, build_dir, observed)
                state.update(
                    status="verified",
                    candidate=str(build_dir / "candidate.json"),
                    release_id=candidate["release_id"],
                )
            else:
                state["status"] = "current"
            if todo["holds"]:
                state["status"] += "_with_holds"
            state.pop("error", None)
            state["finished"] = utc()
            write(statefile, state)
            if state.get("candidate"):
                write(head, dict(manifest=state["candidate"], release_id=state["release_id"]))
        except BaseException as exc:
            state.update(status="failed", error=f"{type(exc).__name__}: {exc}", last_attempt=utc())
            write(statefile, state)
            raise
        return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument(
        "--resume", action="store_true", help="Continue an interrupted calendar-month attempt"
    )
    parser.add_argument("--month", help="With --resume, the previously started local calendar month")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Check configuration and sealed base without discovery or staging",
    )
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.environ.pop("SSLKEYLOGFILE", None)
    cfg = checked_config(args.config)
    month = args.month or datetime.now().strftime("%Y-%m")
    require(not args.month or args.resume, "Selecting a month requires --resume")
    root = Path(cfg["state_dir"])
    root.mkdir(parents=True, exist_ok=True)
    if args.self_test:
        pointer = root / "staging-head.json"
        manifest = load(pointer)["manifest"] if pointer.exists() else cfg["initial_manifest"]
        bundle.verify(load(manifest))
        for name in (
            "inventory_db",
            "irs_ledger",
            "archive_dir",
            "acquisition_root",
            "bmf_cache",
            "olms_zips",
        ):
            require(Path(cfg[name]).exists(), f"Task cannot access configured {name}")
        from urllib.request import Request

        opener = _opener()
        with opener.open(
            Request("https://www.irs.gov/pub/irs-soi/eo1.csv", method="HEAD"), timeout=35
        ) as response:
            require(response.status == 200, "Scheduled account cannot reach the IRS")
        write(
            root / "self-test.json",
            dict(
                verified=True,
                checked=utc(),
                ai_enabled=cfg["ai_enabled"],
                python=sys.executable,
                manifest=manifest,
                irs_head_status=200,
            ),
        )
        return 0
    if args.worker:
        final = run(cfg, month=month, resume=args.resume)
        if final["status"] == "paused_for_space":
            print(
                f"Staging paused. Additional space needed: {final['space_estimate']['shortfall_bytes']:,} bytes"
            )
            return 3
        return 2 if any(h.get("reason") in {"partial", "unavailable"} for h in final.get("holds", [])) else 0
    scratch = Path(cfg.get("build_root", root)) / "scratch"
    scratch.mkdir(exist_ok=True, parents=True)
    env = dict(
        os.environ,
        PYTHON_DOTENV_DISABLED="1",
        PYTHONDONTWRITEBYTECODE="1",
        TEMP=str(scratch),
        TMP=str(scratch),
        SQLITE_TMPDIR=str(scratch),
        IRS_XML_ROOT=cfg["xml_roots"][0],
        # The frozen runtime has no app .env or adjacent XML inventory.
        IRS_XML_INVENTORY_PATH=cfg["inventory_db"],
        IRS_XML_ACQUISITION_ROOT=cfg["acquisition_root"],
    )
    env.pop("SSLKEYLOGFILE", None)
    reserve = Reserve(root, cfg["min_free_gib"])
    reserve.directories.add(scratch.resolve())
    for name in ("bmf_cache", "acquisition_root", "irs_ledger"):
        folder = Path(cfg[name])
        reserve.directories.add((folder if folder.is_dir() else folder.parent).resolve(strict=True))
    reserve.check()
    started = time.monotonic()
    started_at = utc()
    with (root / (month + ".log")).open("a", encoding="utf-8") as log:
        child = subprocess.Popen(
            [sys.executable, "-B", "-u", str(Path(__file__).resolve()), *sys.argv[1:], "--worker"],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            while child.poll() is None:
                reserve.check()
                time.sleep(1)
        except BaseException:
            matching.stop_worker_tree(child)
            raise
        finally:
            usage = dict(
                started=started_at,
                finished=utc(),
                elapsed_seconds=round(time.monotonic() - started, 2),
                minimum_free_bytes=reserve.minimum,
                exit_code=child.poll(),
            )
            with (root / (month + "-attempts.jsonl")).open("a", encoding="utf8") as journal:
                journal.write(json.dumps(usage) + "\n")
    return child.returncode


if __name__ == "__main__":
    raise SystemExit(main())
