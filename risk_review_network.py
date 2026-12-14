"""Stage a small overlay replacing the full grant layer of a verified risk graph.

No edge in the inherited grant layer survives. Non-grant edges and filing state
are read directly from the immutable graph built on this exact main release.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from release_bundle import stamp, ro, utc
from risk_network_changes import Reserve, attach_ro, require


def _start(dest, reserve):
    # Claim a fresh path before opening SQLite. Never resume another release.
    dest.touch(exist_ok=False)
    db = sqlite3.connect(dest, uri=True, timeout=30)
    db.set_progress_handler(reserve.progress, 250000)
    db.execute("PRAGMA cache_size=-160000")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def cache_related(main_path, parent_graph, directory, min_free_gib=200):
    """Cache only the Schedule R EIN relationships sharing targets with grants."""
    from queries import _risk_network as reader

    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    main_path = Path(main_path).resolve(strict=True)
    parent_graph = Path(parent_graph).resolve(strict=True)
    reserve = Reserve(directory, min_free_gib)
    marker = dict(main=stamp(main_path), graph=stamp(parent_graph))
    with closing(ro(parent_graph)) as g:
        meta = dict(g.execute("SELECT key,value FROM risk_network_build_meta"))
        require(meta.get("build_status") == "complete" and meta.get("schema_version") == "1"
                and meta.get("canonical_filings_only") == "1"
                and meta.get("full_source_preflight") == "complete"
                and not meta.get("review_version"), "A certified full parent graph is required")
        reader._validate_source_freshness(meta, main_path)
    cache = directory / "schedule-r-targets.sqlite"
    if cache.exists():
        with closing(ro(cache)) as db:
            row = db.execute("SELECT stamp,edges FROM binding").fetchone()
            require(row and json.loads(row[0]) == marker and
                    row[1] == db.execute("SELECT count(*) FROM related").fetchone()[0],
                    "Different or incomplete Schedule R cache. Stage this release in a new directory.")
        return cache
    temp = directory / "schedule-r-targets.building"
    with closing(_start(temp, reserve)) as db:
        attach_ro(db, parent_graph, "base")
        with db:
            db.execute("CREATE TABLE binding(stamp TEXT NOT NULL, edges INTEGER NOT NULL)")
            db.execute("""CREATE TABLE related(target_key TEXT NOT NULL, source_ein TEXT NOT NULL,
                       filing_id TEXT NOT NULL, tax_year INTEGER)""")
            db.execute("""INSERT INTO related SELECT target_key,source_ein,filing_id,tax_year
                       FROM base.risk_network_edge NOT INDEXED
                       WHERE target_type='organization' AND edge_type<>'grant_paid'""")
            n = db.execute("SELECT changes()").fetchone()[0]
            db.execute("INSERT INTO binding VALUES (?,?)", (json.dumps(marker), n))
        require(db.execute("PRAGMA main.quick_check").fetchone()[0] == "ok", "Bad Schedule R cache")
    require(marker == dict(main=stamp(main_path), graph=stamp(parent_graph)), "Changed graph inputs")
    reserve.check()
    temp.rename(cache)
    return cache


def _source_counts(db):
    return db.execute("""SELECT count(*),coalesce(sum(recipient_ein<>''),0),coalesce(sum(amount),0),
                        coalesce(sum((recipient_ein<>'')*amount),0)
                        FROM grant_review.payment NOT INDEXED""").fetchone()


def _aggregate(db, when):
    from build_risk_network import normalize_text

    db.create_function("risk_normalize", 1, normalize_text, deterministic=True)
    with db:
        db.execute("CREATE TABLE unlinked(id INTEGER PRIMARY KEY,target_key TEXT NOT NULL)")
        # Keep anonymous grants, individuals and aggregate statements in the
        # payment totals without creating artificial organization-name nodes.
        db.execute("""INSERT INTO unlinked SELECT id, 'orgname:' || risk_normalize(recipient_name)
                     FROM grant_review.payment NOT INDEXED WHERE recipient_ein='' AND
                     trim(coalesce(recipient_name,''))<>'' AND method NOT IN
                     ('individual_status','person_not_mailing_organization','no_single_payee',
                      'hold_explicit_individual_status','hold_student_beneficiary',
                      'hold_aggregate_or_unnamed','unresolved_payee_role','institution_for_beneficiary',
                      'individual_or_beneficiary','aggregate_or_unnamed','person_field_unconfirmed')""")
        db.execute("DELETE FROM unlinked WHERE target_key='orgname:'")
    print(utc(), "Computed grant target keys", flush=True)
    with db:
        db.execute("""CREATE TABLE review_nodes(
                    target_key TEXT PRIMARY KEY,target_type TEXT NOT NULL,distinct_org_count INTEGER NOT NULL,
                    edge_count INTEGER NOT NULL,filing_count INTEGER NOT NULL,first_tax_year INTEGER,
                    last_tax_year INTEGER,hub_threshold INTEGER,is_hub INTEGER NOT NULL,
                    computed_at TEXT NOT NULL) WITHOUT ROWID""")
        db.execute("""INSERT INTO review_nodes
             SELECT k, CASE WHEN substr(k,1,4)='ein:' THEN 'organization' ELSE 'organization_name' END,
                    count(DISTINCT donor),count(*),count(DISTINCT filing),min(yr),max(yr),NULL,0,?
             FROM (
                SELECT 'ein:' || recipient_ein k,grantor_ein donor,filing_id filing,yr
                FROM grant_review.payment NOT INDEXED WHERE recipient_ein<>''
                UNION ALL
                SELECT u.target_key,p.grantor_ein,p.filing_id,p.yr FROM unlinked u
                  CROSS JOIN grant_review.payment p ON p.id=u.id
                UNION ALL
                SELECT target_key,source_ein,filing_id,tax_year FROM schedule.related
             ) GROUP BY k""", (when,))
    print(utc(), "Rebuilt organization degrees", flush=True)


def _inputs(main_path, parent_graph, review_path):
    return dict(graph=str(parent_graph), source=str(main_path), graph_stamp=stamp(parent_graph),
                source_stamp=stamp(main_path), payment_stamp=stamp(review_path))


def _build(db, inputs, when):
    from risk_review_reader import VERSION, REVIEW_VERSION, PROVENANCE

    version, bound, complete = db.execute(
        "SELECT version,main_stamp,complete FROM grant_review.metadata").fetchone()
    require(version == REVIEW_VERSION and bound and json.loads(bound) == inputs["source_stamp"]
            and complete == 1, "Select the complete, matching payment release")
    summary = db.execute(
        "SELECT grants,linked,dollars,linked_dollars FROM grant_review.summary").fetchone()
    require(_source_counts(db) == summary, "Reviewed grant totals drifted")
    require(not db.execute("""SELECT 1 FROM grant_review.payment p NOT INDEXED
        WHERE p.recipient_ein=p.grantor_ein OR
        (p.recipient_ein<>'' AND (length(p.recipient_ein)<>9 OR p.recipient_ein GLOB '*[^0-9]*'))
        OR p.confidence NOT BETWEEN 0 AND 1 OR p.pending NOT IN (0,1) LIMIT 1""").fetchone(),
        "Invalid scored identity or self grant")
    _aggregate(db, when)
    meta = dict(db.execute("SELECT key,value FROM base.risk_network_build_meta"))
    prior = db.execute(
        "SELECT rows_written FROM base.risk_network_source_status WHERE source_name='grants'").fetchone()[0]
    nameless = db.execute("""SELECT count(*),coalesce(sum(p.amount),0)
        FROM grant_review.payment p NOT INDEXED LEFT JOIN unlinked u ON u.id=p.id
        WHERE p.recipient_ein='' AND u.id IS NULL""").fetchone()
    grants = summary[0] - nameless[0]
    require(db.execute("SELECT coalesce(sum(edge_count),0) FROM review_nodes").fetchone()[0]
            == grants + db.execute("SELECT count(*) FROM schedule.related").fetchone()[0],
            "Organization node totals disagree with edge totals")
    meta.update(review_version=VERSION, build_mode="reviewed_grant_overlay", built_at=when,
                review_grants=str(summary[0]), review_linked=str(summary[1]),
                review_unrepresented=str(nameless[0]), review_unrepresented_dollars=str(nameless[1]),
                edge_count_written=str(int(meta["edge_count_written"])-prior+grants))
    with db:
        db.execute("""CREATE TABLE risk_graph_review(version TEXT,inputs TEXT,min_score REAL,built_at TEXT)""")
        db.execute("INSERT INTO risk_graph_review VALUES(?,?,?,?)",
                   (VERSION, json.dumps(inputs), float(meta["min_grant_confidence"]), when))
        db.execute("CREATE TABLE risk_network_build_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        db.executemany("INSERT INTO risk_network_build_meta VALUES(?,?)", meta.items())
        db.execute("""CREATE TABLE risk_network_source_status AS
            SELECT * FROM base.risk_network_source_status""")
        db.execute("""UPDATE risk_network_source_status SET rows_written=?,built_at=?,
            object_name=?,note='Reviewed recipients, no inherited grant edges' WHERE source_name='grants'""",
                   (grants, when, PROVENANCE))
    require(db.execute("PRAGMA main.quick_check").fetchone()[0] == "ok", "Overlay integrity error")
    return dict(grants=grants, payments=summary[0], dollars=summary[2], linked=summary[1],
                linked_dollars=summary[3], unrepresented=nameless[0], unrepresented_dollars=nameless[1],
                edges=int(meta["edge_count_written"]))


def verify_review_network(path, review_path, expected, min_free_gib=200):
    """Verify every payment edge through the exact SQL used by risk query modules."""
    from queries import _risk_network as reader
    from risk_review_reader import scoreable_method_sql

    env = {"IRS_GRANT_REVIEW_DB_PATH": str(review_path)}
    reserve = Reserve(Path(path).parent, min_free_gib)
    with closing(reader.connect_readonly(Path(path), environ=env)) as db:
        db.set_progress_handler(reserve.progress, 250000)
        db.execute("PRAGMA main.cache_size=-300000")
        db.execute("PRAGMA raw_graph.cache_size=-80000")
        db.execute("PRAGMA grant_review.cache_size=-96000")
        sums = db.execute("""SELECT count(*),coalesce(sum(amount),0),coalesce(sum(target_ein<>''),0),
                   coalesce(sum((target_ein<>'')*amount),0),coalesce(sum(is_scored),0),
                   coalesce(sum((target_ein='' AND is_scored=1) OR source_ein=target_ein OR
                     target_key<>(CASE WHEN target_ein<>'' THEN 'ein:' || target_ein ELSE target_key END)
                     OR hub_degree<1),0),coalesce(sum(is_scored AND confidence IS NULL),0)
                   FROM temp.review_payment_edges""").fetchone()
        require(tuple(sums[:4]) == (expected["grants"],expected["dollars"]-expected["unrepresented_dollars"],
                expected["linked"],expected["linked_dollars"]) and sums[5]==0,
                f"Full edge reconciliation failed: {tuple(sums)}")
        require(not db.execute("""SELECT 1 FROM grant_review.payment p NOT INDEXED
            LEFT JOIN raw_graph.risk_network_filing_state f ON f.filing_id=p.filing_id
            WHERE f.source_ein IS NOT p.grantor_ein OR f.tax_year IS NOT p.yr LIMIT 1""").fetchone(),
            "Payment does not belong to the certified filing")
        score = float(db.execute("SELECT min_score FROM main.risk_graph_review").fetchone()[0])
        accepted = db.execute(f"""SELECT count(*),coalesce(sum(confidence IS NULL),0)
            FROM grant_review.payment NOT INDEXED WHERE pending=0 AND recipient_ein<>''
            AND {scoreable_method_sql('method')}
            AND (confidence IS NULL OR confidence>=?)""", (score,)).fetchone()
        require(tuple(accepted)==(sums[4],sums[6]), "Scoring inconsistent with payment status")
        return dict(scored=sums[4], scored_without_numeric_confidence=sums[6], verified_grants=sums[0])


def build_review_network(main_path, parent_graph, review_path, target, min_free_gib=200):
    """Call after each ordinary monthly graph refresh and payment release, in a new directory."""
    start = time.monotonic()
    main_path, parent_graph, review_path = (Path(p).resolve(strict=True)
                                           for p in (main_path, parent_graph, review_path))
    target = Path(target).absolute()
    require(not target.exists() and not target.is_symlink(), "Reviewed graph target occupied")
    inputs = _inputs(main_path, parent_graph, review_path)
    cache = cache_related(main_path, parent_graph, target.parent, min_free_gib)
    cache_stamp = stamp(cache)
    reserve = Reserve(target.parent, min_free_gib)
    tmp = target.with_name(target.name + ".building")
    with closing(_start(tmp, reserve)) as db:
        for k, path in (("base",parent_graph),("grant_review",review_path),("schedule",cache)):
            attach_ro(db, path, k)
        result = _build(db, inputs, utc())
    print(utc(), "Verifying every projected grant edge", flush=True)
    result.update(verify_review_network(tmp, review_path, result, min_free_gib))
    reserve.check()
    require(inputs == _inputs(main_path, parent_graph, review_path) and stamp(cache)==cache_stamp,
            "Graph inputs changed during review")
    require(not target.exists() and not target.is_symlink(), "Reviewed graph target occupied")
    tmp.rename(target)
    return dict(result, verified=True, ai=False, seconds=round(time.monotonic()-start, 3),
                inputs=inputs, stage=stamp(target))
