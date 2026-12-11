"""A donor is never its own resolved grantee, including through archived decisions."""
import json
import sqlite3
from contextlib import closing

import pytest

import build_risk_network as graph
import grant_ai_assist_v1 as ai
import grant_nonspecific_recipients as labels
import grant_recipient_source_reviews as reviews
import grant_resolver_updates as updates
import resolve_grant_recipients as resolver
from test_enhanced_grant_queries import build_fixture_db, TARGET_EIN
from test_filed_recipient_reviews import materialize
from test_incremental_grant_matching import raw_main, clone_fixture

DONOR = "510515757"


def test_upgrade_removes_name_only_self_link_without_rerunning_other_grants(tmp_path, monkeypatch):
    old, new = tmp_path/"old.db", tmp_path/"new.db"
    raw_main(old)
    with closing(sqlite3.connect(old)) as db:
        db.execute("UPDATE returns SET ein=? WHERE filing_id='grantor'", (DONOR,))
        db.execute("UPDATE grants SET business_name_line1_txt='Award Maker' WHERE id=1")
        db.commit()
    monkeypatch.setattr(resolver, "now_stamp", lambda: "original")
    resolver.main(["--db", str(old), "--full-refresh", "--track-updates"])
    with closing(sqlite3.connect(old)) as db:
        assert db.execute("""SELECT resolved_ein,match_method,confidence,warning_flags
            FROM grant_recipient_resolved WHERE grant_id=1""").fetchone() == (
                "", "self_link", 0, "inferred_self_link")
        db.execute("""UPDATE grant_recipient_resolved SET resolved_ein=grantor_ein,
            match_method='name_unique_national_exact',match_status='name_exact' WHERE grant_id=1""")
        policy = json.loads(db.execute(f"SELECT policy FROM {updates.TABLE}").fetchone()[0])
        policy[0] = labels.FILED_EIN_POLICY
        db.execute(f"UPDATE {updates.TABLE} SET policy=?,resolved=?",
                   (json.dumps(policy), updates.fingerprint(db, updates.OUTPUT)))
        db.commit()
    clone_fixture(old, new)
    monkeypatch.setattr(resolver, "now_stamp", lambda: "upgrade")
    resolver.main(["--db", str(new), "--update-from", str(old)])
    with closing(sqlite3.connect(new)) as db:
        assert db.execute("""SELECT grant_id,resolved_ein FROM grant_recipient_resolved
            WHERE processed_at='upgrade'""").fetchall() == [(1, "")]
        assert db.execute("SELECT business_name_line1_txt FROM grants WHERE id=1").fetchone() == ("Award Maker",)


@pytest.mark.parametrize("model", ["local:review", "rule:reported_ein_identity_lookup"])
def test_apply_filters_only_the_self_grant_in_a_shared_signature(model, monkeypatch):
    monkeypatch.setattr(ai, "SIG_GRANT_TABLE", "members")
    with closing(build_fixture_db()) as db:
        db.execute("UPDATE grant_recipient_resolved SET grantor_ein=? WHERE grant_id=1", (TARGET_EIN,))
        db.execute("CREATE TABLE members(grant_id, signature_hash)")
        db.executemany("INSERT INTO members VALUES(?, 'shared')", [(1,), (2,)])
        db.execute("DELETE FROM grant_recipient_ai_decision")
        db.execute("""INSERT INTO grant_recipient_ai_decision
            (signature_hash,selected_ein,selected_name,confidence,decision,model,auto_accept,validation_status)
            VALUES('shared',?,'Target',1.0,'SELECT_CANDIDATE',?,1,'ok')""", (TARGET_EIN, model))
        sql, args = ai._applied_source_sql(None, conn=db)
        assert [r[0] for r in db.execute(sql, args)] == [2]
        assert db.execute("SELECT selected_ein FROM grant_recipient_ai_decision").fetchone()[0] == TARGET_EIN


def grant_edges(db):
    filing = graph.Filing("F1", DONOR, "Donor", 2023, "", "", "", "", "", "", "", "")
    edges = graph.NetworkBuilder(db, db, [filing], graph.BuildConfig()).grant_edges()
    return [dict(zip(graph.INSERT_COLUMNS, row)) for row in edges]


def test_effective_view_and_network_never_reinstate_self_after_manual_review():
    with closing(build_fixture_db()) as db:
        db.row_factory = sqlite3.Row
        db.execute("UPDATE grant_recipient_resolved SET grantor_ein=?", (DONOR,))
        db.execute("UPDATE grant_recipient_resolved SET recipient_reported_ein=? WHERE grant_id=1", (DONOR,))
        reviews.create_schema(db)
        materialize(db, 1, TARGET_EIN)
        materialize(db, 2, DONOR)
        db.execute("DROP VIEW "+ai.FINAL_VIEW)
        ai._create_final_view(db)
        assert [tuple(r) for r in db.execute(f"""SELECT final_resolved_ein, final_match_source, final_confidence
            FROM {ai.FINAL_VIEW} ORDER BY grant_id""")] == [(TARGET_EIN, reviews.CONFIRMED, 1), ("", reviews.SELF_LINK, 0)]
        assert db.execute(f"SELECT selected_ein FROM {reviews.TABLE} WHERE grant_id=2").fetchone()[0] == DONOR
        edges = grant_edges(db)
        assert [e["target_ein"] for e in edges] == [TARGET_EIN, None]
        assert [e["is_scored"] for e in edges] == [1, 0]


def test_legacy_risk_fallback_keeps_raw_amount_without_an_ein_loop():
    with closing(build_fixture_db()) as db:
        db.row_factory = sqlite3.Row
        db.execute("DROP VIEW "+ai.FINAL_VIEW)
        db.execute("UPDATE grant_recipient_resolved SET resolved_ein=? WHERE grant_id=1", (DONOR,))
        first = grant_edges(db)[0]
        assert first["target_ein"] is None and not first["is_scored"]
        assert first["amount"] == 1000 and "self_link" in first["confidence_basis"]


def test_single_grant_model_choice_cannot_auto_match_its_grantor():
    selected = dict(ein=DONOR, name_score=1, exact_address=1, zip_match=1)
    sig = dict(sample_grantor_ein="51-0515757", grant_count=1)
    assert ai.new_selection_hold(dict(needs_human_review=False), selected, [selected], sig, 1, .95) == "self_link"
