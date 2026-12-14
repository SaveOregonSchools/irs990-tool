"""End-to-end crosswalk tests with local, disposable IRS and OLMS files."""

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

import olms
from queries import _filing_sources, _olms_common, olms_irs_match_audit


@pytest.fixture
def pair(tmp_path, monkeypatch):
    irs = tmp_path / "irs.db"
    with closing(sqlite3.connect(irs)) as db:
        db.executescript("""
            CREATE TABLE returns(filing_id TEXT PRIMARY KEY,ein,org_name,dba_name,city,state,zip,
                                 tax_year,period_end,us_address_line1,us_address_line2);
            INSERT INTO returns VALUES ('f','012345678','Faculty Council','AFT Local 6161',
                'Springdale','OR','97001',2024,'2025-06-30','123 Main Street',NULL);
            CREATE TABLE grant_filer_name_source(filing_id TEXT PRIMARY KEY,ein,legal_name,dba_name);
            INSERT INTO grant_filer_name_source VALUES ('f','012345678','Faculty Council AFT Local 6161','');
            CREATE TABLE canonical_by_ein_year(filing_id,ein,tax_year);
            INSERT INTO canonical_by_ein_year VALUES ('f','012345678',2024);
            CREATE TABLE return_header_all(filing_id,tax_period_begin_dt);
            INSERT INTO return_header_all VALUES ('f','2024-07-01');
            CREATE TABLE irs990_root(filing_id,total_assets_eoyamt,organization501c3_ind);
            INSERT INTO irs990_root VALUES ('f',35000,NULL);
            CREATE TABLE officers(filing_id,person_name);
            INSERT INTO officers VALUES ('f','Alice M. Lee'),('f','Robert Jones Jr'),('f','Alice Lee');
        """)
    monkeypatch.setattr(_filing_sources, "SOURCE_INVENTORY_DB_PATH", tmp_path / "inventory.db")
    with closing(sqlite3.connect(tmp_path / "olms.db")) as db:
        db.executescript("""
            CREATE TABLE organizations(f_num INTEGER PRIMARY KEY,display_name,union_name,unit_name,
                city,state,zip,designation,designation_number,affiliation,education_scope);
            INSERT INTO organizations VALUES (1,'Faculty Council','Teachers','Faculty Council',
                'Springdale','OR','97001','6161 LU',6161,'AFT','likely_education');
            CREATE TABLE filing_periods(f_num,period_start,period_end,latest_rpt_id);
            INSERT INTO filing_periods VALUES (1,'2024-07-01','2025-06-30',7);
            CREATE TABLE filings(f_num,rpt_id,ttl_assets,ttl_liabilities,ttl_receipts,ttl_disbursements);
            INSERT INTO filings VALUES (1,7,35000,0,0,0);
            CREATE TABLE disbursements_employee_officer(rpt_id,first_name,last_name);
            INSERT INTO disbursements_employee_officer VALUES
                (7,'Alice','Lee'),(7,'Robert','Jones'),(7,'Alice','Lee');
        """)
        yield db, irs


def edit(irs, sql):
    with closing(sqlite3.connect(irs)) as db:
        db.executescript(sql)


def accepted(db):
    return dict(db.execute("SELECT f_num,candidate_ein FROM v_accepted_irs_matches"))


def test_local_and_affiliation_form_a_verified_full_name(pair, monkeypatch):
    db, irs = pair
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert accepted(db) == {1: "012345678"}
    assert db.execute("""SELECT match_method,irs_legal_name,corroborated_periods,shared_names,
                         equal_amounts,evidence_filing_id,evidence_report_id
                         FROM v_accepted_irs_matches""").fetchone() == (
        "CORROBORATED_PERIOD", "Faculty Council AFT Local 6161", 1, 2, "assets=35000", "f", 7)
    db.commit()
    path = db.execute("PRAGMA database_list").fetchone()[2]
    monkeypatch.setattr(_olms_common, "connect_olms_ro", lambda: sqlite3.connect(
        Path(path).as_uri() + "?mode=ro", uri=True))
    headers, rows = olms_irs_match_audit.run({})
    assert rows == list(olms_irs_match_audit.export_rows({}))
    assert rows and all(len(row) == len(headers) for row in rows)
    assert "shared_names" in headers
    assert olms_irs_match_audit.run({"ein": "01-2345678", "f_num": "1"})[1] == rows
    assert not olms_irs_match_audit.run({"ein": "bad"})[1]
    assert not olms_irs_match_audit.run({"f_num": "2"})[1]


@pytest.mark.parametrize("change, expected", [
    ("", True),
    ("UPDATE filing_periods SET period_start='2024-08-01'", False),
    ("UPDATE filing_periods SET latest_rpt_id=8", False),
    ("UPDATE filings SET ttl_assets=0", False),
    ("DELETE FROM disbursements_employee_officer WHERE last_name='Jones'", False),
    ("UPDATE organizations SET designation='6177 LU',designation_number=6177", False),
])
def test_verified_component_needs_same_period_people_and_money(pair, change, expected):
    db, irs = pair
    edit(irs, """UPDATE returns SET dba_name='AFT Local Union No 6161';
                 UPDATE grant_filer_name_source SET legal_name='Faculty Council AFT Local Union No 6161';""")
    if change:
        db.execute(change)
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert bool(accepted(db)) == expected
    if expected:
        assert db.execute("SELECT irs_name_source FROM v_accepted_irs_matches").fetchone() == ("NAME_PART",)


def test_manual_accept_preserves_filing_evidence_and_conflict(pair, tmp_path):
    db, irs = pair
    edit(irs, "UPDATE irs990_root SET organization501c3_ind='X'")
    decisions = tmp_path / "decisions.csv"
    decisions.write_text("f_num,ein,action,note\n1,012345678,accept,Reviewed identity\n")
    olms.build_irs_matches(db, irs, decisions, match_counterparties=False)
    assert db.execute("""SELECT candidate_ein,match_status,reason,comparable_periods,
                         corroborated_periods,evidence_report_id,evidence_filing_id,
                         shared_names,equal_amounts FROM v_accepted_irs_matches""").fetchall() == [
        ("012345678", "MATCHED_MANUAL", "Reviewed identity", 1, 1, 7, "f", 2, "assets=35000")]
    assert db.execute("""SELECT 1 FROM irs_matches WHERE match_status='CANDIDATE_REVIEW'
                         AND reason LIKE '%501(c)(3)%'""").fetchone()
    decisions.write_text("f_num,ein,action,note\n1,111111111,accept,Different EIN\n")
    olms.build_irs_matches(db, irs, decisions, match_counterparties=False)
    assert db.execute("""SELECT candidate_ein,corroborated_periods,evidence_filing_id
                         FROM v_accepted_irs_matches""").fetchall() == [("111111111", None, None)]


def test_care_of_recovery_and_manual_hold(pair, tmp_path):
    db, irs = pair
    edit(irs, """UPDATE returns SET org_name='Faculty Council C/O Office',dba_name=NULL;
                 DELETE FROM grant_filer_name_source;""")
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert accepted(db) == {1: "012345678"}
    reject = tmp_path / "override.csv"
    reject.write_text("f_num,ein,action,note\n1,012345678,reject,verified\n")
    olms.build_irs_matches(db, irs, reject, match_counterparties=False)
    assert not accepted(db)
    assert db.execute("SELECT match_status FROM irs_matches").fetchone() == ("REJECTED_MANUAL",)


def test_alias_from_another_filing_body_only_with_correct_filer(pair, tmp_path, monkeypatch):
    db, irs = pair
    db.execute("DELETE FROM filing_periods")
    db.execute("UPDATE organizations SET union_name='Teachers AFL-CIO'")
    edit(irs, """
        UPDATE returns SET org_name='Teachers',dba_name='Faculty Council';
        UPDATE grant_filer_name_source SET legal_name='Teachers Faculty Council';
        INSERT INTO returns VALUES ('f2','012345678','Teachers',NULL,'Springdale','OR','97001',
                                    2025,'2026-06-30',NULL,NULL);
    """)
    xml = tmp_path / "f2.xml"
    monkeypatch.setenv("IRS_XML_ROOT", str(tmp_path))
    edit(_filing_sources.SOURCE_INVENTORY_DB_PATH, """
        CREATE TABLE source_files(filing_id,object_id,relative_path,source_file,duplicate_status,
                                  keep_source_file,quarantine_status);
        INSERT INTO source_files VALUES ('f2','f2','f2.xml','f2.xml','unique',NULL,NULL);
    """)
    for ein, form, match in [
        ("999999999", "IRS990", False), ("012345678", "IRS990ScheduleI", False),
        ("012345678", "IRS990", True),
    ]:
        xml.write_text(f"""<Return xmlns="urn:irs"><ReturnHeader><Filer><EIN>{ein}</EIN>
            <BusinessName><BusinessNameLine1Txt>Teachers</BusinessNameLine1Txt></BusinessName>
            </Filer></ReturnHeader><ReturnData><{form}><DoingBusinessAsNm>
            <BusinessNameLine1Txt>Faculty Council</BusinessNameLine1Txt>
            </DoingBusinessAsNm></{form}></ReturnData></Return>""")
        olms.build_irs_matches(db, irs, match_counterparties=False)
        assert bool(accepted(db)) == match
    assert db.execute("SELECT irs_name_source,irs_filing_id FROM v_accepted_irs_matches").fetchone() == (
        "DBA_NAME", "f2")


def test_subsection_on_different_return_or_master_file_holds_even_with_evidence(pair, tmp_path):
    db, irs = pair
    edit(irs, """INSERT INTO returns VALUES ('t','012345678','Faculty Council AFT Local 6161',
                NULL,'Springdale','OR','97001',2025,'2026-06-30',NULL,NULL);
                UPDATE irs990_root SET organization501c3_ind='X';""")
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert not accepted(db)
    assert db.execute("SELECT 1 FROM irs_matches WHERE reason LIKE '%501(c)(3)%'").fetchone()
    edit(irs, "UPDATE irs990_root SET organization501c3_ind=NULL;")
    grants = tmp_path / "g.db"
    edit(grants, """CREATE TABLE org_identity(ein,source,subsection);
                    INSERT INTO org_identity VALUES('012345678','bmf_name','03');""")
    olms.build_irs_matches(db, irs, match_counterparties=False, grant_work_path=grants)
    assert not accepted(db)


def test_divisions_do_not_inherit_an_ein_even_when_the_local_number_agrees(pair):
    db, irs = pair
    db.execute("INSERT INTO organizations SELECT 2,display_name,union_name,unit_name,city,state,zip,"
               "designation,designation_number,affiliation,education_scope FROM organizations")
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert accepted(db) == {1: "012345678"}
    db.execute("DELETE FROM filing_periods")
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert not accepted(db)


def test_counterparty_suffix_requires_street_and_unique_ein(pair):
    db, irs = pair
    db.executescript("""
        CREATE TABLE counterparties(counterparty_id TEXT PRIMARY KEY, canonical_name_norm,
            city,state,zip5,matched_ein,match_status,match_method,match_confidence);
        INSERT INTO counterparties VALUES ('x','FACULTY COUNCIL','Springdale','OR','97001',
                                            NULL,'UNMATCHED',NULL,NULL);
        CREATE TABLE payer_payee(row_id INTEGER PRIMARY KEY,rpt_id,street,state,zip);
        INSERT INTO payer_payee VALUES (1,42,'123 Main St','OR','97001');
        CREATE TABLE counterparty_assignments(counterparty_id,payer_payee_row_id);
        INSERT INTO counterparty_assignments VALUES ('x',1);
    """)
    edit(irs, """UPDATE returns SET dba_name='Inc';
                 UPDATE grant_filer_name_source SET legal_name='Faculty Council Inc';""")
    olms.build_irs_matches(db, irs)
    assert db.execute("SELECT matched_ein,match_method FROM counterparties").fetchone() == (
        "012345678", "CORPORATE_SUFFIX_STREET")
    assert db.execute("SELECT filing_id,rpt_id FROM irs_suffix_evidence").fetchone() == ("f", 42)
    # A newer address at the same ZIP must not displace the earlier address.
    edit(irs, """INSERT INTO returns VALUES ('newer','012345678','Faculty Council Inc',NULL,
                 'Springdale','OR','97001',2025,'2026-06-30','999 Main Street',NULL);""")
    olms.build_irs_matches(db, irs)
    assert db.execute("SELECT filing_id,rpt_id FROM irs_suffix_evidence").fetchone() == ("f", 42)
    edit(irs, "UPDATE returns SET us_address_line2='Suite 5';")
    olms.build_irs_matches(db, irs)
    assert db.execute("SELECT matched_ein FROM counterparties").fetchone() == (None,)
    edit(irs, """UPDATE returns SET us_address_line2=NULL;
                 INSERT INTO returns VALUES ('f3','998877665','Faculty Council LLC',NULL,
                    'Springdale','OR','97001',2024,'2025-06-30','89 River Street',NULL);""")
    olms.build_irs_matches(db, irs)
    assert db.execute("SELECT matched_ein FROM counterparties").fetchone() == (None,)


def test_periods_cannot_pool_people_and_amounts(pair):
    db, irs = pair
    edit(irs, """
        UPDATE grant_filer_name_source SET legal_name='Faculty Council AFT Local Union 6161';
        UPDATE returns SET dba_name='AFT Local Union 6161';
        INSERT INTO returns VALUES ('older','012345678','Faculty Council','AFT Local Union 6161',
            'Springdale','OR','97001',2023,'2024-06-30',NULL,NULL);
        INSERT INTO grant_filer_name_source VALUES ('older','012345678','Faculty Council AFT Local Union 6161','');
        INSERT INTO canonical_by_ein_year VALUES ('older','012345678',2023);
        INSERT INTO return_header_all VALUES ('older','2023-07-01');
        INSERT INTO irs990_root VALUES ('older',42000,NULL);
    """)
    db.executescript("""
        UPDATE filings SET ttl_assets=1;
        INSERT INTO filing_periods VALUES (1,'2023-07-01','2024-06-30',6);
        INSERT INTO filings VALUES (1,6,42000,0,0,0);
    """)
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert not accepted(db)
    assert db.execute("SELECT comparable_periods,corroborated_periods FROM irs_matches").fetchone() == (2, 0)


def test_parent_and_domicile_need_separate_evidence(pair):
    db, irs = pair
    db.executescript("""
        UPDATE organizations SET display_name='Teachers',unit_name=NULL,designation='NHQ',
            designation_number=NULL;
        INSERT INTO organizations VALUES (2,'Boston Domicile','Teachers','Boston Domicile',
            'Springdale','OR','97001','LU',NULL,'AFT','likely_education');
    """)
    edit(irs, """UPDATE returns SET org_name='Teachers',dba_name=NULL;
                 DELETE FROM grant_filer_name_source;""")
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert accepted(db) == {1: "012345678"}
    assert "parent" in db.execute("SELECT reason FROM irs_matches WHERE f_num=2").fetchone()[0]


def test_unverified_component_cannot_borrow_a_match_from_payroll(pair):
    db, irs = pair
    edit(irs, "DELETE FROM grant_filer_name_source;")
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert not accepted(db)
    assert db.execute("SELECT match_status,irs_name_source FROM irs_matches").fetchone() == (
        "CANDIDATE_REVIEW", "UNVERIFIED_FIRST_LINE")


@pytest.mark.parametrize("label", ["Eastern Oklahoma", "Eastern Region"])
def test_geographic_dba_does_not_identify_a_union(pair, label):
    db, irs = pair
    db.execute("UPDATE organizations SET unit_name=?,display_name=?", (label, label))
    edit(irs, f"""UPDATE grant_filer_name_source SET legal_name='Civic Organization',dba_name='{label}';""")
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert not accepted(db)
    assert "place name" in db.execute("SELECT reason FROM irs_matches").fetchone()[0]


def test_same_office_prefers_verified_specific_local_and_respects_rejection(pair, tmp_path):
    db, irs = pair
    edit(irs, """
        UPDATE grant_filer_name_source SET legal_name='Faculty Council Local 6161';
        INSERT INTO returns VALUES ('parent','999999999','Faculty Council',NULL,'Springdale','OR',
                                    '97001',2024,'2025-06-30',NULL,NULL);
    """)
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert accepted(db) == {1: "012345678"}
    assert "more specific" in db.execute(
        "SELECT reason FROM irs_matches WHERE candidate_ein='999999999'").fetchone()[0]
    hold = tmp_path / "override.csv"
    hold.write_text("f_num,ein,action,note\n1,,unmatch,do not link\n")
    olms.build_irs_matches(db, irs, hold, match_counterparties=False)
    assert not accepted(db)


def test_generic_unit_needs_distinctive_parent_words_and_repeated_evidence(pair):
    db, irs = pair
    db.execute("""UPDATE organizations SET display_name='Association',unit_name='Association',
               union_name='Professional River Pilots', designation='',designation_number=NULL""")
    edit(irs, """
        UPDATE returns SET org_name='National River Pilots',dba_name='Association';
        UPDATE grant_filer_name_source SET legal_name='National River Pilots Association';
    """)
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert not accepted(db)
    edit(irs, """
        INSERT INTO returns SELECT 'prior',ein,org_name,dba_name,city,state,zip,2023,
            '2024-06-30',us_address_line1,NULL FROM returns;
        INSERT INTO canonical_by_ein_year VALUES ('prior','012345678',2023);
        INSERT INTO return_header_all VALUES ('prior','2023-07-01');
        INSERT INTO grant_filer_name_source SELECT 'prior',ein,legal_name,dba_name FROM grant_filer_name_source;
        INSERT INTO irs990_root VALUES ('prior',10000,NULL);
        INSERT INTO officers SELECT 'prior',person_name FROM officers;
    """)
    db.executescript("""
        INSERT INTO filing_periods VALUES (1,'2023-07-01','2024-06-30',6);
        INSERT INTO filings VALUES (1,6,10000,0,0,0);
        INSERT INTO disbursements_employee_officer SELECT 6,first_name,last_name
            FROM disbursements_employee_officer;
    """)
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert db.execute("""SELECT irs_name_source,corroborated_periods FROM v_accepted_irs_matches""").fetchone() == (
        "UNIT_WORDS", 2)
    db.execute("UPDATE organizations SET union_name='Airline Pilots'")
    olms.build_irs_matches(db, irs, match_counterparties=False)
    assert not accepted(db)
