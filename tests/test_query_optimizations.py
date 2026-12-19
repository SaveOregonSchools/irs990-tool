from contextlib import closing
import sqlite3

from flask import Flask
import pytest

import common
import fac_bulk
import query_name_index
from queries import (
    _filters, _rows as grants, fraud_risk_dashboard as risk,
    lobbying_political_activity as lobby, ngo_core_data as core, ngo_grants_io as both,
    ngo_related_orgs_sched_r as related, nonprofit_deep_dive as deep, people_lookup as people,
)


def test_fac_combines_ein_indexes_before_selecting_periods():
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE fac_reports(report_id TEXT PRIMARY KEY,auditee_ein,auditee_uei,
                fy_start_date,fy_end_date,audit_year,fac_accepted_date,submitted_date,resubmission_version);
            CREATE TABLE fac_additional_eins(report_id, additional_ein);
            CREATE INDEX primary_ein ON fac_reports(auditee_ein);
            CREATE INDEX additional_ein ON fac_additional_eins(additional_ein);
            INSERT INTO fac_reports VALUES
                ('first','a','u',NULL,'2024-12-31',2024,'2025-03-01',NULL,1),
                ('amended','a','u',NULL,'2024-12-31',2024,'2025-03-01',NULL,2),
                ('secondary','b','u',NULL,'2024-12-31',2024,NULL,'2025-02-01',1),
                ('missing1','a','u',NULL,NULL,2021,NULL,NULL,NULL),
                ('missing2','a','u',NULL,NULL,2021,NULL,NULL,NULL);
            INSERT INTO fac_additional_eins VALUES ('amended','a'),('secondary','a'),('secondary','a');
        """)
        sql = []
        db.set_trace_callback(sql.append)
        rows = fac_bulk._reports_for_ein(db, "a", 8)
        assert [(r["report_id"], r["ein_match"]) for r in rows] == [
            ("amended", "primary_ein"), ("secondary", "additional_ein"),
            ("missing2", "primary_ein"), ("missing1", "primary_ein"),
        ]
        plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql[0]))
        assert "INDEX primary_ein" in plan and "INDEX additional_ein" in plan
        assert fac_bulk._reports_for_ein(db, "a", 1) == rows[:1]
        assert not fac_bulk._reports_for_ein(db, "absent", 1)


def test_exact_index_is_optional_read_only_and_release_specific(tmp_path, monkeypatch):
    main = tmp_path / "fixture.sqlite"
    monkeypatch.setattr(common, "DB_PATH", main)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    monkeypatch.setattr(query_name_index, "CACHE", tmp_path / "cache")
    with closing(sqlite3.connect(main)) as db:
        db.executescript("""
            CREATE TABLE returns(filing_id TEXT PRIMARY KEY,ein,org_name,tax_year,state);
            INSERT INTO returns VALUES ('a','111111111','First',2023,'OR'),('b','222222222','Second',2024,'CA');
            CREATE TABLE vw_contractors(id INTEGER PRIMARY KEY,filing_id,contractor_name,
                business_name_line1_txt,business_name_line2_txt);
            INSERT INTO vw_contractors VALUES (1,'a','Same','Same','North'),(2,'b','Same','Same','South'),
                (3,'b','Same North',NULL,NULL);
            CREATE TABLE grants_compat_v1(filing_id TEXT,recipient_name,cash_amount);
            CREATE INDEX payments ON grants_compat_v1(filing_id);
            INSERT INTO grants_compat_v1 VALUES ('a','Same North',100),('a','Same North',200),
                ('a','Different Name',50),('b','Same North',300);
        """)
    form = {"person_name": "same north"}
    reference = people.run(form)
    assert len(reference[1]) == 5
    path = query_name_index.build()
    assert path == query_name_index.build()
    assert people.run(form) == reference
    assert len(people.run(dict(form, state="or", min_year=2023))[1]) == 3
    assert not people.run(dict(form, state="OR", max_year=2024))[1]
    with closing(common.connect_ro()) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        assert query_name_index.attach(db)
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM query_names.recipients")
        for table in ("vw_contractors", "grants_compat_v1"):
            sql = "EXPLAIN QUERY PLAN SELECT * FROM " + table + " t WHERE " + query_name_index.candidate_filter(table, "t")
            plan = [r[3] for r in db.execute(sql, ("same north",))]
            assert any("SEARCH query_names." in s for s in plan)
            assert not any("SCAN t" in s for s in plan)
    with monkeypatch.context() as patch:
        patch.setattr(query_name_index, "attach", lambda _: pytest.fail("substring search must bypass index"))
        assert len(people.run({"person_name": "same", "fuzzy_match": "on"})[1]) == 6
    with closing(sqlite3.connect(main)) as db, db:
        db.execute("INSERT INTO grants_compat_v1 VALUES ('b','Same North',400)")
    with closing(common.connect_ro()) as db:
        assert not query_name_index.attach(db)
    assert len(people.run(form)[1]) == 6


def test_request_timeline_isolated_by_request_release_and_ein(monkeypatch, tmp_path):
    calls = []

    def run(form):
        calls.append(form["ein_list"])
        return ["filing_id", "tax_year", "org_name"], [
            ("old", 2021, "Prior name"), ("amendment", 2024, "Current name")
        ]

    monkeypatch.setattr(core, "run", run)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    app = Flask(__name__)
    with app.test_request_context("/"):
        first = deep._core_years("111111111")
        first[0]["org_name"] = "dashboard only"
        second = risk._core_years("111111111")
        assert len(calls) == 1 and "lobbying_pct_expenses" not in second[0]
        assert [r["org_name"] for r in second] == ["Current name", "Prior name"]
        cte, params = core.filing_cte(second + second)
        with closing(sqlite3.connect(":memory:")) as db:
            assert db.execute(cte + " SELECT * FROM candidate_filings", params).fetchall() == [
                ("amendment", 2024), ("old", 2021)
            ]
        risk._core_years("222222222")
        monkeypatch.setattr(common, "DB_PATH", tmp_path / "next.db")
        risk._core_years("111111111")
    with app.test_request_context("/"):
        risk._core_years("111111111")
    risk._core_years("111111111")
    assert calls == ["111111111", "222222222", "111111111", "111111111", "111111111"]


def test_common_filters_keep_search_boundaries():
    assert _filters.eins({"ein_list": "52-1198450,521198450;invalid 954706948"}) == ["521198450", "954706948"]
    assert _filters.basic({"state": "dc", "min_year": "2024", "max_year": "2021"}) == (False, "DC", 2021, 2024)
    assert _filters.basic({"state": "ZZ", "min_year": "bad", "max_year": 2022}) == (False, None, 2022, 2022)
    assert _filters.filing_where(False, [], "OR", None, None) == ("WHERE 1=0", [])
    assert _filters.filing_where(True, ["a"], "OR", 2024, 2024, core=True)[1] == ["OR", 2024, 2024]
    assert related._build_where_for_candidates([], None, 2024, 2024) == ("WHERE 1=0", [])
    assert related._build_where_for_candidates([], "OR", None, None)[1] == ["OR"]
    assert lobby._build_where(["a"], False, "OR", None, None, "all_rows", None)[1] == ["a"]
    assert lobby._build_where(["a"], True, "OR", None, None, "all_rows", None)[1] == ["a", "OR"]
    assert both._parse_filters({"recipient_state": "ca", "filer_state": "tx", "min_year": 2020})[3:7] == (
        "TX", "CA", 2020, 2020
    )


def test_stream_deduplicates_before_projection_and_counts_raw_budget(monkeypatch):
    monkeypatch.setattr(grants, "BATCH_SIZE", 1)
    statements = [
        ("SELECT 1,NULL,'same' UNION ALL SELECT 1.0,NULL,'same'", []),
        ("SELECT 1,NULL,'other' UNION ALL SELECT 2,NULL,'last'", []),
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA query_only=ON")
        for limit in (1, None):
            stats = {}
            stream = grants.stream(db, statements, [], project=False, limit=limit,
                                   max_rows=3, dedupe=True, stats=stats)
            assert list(stream) == [(1, None, "same"), (1, None, "other")][:limit]
            assert stats == dict(capped=True, deduped=True, last_rowcount=2)
        stream = grants.stream(db, [statements[0], ("INVALID SQL", [])], [], project=False)
        assert next(stream) == (1, None, "same")
        stream.close()
        # With no exact footer requested, the next statement must never run.
        assert list(grants.stream(db, statements + [("INVALID SQL", [])], [], project=False,
                                  limit=2, max_rows=50, dedupe=True)) == [(1, None, "same"), (1, None, "other")]


def test_state_year_index_preserves_selected_filings_and_chunk_limits():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE returns(filing_id, state, tax_year);
            CREATE TABLE canonical_by_ein_year(filing_id, tax_year, ein);
            CREATE INDEX idx_returns_state_year ON returns(state, tax_year);
            CREATE INDEX selected_filing ON canonical_by_ein_year(filing_id);
            INSERT INTO returns VALUES (1,'OR',2024),(2,'OR',2024),(3,NULL,2024),(4,'OR',2023);
            INSERT INTO canonical_by_ein_year VALUES (2,2024,'A'),(3,2024,'B'),(4,2023,'C');
        """)
        source, first = _filters.filing_source(db, "OR", 2024, 2024)
        where, rest = _filters.filing_where(True, [], "OR", 2024, 2024)
        query = f"SELECT c.filing_id {source} {where}"
        assert db.execute(query, first + rest).fetchall() == [(2,)]
        assert "idx_returns_state_year" in db.execute("EXPLAIN QUERY PLAN " + query, first + rest).fetchone()[3]
        assert not _filters.filing_source(db, "OR", 2024, 2024, targeted=True)[1]
        assert list(grants.stream(db, [(query, first+rest), ("SELECT 5 UNION ALL SELECT 6", [])],
                                  [], project=False, limit=2)) == [(2,), (5,)]


def test_ask_sql_preview_preserves_complete_export_and_query_guard(tmp_path, monkeypatch, signed_in_admin):
    import app
    from queries import ask_database as ask
    db_path = tmp_path / "data.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript("CREATE TABLE returns(ein); INSERT INTO returns VALUES ('1'),('2'),('3');")
    monkeypatch.setattr(common, "DB_PATH", db_path)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    calls = []
    sql = "SELECT ein FROM returns ORDER BY ein LIMIT 3"
    monkeypatch.setattr(ask, "_call_ollama", lambda *a: (calls.append(a) or ("ok", sql)))
    form = dict(question="Example", model="fixture", _limit="1", sql_mode="generate")
    with app.app.test_client() as client:
        assert client.get("/").status_code == 200
        assert ask.run(form)[1] == [(sql, "1")]
        assert client.get("/export").status_code == 302
        assert ask.export_headers(form) == ["ein"]
        assert list(ask.export_rows(form)) == [("1",), ("2",), ("3",)]
    assert len(calls) == 1
    failed = ask.run(dict(form, sql_mode="manual", manual_sql="SELECT ein FROM returns"))[1]
    assert not failed and "LIMIT" in failed.report.error


def test_csv_batches_quoted_headers_and_closes_cancelled_iterator(monkeypatch, signed_in_admin):
    import app
    import csv
    import io
    from types import SimpleNamespace
    ended = []

    def export(form):
        try:
            for _ in range(5000):
                yield ('A, "quoted" field', 'two\nlines')
        finally:
            ended.append(True)

    module = SimpleNamespace(META={"key": "fixture"}, HEADERS=["name, original", "notes"], export_rows=export)
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"fixture": module})
    client = app.app.test_client()
    response = client.post("/export", data=dict(qkey="fixture"), buffered=False)
    chunks = iter(response.response)
    assert next(csv.reader(io.StringIO(next(chunks).decode()))) == module.HEADERS
    assert len(next(chunks)) >= 65536
    response.close()
    assert ended == [True]
    body = client.post("/export", data=dict(qkey="fixture"), buffered=True).text
    rows = list(csv.reader(io.StringIO(body)))
    assert len(rows) == 5001 and rows[-1] == ['A, "quoted" field', 'two\nlines']
