"""Acquire missing IRS batches, append verified local paid entries and match a private release."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path, PurePosixPath

import inspect_irs_filing_batches as inspect
import rebuild_irs990_slim_clean as loader
import stage_irs_filing_batches as acquire
from release_bundle import digest, load, require, ro, stamp, write


def recover_retained_xml(folder, batch, state, wanted, roots, reserve):
    """Use original extracted paths when a batch ZIP or acquisition receipt was discarded."""
    located = {}
    for root in roots:
        if any(root != other and other in root.parents for other in roots):
            continue

        def onerror(error):
            raise error

        for path, _, names in os.walk(root, onerror=onerror):
            for name in names:
                match = inspect.XML_FILENAME_RE.fullmatch(name)
                if match and match["object_id"] in wanted:
                    oid = match["object_id"]
                    require(oid not in located, f"Multiple original files for IRS object {oid}")
                    located[oid] = Path(path) / name
    target = folder / (batch + "-local.sqlite")
    with closing(sqlite3.connect(target)) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS files(object_id TEXT PRIMARY KEY, archive_member TEXT, xml_sha256 TEXT,
                     disposition TEXT, preflight_json TEXT, original_path TEXT)""")
        c.execute("DELETE FROM files")
        for oid, path in sorted(located.items()):
            acquire.check_space([folder], reserve)
            sha = digest(path)
            row = acquire.preflight_file(str(path))
            form, ein = state["members"][oid]
            require(
                row["status"] == "ok"
                and (row["return_type"], row["ein"]) == (form, ein)
                and form in row["recognized_forms"]
                and digest(path) == sha,
                f"Invalid original XML for {oid}",
            )
            c.execute(
                "INSERT INTO files VALUES (?,?,?,?,?,?)",
                (oid, path.name, sha, "preflight_local", json.dumps(row), str(path)),
            )
        c.commit()
    return target, set(located)


def acquisition(batches, main, config, reserve, directory):
    if not batches:
        return dict(receipts={}, holds=[], filings=0)
    roots = [Path(x).resolve(strict=True) for x in config["xml_roots"]]
    dest = Path(config["acquisition_root"]).resolve(strict=True)
    archives = Path(config["archive_dir"])
    states = inspect.local_state(
        Path(config["irs_ledger"]), Path(main), Path(config["inventory_db"]), roots, batches, archives
    )
    receipts, holds = {}, []
    count = 0
    with closing(ro(config["irs_ledger"])) as ledger:
        for name in batches:
            state = states[name]
            missing = {
                oid
                for (oid,) in ledger.execute(
                    """SELECT o.object_id FROM open_objects o JOIN members m
                ON m.source=o.source AND m.object_id=o.object_id WHERE o.source=? AND m.batch=?""",
                    (state["index"], name),
                )
            }
            receipt = acquire.stage_batch(name, state, archives, dest, config["workers"], reserve)
            checked = set()
            if receipt["status"] in {"staged", "previously_staged"}:
                require(not receipt.get("preflight_totals", {}).get("review"), f"Unverified filing in {name}")
                path = dest / ".acquisition" / name / "receipt.sqlite"
                with closing(ro(path)) as c:
                    checked = {r[0] for r in c.execute("SELECT object_id FROM files")} & missing
                if checked:
                    receipts[name] = {"batch": name, "file": str(path), "originals": False}
            recover = (missing - checked) & state["held"]
            if recover:
                path, recovered = recover_retained_xml(directory, name, state, recover, roots, reserve)
                if recovered:
                    receipts[name + "-local"] = {"batch": name, "file": str(path), "originals": True}
                    checked.update(recovered)
            if missing - checked:
                holds.append(
                    dict(
                        source="irs_xml",
                        batch=name,
                        reason=receipt["status"],
                        missing_supported_filings=len(missing - checked),
                    )
                )
            count += len(checked)
    return dict(receipts=receipts, holds=holds, filings=count)


def append(main, previous, receipts, config, directory, reserve):
    prepared = directory / "prepared.json"
    if not prepared.exists():
        temp = main.with_suffix(".copying")
        if not main.exists():
            reserve.check(
                max(0, Path(previous).stat().st_size - (temp.stat().st_size if temp.exists() else 0))
            )
            with closing(ro(previous)) as source, closing(sqlite3.connect(temp)) as target:
                source.backup(target, pages=8192, progress=lambda *_: reserve.check())
            # Record that the copy completed before the atomic rename, allowing restart at either boundary.
            write(prepared, dict(source=stamp(previous)))
            temp.replace(main)
        else:
            raise ValueError("Found a staged main without a copy receipt")
    if not main.exists():
        main.with_suffix(".copying").replace(main)
    require(load(prepared)["source"] == stamp(previous), "Prior IRS release changed")
    root = Path(config["acquisition_root"]).resolve()
    expected = {}
    with closing(ro(previous)) as prior:
        for item in receipts.values():
            name = item["batch"]
            with closing(ro(item["file"])) as c:
                original = "original_path" if item["originals"] else "NULL"
                for member, sha, dispo, audit, local in c.execute(
                    f"SELECT archive_member,xml_sha256,disposition,preflight_json,{original} FROM files ORDER BY object_id"
                ):
                    row = json.loads(audit)
                    path = (Path(local) if local else root / name / PurePosixPath(member).name).resolve(
                        strict=True
                    )
                    fid = row["filing_id"]
                    if local:
                        require(
                            any(Path(p).resolve() in path.parents for p in config["xml_roots"]),
                            "Original outside XML roots",
                        )
                    else:
                        require(path.parent == root / name, "Unsafe archived member path")
                    existing = prior.execute(
                        "SELECT ein,return_type FROM returns WHERE filing_id=?", (fid,)
                    ).fetchone()
                    if existing:
                        require(
                            existing == (row["ein"], row["return_type"]),
                            f"Previously loaded filing disagrees with the index: {fid}",
                        )
                        continue
                    require(
                        path.stem == fid
                        and dispo.startswith("preflight_")
                        and row["status"] == "ok"
                        and digest(path) == sha
                        and fid not in expected,
                        f"Staged filing failed source verification: {fid}",
                    )
                    expected[fid] = (str(path), row["ein"], row["return_type"], row["grant_rows"])
    with closing(sqlite3.connect(main)) as c:
        if not (directory / "revision.json").exists():
            loader.prepare_risk_source_identity(c, append_only=True)
            c.commit()
            write(directory / "revision.json", dict(parent=stamp(previous)))
        pairs = 0
        if expected:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            loader.build_schema(c)
            loader.ensure_schema_columns(c)
            files = [
                row[0]
                for fid, row in expected.items()
                if not c.execute("SELECT 1 FROM returns WHERE filing_id=?", (fid,)).fetchone()
            ]
            scratch = directory / "scratch"
            scratch.mkdir(exist_ok=True)
            if files:
                count = loader.load_data(
                    c,
                    [scratch],
                    workers=config["workers"],
                    chunksize=12,
                    commit_every=1000,
                    append_only=True,
                    selected_files=files,
                    strict_errors=True,
                )
                require(count == len(files), "Filing append count differs from acquisition")
            pairs = loader.refresh_appended_canonical(c, expected)
            loader.build_views_indexes(c)
            for fid, row in expected.items():
                got = c.execute(
                    """SELECT source_file,ein,return_type,(SELECT count(*) FROM grants WHERE filing_id=?)
                                   FROM returns WHERE filing_id=?""",
                    (fid, fid),
                ).fetchone()
                require(got == row, f"Installed filing differs from preflight: {fid}")
            c.commit()
            require(
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0, "Main database is still busy"
            )
    return dict(
        filings=len(expected),
        canonical_pairs=pairs,
        grants=sum(r[3] for r in expected.values()),
        batches=list(receipts),
    )


def grant_args(prior, paths, inputs, config, directory):
    args = [
        "--prior-db",
        prior["main"],
        "--prior-work-db",
        prior["grants"],
        "--db",
        paths["main"],
        "--work-db",
        paths["grants"],
        "--bmf-dir",
        inputs["bmf_dir"],
        "--archive-root",
        inputs["grant_archive"],
        "--prior-review-audit",
        inputs["prior_review_audit"],
        "--filed-review-xml-root",
        config["xml_roots"][0],
        "--run-dir",
        directory / "matching",
        "--min-free-gib",
        config["min_free_gib"],
        "--execute",
    ]
    if config.get("ai_enabled") is True:
        args.extend(["--ai", "--ai-min-total-amount", config["ai_min_total_amount"]])
        provider = config.get("ai_provider", "ollama")
        if provider not in ("ollama", "codex"):
            raise ValueError("Unknown grant AI provider")
        if provider == "codex":
            args.extend(["--ai-provider", provider, "--ai-credit-budget", config["ai_credit_budget"],
                         "--ai-reasoning-effort", config.get("ai_reasoning_effort", "low"),
                         "--ai-groups-per-request", config.get("ai_groups_per_request", 5),
                         "--ai-workers", config.get("ai_workers", 2)])
        if "ai_mode" in config:
            args.extend(["--ai-mode", config["ai_mode"]])
    if (directory / "matching" / "run-state.json").exists():
        args.append("--resume")
    return list(map(str, args))
