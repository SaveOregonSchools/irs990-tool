"""Project a sparse edge delta, apply it to one private graph, and certify the new release."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import build_risk_network as graph
from risk_network_changes import attach_ro, file_stamp, require, run_step

COLUMNS = ",".join(graph.INSERT_COLUMNS)
SEMANTIC = tuple(c for c in graph.INSERT_COLUMNS if c not in ("built_at", "hub_degree", "hub_suppressed"))
SCOPE = "full_plus_incremental"


def setting(conn, key, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def remember(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, str(value)))


def difference(left, right):
    return " OR ".join(f"{left}.{name} COLLATE BINARY IS NOT {right}.{name}" for name in SEMANTIC)


def selected(source, ids):
    if not ids:
        return []
    rows = graph.select_filings(source, filing_ids=ids, canonical_only=True)
    require({f.filing_id for f in rows} == set(ids) and len(rows) == len(ids), "Canonical filing selection changed")
    return rows


def project(plan, source, config, check):
    plan.executescript(f"""
        CREATE TABLE IF NOT EXISTS edge_remove(edge_id TEXT NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS edge_add AS SELECT {COLUMNS} FROM parent_graph.risk_network_edge WHERE 0;
        CREATE UNIQUE INDEX IF NOT EXISTS add_identity ON edge_add(edge_id);
        CREATE TABLE IF NOT EXISTS targets(target_key TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE TEMP TABLE batch(filing_id TEXT PRIMARY KEY,whole INTEGER);
        CREATE TEMP TABLE before_edges AS SELECT {COLUMNS} FROM parent_graph.risk_network_edge WHERE 0;
        CREATE UNIQUE INDEX temp.old_identity ON before_edges(edge_id);
        CREATE TEMP TABLE risk_network_edge AS SELECT {COLUMNS} FROM parent_graph.risk_network_edge WHERE 0;
        CREATE UNIQUE INDEX temp.new_identity ON risk_network_edge(edge_id);
    """)
    after = setting(plan, "project_after", "")
    batch_number = 0
    while rows := plan.execute("""SELECT filing_id,whole,current_filing FROM filings WHERE filing_id>?
                                  ORDER BY filing_id LIMIT 250""", (after,)).fetchall():
        with plan:
            for table in ("batch", "before_edges", "risk_network_edge"):
                plan.execute(f"DELETE FROM temp.{table}")
            plan.executemany("INSERT INTO temp.batch VALUES (?,?)", [(r[0], r[1]) for r in rows])
            plan.execute(f"""INSERT INTO temp.before_edges SELECT {",".join("e."+c for c in graph.INSERT_COLUMNS)}
                FROM temp.batch b CROSS JOIN parent_graph.risk_network_edge e INDEXED BY idx_risk_edge_filing
                ON e.filing_id=b.filing_id WHERE b.whole OR e.edge_type='grant_paid'""")
            for whole in (True, False):
                ids = [r[0] for r in rows if r[1] == whole and r[2]]
                if ids:
                    builder = graph.NetworkBuilder(source, plan, selected(source, ids), config)
                    if whole:
                        builder.build_edges()
                    else:
                        builder._insert(builder.grant_edges(), "grants")
            for old, new, action in (("before_edges", "risk_network_edge", "edge_remove"),
                                     ("risk_network_edge", "before_edges", "edge_add")):
                changed = f"FROM temp.{old} o LEFT JOIN temp.{new} n ON n.edge_id=o.edge_id WHERE n.edge_id IS NULL OR {difference('o','n')}"
                fields = "o.edge_id" if action == "edge_remove" else ",".join("o."+c for c in graph.INSERT_COLUMNS)
                plan.execute(f"INSERT INTO {action} SELECT {fields} {changed}")
                plan.execute(f"INSERT OR IGNORE INTO targets SELECT o.target_key {changed}")
            after = rows[-1][0]
            remember(plan, "project_after", after)
        batch_number += 1
        if batch_number % 200 == 0:
            check()
            print(f"Projected changes through filing {after}", flush=True)


def seed(plan, parent, part, check, reserve):
    check()
    size = parent.stat().st_size
    if part.exists():
        identity = part.stat()
        require(setting(plan, "copy_identity") == f"{identity.st_dev}/{identity.st_ino}" and identity.st_nlink == 1,
                "Refusing to overwrite an unowned partial graph")
    else:
        with part.open("xb"):
            identity = part.stat()
            with plan:
                remember(plan, "copy_identity", f"{identity.st_dev}/{identity.st_ino}")
    reserve.check(max(0, size - part.stat().st_size))
    copied = hashlib.sha256()
    with parent.open("rb") as src, part.open("r+b") as dst:
        while block := src.read(8 * 1024 ** 2):
            reserve.check()
            copied.update(block)
            dst.write(block)
        dst.truncate(size)
        dst.flush()
        os.fsync(dst.fileno())
    actual = hashlib.sha256()
    with part.open("rb") as dst:
        while block := dst.read(8 * 1024 ** 2):
            reserve.check()
            actual.update(block)
    require(actual.digest() == copied.digest(), "The private graph copy differs from its parent")
    remember(plan, "parent_sha256", copied.hexdigest())


def position(conn, phase, default=""):
    row = conn.execute("SELECT value FROM risk_refresh_state WHERE name=?", (phase,)).fetchone()
    return row[0] if row else default


def advance(conn, phase, value):
    conn.execute("INSERT OR REPLACE INTO risk_refresh_state VALUES (?,?)", (phase, str(value)))


def apply_edges(out, table, reserve):
    cursor = int(position(out, table, "0"))
    total = out.execute(f"SELECT count(*) FROM delta.{table}").fetchone()[0]
    inherited = {"hub_degree": "coalesce(n.distinct_org_count,0)", "hub_suppressed": "coalesce(n.is_hub,0)"}
    fields = ",".join(inherited.get(col, "a." + col) for col in graph.INSERT_COLUMNS)
    while cursor < total:
        reserve.check()
        end = min(cursor + 6000, total)
        with out:
            if table == "edge_remove":
                changed = out.execute("""DELETE FROM risk_network_edge WHERE edge_id IN (
                    SELECT edge_id FROM delta.edge_remove WHERE rowid>? AND rowid<=?)""", (cursor, end)).rowcount
            else:
                changed = out.execute(f"""INSERT INTO risk_network_edge({COLUMNS}) SELECT {fields}
                    FROM delta.edge_add a LEFT JOIN risk_network_node_stats n ON n.target_key=a.target_key
                    WHERE a.rowid>? AND a.rowid<=?""", (cursor, end)).rowcount
            require(changed == end - cursor, f"Unexpected edge count while applying {table} at {cursor}")
            advance(out, table, end)
        cursor = end
        if cursor % 300000 == 0:
            print(f"Applied {cursor:,}/{total:,} {table} rows", flush=True)


def update_filing_state(out, source, config, reserve):
    last = position(out, "filings")
    while rows := out.execute("""SELECT filing_id,current_filing FROM delta.filings WHERE whole=1 AND filing_id>?
                                 ORDER BY filing_id LIMIT 500""", (last,)).fetchall():
        reserve.check()
        filings = selected(source, [r[0] for r in rows if r[1]])
        with out:
            out.executemany("DELETE FROM risk_network_filing_state WHERE filing_id=?", [(r[0],) for r in rows])
            graph.NetworkBuilder(source, out, filings, config).write_filing_state()
            last = rows[-1][0]
            advance(out, "filings", last)


def update_hubs(out, config, reserve):
    last = position(out, "hub")
    count = 0
    while rows := out.execute("SELECT target_key FROM delta.targets WHERE target_key>? ORDER BY target_key LIMIT 1000", (last,)).fetchall():
        reserve.check()
        with out:
            graph.refresh_hub_metadata(out, config, {r[0] for r in rows})
            last = rows[-1][0]
            advance(out, "hub", last)
        count += len(rows)
        if count % 100000 == 0:
            print(f"Updated {count:,} target nodes this run", flush=True)


def edit_copy(plan, state, current, part, full, reserve, job, work):
    _, source, _, snap, meta, config, _, check = state
    added = plan.execute("SELECT count(*) FROM edge_add").fetchone()[0]
    removed = plan.execute("SELECT count(*) FROM edge_remove").fetchone()[0]
    expected = int(meta["edge_count_written"]) + added - removed
    st = part.stat()
    require(setting(plan, "copy_identity") == f"{st.st_dev}/{st.st_ino}" and st.st_nlink == 1,
            "Private graph identity changed")
    with closing(sqlite3.connect(part.as_uri() + "?mode=rw", uri=True)) as out:
        out.row_factory = sqlite3.Row
        out.execute("PRAGMA trusted_schema=OFF")
        out.execute("PRAGMA journal_mode=DELETE")
        out.execute("PRAGMA synchronous=FULL")
        out.execute("PRAGMA cache_size=-131072")
        out.execute("PRAGMA temp_store=FILE")
        out.set_progress_handler(reserve.progress, 100000)
        attach_ro(out, work, "delta")
        info = dict(out.execute("SELECT key,value FROM risk_network_build_meta"))
        if info.get("release_delta_id") == job and info.get("build_status") == "complete":
            return expected
        if not out.execute("SELECT 1 FROM sqlite_schema WHERE name='risk_refresh_state'").fetchone():
            require(info == meta, "Starting graph is different from the accepted parent")
            with out:
                out.execute("BEGIN IMMEDIATE")
                out.execute("CREATE TABLE risk_refresh_state(name TEXT PRIMARY KEY,value TEXT NOT NULL)")
                advance(out, "job", job)
                out.execute("UPDATE risk_network_build_meta SET value='staging' WHERE key='build_status'")
        require(position(out, "job") == job, "This graph belongs to another update")
        for table in ("edge_remove", "edge_add"):
            run_step(plan, table, lambda: apply_edges(out, table, reserve), check)
        run_step(plan, "filing-state", lambda: update_filing_state(out, source, config, reserve), check)
        run_step(plan, "node-statistics", lambda: update_hubs(out, config, reserve), check)
        with out:
            writer = graph.NetworkBuilder(source, out, [], config)
            writer.build_edges()
            writer.write_source_status()
            graph.write_meta(out, current, "release_delta", full.expected_filing_count, config, expected,
                             build_scope=SCOPE, source_snapshot=snap, full_preflight=full)
            out.executemany("INSERT OR REPLACE INTO risk_network_build_meta VALUES (?,?)",
                            [("release_delta_id", job), ("parent_source_snapshot", meta["source_snapshot_id"])])
            out.execute("DROP TABLE risk_refresh_state")
            check()
    return expected


def validate_delta(path, work, current, config, reserve):
    with closing(graph.connect_source_readonly(path)) as c:
        attach_ro(c, work, "delta")
        attach_ro(c, current, "src")
        c.set_progress_handler(reserve.progress, 100000)
        c.create_function("risk_normalize_ein", 1, graph.normalize_ein, deterministic=True)
        c.create_function("risk_clean_text", 1, graph._clean, deterministic=True)
        c.execute("BEGIN")
        checks = {
            "added and replaced edge values": f"""SELECT a.edge_id FROM delta.edge_add a
                LEFT JOIN risk_network_edge e ON e.edge_id=a.edge_id
                WHERE e.edge_id IS NULL OR {difference('a','e')} LIMIT 1""",
            "withdrawn edges": """SELECT r.edge_id FROM delta.edge_remove r
                CROSS JOIN risk_network_edge e ON e.edge_id=r.edge_id
                WHERE NOT EXISTS(SELECT 1 FROM delta.edge_add a WHERE a.edge_id=r.edge_id) LIMIT 1""",
            "canonical filing coverage": """SELECT filing_id FROM src.canonical_by_ein_year
                EXCEPT SELECT filing_id FROM risk_network_filing_state ORDER BY 1 LIMIT 1""",
            "retired filings": """SELECT filing_id FROM risk_network_filing_state
                EXCEPT SELECT filing_id FROM src.canonical_by_ein_year ORDER BY 1 LIMIT 1""",
            "canonical filing identity": """SELECT s.filing_id FROM risk_network_filing_state s
                LEFT JOIN src.returns r ON r.filing_id=s.filing_id
                WHERE r.filing_id IS NULL OR s.source_ein IS NOT risk_normalize_ein(r.ein)
                  OR s.tax_year IS NOT r.tax_year OR s.period_end IS NOT risk_clean_text(r.period_end)
                  OR s.return_ts IS NOT risk_clean_text(r.return_ts) LIMIT 1""",
            "source-specific edge counts": """WITH actual AS (
                SELECT provenance_table,count(*) AS n FROM risk_network_edge GROUP BY provenance_table)
                SELECT s.source_name FROM risk_network_source_status s LEFT JOIN actual a ON a.provenance_table=s.object_name
                WHERE s.available<>1 OR s.rows_written<>coalesce(a.n,0) LIMIT 1""",
        }
        for name, sql in checks.items():
            print("Verifying", name, flush=True)
            row = c.execute(sql).fetchone()
            require(row is None, f"Verification failed for {name}: {tuple(row) if row else ''}")
        # Independently derive every affected target's degree, filing/year
        # coverage and suppression threshold, including the last removed edge.
        threshold = graph._hub_threshold_sql(config)
        row = c.execute(f"""WITH counts AS (
            SELECT t.target_key, min(e.target_type) AS target_type, count(e.edge_id) AS edges,
                   count(DISTINCT e.source_ein) AS orgs,count(DISTINCT e.filing_id) AS filings,
                   min(e.tax_year) AS first_year,max(e.tax_year) AS last_year
            FROM delta.targets t LEFT JOIN risk_network_edge e ON e.target_key=t.target_key GROUP BY t.target_key
        ), expected AS (SELECT counts.*, {threshold} AS threshold FROM counts)
        SELECT a.target_key FROM expected a LEFT JOIN risk_network_node_stats n ON n.target_key=a.target_key
        WHERE (a.edges=0 AND n.target_key IS NOT NULL) OR (a.edges>0 AND
              (n.target_key IS NULL OR n.target_type IS NOT a.target_type OR n.edge_count<>a.edges
               OR n.distinct_org_count<>a.orgs OR n.filing_count<>a.filings OR n.first_tax_year IS NOT a.first_year
               OR n.last_tax_year IS NOT a.last_year OR n.hub_threshold IS NOT a.threshold
               OR n.is_hub<>(a.threshold IS NOT NULL AND a.orgs>a.threshold))) LIMIT 1""").fetchone()
        require(row is None, f"Incorrect recomputed node statistics: {tuple(row) if row else ''}")


def materialize(plan, state, current, parent, target, part, receipt, full, totals, reserve):
    _, source, _, snap, meta, config, binding, check = state
    work = Path(str(target) + ".changes.sqlite")
    job = hashlib.sha256(binding.encode()).hexdigest()
    attach_ro(plan, parent, "parent_graph")
    verified = setting(plan, "verified_file")
    if verified is None:
        require(not target.exists() and not receipt.exists(), "A graph or receipt already occupies the staging destination")
        run_step(plan, "project-edges", lambda: project(plan, source, config, check), check)
        run_step(plan, "seed", lambda: seed(plan, parent, part, check, reserve), check)
        expected = edit_copy(plan, state, current, part, full, reserve, job, work)
        start = time.monotonic()
        graph.validate_completed_sidecar(part, expected_filings=full.expected_filing_count, expected_edges=expected,
                                        expected_scope=SCOPE, source_snapshot=snap, full_preflight=full,
                                        sort_hubs=True, progress=reserve.progress)
        validate_delta(part, work, current, config, reserve)
        check()
        graph.assert_destination_auxiliaries_clear(part)
        with plan:
            remember(plan, "verified_file", json.dumps(file_stamp(part)[1:]))
            remember(plan, "edge_count", expected)
            plan.execute("INSERT INTO steps VALUES ('verify',?)", (time.monotonic() - start,))
        verified = setting(plan, "verified_file")
    fingerprint = json.loads(verified)
    check()
    if not target.exists():
        require(part.is_file() and file_stamp(part)[1:] == fingerprint, "Certified graph changed before publication")
        graph.assert_destination_auxiliaries_clear(target)
        graph.assert_destination_auxiliaries_clear(part)
        # Windows rename fails if the destination exists. POSIX rename would
        # replace it, so acquire the final name with a same-volume hard link.
        if os.name == "nt":
            part.rename(target)
        else:
            os.link(part, target)
    require(file_stamp(target)[1:] == fingerprint, "Existing output differs from the certified graph")
    if part.exists():
        require(part.samefile(target), "Unexpected private graph after publication")
        part.unlink()
    graph.assert_destination_auxiliaries_clear(target)
    from queries import _risk_network as runtime
    env = {"IRS_RISK_NETWORK_DB_PATH": str(target)}
    require(runtime.available(str(current), env), "The application declined the staged graph")
    actual = runtime.build_metadata(target, main_db_path=str(current), environ=env)["meta"]
    require(actual["source_snapshot_id"] == snap.portable_stamp.snapshot_id and actual["release_delta_id"] == job,
            "Runtime metadata differs from the certified graph")
    check()
    if receipt.exists():
        result = json.loads(receipt.read_text(encoding="utf8"))
        require(result["job"] == job and result["graph_stamp"] == fingerprint, "Receipt belongs to another graph")
        return result
    seconds = dict(plan.execute("SELECT name,seconds FROM steps"))
    counts = {table: plan.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
              for table in ("edge_add", "edge_remove", "targets")}
    result = dict(verified=True, runtime_available=True, job=job, source_snapshot=snap.portable_stamp.snapshot_id,
                  parent_snapshot=meta["source_snapshot_id"], parent_copy_sha256=setting(plan, "parent_sha256"),
                  graph_stamp=fingerprint, canonical_filings=full.expected_filing_count, edges=int(actual["edge_count_written"]),
                  previous_edges=int(meta["edge_count_written"]), changed_filings=totals, delta=counts,
                  seconds=seconds, elapsed_seconds=time.time() - float(setting(plan, "started")),
                  minimum_free_bytes=min(reserve.minimum, int(setting(plan, "minimum_free"))), finished_at=graph.utc_now())
    temp = receipt.with_suffix(".writing")
    with temp.open("w", encoding="utf8") as handle:
        json.dump(result, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, receipt)
    return result
