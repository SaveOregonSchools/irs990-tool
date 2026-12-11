"""Filing priority across the monthly and supervised paths. Only fixture databases."""
from contextlib import closing
import json
import sqlite3

import pytest

import grant_ai_assist_v1 as ai
from grant_candidate_reuse import filed_candidate_missing
from grant_final_stage import prepare_batch, review_queue, pending
from grant_reported_ein import valid_ein
from grant_resolver_updates import TABLE, OUTPUT, fingerprint
import resolve_grant_recipients as resolver
from test_grant_final_stage import SCHEMA, original
from test_incremental_grant_matching import raw_main, clone_fixture
from test_reported_ein_triage import TARGET_EIN, build_conn, fixture_rows, insert_candidate

ALT = "235670121"
OTHER = "825570115"


@pytest.mark.parametrize("raw", ("", "000000000", "00-9876512", "123456789", "123-45-6701",
                                 "X123456781", "555555555", "12345678", "1234567890"))
def test_invalid_ein_does_not_get_a_vote(raw):
    assert not valid_ein(raw)
    with closing(build_conn()) as db:
        insert_candidate(db)
        sig, candidates = fixture_rows(db)
        packet = ai.build_ai_input(dict(dict(sig), reported_ein=raw), candidates)
        assert not packet["grant_recipient_signature"]["reported_ein"]
        assert not packet["candidates"][0]["reported_ein_match"]


def test_filed_candidate_survives_both_limits_with_original_id_and_score():
    with closing(build_conn()) as db:
        sig = fixture_rows(db)[0]
        ai.create_candidate_schema(db)
        base = dict(db.execute("SELECT * FROM org_identity").fetchone())
        base.update(street_norm="REMOTE", state="TX", city="AUSTIN", zip5="78900", name_norm="OTHER")
        best = dict(base, identity_id=2, ein=ALT, name_norm=sig["recipient_name_norm"],
                    street_norm=sig["street_norm"], state="CA", city="PALO ALTO", zip5="94304")
        all_rows = ai.best_candidates_by_ein(sig, [base, best], 2, 45)
        assert [r.ein for r in all_rows] == [ALT, TARGET_EIN]
        assert ai.best_candidates_by_ein(sig, [base, best], 1, 45) == [all_rows[-1]]
        ai.insert_candidate_rows(db, sig["signature_hash"], all_rows)
        got = ai.candidates_for_signature(db, sig["signature_hash"], 1)
        assert [(r["candidate_id"], r["ein"]) for r in got] == [("C2", TARGET_EIN)]
        assert ai.build_ai_input(sig, got)["candidates"][0]["reported_ein_match"]
        ai.create_signature_schema(db)
        _, review, _ = ai._fetch_migration_batch_context(db, [sig["signature_hash"]], 1, False)
        assert ai.candidate_set_fingerprint(review[sig["signature_hash"]]) == ai.candidate_set_fingerprint(got)


def test_reuse_checks_the_previous_cutoff():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""ATTACH ':memory:' AS grant_work;
            CREATE TABLE grant_work.org_identity(ein);
            CREATE TABLE grant_work.grant_recipient_ai_candidate(signature_hash,ein,reported_ein_match);""")
        row = dict(signature_hash="K", reported_ein=TARGET_EIN, candidate_count=20)
        assert not filed_candidate_missing(db, row, 20)
        db.execute("INSERT INTO grant_work.org_identity VALUES(?)", (TARGET_EIN,))
        assert filed_candidate_missing(db, row, 20)
        db.execute("INSERT INTO grant_work.grant_recipient_ai_candidate VALUES('K',?,1)", (TARGET_EIN,))
        assert not filed_candidate_missing(db, row, 20)


def test_unknown_is_unverified_or_review_only_and_never_a_fabricated_identity():
    with closing(build_conn()) as db:
        insert_candidate(db)
        db.execute("UPDATE sig_fixture SET reported_ein=?", (ALT,))
        sig, candidates = fixture_rows(db)
        row, reason = ai.reported_ein_triage_decision_row(db, sig, candidates)
        assert (reason, row[1], row[3]) == ("reported_ein_unknown_kept_unverified", "KEEP_REPORTED_EIN", ALT)
        db.execute("""UPDATE sig_fixture SET first_pass_statuses_json='{"conflicting_ein_match":1}'""")
        sig, candidates = fixture_rows(db)
        row, reason = ai.reported_ein_triage_decision_row(db, sig, candidates)
        assert reason == "reported_ein_conflict_review"
        assert row[1:5] == ("HUMAN_REVIEW", "", "", "") and not row[10]
        options = json.loads(row[17])["reported_ein_triage"]["review_candidates"]
        assert options[0] == {"source": "as_filed", "ein": ALT} and options[1]["ein"] == TARGET_EIN
        assert not db.execute("SELECT 1 FROM org_identity WHERE ein=?", (ALT,)).fetchone()


@pytest.mark.parametrize("indexed", [False, True])
def test_valid_filed_ein_wins_over_a_distant_name_and_keeps_source_fields(indexed):
    from test_filed_identity_conflicts import profile
    idx = resolver.OrgIndex(enable_fuzzy=False)
    idx.add(profile(TARGET_EIN, "Orchard Theater", 3, street="91 North Road"))
    if indexed:
        idx.add(profile(ALT, "West Arts Trust", 3, street="345 South Street"))
    row = dict(grant_id=1, filing_id="p", grantor_ein=OTHER, grantor_name="Donor",
               recipient_ein=ALT[:2] + "-" + ALT[2:], business_name_line1_txt="Orchard Theater",
               business_name_line2_txt=None, recipient_address1="80 Main Street", recipient_city="Boise",
               recipient_state="ID", recipient_zip="83702", tax_year=2024, return_type="990",
               cash_grant_amt=40, non_cash_assistance_amt=None, purpose_of_grant_txt="General")
    res = resolver.resolve_with_options(row, idx, resolver.parse_args([]))
    assert (res.resolved_ein, res.match_status, res.match_method) == (ALT, "as_filed", "grantor_reported_ein")
    assert res.resolved_org_name == res.resolved_filing_id == ""
    assert res.recipient_reported_name == "Orchard Theater" and row["recipient_ein"] == "23-5670121"
    row["grantor_ein"] = ALT
    assert not resolver.resolve_with_options(row, idx, resolver.parse_args([])).resolved_ein


def test_paid_ein_registry_conflict_blocks_an_assertion_in_both_paths():
    with closing(build_conn()) as work, closing(sqlite3.connect(":memory:")) as main:
        main.executescript(SCHEMA)
        work.execute("""UPDATE sig_fixture SET reported_ein=?,recipient_name='Learning Policy Institute',
            recipient_name_norm='LEARNING POLICY INSTITUTE',street_norm='1530 PAGE MILL RD NO 200',
            first_pass_statuses_json='{"as_filed":1}'""", (ALT,))
        insert_candidate(work)
        sig, candidates = fixture_rows(work)
        result, reason = ai.reported_ein_triage_decision_row(work, sig, candidates)
        assert (result[1], result[3], reason) == ("HUMAN_REVIEW", "", "reported_ein_conflict_review")
        assert ai.reported_ein_shortcut_decision_row(work, sig, candidates) == (None, reason)
        source = original()
        source["grants"][0].update(name1="Learning Policy Institute", name2="", ordinal=1, cash=1, reported=ALT,
            address=["1530 Page Mill Road No 200", "", "Palo Alto", "CA", "94304"])
        actual = prepare_batch(main, work, None, None, {"G1":source}, None, None)["decisions"]["G1"]
        assert actual["level"] == "E" and actual["proof"]["review_candidates"][-1]["ein"] == TARGET_EIN
        work.execute("DELETE FROM org_identity")
        sig, candidates = fixture_rows(work)
        result, reason = ai.reported_ein_triage_decision_row(work, sig, candidates)
        assert (result[1], result[3], reason) == ("KEEP_REPORTED_EIN", ALT, "reported_ein_kept_as_filed")
        assert prepare_batch(main, work, None, None, {"G1":source}, None, None)["decisions"]["G1"]["ein"] == ALT


def test_unapplied_or_held_reported_ein_cannot_reappear_in_the_final_view():
    from grant_recipient_source_reviews import final_values_sql
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""CREATE TABLE base(match_status,resolved_ein,resolved_org_name,confidence);
            CREATE TABLE applied(selected_ein,selected_name,ai_confidence,model);
            INSERT INTO applied VALUES(NULL,NULL,NULL,NULL);""")
        db.execute("INSERT INTO base VALUES('as_filed',?,'',0)", (ALT,))
        query = final_values_sql("base", "applied", False, has_status=True)
        actual = lambda: db.execute(f"select {query['ein']}, {query['source']} from base cross join applied").fetchone()
        assert actual() == ("", "reported_ein_review")
        db.execute("UPDATE applied SET selected_ein=?, model='rule:reported_ein_from_filing_unverified'", (ALT,))
        assert actual() == (ALT, "reported_ein_from_filing_unverified")
        db.execute("UPDATE applied SET selected_ein=?, model='reviewed'", (TARGET_EIN,))
        assert actual() == (TARGET_EIN, "ai_assisted")


def test_local_dispute_keeps_both_identities_without_a_cloud_ballot(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA + """
            CREATE TABLE grant_recipient_resolved(grant_id, filing_id, recipient_reported_ein,
                match_status,match_method,resolved_ein,warning_flags);""")
        source = original()
        source["grants"][0].update(ordinal=1, name2="", reported=TARGET_EIN, cash=1)
        db.execute("""INSERT INTO grant_recipient_resolved VALUES(1,'F',?,
            'conflicting_ein_match','filed_identity_conflict','',?)""", (TARGET_EIN, "competing_ein="+ALT))
        sources = {"G1": source}
        stage = prepare_batch(db, None, None, None, sources, None, None, enabled=True)
        choice = stage["decisions"]["G1"]
        assert choice["level"] == "E" and choice["ein"] == ""
        assert choice["proof"]["review_candidates"] == [
            dict(ein=TARGET_EIN, source="as_filed"), dict(ein=ALT, source="first_pass_lead")]
        assert review_queue(stage, *pending(tmp_path, sources, stage, {"test": 1})) == ({}, {})


@pytest.mark.parametrize("prior_version", ["nonfuzzy_v6_attachment_labels", "nonfuzzy_v7_valid_reported_ein",
                                           "nonfuzzy_v8_no_self_links"])
def test_old_checkpoint_incremental_matches_clean_rebuild(tmp_path, monkeypatch, prior_version):
    # The full and incremental runs naturally have different wall-clock times.
    monkeypatch.setattr(resolver, "now_stamp", lambda: "fixture_time")
    old, new, fresh = [tmp_path / (n + ".db") for n in ("prior", "new", "fresh")]
    raw_main(old)
    with closing(sqlite3.connect(old)) as db:
        db.execute("UPDATE returns SET ein=? WHERE filing_id='grantor'", (OTHER,))
        db.execute("""UPDATE returns SET ein=?, us_address_line1='1 Sea Rd',
                   city='SALEM',state='OR',zip='97301' WHERE filing_id='one'""", (TARGET_EIN,))
        db.executemany("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,
             us_address_line1_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd,cash_grant_amt)
             VALUES(?,'grantor',?,'Original Recipient','1 Sea Rd','SALEM','OR','97301',20)""",
             [(6, "000000000"), (7, ALT), (8, OTHER), (9, "47-2772048")])
        db.execute("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,
            us_address_line1_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd,cash_grant_amt)
            VALUES(10,'grantor',?,'Unlisted Neighborhood Fund','77 Oak St','Boise','ID','83702',100)""", (ALT,))
        db.commit()
    resolver.main(["--db",str(old),"--full-refresh","--track-updates"])
    with closing(sqlite3.connect(old)) as db:
        # Reconstruct a certified prior output with the original placeholder and a conflicting link.
        db.execute("""UPDATE grant_recipient_resolved SET recipient_reported_ein='000000000'
                      WHERE grant_id=6""")
        db.execute("""UPDATE grant_recipient_resolved SET resolved_ein=?,
            match_status='reported_ein_not_found_name_matched',match_method='name_address_zip_exact'
            WHERE grant_id=7""", (TARGET_EIN,))
        if prior_version != "nonfuzzy_v8_no_self_links":
            db.execute("UPDATE grant_recipient_resolved SET resolved_ein=? WHERE grant_id=8", (OTHER,))
        if prior_version != "nonfuzzy_v6_attachment_labels":
            db.execute("UPDATE grant_recipient_resolved SET recipient_reported_ein='' WHERE grant_id=6")
        db.execute("""UPDATE grant_recipient_resolved SET resolved_ein='',match_status='unresolved',
            match_method='none' WHERE grant_id=10""")
        policy = json.loads(db.execute(f"SELECT policy FROM {TABLE}").fetchone()[0])
        policy[0] = prior_version
        db.execute(f"UPDATE {TABLE} SET policy=?,resolved=?", (json.dumps(policy), fingerprint(db, OUTPUT)))
        db.commit()
    clone_fixture(old, new)
    clone_fixture(old, fresh)
    from plan_grant_update import plan
    from grant_resolver_updates import filed_policy_ids
    with closing(sqlite3.connect(old)) as db:
        db.row_factory = sqlite3.Row
        db.execute("ATTACH ':memory:' AS work")
        preview = plan(db)
        expected = set(filed_policy_ids(db, self_links=prior_version != "nonfuzzy_v8_no_self_links"))
        if prior_version == "nonfuzzy_v6_attachment_labels":
            # v6 also upgrades invalid identifiers in the raw input.
            expected.update((6, 8))
    with monkeypatch.context() as m:
        attempted = set()
        run = resolver.resolve_with_options
        def observe(row, *args, **kwargs):
            attempted.add(row["grant_id"])
            return run(row, *args, **kwargs)
        m.setattr(resolver, "resolve_with_options", observe)
        resolver.main(["--db", str(new), "--update-from", str(old)])
    assert expected == attempted
    assert len(attempted) == preview["historical_first_pass_grants_to_check"]
    resolver.main(["--db", str(fresh), "--full-refresh", "--track-updates"])
    with closing(sqlite3.connect(new)) as db, closing(sqlite3.connect(fresh)) as reference:
        assert list(db.execute(OUTPUT)) == list(reference.execute(OUTPUT))
        assert db.execute("SELECT recipient_ein FROM grants WHERE id=6").fetchone()[0] == "000000000"
        assert list(db.execute("""SELECT recipient_reported_ein,resolved_ein FROM grant_recipient_resolved
                   WHERE grant_id>=6 ORDER BY grant_id""")) == [
                       ("", TARGET_EIN), (ALT, ""), (OTHER, ""), (TARGET_EIN, TARGET_EIN), (ALT, ALT)]
