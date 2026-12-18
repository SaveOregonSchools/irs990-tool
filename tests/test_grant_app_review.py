"""Monthly review readers must not silently fall back to stale production evidence."""
from contextlib import closing
import json
import sqlite3

import pytest

import common
import query_name_index
from grant_field_stage import FIELDS
from queries import people_lookup, ask_database, fraud_risk_dashboard, ngo_grants_in, ngo_grants_io, ngo_grants_out
from release_bundle import stamp

DONOR, RECIPIENT, OLD = "110000001", "220000002", "330000003"


@pytest.fixture
def staged(tmp_path, monkeypatch):
    main = tmp_path / "main.db"
    review = tmp_path / "review.db"
    with closing(sqlite3.connect(main)) as db:
        db.executescript("""
            CREATE TABLE vw_contractors(id INTEGER PRIMARY KEY, filing_id, contractor_name);
            CREATE TABLE returns(filing_id PRIMARY KEY,ein,org_name,dba_name,city,state,zip);
            INSERT INTO returns VALUES('f','110000001','Donor',NULL,'Seattle','WA','98101');
            ALTER TABLE returns ADD COLUMN tax_year INTEGER DEFAULT 2023;
            CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id,return_type,return_ts,period_end);
            INSERT INTO canonical_by_ein_year VALUES('110000001',2023,'f','990','2024-01','2023-12');
            CREATE TABLE grants(id INTEGER PRIMARY KEY,filing_id,filer_ein,filer_name,recipient_ein,
              business_name_line1_txt,business_name_line2_txt,recipient_person_nm,filed_payee_source,
              us_address_line1_txt,us_address_line2_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd,
              foreign_address_line1_txt,foreign_city_nm,foreign_country_cd,foreign_postal_cd,
              foreign_province_or_state_nm,cash_grant_amt,non_cash_assistance_amt,purpose_of_grant_txt);
            INSERT INTO grants VALUES
              (1,'f','110000001','Donor','330000003','Museum','ATTN Finance',NULL,NULL,
               'C/O Trust','10 King St','Toronto',NULL,NULL,NULL,NULL,'CA','K1K 1K1','ON',50,25,'arts'),
              (2,'f','110000001','Donor','330000003','Student','C/O College',NULL,NULL,
               '3 Main St',NULL,'Seattle','WA','98101',NULL,NULL,NULL,NULL,NULL,40,NULL,'tuition'),
              (3,'f','110000001','Donor',NULL,NULL,NULL,'Town Arts','RecipientPersonNm',
               '4 Pine St',NULL,'Seattle','WA','98101',NULL,NULL,NULL,NULL,NULL,100,NULL,'culture'),
              (4,'f','110000001','Donor','220000002','Town Arts',NULL,NULL,NULL,
               '4 Pine St',NULL,'Seattle','WA','98101',NULL,NULL,NULL,NULL,NULL,60,NULL,'music');
            CREATE VIEW grants_compat_v1 AS SELECT filing_id,recipient_ein,business_name_line1_txt recipient_name,
                us_city_nm city,us_state_abbreviation_cd state,foreign_country_cd country,cash_grant_amt cash_amount,
                non_cash_assistance_amt noncash_amount,purpose_of_grant_txt purpose FROM grants;
            CREATE TABLE grant_recipient_resolved(grant_id,resolved_ein);
            INSERT INTO grant_recipient_resolved VALUES(2,'330000003');
            CREATE TABLE grant_recipient_ai_applied(grant_id,selected_ein);
            INSERT INTO grant_recipient_ai_applied VALUES(2,'330000003');
        """)
    with closing(sqlite3.connect(review)) as db:
        db.executescript(f"""
            CREATE TABLE metadata(version,main_stamp,complete);
            CREATE TABLE summary(grants,linked,dollars,linked_dollars,created);
            INSERT INTO summary VALUES(4,3,275,235,'2026-12-11');
            CREATE TABLE payment(id INTEGER PRIMARY KEY,filing_id,grantor_ein,yr,amount,
                recipient_ein,method,confidence,recipient_name,pending DEFAULT 0);
            CREATE INDEX payment_in ON payment(recipient_ein,yr,id);
            CREATE INDEX payment_out ON payment(grantor_ein,yr,id);
            CREATE INDEX payment_filing ON payment(filing_id,id);
            INSERT INTO payment VALUES
              (1,'f','110000001',2023,75,'220000002','verified_foreign',NULL,'Museum',0),
              (2,'f','110000001',2023,40,'','individual',NULL,'Student',0),
              (3,'f','110000001',2023,100,'220000002','verified_business',NULL,'Town Arts',0),
              (4,'f','110000001',2023,60,'220000002','exact',0.99,'Town Arts',0);
            CREATE TABLE effective(id INTEGER PRIMARY KEY,applied,input_ein,reason,hold,{','.join(FIELDS)});
            INSERT INTO effective(id,applied,input_ein,reason,hold,business_name_line1_txt,
                 foreign_address_line1_txt,foreign_city_nm,name_routing,address_routing)
                VALUES(1,19,'220000002','verified_foreign',1,'Museum','10 King St','Toronto','ATTN Finance','C/O Trust');
            INSERT INTO effective(id,applied,input_ein,reason,hold,business_name_line1_txt,
                 us_address_line1_txt,us_city_nm,name_routing)
                VALUES(2,16,'330000003','individual',1,'Student','3 Main St','Seattle','C/O College'),
                      (3,32,NULL,'verified_business',0,'Town Arts','4 Pine St','Seattle',NULL);
        """)
        db.execute("INSERT INTO metadata VALUES('monthly-grant-fields-1',?,1)", (json.dumps(stamp(main)),))
        db.commit()
    monkeypatch.setattr(common, "DB_PATH", main)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", review)
    yield main, review


def test_exact_search_targets_reviewed_payment_ids_and_expires_with_review(staged, monkeypatch, tmp_path):
    monkeypatch.setattr(query_name_index, "CACHE", tmp_path / "index")
    form = {"person_name": "Town Arts", "state": "WA", "min_year": "2023"}
    expected = people_lookup.run(form)
    assert len(expected[1]) == 2
    query_name_index.build()
    assert people_lookup.run(form) == expected
    with closing(common.connect_ro()) as db:
        assert query_name_index.attach(db)
        assert db.execute("SELECT key FROM query_names.recipients WHERE name='TOWN ARTS'").fetchall() == [(3,), (4,)]
        assert len(db.execute("SELECT * FROM grants_compat_v1 LIMIT 0").description) == 9
        where = query_name_index.candidate_filter("grants_compat_v1", "t")
        plan = db.execute("EXPLAIN QUERY PLAN SELECT * FROM temp.grant_search_rows t WHERE " + where,
                          ("Town Arts",)).fetchall()
        assert any("SEARCH p USING INTEGER PRIMARY KEY" in row[3] for row in plan)
    with closing(sqlite3.connect(staged[1])) as db, db:
        db.execute("UPDATE payment SET recipient_name='New Label' WHERE id=3")
    with closing(common.connect_ro()) as db:
        assert not query_name_index.attach(db)
    assert len(people_lookup.run(form)[1]) == 1
    assert len(people_lookup.run({"person_name": "New Label"})[1]) == 1


@pytest.mark.parametrize("module,mode", [(ngo_grants_in, "received"), (ngo_grants_io, "received"),
                                         (ngo_grants_io, "paid"), (ngo_grants_out, "paid")])
def test_monthly_reports_and_exports(staged, module, mode):
    form = {"mode": mode, "ein_list": DONOR if mode == "paid" else RECIPIENT}
    headers, rows = module.run(form)
    assert headers == module.export_headers(form)
    assert rows == list(module.export_rows(form))
    data = {r["grant_id"]: r for r in (dict(zip(headers, row, strict=True)) for row in rows)}
    assert set(data) == ({1, 2, 3, 4} if mode == "paid" else {1, 3, 4})
    assert data[1]["recipient_country"] == "CA"
    assert data[1]["reported_recipient_ein"] == OLD and data[1]["recipient_ein"] == RECIPIENT
    assert data[1]["reported_recipient_address1"] == "C/O Trust"
    assert data[1]["effective_recipient_address1"] == "10 King St"
    assert data[1]["effective_recipient_name"] == "Museum"
    assert data[1]["name_routing"] == "ATTN Finance"
    assert data[3]["effective_recipient_name"] == "Town Arts"
    assert data[3]["reported_person_field"] == "Town Arts"
    assert data[3]["final_confidence"] is None
    if mode == "paid":
        assert data[2]["recipient_ein"] == "" and data[2]["ai_model"] is None
    else:
        assert module.run(dict(form, ein_list=OLD))[1] == []
    as_filed = dict(form, review_mode_shown="1", ein_list=DONOR if mode == "paid" else OLD)
    raw_headers, raw_rows = module.run(as_filed)
    assert "reported_recipient_ein" in raw_headers and "correction_mask" not in raw_headers
    assert len(raw_rows) == (4 if mode == "paid" else 2)
    assert raw_headers == module.export_headers(as_filed) and raw_rows == list(module.export_rows(as_filed))


def test_statistics_risk_and_approved_sql(staged):
    with closing(common.connect_ro()) as db:
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
        assert db.execute("SELECT count FROM app_data_stats WHERE bucket='enhanced_match'").fetchone()[0] == 3
        assert db.execute("SELECT count FROM app_data_stats WHERE bucket='no_match'").fetchone()[0] == 1
        assert db.execute("SELECT recipient_person_nm FROM main.grants WHERE id=3").fetchone()[0] == "Town Arts"
        assert tuple(db.execute("SELECT recipient_person_nm,business_name_line1_txt FROM grants WHERE id=3").fetchone()) == (None, "Town Arts")
        for table in ("grant_review.payment", "main.grants"):
            with pytest.raises(sqlite3.OperationalError):
                db.execute("DELETE FROM " + table)
        assert fraud_risk_dashboard._grant_resolution_spec(db)["table"].startswith("temp.")
        sql, args = fraud_risk_dashboard._indexed_incoming_grant_rows_sql(db, RECIPIENT)
        assert sorted(db.execute(sql, args)) == [(DONOR, "Donor", 2023, n) for n in (60, 75, 100)]
        assert "payment_in" in str(db.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall())
    sql = "SELECT g.recipient_ein,g.recipient_name FROM grants_compat_v1 g WHERE g.recipient_ein='220000002' LIMIT 10"
    assert ask_database._validate_sql(sql)[0]
    assert len(ask_database._run_sql_preview(sql)[1]) == 3
    for unsafe in (sql.replace(" LIMIT 10", ""), "DELETE FROM grants", "SELECT * FROM payment LIMIT 1",
                   "SELECT * FROM grant_review.payment LIMIT 3", "SELECT * FROM main.grants_compat_v1 LIMIT 3",
                   "SELECT g.unknown FROM grants_compat_v1 g LIMIT 1"):
        assert not ask_database._validate_sql(unsafe)[0]


def test_high_confidence_unverified_ein_is_context_only(staged):
    with closing(sqlite3.connect(staged[1])) as q, q:
        q.execute("UPDATE payment SET method='reported_ein_from_filing_unverified',confidence=.935 WHERE id=1")
    with closing(common.connect_ro()) as db:
        sql, args = fraud_risk_dashboard._indexed_incoming_grant_rows_sql(db, RECIPIENT)
        assert sorted(db.execute(sql, args)) == [(DONOR, "Donor", 2023, n) for n in (60, 100)]
        trusted = fraud_risk_dashboard._trusted_grant_identity_sql(
            "r", ein_col="final_resolved_ein", confidence_col="final_confidence",
            match_source_col="final_match_source")
        assert db.execute(f"""SELECT final_resolved_ein, total_amount, ({trusted})
            FROM temp.grant_recipient_resolved_plus_ai_v1 r WHERE grant_id=1""").fetchone() == (RECIPIENT, 75, 0)


def test_pending_recipients_stay_visible_but_are_not_scored(staged):
    _, review = staged
    with closing(sqlite3.connect(review)) as q:
        q.execute("UPDATE payment SET pending=1 WHERE id=1")
        q.execute("UPDATE payment SET confidence=0.5 WHERE id=3")
        q.commit()
    with closing(common.connect_ro()) as db:
        sql, args = fraud_risk_dashboard._indexed_incoming_grant_rows_sql(db, RECIPIENT)
        assert db.execute(sql, args).fetchall() == [(DONOR, "Donor", 2023, 60)]
        assert db.execute("SELECT count(*) FROM grants_compat_v1 WHERE recipient_ein=?", (RECIPIENT,)).fetchone()[0] == 3


def test_pending_amount_is_identified_in_profile_rankings_and_sql_guidance(staged, monkeypatch):
    from queries import nonprofit_deep_dive as profile

    with closing(sqlite3.connect(staged[1])) as q:
        q.execute("UPDATE payment SET pending=1 WHERE id=3")
        q.commit()
    with closing(common.connect_ro()) as db:
        incoming = profile._top_grantors_by_year(db, RECIPIENT)[2023]
        outgoing = profile._top_grantees_by_year(db, DONOR)[2023]
        for display in (profile._grantor_rows(incoming), profile._top_grantors_text(incoming)):
            assert "$235 (includes $100 pending payee review)" in display
        for display in (profile._grantee_rows(outgoing), profile._top_grantees_text(outgoing)):
            assert "$160 (includes $100 pending payee review)" in display
            assert display.count("pending payee review") == 1
        # Never fall back to unlabeled legacy aggregates under a reviewed release.
        monkeypatch.setattr(ngo_grants_in, "profile_rows", lambda _: ([], []))
        monkeypatch.setattr(ngo_grants_out, "profile_rows", lambda _: ([], []))
        with pytest.raises(RuntimeError):
            profile._top_grantors_by_year(db, RECIPIENT)
        with pytest.raises(RuntimeError):
            profile._top_grantees_by_year(db, DONOR)
    assert "pending payee review" in ask_database.render_fields({})
    assert "pending payee review" in ask_database._load_schema_guide()
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    assert "pending payee review" not in ask_database.render_fields({})
    assert "pending payee review" not in ask_database._load_schema_guide()


def test_preview_routes_are_read_only_and_report_corrected_stats(staged, monkeypatch, signed_in_admin):
    import app

    monkeypatch.setattr(app.DATA_IMPORT_MANAGER, "start", lambda *_: pytest.fail("unexpected import"))
    with app.app.test_client() as client:
        assert client.post("/data-import", data={"confirm": "on"}).status_code == 403
        assert b"Imports are disabled" in client.get("/data-import").data
        summary, _, updated, error = app._read_stats_cache()
        assert error is None and updated == "2026-12-11"
        assert {"label": "Grant Payments", "value": "4"} in summary
        assert {"label": "Linked Payments", "value": "3"} in summary


def test_report_planner_does_not_materialize_the_grant_population(staged):
    with closing(common.connect_ro()) as db:
        for build in (ngo_grants_in._build_enhanced_sql, ngo_grants_io._build_received_enhanced_sql):
            sql, args = build(False, [RECIPIENT], None, None, None, reviewed=True)
            details = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql, args)]
            assert all("MATERIALIZE grants" not in row for row in details)


def test_refuse_wrong_release(staged):
    main, review = staged
    with closing(sqlite3.connect(review)) as q:
        q.execute("UPDATE metadata SET complete=0")
        q.commit()
    with pytest.raises(ValueError, match="incomplete"):
        common.connect_ro()
    with closing(sqlite3.connect(review)) as q:
        q.execute("UPDATE metadata SET complete=1,main_stamp='[]'")
        q.commit()
    with pytest.raises(ValueError, match="another IRS"):
        common.connect_ro()
