import argparse
import sqlite3
from collections import Counter
from pathlib import Path

import pytest

import grant_ai_assist_v1 as grant_ai
import resolve_grant_recipients as grant_resolver
import stage_grant_update as stage
from risk_source_identity import (
    ensure_risk_source_identity,
    read_risk_source_identity,
)


@pytest.fixture(autouse=True)
def _restore_grant_work_configuration():
    names = (
        "GRANT_WORK_DB_PATH",
        "GRANT_WORK_SIDECAR_ENABLED",
        "ORG_IDENTITY_TABLE",
        "ORG_TOKEN_TABLE",
        "ORG_IDENTITY_FTS_TABLE",
        "SIG_TABLE",
        "SIG_GRANT_TABLE",
        "CAND_TABLE",
        "CAND_RUN_TABLE",
    )
    prior = {name: getattr(grant_ai, name) for name in names}
    try:
        yield
    finally:
        for name, value in prior.items():
            setattr(grant_ai, name, value)


def _build_main(path: Path, *, include_resolved: bool = True) -> None:
    current_candidate_hash = grant_ai.candidate_set_fingerprint(
        [
            {
                "candidate_id": "cand:1",
                "ein": "111111111",
                "candidate_score": 95,
            }
        ]
    )
    conn = sqlite3.connect(path)
    try:
        if include_resolved:
            conn.executescript(
                """
                CREATE TABLE grant_recipient_resolved (
                  grant_id INTEGER PRIMARY KEY,
                  resolved_ein TEXT,
                  resolved_org_name TEXT,
                  confidence NUMERIC
                );
                INSERT INTO grant_recipient_resolved VALUES
                  (1, NULL, NULL, 0.0),
                  (900, '900000000', 'Old deterministic row', 0.9);
                """
            )
        conn.executescript(
            """
            CREATE TABLE grant_recipient_ai_decision (
              signature_hash TEXT PRIMARY KEY,
              decision TEXT,
              selected_candidate_id TEXT,
              selected_ein TEXT,
              selected_name TEXT,
              confidence NUMERIC,
              auto_accept INTEGER,
              validation_status TEXT,
              model TEXT,
              candidate_set_hash TEXT
            );

            CREATE TABLE grant_recipient_ai_applied (
              grant_id INTEGER PRIMARY KEY,
              signature_hash TEXT NOT NULL,
              selected_ein TEXT NOT NULL,
              selected_name TEXT,
              ai_confidence NUMERIC,
              ai_decision TEXT,
              model TEXT,
              applied_at TEXT
            );
            INSERT INTO grant_recipient_ai_applied VALUES
              (900, 'SIG_OLD', '900000000', 'Old visible recipient', 0.9,
               'SELECT_CANDIDATE', 'old-model', 'old-timestamp');

            CREATE VIEW grant_recipient_resolved_plus_ai_v1 AS
            SELECT grant_id, selected_ein AS final_resolved_ein
            FROM grant_recipient_ai_applied;
            """
        )
        conn.execute(
            "INSERT INTO grant_recipient_ai_decision VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "SIG_CURRENT",
                "SELECT_CANDIDATE",
                "cand:1",
                "111111111",
                "Current recipient",
                0.97,
                1,
                "ok",
                "reviewed-model",
                current_candidate_hash,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _build_work(path: Path, *, include_mapping: bool = True) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE grant_recipient_signature (
              signature_hash TEXT PRIMARY KEY,
              reported_ein TEXT,
              ai_queue_status TEXT,
              updated_at TEXT
            );
            INSERT INTO grant_recipient_signature VALUES
              ('SIG_CURRENT', '', 'adjudicated', 'current-timestamp');

            CREATE TABLE grant_recipient_ai_candidate (
              signature_hash TEXT NOT NULL,
              candidate_id TEXT NOT NULL,
              candidate_rank INTEGER NOT NULL,
              ein TEXT NOT NULL,
              candidate_score NUMERIC,
              PRIMARY KEY (signature_hash, candidate_id)
            );
            INSERT INTO grant_recipient_ai_candidate VALUES
              ('SIG_CURRENT', 'cand:1', 1, '111111111', 95);
            CREATE INDEX idx_fixture_candidate_sig_rank
              ON grant_recipient_ai_candidate(signature_hash, candidate_rank);
            """
        )
        if include_mapping:
            conn.executescript(
                """
                CREATE TABLE grant_recipient_signature_grant (
                  signature_hash TEXT NOT NULL,
                  grant_id INTEGER NOT NULL,
                  PRIMARY KEY (signature_hash, grant_id)
                );
                INSERT INTO grant_recipient_signature_grant VALUES ('SIG_CURRENT', 1);
                """
            )
        conn.commit()
    finally:
        conn.close()


def _args(main: Path, work: Path) -> argparse.Namespace:
    return argparse.Namespace(
        db=str(main),
        work_db=str(work),
        full_refresh=True,
        min_confidence=0.0,
        batch_size=1,
    )


def _visible_layer(path: Path):
    conn = sqlite3.connect(path)
    try:
        applied = conn.execute(
            "SELECT grant_id,signature_hash,selected_ein,selected_name,model,applied_at "
            "FROM grant_recipient_ai_applied ORDER BY grant_id"
        ).fetchall()
        view_rows = conn.execute(
            "SELECT grant_id,final_resolved_ein "
            "FROM grant_recipient_resolved_plus_ai_v1 ORDER BY grant_id"
        ).fetchall()
        return applied, view_rows
    finally:
        conn.close()


def _seed_source_identity(path: Path):
    conn = sqlite3.connect(path)
    try:
        identity = ensure_risk_source_identity(conn)
        conn.commit()
        return identity
    finally:
        conn.close()


def test_staged_reconciliation_matches_full_rebuild_and_preserves_unchanged_timestamps(tmp_path, monkeypatch):
    prior_main, prior_work = tmp_path / "prior.db", tmp_path / "prior-work.db"
    main, work = tmp_path / "stage.db", tmp_path / "work.db"
    reference, ref_work = tmp_path / "full.db", tmp_path / "full-work.db"
    for db in (prior_main, main, reference):
        _build_main(db)
    for db in (prior_work, work, ref_work):
        _build_work(db)
    a = argparse.Namespace(db=main, work_db=work, prior_db=prior_main, prior_work_db=prior_work, min_free_gib=0)
    assert stage.reconcile_applied(a) == (1, 1, 1)
    grant_ai.cmd_apply_decisions(_args(reference, ref_work))
    actual, visible = _visible_layer(main)
    ref, ref_visible = _visible_layer(reference)
    assert [r[:-1] for r in actual] == [r[:-1] for r in ref] and visible == ref_visible
    with sqlite3.connect(main) as c:
        c.execute("UPDATE grant_recipient_ai_applied SET applied_at='original time'")
    assert stage.reconcile_applied(a) == (1, 0, 0)
    assert _visible_layer(main)[0][0][-1] == "original time"
    with sqlite3.connect(main) as c:
        c.execute("UPDATE grant_recipient_ai_decision SET selected_name='Updated name'")
    assert stage.reconcile_applied(a) == (1, 1, 0)
    assert _visible_layer(main)[0][0][3] == "Updated name"
    with sqlite3.connect(main) as c:
        c.execute("UPDATE grant_recipient_ai_decision SET auto_accept=0")
    before = _visible_layer(main)
    with monkeypatch.context() as patch:
        def fail(conn):
            raise RuntimeError("interrupted publication")
        patch.setattr(grant_ai, "_create_final_view", fail)
        with pytest.raises(RuntimeError, match="interrupted publication"):
            stage.reconcile_applied(a)
    assert _visible_layer(main) == before
    assert stage.reconcile_applied(a) == (0, 0, 1)
    assert _visible_layer(main)[0] == []
    a.db = prior_main
    with pytest.raises((ValueError, RuntimeError), match="database"):
        stage.reconcile_applied(a)
    assert _visible_layer(prior_main)[0][0][1] == "SIG_OLD"


@pytest.mark.parametrize("model", [
    "rule:reported_ein_identity_lookup", "rule:reported_ein_address_location",
    "rule:reported_ein_from_filing_unverified",
])
def test_filed_correction_takes_precedence_per_payment(tmp_path, monkeypatch, model):
    path = tmp_path / "stage.db"
    _build_main(path)
    monkeypatch.setattr(grant_ai, "SIG_GRANT_TABLE", "main.placements")
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            DELETE FROM grant_recipient_resolved;
            DELETE FROM grant_recipient_ai_applied;
            ALTER TABLE grant_recipient_resolved ADD COLUMN match_method TEXT;
            ALTER TABLE grant_recipient_resolved ADD COLUMN match_status TEXT;
            ALTER TABLE grant_recipient_resolved ADD COLUMN recipient_reported_ein TEXT;
            CREATE TABLE placements(grant_id INTEGER PRIMARY KEY,signature_hash TEXT);
        """)
        conn.execute("UPDATE grant_recipient_ai_decision SET model=?", (model,))
        methods = ("filed_identity_corrected", "filed_schedule_corrected", "filed_counterparty_identified",
                   "name_address_match", "filed_identity_reported", "filed_identity_corrected")
        for gid, method in enumerate(methods, 1):
            resolved = "111111111" if gid == 6 else "222222222"
            conn.execute("INSERT INTO grant_recipient_resolved VALUES (?,?,?,?,?,?,?)",
                         (gid, resolved, "Named recipient", .99, method, "name_address_high_confidence", "111111111"))
            conn.execute("INSERT INTO placements VALUES (?, 'SIG_CURRENT')", (gid,))
            conn.execute("INSERT INTO grant_recipient_ai_applied VALUES (?, 'SIG_CURRENT','111111111','Reported',"
                         ".97,'KEEP_REPORTED_EIN',?,'prior time')", (gid, model))
        source, params = grant_ai._applied_source_sql(None, conn=conn)
        assert {row[0] for row in conn.execute(source, params)} == {4, 5, 6}
        assert grant_ai.remove_superseded_reported_shortcuts(conn) == 3
        assert grant_ai.remove_superseded_reported_shortcuts(conn) == 0
        assert list(conn.execute("SELECT grant_id,applied_at FROM grant_recipient_ai_applied ORDER BY grant_id")) == [
            (4, "prior time"), (5, "prior time"), (6, "prior time")]
        assert conn.execute("SELECT model FROM grant_recipient_ai_decision").fetchone() == (model,)
        for reviewed_model in ("archived-review-model", "rule:candidate_evidence"):
            conn.execute("UPDATE grant_recipient_ai_decision SET model=?", (reviewed_model,))
            assert {row[0] for row in conn.execute(source, params)} == set(range(1, 7))


def test_apply_full_refresh_refuses_typo_without_creating_work_db(tmp_path):
    main = tmp_path / "main.db"
    missing_work = tmp_path / "grant-work-typo.db"
    _build_main(main)
    before = _visible_layer(main)

    with pytest.raises(FileNotFoundError, match="Grant work database file does not exist"):
        grant_ai.cmd_apply_decisions(_args(main, missing_work))

    assert not missing_work.exists()
    assert _visible_layer(main) == before


def test_apply_full_refresh_refuses_non_file_work_path(tmp_path):
    main = tmp_path / "main.db"
    work_directory = tmp_path / "work-directory"
    work_directory.mkdir()
    _build_main(main)
    before = _visible_layer(main)

    with pytest.raises(RuntimeError, match="Grant work database path is not a regular file"):
        grant_ai.cmd_apply_decisions(_args(main, work_directory))

    assert _visible_layer(main) == before


def test_apply_full_refresh_checks_work_objects_before_touching_visible_layer(tmp_path):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main)
    _build_work(work, include_mapping=False)
    before = _visible_layer(main)

    with pytest.raises(RuntimeError, match="grant_recipient_signature_grant"):
        grant_ai.cmd_apply_decisions(_args(main, work))

    assert _visible_layer(main) == before


def test_apply_full_refresh_checks_main_objects_before_touching_visible_layer(tmp_path):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main, include_resolved=False)
    _build_work(work)
    before = _visible_layer(main)

    with pytest.raises(RuntimeError, match="grant_recipient_resolved"):
        grant_ai.cmd_apply_decisions(_args(main, work))

    assert _visible_layer(main) == before


def test_apply_refuses_incremental_mode_before_touching_visible_layer(tmp_path):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main)
    _build_work(work)
    before = _visible_layer(main)
    args = _args(main, work)
    args.full_refresh = False

    with pytest.raises(RuntimeError, match="requires --full-refresh.*stale or revoked"):
        grant_ai.cmd_apply_decisions(args)

    assert _visible_layer(main) == before


def test_apply_parser_requires_explicit_full_refresh_flag():
    parser = grant_ai.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["apply-decisions"])


def test_apply_rejects_stale_candidate_set_before_touching_visible_layer(tmp_path):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main)
    _build_work(work)
    before = _visible_layer(main)
    conn = sqlite3.connect(work)
    try:
        conn.execute(
            "INSERT INTO grant_recipient_ai_candidate VALUES (?,?,?,?,?)",
            ("SIG_CURRENT", "cand:2", 2, "222222222", 94),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="stale/invalid candidate_set_hash"):
        grant_ai.cmd_apply_decisions(_args(main, work))

    assert _visible_layer(main) == before
    conn = sqlite3.connect(main)
    try:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?",
            (grant_ai.APPLIED_STAGING_TABLE,),
        ).fetchone() is None
    finally:
        conn.close()


def test_apply_allows_only_audited_legacy_nonselection_candidate_prefix(tmp_path):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main)
    _build_work(work)
    prefix_hash = grant_ai.candidate_set_fingerprint(
        [{"candidate_id": "C1", "ein": "222222222", "candidate_score": 91}]
    )

    conn = sqlite3.connect(main)
    try:
        conn.execute(
            "INSERT INTO grant_recipient_resolved VALUES (?,?,?,?)",
            (2, None, None, 0.0),
        )
        conn.execute(
            "INSERT INTO grant_recipient_ai_decision VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "SIG_LEGACY_REVIEW",
                "HUMAN_REVIEW",
                "",
                "",
                "",
                0.0,
                0,
                "ok",
                "rule:reported_ein_no_ai_review",
                prefix_hash,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    conn = sqlite3.connect(work)
    try:
        conn.execute(
            "INSERT INTO grant_recipient_signature VALUES (?,?,?,?)",
            ("SIG_LEGACY_REVIEW", "222222222", "adjudicated", "legacy"),
        )
        conn.execute(
            "INSERT INTO grant_recipient_signature_grant VALUES (?,?)",
            ("SIG_LEGACY_REVIEW", 2),
        )
        conn.executemany(
            "INSERT INTO grant_recipient_ai_candidate VALUES (?,?,?,?,?)",
            [
                ("SIG_LEGACY_REVIEW", "C1", 1, "222222222", 91),
                ("SIG_LEGACY_REVIEW", "C2", 2, "333333333", 88),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    grant_ai.cmd_apply_decisions(_args(main, work))

    conn = sqlite3.connect(main)
    try:
        assert conn.execute(
            "SELECT signature_hash FROM grant_recipient_ai_applied ORDER BY signature_hash"
        ).fetchall() == [("SIG_CURRENT",)]
    finally:
        conn.close()


def test_apply_rejects_candidate_prefix_for_other_nonselection_models(tmp_path):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main)
    _build_work(work)
    before = _visible_layer(main)
    conn = sqlite3.connect(main)
    try:
        conn.execute(
            """
            UPDATE grant_recipient_ai_decision
            SET decision='HUMAN_REVIEW', selected_candidate_id='', selected_ein='',
                selected_name='', confidence=0, auto_accept=0,
                model='rule:candidate_evidence'
            WHERE signature_hash='SIG_CURRENT'
            """
        )
        conn.commit()
    finally:
        conn.close()
    conn = sqlite3.connect(work)
    try:
        conn.execute(
            "INSERT INTO grant_recipient_ai_candidate VALUES (?,?,?,?,?)",
            ("SIG_CURRENT", "cand:2", 2, "222222222", 94),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="stale/invalid candidate_set_hash"):
        grant_ai.cmd_apply_decisions(_args(main, work))

    assert _visible_layer(main) == before


def test_apply_candidate_freshness_scans_are_index_ordered_without_temp_sort(tmp_path):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main)
    _build_work(work)
    grant_ai.configure_grant_work_sidecar(str(main), str(work))
    conn = grant_ai.connect(str(main), readonly=True)
    try:
        for sql in (
            grant_ai._apply_decision_freshness_sql(),
            grant_ai._apply_candidate_freshness_sql(),
        ):
            details = [
                str(row[3]).upper()
                for row in conn.execute("EXPLAIN QUERY PLAN " + sql)
            ]
            assert not any("TEMP B-TREE" in detail for detail in details), details
            assert any("INDEX" in detail for detail in details), details
    finally:
        conn.close()


def test_apply_min_confidence_is_inclusive_and_full_refresh_removes_excluded_rows(tmp_path):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main)
    _build_work(work)
    args = _args(main, work)
    args.min_confidence = 0.97

    grant_ai.cmd_apply_decisions(args)

    assert [row[0] for row in _visible_layer(main)[0]] == [1]

    args.min_confidence = 0.98

    grant_ai.cmd_apply_decisions(args)

    applied, view_rows = _visible_layer(main)
    assert applied == []
    assert view_rows == [(1, None), (900, "900000000")]


def test_apply_full_refresh_rolls_back_visible_swap_on_view_failure(tmp_path, monkeypatch):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main)
    _build_work(work)
    before = _visible_layer(main)
    identity_before = _seed_source_identity(main)

    def fail_view_creation(_conn):
        raise RuntimeError("forced final-view failure")

    monkeypatch.setattr(grant_ai, "_create_final_view", fail_view_creation)
    with pytest.raises(RuntimeError, match="forced final-view failure"):
        grant_ai.cmd_apply_decisions(_args(main, work))

    assert _visible_layer(main) == before
    conn = sqlite3.connect(main)
    try:
        identity_after = read_risk_source_identity(conn, required=True)
        assert identity_after is not None
        assert identity_after.database_id == identity_before.database_id
        assert identity_after.revision_id == identity_before.revision_id
    finally:
        conn.close()


def test_apply_full_refresh_atomically_installs_staged_layer(tmp_path):
    main = tmp_path / "main.db"
    work = tmp_path / "work.db"
    _build_main(main)
    _build_work(work)
    identity_before = _seed_source_identity(main)

    grant_ai.cmd_apply_decisions(_args(main, work))

    conn = sqlite3.connect(main)
    try:
        identity_after = read_risk_source_identity(conn, required=True)
        assert identity_after is not None
        assert identity_after.database_id == identity_before.database_id
        assert identity_after.revision_id != identity_before.revision_id
        assert conn.execute(
            "SELECT grant_id,signature_hash,selected_ein,selected_name,ai_confidence,"
            "ai_decision,model FROM grant_recipient_ai_applied"
        ).fetchall() == [
            (1, "SIG_CURRENT", "111111111", "Current recipient", 0.97, "SELECT_CANDIDATE", "reviewed-model")
        ]
        assert conn.execute(
            "SELECT grant_id,final_resolved_ein,final_match_source "
            "FROM grant_recipient_resolved_plus_ai_v1 ORDER BY grant_id"
        ).fetchall() == [
            (1, "111111111", "ai_assisted"),
            (900, "900000000", "deterministic"),
        ]
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?",
            (grant_ai.APPLIED_STAGING_TABLE,),
        ).fetchone() is None

        leading_columns = set()
        for index_row in conn.execute("PRAGMA index_list(grant_recipient_ai_applied)"):
            index_name = index_row[1].replace("'", "''")
            columns = conn.execute(f"PRAGMA index_info('{index_name}')").fetchall()
            if columns:
                leading_columns.add(columns[0][2])
        assert {"selected_ein", "signature_hash"}.issubset(leading_columns)
    finally:
        conn.close()


def test_deterministic_resolver_preserves_database_id_and_rotates_revision(
    tmp_path, monkeypatch
):
    main = tmp_path / "resolver-main.db"
    sqlite3.connect(main).close()
    identity_before = _seed_source_identity(main)

    monkeypatch.setattr(grant_resolver, "build_org_index", lambda _conn, *, enable_fuzzy: object())
    monkeypatch.setattr(
        grant_resolver,
        "process",
        lambda _conn, _index, _args: Counter(),
    )

    assert grant_resolver.main(["--db", str(main), "--full-refresh"]) == 0

    conn = sqlite3.connect(main)
    try:
        identity_after = read_risk_source_identity(conn, required=True)
        assert identity_after is not None
        assert identity_after.database_id == identity_before.database_id
        assert identity_after.revision_id != identity_before.revision_id
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (grant_resolver.RESOLVED_TABLE,),
        ).fetchone() is not None
    finally:
        conn.close()


def test_name_backfill_rotates_revision_with_visible_source_updates(
    tmp_path, monkeypatch
):
    main = tmp_path / "backfill-main.db"
    _build_main(main)
    conn = sqlite3.connect(main)
    try:
        conn.executescript(
            """
            CREATE TABLE org_identity (
              identity_id INTEGER PRIMARY KEY,
              ein TEXT,
              display_name TEXT,
              source TEXT,
              source_rank INTEGER,
              tax_year INTEGER
            );
            INSERT INTO org_identity VALUES
              (1, '111111111', 'Backfilled Recipient', 'returns_org_name', 1, 2024);
            UPDATE grant_recipient_resolved
               SET resolved_ein='111111111', resolved_org_name=NULL
             WHERE grant_id=1;
            """
        )
        identity_before = ensure_risk_source_identity(conn)
        conn.commit()
    finally:
        conn.close()

    opened = []
    real_connect = grant_ai.connect

    def tracked_connect(*args, **kwargs):
        opened.append(real_connect(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(grant_ai, "connect", tracked_connect)
    grant_ai.cmd_backfill_ein_names(argparse.Namespace(db=str(main), dry_run=False))
    opened[-1].close()

    conn = sqlite3.connect(main)
    try:
        identity_after = read_risk_source_identity(conn, required=True)
        assert identity_after is not None
        assert identity_after.database_id == identity_before.database_id
        assert identity_after.revision_id != identity_before.revision_id
        assert conn.execute(
            "SELECT resolved_org_name FROM grant_recipient_resolved WHERE grant_id=1"
        ).fetchone()[0] == "Backfilled Recipient"
    finally:
        conn.close()
