"""Offline fixtures for Ask's approved local research sources."""
from contextlib import closing
import sqlite3

import pytest

import common
import fac_bulk
from queries import _ask_sources as sources


EIN = "012345678"


def ask(topic, eins=(EIN,), **kw):
    answer = sources.execute(dict(topic=topic, eins=list(eins), **kw))
    assert all(len(row) == len(answer.headers) for row in answer.rows)
    return answer


@pytest.fixture
def fac(tmp_path, monkeypatch):
    path = tmp_path / "fac.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(fac_bulk._SCHEMA_SQL)
        db.executemany("INSERT INTO fac_metadata VALUES (?,?)", [
            ("build_status", "complete"), ("schema_version", fac_bulk.SCHEMA_VERSION),
            ("source_as_of_date", "2025-09-01"),
        ])
        for year in range(2018, 2025):
            db.execute("""INSERT INTO fac_reports
                         (report_id,source_era,audit_year,auditee_ein,fy_end_date,total_amount_expended,raw_json,source_key)
                         VALUES (?,'current',?,?,?,500,'{}','source')""",
                       (str(year), year, EIN, f"{year}-12-31"))
        db.executescript("""
            INSERT INTO fac_additional_eins VALUES ('a','2018',2018,'111111111','{}','source');
            INSERT INTO fac_findings
                (record_key,report_id,reference_number,award_reference,type_requirement,is_questioned_costs,raw_json,source_key)
                VALUES ('f1','2018','ref1','a1','N',1,'{}','source'),
                       ('f2','2018','ref2','a2','B',0,'{}','source');
            INSERT INTO fac_findings_text VALUES
                ('t1','2018',2018,'ref1','Narrative.',0,'{}','source'),
                ('t2','2018',2018,'ref1','More detail.',0,'{}','source'),
                ('t3','2019',2019,'ref1','Unrelated report.',0,'{}','source');
            INSERT INTO fac_corrective_action_plans VALUES ('c1','2018',2018,'ref1','Action.',0,'{}','source');
            INSERT INTO fac_awards
                (record_key,report_id,award_reference,federal_program_name,amount_expended,raw_json,source_key)
                VALUES ('a1','2018','a1','Test program',500,'{}','source');
        """)
        db.commit()
    monkeypatch.setattr(fac_bulk, "DEFAULT_FAC_DB_PATH", path)
    return path


def test_audit_year_before_preview_with_questioned_costs_and_separate_narratives(fac):
    before = fac.read_bytes()
    answer = ask("audits", start=2018, end=2018, questioned_costs=True)
    assert len(answer.rows) == 1 and "2025-09-01" in answer.source
    row = dict(zip(answer.headers, answer.rows[0]))
    assert row["match_basis"] == "primary_ein" and row["reference_number"] == "ref1"
    assert row["finding_excerpt"] == "Narrative. More detail."
    assert row["corrective_action_excerpt"] == "Action."
    assert row["is_questioned_costs"] == 1 and row["is_repeat_finding"] is None
    assert fac.read_bytes() == before


def test_audit_partial_coverage_and_unduplicated_awards(fac):
    answer = ask("audits", ["111111111", "222222222"], audit_detail="awards")
    assert len(answer.rows) == 1 and str(answer.rows[0][2]) == "additional_ein"
    assert answer.rows[0][answer.headers.index("amount_expended")] == 500
    assert any("No local FAC match for 222222222" in s for s in answer.notes)
    report = ask("audits", audit_detail="reports", limit=1)
    assert len(report.rows) == 1 and report.truncated and report.rows[0][1] == 2024
    assert "No matching findings" in ask("audits", start=2024, end=2024, audit_detail="findings").summary
    assert "$500" in ask("audits", end=2018).summary
    assert "outside" in ask("audits", start=2026).notes[-1]


@pytest.fixture
def filings(tmp_path, monkeypatch):
    path = tmp_path / "main.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE returns(filing_id,ein,org_name,state);
            CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id);
            CREATE TABLE officers(id,filing_id,person_name,title_txt,comp_from_org,comp_from_related,
                                  other_compensation,is_officer,is_director,is_key_employee,is_former);
            CREATE TABLE vw_contractors(id,filing_id,contractor_name,services_desc,compensation_amt);
            CREATE TABLE irs990_schedule_j_rltd_org_officer_trst_key_empl_grp(filing_id,person_nm,title_txt);
            CREATE TABLE irs990_schedule_l_loans_btwn_org_interested_prsn_grp
                (filing_id,person_nm,placeholder_ind,balance_due_amt);
            INSERT INTO returns VALUES ('old','012345678','Original','OR'),('new','012345678','Revised','OR'),
                                       ('other','998765432','Other','WA');
            INSERT INTO canonical_by_ein_year VALUES ('012345678',2023,'new'),('998765432',2023,'other');
            INSERT INTO officers VALUES
                (1,'old','Test Officer','CEO',1000,NULL,NULL,1,0,0,0),
                (2,'new','Test Officer','CEO',500,50,NULL,1,0,0,0),
                (3,'other','Test Officer','Chair',750,NULL,75,1,0,0,0);
            INSERT INTO vw_contractors VALUES (1,'old','Old Co','Audit',400),(2,'new','New Co','Audit',200);
            INSERT INTO irs990_schedule_j_rltd_org_officer_trst_key_empl_grp VALUES ('new','Test Officer','CEO');
            INSERT INTO irs990_schedule_l_loans_btwn_org_interested_prsn_grp VALUES
                ('new','Test Officer',0,150), ('new','Placeholder',1,NULL),('new','',0,NULL);
        """)
    monkeypatch.setattr(common, "DB_PATH", path)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)


def test_cohort_compensation_ranked_on_filer_amount_only(filings):
    answer = ask("executives", [EIN, "998765432"], limit=1)
    assert answer.truncated and answer.rows[0][:8] == ("998765432", "Other", 2023, "Test Officer", "Chair", 750, None, 75)
    assert ask("executives", [EIN, "998765432"], state="OR").rows[0][5:8] == (500, 50, None)
    assert ask("contractors").rows == [(EIN, "Revised", 2023, "New Co", "Audit", 200, "new")]
    assert not ask("contractors", start=2024).rows
    assert ask("executives", executive_role="officer").rows[0][5] == 500
    assert not ask("executives", executive_role="director").rows


def test_person_scope_exact_name_and_schedule_l_placeholders(filings):
    assert len(ask("people", [], person="test officer", people_detail="schedule_j").rows) == 1
    assert not ask("people", [], person="test off", people_detail="schedule_j").rows
    assert not ask("people", [], person="Test Officer", state="WA", people_detail="schedule_j").rows
    loan = ask("people", people_detail="schedule_l")
    assert len(loan.rows) == 1 and "balance_due=150" in loan.rows[0][4]
    assert len(ask("people", person="Test Officer").rows) == 3
    assert len(ask("people", [], person="Test Officer").rows) == 4


def test_olms_requires_unique_accepted_identity_and_period_end(monkeypatch, tmp_path):
    path = tmp_path / "olms.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE v_accepted_irs_matches(candidate_ein,f_num);
            INSERT INTO v_accepted_irs_matches VALUES ('012345678',123),('222222222',234),('222222222',345);
            CREATE TABLE filing_periods(f_num,period_start,period_end,latest_rpt_id,latest_form_type);
            CREATE TABLE filings(rpt_id,members,ttl_receipts,ttl_disbursements,ttl_assets,ttl_liabilities);
            CREATE TABLE organizations(f_num,display_name);
            INSERT INTO organizations VALUES (123,'Test Union');
            INSERT INTO filing_periods VALUES (123,'2022-10-01','2023-09-30',20231,'LM-2');
            INSERT INTO filings VALUES (20231,37,550,200,560,10);
        """)
    monkeypatch.setattr(common, "OLMS_DB_PATH", path)
    assert ask("union", start=2023).rows[0][:4] == (EIN, "Test Union", 123, "2022-10-01")
    assert not ask("union", end=2022).rows
    with pytest.raises(ValueError, match="No unique"):
        ask("union", ["222222222"], union_detail="vendors")


def test_olms_ignores_blank_category_placeholders(monkeypatch):
    monkeypatch.setattr(sources.olms_union_deep_dive, "_selected_fnum", lambda form: 123)
    monkeypatch.setattr(common, "connect_olms_ro", lambda: sqlite3.connect(":memory:"))

    def payments(form, *, grants):
        assert grants and form["scope"] == "all" and form["f_nums"] == "123"
        cols = sources._olms_payments.SUMMARY_HEADERS
        first = ",".join(f"NULL AS {col}" for col in cols)
        second = ",".join("100" if col == "total_amount" else "NULL" for col in cols)
        return f"SELECT {first} UNION ALL SELECT {second}", []
    monkeypatch.setattr(sources._olms_payments, "build_sql", payments)
    answer = ask("union", union_detail="grants")
    assert len(answer.rows) == 1 and answer.rows[0][-2] == 100


def test_risk_uses_local_mode_and_filters_by_evidence_year(monkeypatch):
    def report(form):
        assert form == {"ein": EIN, "external_mode": "local"}
        return {"org_name": "AYCO", "leads": [dict(
            severity="High", track="Investigate", years=[2024, 2023], history=[("2023","Example")],
            title="Lead", confidence="Medium", alternative="Alternative", next_step="Verify",
            lead_id="id", filing_ids=["ref"])]}
    monkeypatch.setattr(sources.fraud_risk_dashboard, "_build_report", report)
    assert ask("risk", start=2023, end=2023, risk_detail="high").rows[0][-1] == "ref"
    assert not ask("risk", start=2025).rows
    assert not ask("risk", risk_detail="low").rows


def test_network_retains_shared_identity_evidence_and_limits(monkeypatch):
    def network(path, ein, **kw):
        assert kw["min_tax_year"] == 2023 and kw["max_tax_year"] == 2024
        edge = dict(tax_year=2024, source_ein="111111111", source_name="Other", edge_type="person_role",
                    target_ein=None, target_name="Person", target_type="person", amount=None, amount_kind="",
                    confidence_basis="name", provenance_table="officers", provenance_row_id="123",
                    filing_id="other", focal_filing_id="ours", focal_tax_year=2023)
        return dict(coverage=dict(requested_window_has_coverage=True), truncated={"shared_edges":True},
                    shared_neighbors=[edge,dict(edge,target_type="contractor")])
    monkeypatch.setattr(sources._risk_network, "network_for_ein", network)
    answer = ask("network", start=2023, end=2024, network_detail="people")
    assert len(answer.rows)==1 and answer.truncated
    assert answer.rows[0][-3:] == (2023,"ours","other")


def test_shared_role_requires_both_checked_returns(filings):
    def edge(other="other", source="officers"):
        return dict(provenance_table=source, provenance_row_id="3", filing_id=other,
                    focal_provenance_table="officers", focal_provenance_row_id="2", focal_filing_id="new")

    candidates = [edge(), edge(other="wrong"), edge(source="other_table")]
    assert sources._shared_role_matches(candidates, "officer") == [edge()]
    assert not sources._shared_role_matches(candidates, "director")


def test_screening_empty_distinct_from_unavailable(monkeypatch):
    monkeypatch.setattr(sources._risk_screening, "lookup_irs_status",
                        lambda ein, limit: dict(available=False))
    with pytest.raises(ValueError, match="unavailable"):
        ask("screening")
    with pytest.raises(ValueError, match="snapshot"):
        ask("screening", start=2021)
    monkeypatch.setattr(sources._risk_screening, "lookup_irs_status",
                        lambda ein, limit: dict(available=True, coverage=[], results=[]))
    assert ask("screening").rows == []


@pytest.mark.parametrize("topic,eins", [
    ("people", []), ("risk", ["123"]), ("network", [EIN, "123456789"]), ("other", [EIN]),
    ("audits", [str(i).zfill(9) for i in range(26)]), ("contractors", []),
])
def test_bounds_before_read(topic, eins):
    with pytest.raises(ValueError):
        ask(topic, eins)
