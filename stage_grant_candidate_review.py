"""Collect expanded review packets separately from archived decisions and matching."""

import json
import sqlite3
import sys
import time
from argparse import ArgumentParser
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, nullcontext
from itertools import islice
from pathlib import Path

import grant_evidence_keys
import grant_evidence_search as search
from grant_evidence_index import modules_hash
from release_bundle import require, ro, stamp, utc, write
from stage_grant_evidence import attach_readonly, protect_outputs, space

# Walk signatures once in decreasing grant value. Only inspect the individual
# payments for the current signature, so a small review doesn't scan all grants.
GROUPS = """
 SELECT signature_hash,total_amount
 FROM work.grant_recipient_signature
 WHERE total_amount>=? AND coalesce(reported_ein,'')=''
 ORDER BY total_amount DESC,signature_hash
"""
MEMBERS = """
 SELECT a.id,a.leads,a.reason FROM work.grant_recipient_signature_grant s
 CROSS JOIN assessment a ON a.id=s.grant_id
 CROSS JOIN subject p ON p.id=a.id
 LEFT JOIN checks c ON c.id=a.id
 WHERE s.signature_hash=? AND p.masked=0 AND coalesce(c.cleared,0)=0
   AND a.reason NOT IN ('prior_review','prior_decision','protected_payment','intermediary',
                        'generic_label','missing_identity_or_year','missing_address_or_name')
 ORDER BY a.id
"""


def requested(evidence, minimum, signatures):
    if signatures:
        for sig in dict.fromkeys(signatures):
            yield sig, None, []
        return
    for sig, amount in evidence.execute(GROUPS, (minimum,)):
        members = evidence.execute(MEMBERS, (sig,)).fetchall()
        if members:
            yield sig, amount, members


def open_reader(path):
    # Worker processes only receive the read-only workspace, never the output path.
    global reader
    reader = ro(path)
    reader.row_factory = sqlite3.Row
    reader.execute("PRAGMA cache_size=-65536")


def worker_task(item):
    return prepare_packet(reader, item)


def prepare_packet(work, item):
    sig, amount, members = item
    leads = sorted({ein for _, text, _ in members if text for ein in text.split(",")})
    packet = search.review_packet(work, sig, leads[:64])
    packet["other_leads_omitted"] = max(0, len(leads) - 64)
    packet["open_payments"] = [gid for gid, _, _ in members]
    packet["reasons"] = sorted({reason for _, _, reason in members})
    return (
        sig,
        amount,
        packet["trigger"] or "unchanged",
        len(packet["added"]),
        json.dumps(packet, sort_keys=True, separators=(",", ":")),
    )


def run(evidence, work, out, *, minimum, limit, signatures, guard, binding, workers=1):
    """Save only complete packets. Repeated runs skip previously computed signatures."""
    out.executescript("""
        CREATE TABLE IF NOT EXISTS inputs(binding TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS packets(signature_hash TEXT PRIMARY KEY,amount NUMERIC,
            trigger TEXT,added INTEGER,review TEXT NOT NULL);
    """)
    value = json.dumps(binding, sort_keys=True)
    prior = out.execute("SELECT binding FROM inputs").fetchall()
    require(not prior or prior == [(value,)], "Candidate inputs changed. Start a new review directory.")
    out.execute("INSERT OR IGNORE INTO inputs VALUES(?)", (value,))
    out.commit()
    started = time.monotonic()
    added = seen = 0
    items = requested(evidence, minimum, signatures)
    if limit:
        items = islice(items, limit)
    workspace = work.execute("PRAGMA database_list").fetchone()[2]
    pool = (
        ProcessPoolExecutor(max_workers=workers, initializer=open_reader, initargs=(workspace,))
        if workers > 1
        else nullcontext()
    )
    with pool as processes:
        while batch := list(islice(items, 200)):
            guard()
            seen += len(batch)
            pending = [
                item
                for item in batch
                if not out.execute(
                    "SELECT 1 FROM packets WHERE signature_hash=?", (item[0],)
                ).fetchone()
            ]
            results = (
                processes.map(worker_task, pending, chunksize=4)
                if processes
                else (prepare_packet(work, item) for item in pending)
            )
            rows = list(results)
            guard()
            with out:
                out.executemany("INSERT INTO packets VALUES(?,?,?,?,?)", rows)
            added += len(rows)
            if seen % 1000 == 0:
                print(
                    utc(),
                    "review packets",
                    seen,
                    round(time.monotonic() - started, 1),
                    "seconds",
                    flush=True,
                )
    summary = [
        dict(trigger=k, groups=n, expanded=found, additional_eins=extra)
        for k, n, found, extra in out.execute("""SELECT trigger,count(*),sum(added>0),sum(added)
                FROM packets GROUP BY trigger ORDER BY trigger""")
    ]
    return dict(
        checked=utc(),
        new_packets=added,
        selected=seen,
        cumulative=summary,
        ai=False,
        seconds=time.monotonic() - started,
    )


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--run-dir", type=Path, required=True, help="Completed evidence run")
    parser.add_argument(
        "--review-dir", type=Path, required=True, help="Separate destination for review packets"
    )
    parser.add_argument("--work-db", type=Path, required=True)
    parser.add_argument(
        "--signature",
        action="append",
        help="Inspect specific signatures, including held or historical cases",
    )
    parser.add_argument("--min-group-dollars", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0, help="Stop after the first N groups by value")
    parser.add_argument("--min-free-gib", type=int, default=200)
    args = parser.parse_args(argv)
    require(1 <= args.workers <= 8, "Choose 1 through 8 search workers")
    require(min(args.limit, args.min_group_dollars, args.min_free_gib) >= 0, "Negative review limit")
    require(
        not (args.signature and (args.limit or args.min_group_dollars)),
        "Choose signatures or a value range",
    )
    source = (args.run_dir / "evidence.sqlite").resolve(strict=True)
    workspace = args.work_db.resolve(strict=True)
    root = args.review_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    require(root != source.parent, "Use a separate review directory")
    protect_outputs(root, (source, workspace))

    def guard():
        return space(root, args.min_free_gib)

    guard()
    with (
        closing(sqlite3.connect(root / "run.lock", timeout=0)) as lock,
        closing(ro(source)) as evidence,
        closing(ro(workspace)) as work,
    ):
        lock.execute("BEGIN EXCLUSIVE")
        work.row_factory = sqlite3.Row
        release = json.loads(evidence.execute("SELECT payload FROM binding").fetchone()[0])
        require(
            release["sources"][1] == [str(workspace), list(stamp(workspace))],
            "Unrelated grant workspace",
        )
        require(
            evidence.execute("SELECT 1 FROM receipt WHERE key='completed'").fetchone(),
            "Grant evidence verification is incomplete",
        )
        attach_readonly(evidence, "work", workspace)
        evidence.execute("PRAGMA main.cache_size=-196608")
        evidence.execute("PRAGMA work.cache_size=-196608")
        work.execute("PRAGMA main.cache_size=-196608")
        binding = dict(
            release=release,
            selection="explicit" if args.signature else "open",
            evidence=stamp(source),
            search=modules_hash(search, search.grants, grant_evidence_keys, sys.modules[__name__]),
        )
        with closing(sqlite3.connect(root / "candidates.sqlite")) as out:
            result = run(
                evidence,
                work,
                out,
                minimum=args.min_group_dollars,
                limit=args.limit,
                signatures=args.signature,
                guard=guard,
                binding=binding,
                workers=args.workers,
            )
            require(
                stamp(source) == binding["evidence"]
                and list(stamp(workspace)) == release["sources"][1][1],
                "Evidence changed during review",
            )
            result.update(
                minimum=args.min_group_dollars, limit=args.limit, explicit=bool(args.signature)
            )
            write(root / "review.json", result)
            print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
