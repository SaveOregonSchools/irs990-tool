"""Discover every filing whose graph inputs differ between two checkpointed releases."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, replace
from pathlib import Path

import build_risk_network as graph

GIB = 1024 ** 3
# Version 1 builders used the same physical edge identity, fields and hub rules.
# Early v1 builders did not score documentary confirmations. Replay those on adoption.
EDGE_POLICY = graph.EDGE_POLICY_VERSION
GRANT_FIELDS = (
    "filing_id", "final_resolved_ein", "final_resolved_org_name", "final_confidence",
    "final_match_source", "match_status", "warning_flags", "recipient_reported_ein",
    "recipient_reported_name", "purpose", "cash_amount", "noncash_amount", "total_amount",
)


class Reserve:
    BUFFER = 2 * GIB

    def __init__(self, directory: Path, gib: float):
        if not 0 < gib < float("inf"):
            raise ValueError("A positive finite free-space minimum is required")
        self.directories = {directory.resolve(), Path(tempfile.gettempdir()).resolve()}
        self.floor = int(gib * GIB)
        self.minimum = self.check()
        self.last = 0.0
        self.error = ""

    def check(self, additional=0):
        free = min(shutil.disk_usage(p).free for p in self.directories)
        self.minimum = min(free, getattr(self, "minimum", free))
        if free < self.floor + self.BUFFER + additional:
            raise RuntimeError(f"Free-space guard stopped the update with {free:,} bytes available")
        return free

    def progress(self):
        if time.monotonic() - self.last >= 0.5:
            self.last = time.monotonic()
            try:
                self.check()
            except (OSError, RuntimeError) as exc:
                self.error = str(exc)
                return 1
        return 0


def file_stamp(path):
    st = path.stat()
    with path.open("rb") as handle:
        header = hashlib.sha256(handle.read(100)).hexdigest()
    return [str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, header]


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def attach_ro(conn, path, schema):
    conn.execute(f"ATTACH DATABASE ? AS {schema}", (path.as_uri() + "?mode=ro",))


@contextmanager
def inputs(prior, current, parent, reserve):
    with ExitStack() as stack:
        conns = [stack.enter_context(closing(graph.connect_source_readonly(p))) for p in (prior, current, parent)]
        old, new, base = conns
        old_snap, new_snap = [graph.begin_source_snapshot(c, p, require_checkpointed=True)
                              for c, p in ((old, prior), (new, current))]
        graph.assert_destination_auxiliaries_clear(parent)
        stamp = file_stamp(parent)
        base.execute("BEGIN")
        meta = dict(base.execute("SELECT key,value FROM risk_network_build_meta"))
        for conn in conns:
            conn.set_progress_handler(reserve.progress, 100000)
        require(graph.parse_portable_metadata(meta) == old_snap.portable_stamp, "Parent graph belongs to a different prior source")
        require(old_snap.portable_stamp.database_id == new_snap.portable_stamp.database_id, "Source lineages differ")
        for source in (old, new):
            require("id" not in graph._columns(source, graph.ENHANCED_GRANT_VIEW),
                    "The enhanced view shadows the grant ID used for edge provenance")
        require(meta.get("build_status") == "complete" and meta.get("canonical_filings_only") == "1"
                and meta.get("build_scope") in ("full", "full_plus_incremental")
                and meta.get("selected_filing_count") == meta.get("source_selected_filing_count")
                and meta.get("full_source_preflight") == "complete" and meta.get("schema_version") == graph.SCHEMA_VERSION
                and meta.get("edge_policy_version", "1") == EDGE_POLICY, "A compatible complete canonical parent graph is required")
        config = graph.BuildConfig(min_grant_confidence=float(meta["min_grant_confidence"]),
                                   person_hub_threshold=int(meta["person_hub_threshold"]),
                                   address_hub_threshold=int(meta["address_hub_threshold"]),
                                   contractor_hub_threshold=int(meta["contractor_hub_threshold"]))
        binding = json.dumps(dict(version=1, old=old_snap.portable_stamp.snapshot_id, new=new_snap.portable_stamp.snapshot_id,
                                  parent=stamp, config=asdict(config), policy=EDGE_POLICY), sort_keys=True)
        def check():
            reserve.check()
            for c, p, s in ((old, prior, old_snap), (new, current, new_snap)):
                graph.assert_source_snapshot_unchanged(c, p, s, require_checkpointed=True)
                graph.assert_source_portable_stamp_matches_snapshot(p, s)
            graph.assert_destination_auxiliaries_clear(parent)
            require(file_stamp(parent) == stamp, "Parent graph changed during the update")
        check()
        yield old, new, base, new_snap, meta, config, binding, check
        check()


def open_plan(path, binding, reserve):
    creating = not path.exists() or path.stat().st_size == 0
    conn = sqlite3.connect(path.as_uri() + "?mode=rwc", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("PRAGMA cache_size=-65536")
        conn.set_progress_handler(reserve.progress, 100000)
        if creating:
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE steps(name TEXT PRIMARY KEY,seconds REAL NOT NULL);
                CREATE TABLE filings(filing_id TEXT PRIMARY KEY,whole INTEGER NOT NULL,
                                     current_filing INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID;
            """)
            conn.execute("INSERT INTO settings VALUES ('binding',?)", (binding,))
            conn.commit()
        row = conn.execute("SELECT value FROM settings WHERE key='binding'").fetchone()
        require(row is not None and row[0] == binding, "Change ledger belongs to another source or parent graph")
        return conn
    except BaseException:
        conn.close()
        raise


def run_step(conn, name, work, check):
    if conn.execute("SELECT 1 FROM steps WHERE name=?", (name,)).fetchone():
        return
    start = time.monotonic()
    print(f"Starting {name}", flush=True)
    with conn:
        work()
        check()
        elapsed = time.monotonic() - start
        conn.execute("INSERT INTO steps VALUES (?,?)", (name, elapsed))
    print(f"Finished {name} in {elapsed:.1f}s", flush=True)


def add_filings(conn, sql, whole):
    # Both owners matter when a stable source row moves to a different filing.
    cursor = conn.execute(sql)
    while rows := cursor.fetchmany(4000):
        ids = {fid for row in rows for fid in row if fid is not None}
        conn.executemany("""INSERT INTO filings(filing_id,whole) VALUES (?,?)
                            ON CONFLICT(filing_id) DO UPDATE SET whole=max(whole,excluded.whole)""",
                         ((fid, whole) for fid in ids))


def differs(columns, left, right):
    return " OR ".join(f"({left}.{col} COLLATE BINARY IS NOT {right}.{col} OR "
                       f"typeof({left}.{col})<>typeof({right}.{col}))" for col in columns)


def raw_changes(conn, table):
    quote = graph._quote_identifier
    obj = quote(table)
    schemas = [list(conn.execute(f"PRAGMA {alias}.table_info({obj})")) for alias in ("past", "present")]
    keys = [r["name"] for r in sorted(schemas[0], key=lambda r: r["pk"]) if r["pk"]]
    expected = ["ein", "tax_year"] if table == "canonical_by_ein_year" else ["filing_id"] if table == "returns" else ["id"]
    require(keys == expected and [r["name"] for r in sorted(schemas[1], key=lambda r: r["pk"]) if r["pk"]] == keys,
            f"Unsupported source primary key in {table}")
    if table in ("canonical_by_ein_year", "grants"):
        fields = ["filing_id"]
    else:
        fields = [r["name"] for r in schemas[0] if r["name"] not in keys]
        require(set(fields) == {r["name"] for r in schemas[1] if r["name"] not in keys},
                f"Graph input columns changed in {table}; rebuild or migrate the input comparison")
    on = " AND ".join(f"a.{quote(k)}=b.{quote(k)} COLLATE BINARY" for k in keys)
    missing = "b." + quote(keys[0]) + " IS NULL"
    changes = differs([quote(k) for k in fields], "a", "b")
    add_filings(conn, f"""SELECT DISTINCT a.filing_id,b.filing_id FROM present.{obj} a LEFT JOIN past.{obj} b
                           ON {on} WHERE {missing} OR {changes}""", table != "grants")
    add_filings(conn, f"""SELECT DISTINCT a.filing_id FROM past.{obj} a LEFT JOIN present.{obj} b ON {on}
                           WHERE {missing}""", table != "grants")


def grant_changes(conn, legacy):
    view, resolved = graph.ENHANCED_GRANT_VIEW, graph.DETERMINISTIC_GRANT_TABLE
    # The two enhanced views expand to several joins. Use unique grant-ID lookups,
    # avoiding a materialized outer join of two national views.
    changes = differs(GRANT_FIELDS, "a", "b")
    if legacy:
        changes += f" OR b.final_match_source='{graph.filed_reviews.CONFIRMED}'"
    add_filings(conn, f"""SELECT DISTINCT a.filing_id,b.filing_id
                          FROM past.{resolved} p CROSS JOIN past.{view} a ON a.grant_id=p.grant_id
                          CROSS JOIN present.{view} b ON b.grant_id=p.grant_id
                          WHERE {changes}""", False)


def prepare_plan(conn, old, new, meta, check):
    def preflight():
        graph.validate_full_source(old, check_row_parity=False)
        result = graph.validate_full_source(new, check_row_parity=True)
        result = replace(result, expected_filing_count=graph.count_selected_filings(new, canonical_only=True))
        conn.execute("INSERT INTO settings VALUES ('preflight',?)", (json.dumps(asdict(result)),))
    run_step(conn, "source-preflight", preflight, check)
    for table in graph.FULL_REQUIRED_FILING_INDEX_TABLES:
        run_step(conn, "compare-" + table, lambda: raw_changes(conn, table), check)
    run_step(conn, "compare-enhanced-grants", lambda: grant_changes(conn, "edge_policy_version" not in meta), check)
    def select():
        conn.execute("""UPDATE filings SET current_filing=EXISTS(
            SELECT 1 FROM present.canonical_by_ein_year c WHERE c.filing_id=filings.filing_id)""")
        conn.execute("""DELETE FROM filings WHERE current_filing=0 AND NOT EXISTS(
            SELECT 1 FROM past.canonical_by_ein_year c WHERE c.filing_id=filings.filing_id)""")
    run_step(conn, "canonical-scope", select, check)
    return graph.FullSourcePreflight(**json.loads(conn.execute("SELECT value FROM settings WHERE key='preflight'").fetchone()[0]))
