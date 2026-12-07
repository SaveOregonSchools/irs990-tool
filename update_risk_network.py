"""Build a new, verified national risk graph from the prior accepted graph and two source releases."""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import build_risk_network as graph
from risk_network_changes import Reserve, attach_ro, inputs, open_plan, prepare_plan, require


def update(prior, current, parent, target, *, min_free_gib=100, prepare_only=False):
    prior, current, parent, target = (Path(p).expanduser().resolve() for p in (prior, current, parent, target))
    for path in (prior, current, parent):
        require(path.is_file(), f"Missing input: {path}")
    work = Path(str(target) + ".changes.sqlite")
    part = Path(str(target) + ".building")
    lockfile = Path(str(target) + ".update-lock")
    receipt = Path(str(target) + ".receipt.json")
    paths = [prior, current, parent, target, part, work, lockfile, receipt]
    for i, path in enumerate(paths):
        for other in paths[:i]:
            graph.ensure_distinct_database_paths(path, other)
    for path in (target, part, work, lockfile, receipt):
        require(not any(str(path).lower() == (str(original) + suffix).lower()
                        for original in (prior, current, parent) for suffix in ("-wal", "-shm", "-journal")),
                "A staging path aliases an input auxiliary file")
    reserve = Reserve(target.parent, min_free_gib)
    with closing(sqlite3.connect(lockfile, timeout=0)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        with inputs(prior, current, parent, reserve) as state:
            old, new, base, snap, meta, config, binding, check = state
            if not work.exists() or work.stat().st_size == 0:
                require(not any(p.exists() for p in (target, part, receipt)), "Choose a new staging output path")
            with closing(open_plan(work, binding, reserve)) as plan:
                attach_ro(plan, prior, "past")
                attach_ro(plan, current, "present")
                with plan:
                    plan.execute("INSERT OR IGNORE INTO settings VALUES ('started',?)", (str(time.time()),))
                full = prepare_plan(plan, old, new, meta, check)
                totals = {("whole" if r[0] else "grant_only") + ("_current" if r[1] else "_retired"): r[2]
                          for r in plan.execute("SELECT whole,current_filing,count(*) FROM filings GROUP BY 1,2")}
                print("Changed canonical filings", totals, flush=True)
                with plan:
                    plan.execute("""INSERT INTO settings VALUES ('minimum_free',?) ON CONFLICT(key)
                                    DO UPDATE SET value=min(CAST(value AS INTEGER),CAST(excluded.value AS INTEGER))""",
                                 (str(reserve.minimum),))
                if prepare_only:
                    return totals
                from risk_network_refresh import materialize
                return materialize(plan, state, current, parent, target, part, receipt, full, totals, reserve)


def add_arguments(parser):
    parser.add_argument("--prior-db", required=True, type=Path)
    parser.add_argument("--db", required=True, type=Path, help="Checkpointed new main database")
    parser.add_argument("--prior-sidecar", required=True, type=Path)
    parser.add_argument("--sidecar", required=True, type=Path, help="New staging output path")
    parser.add_argument("--min-free-gib", type=float, default=100)
    parser.add_argument("--prepare-only", action="store_true", help="Only build the resumable source-change ledger")


def run_args(args):
    report = update(args.prior_db, args.db, args.prior_sidecar, args.sidecar,
                    min_free_gib=args.min_free_gib, prepare_only=args.prepare_only)
    print(json.dumps(report, indent=2))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    return run_args(parser.parse_args(argv))


if __name__ == "__main__":
    main()
