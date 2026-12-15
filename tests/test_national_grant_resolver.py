"""National name safeguards on fresh, staged, incremental and reviewed grants."""
from contextlib import closing
import json
import sqlite3

import pytest

import grant_ai_assist_v1 as ai
import grant_nonspecific_recipients as policy
import grant_recipient_source_reviews as reviews
import grant_resolver_updates as updates
import plan_grant_update
import resolve_grant_recipients as resolver
from test_enhanced_grant_queries import TARGET_EIN, build_fixture_db
from test_filed_recipient_reviews import materialize
from test_grant_no_self_links import grant_edges
from test_incremental_grant_matching import clone_fixture, raw_main

EIN = "272581852"
NATIONAL = "name_unique_national_exact"


def fixture(path, *, label="AYCO", end="2019-12-31", formed=2010, monthly=False):
    raw_main(path)
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE returns SET period_end=? WHERE filing_id='grantor'", (end,))
        db.execute("UPDATE returns SET ein=?,org_name=?,state='OR' WHERE filing_id='one'", (EIN, label))
        db.execute("INSERT INTO irs990_root(filing_id,formation_yr) VALUES ('one',?)", (formed,))
        db.execute("""UPDATE grants SET business_name_line1_txt=?,us_address_line1_txt='25 British American Blvd',
                      us_city_nm='Latham',us_state_abbreviation_cd='NY',us_zip_cd='12110' WHERE id=1""", (label,))
        if monthly:
            db.execute("CREATE TABLE grant_monthly_fields(id INTEGER PRIMARY KEY,sig,chosen,hold,reason)")
        db.commit()


def result(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("""SELECT resolved_ein,match_status,match_method FROM grant_recipient_resolved
                             WHERE grant_id=1""").fetchone()


@pytest.mark.parametrize("monthly", (False, True))
@pytest.mark.parametrize("formed,end,expected", [
    (2024, "2023-12-31", "national_hold_before_formation"),
    (2024, "2024-01-31", NATIONAL),
    (2024, None, NATIONAL),
    (2024, "bad", NATIONAL),
    (None, "2019-12-31", NATIONAL),
])
def test_formation_uses_period_end_and_never_guesses_a_date(tmp_path, monthly, formed, end, expected):
    path = tmp_path / "stage.db"
    fixture(path, label="Distant Arts Trust", formed=formed, end=end, monthly=monthly)
    resolver.main(["--db", str(path), "--full-refresh"])
    assert result(path) == ((EIN, "name_exact", NATIONAL) if expected == NATIONAL
                            else ("", "national_hold", expected))


def test_short_name_is_held_without_fuzzy_fallback_and_stronger_evidence_wins(tmp_path):
    path = tmp_path / "stage.db"
    fixture(path)
    resolver.main(["--db", str(path), "--full-refresh", "--enable-fuzzy"])
    assert result(path) == ("", "national_hold", "national_hold_short_name")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("""SELECT total_amount,recipient_reported_name,recipient_state,confidence
                          FROM grant_recipient_resolved WHERE grant_id=1""").fetchone() == (200, "AYCO", "NY", 0)
        db.execute("UPDATE grants SET recipient_ein='14-1782466' WHERE id=1")
        db.commit()
    resolver.main(["--db", str(path), "--full-refresh"])
    assert result(path) == ("141782466", "as_filed", "grantor_reported_ein")


def test_monthly_short_names_wait_for_the_projection_with_other_donor_evidence(tmp_path):
    path = tmp_path / "stage.db"
    fixture(path, monthly=True)
    resolver.main(["--db", str(path), "--full-refresh", "--track-updates"])
    assert result(path) == (EIN, "name_exact", NATIONAL)


@pytest.mark.parametrize("change", ["v9", "formation", "period"])
def test_selective_recheck_matches_fresh_and_is_idempotent(tmp_path, monkeypatch, change):
    old, new, fresh = (tmp_path / (n + ".db") for n in ("old", "new", "fresh"))
    fixture(old, label="AYCO" if change == "v9" else "Distant Arts Trust",
            formed=2024 if change == "period" else 2010, end="2024-01-01" if change == "period" else "2019-12-31")
    with monkeypatch.context() as patch:
        if change == "v9":
            patch.setattr(resolver, "national_check", lambda *a: lambda *a: "")
            patch.setattr(policy, "POLICY", policy.PRESERVE_POLICY)
        patch.setattr(resolver, "now_stamp", lambda: "prior")
        resolver.main(["--db", str(old), "--full-refresh", "--track-updates"])
    assert result(old) == (EIN, "name_exact", NATIONAL)
    if change == "v9":
        with closing(sqlite3.connect(old)) as db:
            db.row_factory = sqlite3.Row
            db.execute("ATTACH ':memory:' AS work")
            assert plan_grant_update.plan(db)["prior_policy_grants_to_recheck"] == 1
    clone_fixture(old, new)
    with closing(sqlite3.connect(new)) as db:
        if change == "formation":
            db.execute("UPDATE irs990_root SET formation_yr=2024 WHERE filing_id='one'")
        elif change == "period":
            db.execute("UPDATE returns SET period_end='2023-12-31' WHERE filing_id='grantor'")
        db.commit()
    clone_fixture(new, fresh)
    monkeypatch.setattr(resolver, "now_stamp", lambda: "stage")
    run = ["--db", str(new), "--update-from", str(old)]
    resolver.main(run)
    resolver.main(run)
    resolver.main(["--db", str(fresh), "--full-refresh", "--track-updates"])
    assert result(new) == result(fresh)
    assert result(new)[1] == "national_hold"
    with closing(sqlite3.connect(new)) as db:
        assert db.execute("SELECT grant_id FROM grant_recipient_resolved WHERE processed_at='stage'").fetchall() == [(1,)]
        assert json.loads(db.execute(f"SELECT policy FROM {updates.TABLE}").fetchone()[0])[0] == policy.POLICY


def test_stale_decisions_cannot_restore_a_national_hold_but_current_source_review_can(monkeypatch):
    monkeypatch.setattr(ai, "SIG_GRANT_TABLE", "members")
    with closing(build_fixture_db()) as db:
        db.row_factory = sqlite3.Row
        db.execute("UPDATE grant_recipient_resolved SET match_status='national_hold',match_method='national_hold_short_name' WHERE grant_id=2")
        db.execute("CREATE TABLE members(grant_id,signature_hash)")
        db.executemany("INSERT INTO members VALUES(?,'sig-2')", [(1,), (2,)])
        sql, params = ai._applied_source_sql(None, conn=db)
        assert [r[0] for r in db.execute(sql, params)] == [1]
        reviews.create_schema(db)
        db.execute("DROP VIEW " + ai.FINAL_VIEW)
        ai._create_final_view(db)
        select = f"SELECT final_resolved_ein,final_match_source FROM {ai.FINAL_VIEW} WHERE grant_id=2"
        assert tuple(db.execute(select).fetchone()) == ("", "national_hold")
        assert [r["target_ein"] for r in grant_edges(db)] == [TARGET_EIN, None]
        materialize(db, 2, TARGET_EIN)
        assert tuple(db.execute(select).fetchone()) == (TARGET_EIN, reviews.CONFIRMED)


def test_unverified_reported_ein_remains_visible_without_incoming_edge():
    with closing(build_fixture_db()) as db:
        db.row_factory = sqlite3.Row
        db.execute("UPDATE grant_recipient_resolved SET match_status='as_filed',match_method='grantor_reported_ein' WHERE grant_id=1")
        db.execute("DROP VIEW " + ai.FINAL_VIEW)
        ai._create_final_view(db)
        first = grant_edges(db)[0]
        assert first["target_ein"] is None and not first["is_scored"]
        assert first["amount"] == 1000 and "reported_ein_review" in first["confidence_basis"]
