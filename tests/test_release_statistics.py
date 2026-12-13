"""Keep production data and network providers out of the statistics fixtures."""
import sqlite3
from contextlib import closing

import pytest

import release_statistics as stats
from release_bundle import verify_dashboard_counts


def create(path, sql):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(sql)


def test_snapshot_is_specific_to_file_and_page_cannot_collect(tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "CACHE", tmp_path / "stats")
    path = tmp_path / "irs.db"
    create(path, """
        CREATE TABLE returns(filing_id);
        INSERT INTO returns VALUES ('1'),('2');
        CREATE TABLE app_data_stats(section,metric,count);
        INSERT INTO app_data_stats VALUES ('filings','total_filings',2);
        CREATE TABLE app_data_stats_meta(key,value);
        INSERT INTO app_data_stats_meta VALUES ('refreshed_at','2026-10-01');
    """)
    paths = {"main": path, "grants": path, "fac": tmp_path / "unavailable.db"}
    stats.prepare({"main": path})
    monkeypatch.setattr(stats, "_collect", lambda *_: pytest.fail("Unexpected scan"))
    stats.prepare({"main": path})
    overview = stats.overview(paths)
    main, duplicate, missing = overview["files"]
    assert main["metrics"]["Filings"] == 2
    assert main["dates"]["IRS cache"] == "2026-10-01"
    assert overview["available"] == 1 and duplicate["warning"] and missing["warning"]
    assert not paths["fac"].exists()
    create(path, "UPDATE app_data_stats SET count=3; INSERT INTO returns VALUES ('3');")
    changed = stats.overview(paths)["files"][0]
    assert changed["warning"] == "Detailed counts pending"
    assert changed["metrics"]["Filings"] == 3


def test_match_partition_preserves_accepted_alternatives_and_lm5(tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "CACHE", tmp_path / "stats")
    olms = tmp_path / "olms.db"
    create(olms, """
        CREATE TABLE filings(form_type);
        INSERT INTO filings VALUES ('LM-2'),('LM-5');
        CREATE TABLE organizations(f_num);
        INSERT INTO organizations VALUES (1),(2),(3),(4);
        CREATE TABLE irs_matches(f_num,match_status,corroborated_periods);
        INSERT INTO irs_matches VALUES (1,'MATCHED_HIGH_CONFIDENCE',1),(1,'CANDIDATE_REVIEW',0),
            (2,'MATCHED_MANUAL',0),(3,'CANDIDATE_REVIEW',0),(3,'CANDIDATE_REVIEW',0);
        CREATE VIEW v_accepted_irs_matches AS SELECT * FROM irs_matches WHERE match_status LIKE 'MATCHED%';
        CREATE TABLE counterparties(matched_ein);
        CREATE TABLE olms_meta(key,value);
        INSERT INTO olms_meta VALUES ('data_as_of','2026-10-02');
        CREATE TABLE olms_stats_cache(metric,bucket,value,updated_at);
        INSERT INTO olms_stats_cache VALUES ('total_reports','',2,'2026-10-03'),
           ('unique_labor_organizations','',4,'2026-10-03'),('irs_high_confidence_matches','',2,'2026-10-04');
    """)
    stats.prepare({"olms": olms})
    item = stats.overview({"olms": olms})["files"][0]
    assert not item["warning"]
    for label in ("Automatic", "Manual", "Review only", "No candidate", "LM-5", "Corroborated links"):
        assert item["metrics"][label] == 1
    assert item["dates"]["DOL through"] != item["dates"]["Matching"]
    create(olms, "UPDATE olms_stats_cache SET value=1 WHERE metric='total_reports';")
    with pytest.raises(ValueError, match="OLMS"):
        stats.prepare({"olms": olms})


def test_rehearsal_validates_filing_counts_even_with_review():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            ATTACH ':memory:' AS grant_review;
            CREATE TABLE grant_review.summary(grants,linked);
            INSERT INTO grant_review.summary VALUES (3,1);
            CREATE TABLE returns(id);
            CREATE TABLE app_data_stats(section,metric,bucket,count);
            INSERT INTO app_data_stats VALUES ('raw_grants','total_grants','canonical',3),
              ('grant_match_summary','enhanced_grant_outcomes','enhanced_match',1),
              ('filings','total_filings','',1);
        """)
        with pytest.raises(ValueError, match="filing count"):
            verify_dashboard_counts(db)
        db.execute("INSERT INTO returns VALUES (1)")
        assert verify_dashboard_counts(db) == {"filings": 1, "grants": 3}


def test_incomplete_snapshots_and_invalid_graph_do_not_hide_other_sources(tmp_path):
    path = tmp_path / "screening.db"
    create(path, """
        CREATE TABLE screening_dataset(title,source_date,retrieved_at,record_count,complete_snapshot,dataset_key);
        INSERT INTO screening_dataset VALUES ('First','2026-01-01','2026-01-05',0,0,'a');
    """)
    bad = tmp_path / "wrong.db"
    create(bad, "CREATE TABLE other(id)")
    data = stats.overview({"screening": path, "graph": bad})
    assert data["files"][0]["sources"][0][1:3] == ("2026-01-01", "2026-01-05")
    assert data["files"][0]["warning"] == "Incomplete snapshot"
    assert data["files"][1]["warning"]
