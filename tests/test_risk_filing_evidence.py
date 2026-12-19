"""Round trips through the importer, version selection and read-only legacy fallback."""

from contextlib import closing
from pathlib import Path
import sqlite3
from xml.etree import ElementTree as ET

import pytest

import common
import olms_evidence
import rebuild_irs990_slim_clean as loader
import risk_filing_evidence as evidence
from queries import _filing_sources as sources, ngo_core_data as core, people_lookup


EIN = "001234567"
EZ = """
<CashSavingsAndInvestmentsGrp><BOYAmt>404</BOYAmt><EOYAmt>38891</EOYAmt></CashSavingsAndInvestmentsGrp>
<Form990TotalAssetsGrp><BOYAmt>0</BOYAmt><EOYAmt>74159</EOYAmt></Form990TotalAssetsGrp>
<SumOfTotalLiabilitiesGrp><BOYAmt>100</BOYAmt><EOYAmt>3237</EOYAmt></SumOfTotalLiabilitiesGrp>
<NetAssetsOrFundBalancesEOYAmt>70922</NetAssetsOrFundBalancesEOYAmt>
<EngagedInExcessBenefitTransInd>false</EngagedInExcessBenefitTransInd>"""

FULL = """
<Organization501c3Ind>X</Organization501c3Ind>
<CYTotalRevenueAmt>0</CYTotalRevenueAmt><TotalRevenueAmt>700</TotalRevenueAmt>
<CYTotalExpensesAmt>0</CYTotalExpensesAmt><TotalFunctionalExpensesAmt>550</TotalFunctionalExpensesAmt>
<CYGrantsAndSimilarPaidAmt>85</CYGrantsAndSimilarPaidAmt>
<GrantsToDomesticOrgsGrp><TotalAmt>60</TotalAmt></GrantsToDomesticOrgsGrp>
<GrantsToDomesticIndividualsGrp><TotalAmt>20</TotalAmt></GrantsToDomesticIndividualsGrp>
<ForeignGrantsGrp><TotalAmt>5</TotalAmt></ForeignGrantsGrp>
<FeesForServicesLobbyingGrp><TotalAmt>10</TotalAmt></FeesForServicesLobbyingGrp>
<LobbyingActivitiesInd>0</LobbyingActivitiesInd>
<IndependentAuditFinclStmtInd>0</IndependentAuditFinclStmtInd>
<ConsolidatedAuditFinclStmtInd>1</ConsolidatedAuditFinclStmtInd>
<FSAuditedInd>1</FSAuditedInd>
<FSAuditedBasisGrp><ConsolAndSepBasisFinclStmtInd>X</ConsolAndSepBasisFinclStmtInd></FSAuditedBasisGrp>
<PriorPeriodAdjustmentsAmt>-3000</PriorPeriodAdjustmentsAmt>
<LandBldgEquipBasisNetGrp><EOYAmt>900</EOYAmt></LandBldgEquipBasisNetGrp>
<InvestmentsOtherSecuritiesGrp><EOYAmt>0</EOYAmt></InvestmentsOtherSecuritiesGrp>
<DisregardedEntityInd>0</DisregardedEntityInd><RelatedEntityInd>0</RelatedEntityInd>
<RelatedOrganizationCtrlEntInd>1</RelatedOrganizationCtrlEntInd>
<EngagedInExcessBenefitTransInd>1</EngagedInExcessBenefitTransInd><PYExcessBenefitTransInd>0</PYExcessBenefitTransInd>
<VotingMembersGoverningBodyCnt>4</VotingMembersGoverningBodyCnt>
<VotingMembersIndependentCnt>3</VotingMembersIndependentCnt>
<MaterialDiversionOrMisuseInd>1</MaterialDiversionOrMisuseInd>
<ConflictOfInterestPolicyInd>false</ConflictOfInterestPolicyInd>
<Form990PartVIISectionAGrp>
<PersonNm>A Trustee</PersonNm><IndividualTrusteeOrDirectorInd>1</IndividualTrusteeOrDirectorInd>
<InstitutionalTrusteeInd>1</InstitutionalTrusteeInd><OfficerInd>1</OfficerInd>
<ReportableCompFromOrgAmt>0</ReportableCompFromOrgAmt>
</Form990PartVIISectionAGrp>
<Form990PartVIISectionAGrp>
<BusinessName><BusinessNameLine1Txt>B</BusinessNameLine1Txt></BusinessName>
<InstitutionalTrusteeInd>X</InstitutionalTrusteeInd></Form990PartVIISectionAGrp>
<Form990PartVIISectionAGrp>
<PersonNm>C</PersonNm><IndividualTrusteeOrDirectorInd>1</IndividualTrusteeOrDirectorInd>
<FormerOfcrDirectorTrusteeInd>1</FormerOfcrDirectorTrusteeInd></Form990PartVIISectionAGrp>"""

SCHEDULES = """
<IRS990ScheduleI><GrantRecordsMaintainedInd>0</GrantRecordsMaintainedInd>
<RecipientTable><RecipientEIN>103456789</RecipientEIN>
<CashGrantAmt>55</CashGrantAmt><NonCashAssistanceAmt>5</NonCashAssistanceAmt></RecipientTable>
<GrantsOtherAsstToIndivInUSGrp><GrantTypeTxt>Groceries</GrantTypeTxt>
<RecipientCnt>3</RecipientCnt><CashGrantAmt>0</CashGrantAmt><NonCashAssistanceAmt>20</NonCashAssistanceAmt>
<ValuationMethodUsedDesc>Cost</ValuationMethodUsedDesc>
</GrantsOtherAsstToIndivInUSGrp></IRS990ScheduleI>
<IRS990ScheduleL>
<DisqualifiedPersonExBnftTrGrp><TransactionCorrectedInd>0</TransactionCorrectedInd></DisqualifiedPersonExBnftTrGrp>
<DisqualifiedPersonExBnftTrGrp>
<BusinessName><BusinessNameLine1Txt>Example</BusinessNameLine1Txt>
<BusinessNameLine2Txt>LLC</BusinessNameLine2Txt></BusinessName>
<TransactionCorrectedInd>1</TransactionCorrectedInd></DisqualifiedPersonExBnftTrGrp>
<DisqualifiedPersonExBnftTrGrp><PersonNm>A Trustee</PersonNm><TransactionDesc>Use</TransactionDesc>
<TransactionCorrectedInd>false</TransactionCorrectedInd></DisqualifiedPersonExBnftTrGrp>
<LoansBtwnOrgInterestedPrsnGrp>
<PersonNm>A Trustee</PersonNm><RelationshipWithOrgTxt>Director</RelationshipWithOrgTxt>
<LoanFromOrganizationInd>X</LoanFromOrganizationInd><LoanToOrganizationInd>0</LoanToOrganizationInd>
<BoardOrCommitteeApprovalInd>0</BoardOrCommitteeApprovalInd><DefaultInd>true</DefaultInd>
<WrittenAgreementInd>false</WrittenAgreementInd><BalanceDueAmt>180</BalanceDueAmt>
<OriginalPrincipalAmt>200</OriginalPrincipalAmt></LoansBtwnOrgInterestedPrsnGrp>
<LoansBtwnOrgInterestedPrsnGrp><DefaultInd>false</DefaultInd></LoansBtwnOrgInterestedPrsnGrp>
<GrntAsstBnftInterestedPrsnGrp><PersonNm>A Trustee</PersonNm><CashGrantAmt>5</CashGrantAmt></GrntAsstBnftInterestedPrsnGrp>
<BusTrInvolveInterestedPrsnGrp><NameOfInterested><BusinessName>
<BusinessNameLine1Txt>Vendor</BusinessNameLine1Txt></BusinessName></NameOfInterested>
<TransactionAmt>25</TransactionAmt></BusTrInvolveInterestedPrsnGrp>
</IRS990ScheduleL>
<IRS990ScheduleO><SupplementalInformationDetail><FormAndLineReferenceDesc>AMENDED RETURN</FormAndLineReferenceDesc>
<ExplanationTxt>Changed control answer</ExplanationTxt></SupplementalInformationDetail></IRS990ScheduleO>
<IRS990ScheduleR>
<IdDisregardedEntitiesGrp><EIN>005678910</EIN>
<DisregardedEntityName><BusinessNameLine1Txt>Property</BusinessNameLine1Txt></DisregardedEntityName>
<DirectControllingEntityName><BusinessNameLine1Txt>Filer</BusinessNameLine1Txt></DirectControllingEntityName>
<TotalIncomeAmt>10</TotalIncomeAmt><EndOfYearAssetsAmt>990</EndOfYearAssetsAmt></IdDisregardedEntitiesGrp>
<IdRelatedTaxExemptOrgGrp/><IdRelatedOrgTxblPartnershipGrp><EIN>006789101</EIN></IdRelatedOrgTxblPartnershipGrp>
</IRS990ScheduleR>"""


def xml(form, schedules="", *, kind="990", year=2024, month=1, start="01-01", end="12-31"):
    return f"""<Return xmlns="http://www.irs.gov/efile" returnVersion="2024v5.1">
    <ReturnHeader><Filer><EIN>{EIN}</EIN><BusinessName><BusinessNameLine1Txt>Filer</BusinessNameLine1Txt>
    </BusinessName></Filer><TaxYr>{year}</TaxYr><TaxPeriodBeginDt>{year}-{start}</TaxPeriodBeginDt>
    <TaxPeriodEndDt>{year}-{end}</TaxPeriodEndDt><ReturnTypeCd>{kind}</ReturnTypeCd>
    <ReturnTs>{year+1}-{month:02}-01T00:00:00Z</ReturnTs></ReturnHeader>
    <ReturnData><IRS{kind}>{form}</IRS{kind}>{schedules}</ReturnData></Return>"""


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "DB_PATH", tmp_path / "fixture.db")
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    monkeypatch.setattr(sources, "SOURCE_INVENTORY_DB_PATH", tmp_path / "inventory.db")
    monkeypatch.setenv("IRS_XML_ROOT", str(tmp_path))
    monkeypatch.delenv("IRS_XML_ACQUISITION_ROOT", raising=False)
    with closing(sqlite3.connect(":memory:")) as conn:
        monkeypatch.setattr(core, "connect_ro", lambda: conn)
        loader.build_schema(conn)
        loader.ensure_schema_columns(conn)
        yield conn


def ingest(conn, files):
    paths = [str(path) for path in files]
    for path, text in files.items():
        path.write_text(text, encoding="utf-8")
    assert loader.load_data(conn, [Path(paths[0]).parent], workers=1, chunksize=1, commit_every=10,
                            selected_files=paths, strict_errors=True) == len(paths)
    loader.rebuild_canonical(conn)
    loader.build_views_indexes(conn)


def inventory(paths, *, quarantine=None):
    with closing(sqlite3.connect(sources.SOURCE_INVENTORY_DB_PATH)) as conn:
        conn.execute("""CREATE TABLE source_files(filing_id,object_id,relative_path,source_file,
                        duplicate_status,keep_source_file,quarantine_status)""")
        for path in paths:
            conn.execute("INSERT INTO source_files VALUES(?,?,?,?,?,?,?)",
                         (path.stem, sources.object_id_from_filing_id(path.stem), path.name,
                          str(path), "unique", None, quarantine))
        conn.commit()


def lookup(db):
    years = core.timeline(EIN)
    return evidence.load(db, EIN, years)[years[0]["filing_id"]]


def test_investigator_comparisons_from_import_to_queue_and_export(db, tmp_path):
    from queries import _risk_evidence, _risk_filing_rules, _risk_queue

    def form(answer, fees):
        return f"""<Organization501c3Ind>X</Organization501c3Ind>
        <MaterialDiversionOrMisuseInd>{answer}</MaterialDiversionOrMisuseInd>
        <CYTotalProfFndrsngExpnsAmt>{fees}</CYTotalProfFndrsngExpnsAmt>
        <CYTotalFundraisingExpenseAmt>0</CYTotalFundraisingExpenseAmt>
        <CYTotalExpensesAmt>50000</CYTotalExpensesAmt>
        <TotalFunctionalExpensesGrp><TotalAmt>50000</TotalAmt>
          <ProgramServicesAmt>10000</ProgramServicesAmt><ManagementAndGeneralAmt>40000</ManagementAndGeneralAmt>
          <FundraisingAmt>0</FundraisingAmt></TotalFunctionalExpensesGrp>"""

    earlier = tmp_path / "202500000000000001_public.xml"
    selected = tmp_path / "202500000000000002_public.xml"
    note = """<IRS990ScheduleO><SupplementalInformationDetail>
      <FormAndLineReferenceDesc>Form 990, Part VI, Section A, Line 5</FormAndLineReferenceDesc>
      <ExplanationTxt>Recovery &lt;pending&gt;.</ExplanationTxt>
      </SupplementalInformationDetail></IRS990ScheduleO>"""
    ingest(db, {
        earlier: xml(form(1, 99999), note),
        selected: xml("<AmendedReturnInd>X</AmendedReturnInd>" + form(0, 4100), month=2),
        tmp_path / "202400000000000001_public.xml": xml(form(0, 0), year=2023),
        tmp_path / "202300000000000001_public.xml": xml(form(0, 0), year=2022),
    })
    db.execute("PRAGMA query_only=ON")
    years = core.timeline(EIN)
    records = evidence.load(db, EIN, years)
    items = []
    _risk_filing_rules.apply(items, years, records)
    score, leads = _risk_queue.prepare(items, years, _risk_evidence.filing_index(db, records))
    assert score == 0 and all(lead["track"] == "Research" for lead in leads)
    by_rule = {lead["event_key"]: lead for lead in leads}
    assert set(by_rule) == {"diversion-amendment", "fundraising-fees", "program-share"}
    assert by_rule["diversion-amendment"]["filing_ids"] == [earlier.stem, selected.stem]
    assert by_rule["fundraising-fees"]["filing_ids"] == [selected.stem]
    assert by_rule["program-share"]["years"] == [2024, 2023, 2022]
    report = dict(ein=EIN, org_name="Filer", leads=leads)
    for printed in (False, True):
        html = _risk_queue.render(report, print_mode=printed)
        assert "Recovery &lt;pending&gt;." in html and "Recovery <pending>" not in html
        assert "$4,100" in html and "$99,999" not in html and "20.00%" in html
        assert "IRS referral guidance" in html and "31 USC § 3729" in html
    exported = [dict(zip(_risk_queue.HEADERS, row, strict=True)) for row in _risk_queue.export(report)]
    assert len(exported) == 3
    change = next(row for row in exported if row["lead_id"] == by_rule["diversion-amendment"]["lead_id"])
    assert "Yes → No" in change["evidence"] and "Recovery <pending>" in change["evidence_by_period"]
    assert "No matching line reference located" in change["evidence_by_period"]
    assert len(change["sources"].split()) == 2


def test_full_import_preserves_source_lines_and_individual_aid_without_creating_recipient_matches(db, tmp_path):
    path = tmp_path / "001_public.xml"
    ingest(db, {path: xml(FULL, SCHEDULES)})
    assert loader.preflight_file(str(path))["schedule_l_rows"] == 7
    record = lookup(db)
    assert record["source"] == "stored" and record["filing_id"] == "001_public"
    assert db.execute("SELECT total_revenue,total_expenses FROM core_hot").fetchone() == (0, 0)
    assert db.execute("SELECT count(*) FROM grants").fetchone() == (1,)
    assert (record["grants_paid"], record["grants_domestic_org"], record["grants_domestic_individual"],
            record["grants_foreign"], record["schedule_i_org_total"]) == (85, 60, 20, 5, 60)
    assert record["grant_records"] is False
    assert record["individual_aid"] == [dict(category="Groceries", recipients=3, cash=0, noncash=20,
                                              valuation="Cost", description=None)]
    assert (record["disregarded_entity"], record["related_entity"], record["controlled_entity"]) == (False, False, True)
    assert record["schedule_r_related_rows"] == 1
    assert record["ownership"] == [dict(ein="005678910", name="Property", controller="Filer",
                                        activity=None, income=10, assets=990)]
    assert (record["audited"], record["audit_basis"], record["separate_audit"],
            record["consolidated_audit"]) == (True, "both", False, True)
    assert (record["directors"], record["voting_members"], record["independent_members"]) == (2, 4, 3)
    assert record["governance"]["material_diversion"] is True
    assert record["governance"]["conflict_policy"] is False
    assert record["governance"]["audit_committee"] is None
    assert (record["lobbying"], record["lobbying_fees"], record["is_501c3"]) == (False, 10, True)
    assert (record["prior_adjustment"], record["land_equipment"], record["other_securities"]) == (-3000, 900, 0)
    assert record["officer_pay"][0]["from_org"] == 0
    assert record["excess_current"] is True and record["excess_prior"] is False
    assert [(r["placeholder"], r["person"], r["business"], r["corrected"]) for r in record["excess_transactions"]] == [
        (True, None, None, False), (False, None, "Example LLC", True), (False, "A Trustee", None, False)]
    assert db.execute(f"""SELECT placeholder_ind, person_nm, business_name_line1_txt,
                       business_name_line2_txt, transaction_corrected_ind FROM {evidence.EXCESS} ORDER BY id""").fetchall() == [
        ("1", None, None, None, "0"), ("0", None, "Example", "LLC", "1"), ("0", "A Trustee", None, None, "false")]
    assert record["loans"][0] == dict(person="A Trustee", business=None, relationship="Director", purpose=None,
                                      original=200, balance=180, from_org=True, to_org=False, default=True,
                                      approved=False, written=False, placeholder=False)
    assert record["loans"][1]["placeholder"] is True
    assert record["business_transactions"][0]["business"] == "Vendor"
    assert record["insider_assistance"][0]["amount"] == 5
    assert db.execute(f"SELECT default_ind, written_agreement_ind, balance_due_amt FROM {evidence.LOANS} ORDER BY id").fetchone() == ("true", "false", 180)


def test_schedule_r_evidence_matches_imported_rows_and_legacy_xml(db, tmp_path):
    path = tmp_path / "002_public.xml"
    attachment = """
    <IRS990ScheduleR>
      <IdDisregardedEntitiesGrp>
        <DirectControllingEntityName><BusinessNameLine1Txt>Separate</BusinessNameLine1Txt>
          <BusinessNameLine2Txt>Controller</BusinessNameLine2Txt></DirectControllingEntityName>
        <BusinessName><BusinessNameLine1Txt>Property</BusinessNameLine1Txt>
          <BusinessNameLine2Txt>LLC</BusinessNameLine2Txt></BusinessName>
        <TotalIncomeAmt>-2</TotalIncomeAmt><EndOfYearAssetsAmt>0</EndOfYearAssetsAmt>
      </IdDisregardedEntitiesGrp>
      <IdDisregardedEntitiesGrp><OtherTxt>unrecognized</OtherTxt></IdDisregardedEntitiesGrp>
      <IdRelatedTaxExemptOrgGrp><OtherTxt>unrecognized</OtherTxt></IdRelatedTaxExemptOrgGrp>
      <IdRelatedOrgTxblPartnershipGrp><OwnershipPct>0</OwnershipPct></IdRelatedOrgTxblPartnershipGrp>
      <IdRelatedOrgTxblCorpTrGrp><ControlledOrganizationInd>0</ControlledOrganizationInd></IdRelatedOrgTxblCorpTrGrp>
      <TransactionsRelatedOrgGrp><InvolvedAmt>20</InvolvedAmt></TransactionsRelatedOrgGrp>
      <UnrelatedOrgTxblPartnershipGrp><OwnershipPct>0.3</OwnershipPct></UnrelatedOrgTxblPartnershipGrp>
    </IRS990ScheduleR>"""
    ingest(db, {path: xml(FULL, attachment)})
    stored = lookup(db)
    assert stored["source"] == "stored" and stored["schedule_r"]
    rows = db.execute("""SELECT relationship_category, related_name_line1, related_name_line2,
                         total_income_amt, end_of_year_assets_amt FROM sched_r_related_orgs_expanded""").fetchall()
    assert len(rows) == 5 and ("Disregarded Entity", "Property", "LLC", -2, 0) in rows
    assert stored["schedule_r_related_rows"] == 2
    assert stored["ownership"] == [dict(name="Property LLC", controller="Separate Controller",
                                       ein=None, activity=None, income=-2, assets=0)]
    inventory([path])
    db.execute("DELETE FROM risk_filing_evidence")
    db.commit()
    db.execute("PRAGMA query_only=ON")
    fallback = lookup(db)
    assert fallback["source"] == "xml"
    assert dict(fallback, source="stored") == stored


def test_same_period_history_read_only_mixed_sources_reimport_and_form_changes(db, tmp_path):
    prior = tmp_path / "0001_public.xml"
    current = tmp_path / "0005_public.xml"
    ingest(db, {
        prior: xml("<DisregardedEntityInd>X</DisregardedEntityInd>"),
        tmp_path / "0002_public.xml": xml("", month=2, start="05-01"),
        tmp_path / "0003_public.xml": xml("", month=3, end="06-01"),
        tmp_path / "0004_public.xml": xml(EZ, kind="990EZ", month=4),
        current: xml("<AmendedReturnInd>X</AmendedReturnInd>" + FULL, SCHEDULES, month=5),
    })
    stored = lookup(db)
    assert stored["amended"] and stored["amendment_summary"] == "Changed control answer"
    assert [v["filing_id"] for v in stored["prior"]] == [prior.stem]
    assert stored["prior"][0]["disregarded_entity"] is True
    inventory([prior, current])
    db.execute("DELETE FROM risk_filing_evidence WHERE filing_id=?", (prior.stem,))
    db.commit()
    db.execute("PRAGMA query_only=ON")
    mixed = lookup(db)
    assert mixed["source"] == "stored" and mixed["prior"][0]["source"] == "xml"
    mixed["prior"][0]["source"] = "stored"
    assert mixed == stored
    db.execute("PRAGMA query_only=OFF")
    ingest(db, {current: xml("<AmendedReturnInd>X</AmendedReturnInd>", month=5)})
    assert lookup(db)["excess_transactions"] == []
    assert db.execute(f"SELECT count(*) FROM {evidence.EXCESS}").fetchone() == (0,)
    ingest(db, {current: xml("", kind="990PF", month=5)})
    assert lookup(db)["reason"] == "unsupported"
    assert not db.execute("SELECT 1 FROM risk_filing_evidence WHERE filing_id=?", (current.stem,)).fetchone()


def test_ez_totals_are_scoped_and_legacy_exports_do_not_expose_cash_or_scan_xml(db, tmp_path, monkeypatch):
    path = tmp_path / "002_public.xml"
    ingest(db, {path: xml(EZ, kind="990EZ")})
    inventory([path])
    fields = ("total_assets_boy", "total_assets_eoy", "total_liabilities_boy", "total_liabilities_eoy")

    def balances(form):
        headers, rows = core.run(form)
        assert rows == list(core.export_rows(form)) and len(rows[0]) == len(headers)
        return tuple(dict(zip(headers, rows[0]))[key] for key in fields)

    expected = (0, 74159, 100, 3237)
    targeted, broad = {"ein_list": EIN}, {"return_all": "on"}
    assert balances(targeted) == balances(broad) == expected
    assert lookup(db)["excess_current"] is False
    assert db.execute(olms_evidence._irs_period_sql(db), (EIN,)).fetchone()[3:5] == (74159, 3237)
    for table in ("irs990_ez_form990_total_assets_grp", "irs990_ez_sum_of_total_liabilities_grp"):
        db.execute(f"UPDATE {table} SET boyamt=404, eoyamt=38891")
    db.execute("DELETE FROM risk_filing_evidence")
    assert balances(targeted) == expected
    with monkeypatch.context() as guard:
        guard.setattr(evidence, "_legacy", lambda *_: pytest.fail("broad export opened XML"))
        assert balances(broad) == (None,) * 4
        assert db.execute(olms_evidence._irs_period_sql(db), (EIN,)).fetchone()[3:5] == (None, None)
    db.execute("DROP TABLE risk_filing_evidence")
    assert balances(targeted) == expected
    path.unlink()
    assert balances(targeted) == (None,) * 4
    assert not any(evidence.ez_balances(ET.fromstring("<IRS990EZ><Cash><EOYAmt>10</EOYAmt></Cash></IRS990EZ>"))[0].values())


@pytest.mark.parametrize("cause", ["missing", "quarantined", "parse_error", "identity_mismatch", "digest"])
def test_legacy_no_unverified_fallback(db, tmp_path, cause):
    path = tmp_path / "003_public.xml"
    ingest(db, {path: xml(FULL)})
    db.execute("UPDATE risk_filing_evidence SET payload=X'00'")
    if cause != "missing":
        inventory([path], quarantine="excluded" if cause == "quarantined" else None)
    if cause == "parse_error":
        path.write_text("<Return>")
    if cause == "identity_mismatch":
        db.execute("DROP TABLE grant_filer_identity_evidence")
        path.write_text(xml(FULL).replace(EIN, "999999999"))
    if cause == "digest":
        path.write_text(xml(FULL) + "\n")
    unavailable = lookup(db)
    assert unavailable["available"] is False
    assert unavailable["reason"] == ("identity_mismatch" if cause == "digest" else cause)


def test_migration_keeps_historical_rows_unclassified_until_verified(db):
    db.execute("DROP TABLE risk_filing_evidence")
    db.execute(f"DROP TABLE {evidence.EXCESS}")
    db.execute(f"CREATE TABLE {evidence.EXCESS}(id INTEGER PRIMARY KEY, filing_id TEXT, person_nm TEXT)")
    db.execute(f"INSERT INTO {evidence.EXCESS}(filing_id,person_nm) VALUES ('old','Officer')")
    loader.ensure_schema_columns(db)
    loader.ensure_schema_columns(db)
    assert db.execute(f"SELECT person_nm,placeholder_ind FROM {evidence.EXCESS}").fetchall() == [("Officer", None)]
    assert db.execute("SELECT count(*) FROM risk_filing_evidence").fetchone() == (0,)


def test_schedule_l_person_lookup_and_export_keep_business_and_placeholder_rows_separate(db, tmp_path, monkeypatch):
    monkeypatch.setattr(people_lookup, "connect_ro", lambda: db)
    monkeypatch.setattr(people_lookup.query_name_index, "attach", lambda _: False)
    ingest(db, {tmp_path / "004_public.xml": xml(FULL, SCHEDULES)})
    db.execute(f"UPDATE {evidence.EXCESS} SET person_nm='Template' WHERE placeholder_ind='1'")
    for name in ("Template", "Example LLC", "Vendor"):
        assert not people_lookup.run({"person_name": name})[1]
    form = {"person_name": "A Trustee"}
    headers, rows = people_lookup.run(form)
    assert rows == list(people_lookup.export_rows(form))
    details = [r[headers.index("detail")] for r in rows if r[headers.index("found_in")].startswith("Schedule L")]
    assert len(details) == 3
    assert any("corrected=false" in s for s in details)
    assert any("written_agreement=false" in s and "from_org=X" in s and "balance_due=180" in s for s in details)
