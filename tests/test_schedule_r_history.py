from contextlib import closing
import sqlite3

import pytest

import backfill_schedule_r as backfill
import common
import monthly_update
from queries import ask_database, fraud_risk_dashboard, ngo_related_orgs_sched_r as report
import rebuild_irs990_slim_clean as loader
import release_statistics
import schedule_r


XML = """<Return xmlns="http://www.irs.gov/efile" returnVersion="2024v5.1">
<ReturnHeader><Filer><EIN>123456789</EIN><BusinessName><BusinessNameLine1Txt>Filer</BusinessNameLine1Txt>
</BusinessName><USAddress><StateAbbreviationCd>OR</StateAbbreviationCd></USAddress></Filer>
<TaxYr>2024</TaxYr><TaxPeriodEndDt>2024-12-31</TaxPeriodEndDt><ReturnTypeCd>990</ReturnTypeCd></ReturnHeader>
<ReturnData><IRS990/><IRS990ScheduleR>
<IdRelatedTaxExemptOrgGrp/><IdDisregardedEntitiesGrp/><TransactionsRelatedOrgGrp/>
<IdDisregardedEntitiesGrp>
  <DirectControllingEntityName><BusinessNameLine1Txt>Filer</BusinessNameLine1Txt>
    <BusinessNameLine2Txt>Foundation</BusinessNameLine2Txt></DirectControllingEntityName>
  <DisregardedEntityName><BusinessNameLine1Txt>First LLC</BusinessNameLine1Txt></DisregardedEntityName>
  <USAddress><AddressLine1Txt>One</AddressLine1Txt><AddressLine2Txt>Suite 3</AddressLine2Txt>
    <CityNm>Portland</CityNm><StateAbbreviationCd>OR</StateAbbreviationCd><ZIPCd>01234</ZIPCd></USAddress>
  <EIN>001234567</EIN><LegalDomicileStateCd>DE</LegalDomicileStateCd>
  <PrimaryActivitiesTxt>Properties</PrimaryActivitiesTxt><TotalIncomeAmt>-10</TotalIncomeAmt>
  <EndOfYearAssetsAmt>0</EndOfYearAssetsAmt>
</IdDisregardedEntitiesGrp>
<IdDisregardedEntitiesGrp>
  <DisregardedEntityName><BusinessNameLine1Txt>Second</BusinessNameLine1Txt>
    <BusinessNameLine2Txt>LLC</BusinessNameLine2Txt></DisregardedEntityName>
  <DirectControllingNACd>N/A</DirectControllingNACd><PrimaryActivitiesTxt>Properties</PrimaryActivitiesTxt>
  <ForeignAddress><AddressLine1Txt>Rue</AddressLine1Txt><CityNm>Montreal</CityNm>
    <ProvinceOrStateNm>QC</ProvinceOrStateNm><CountryCd>CA</CountryCd>
    <ForeignPostalCd>H1H 1H1</ForeignPostalCd></ForeignAddress>
  <LegalDomicileForeignCountryCd>FR</LegalDomicileForeignCountryCd>
</IdDisregardedEntitiesGrp>
<IdDisregardedEntitiesGrp><TotalIncomeAmt>0</TotalIncomeAmt></IdDisregardedEntitiesGrp>
<IdRelatedTaxExemptOrgGrp>
  <DisregardedEntityName><BusinessNameLine1Txt>Public Fund</BusinessNameLine1Txt></DisregardedEntityName>
  <DirectControllingEntityName><BusinessNameLine1Txt>Parent</BusinessNameLine1Txt>
    <BusinessNameLine2Txt>Inc</BusinessNameLine2Txt></DirectControllingEntityName>
  <EIN>222222222</EIN><ControlledOrganizationInd>1</ControlledOrganizationInd>
</IdRelatedTaxExemptOrgGrp>
<IdRelatedOrgTxblCorpTrGrp>
  <RelatedOrganizationName><BusinessNameLine1Txt>Trust</BusinessNameLine1Txt></RelatedOrganizationName>
  <EntityTypeTxt>T</EntityTypeTxt><ShareOfEOYAssetsAmt>700</ShareOfEOYAssetsAmt>
</IdRelatedOrgTxblCorpTrGrp>
<IdRelatedOrgTxblPartnershipGrp>
  <RelatedOrganizationName><BusinessNameLine1Txt>Investor</BusinessNameLine1Txt></RelatedOrganizationName>
  <OwnershipPct>0.12500</OwnershipPct><ShareOfTotalIncomeAmt>-12</ShareOfTotalIncomeAmt>
  <GeneralOrManagingPartnerInd>true</GeneralOrManagingPartnerInd><UBICodeVAmt>15</UBICodeVAmt>
  <DisproportionateAllocationsInd>0</DisproportionateAllocationsInd>
</IdRelatedOrgTxblPartnershipGrp>
<TransactionsRelatedOrgGrp>
  <OtherOrganizationName><BusinessNameLine1Txt>Payee</BusinessNameLine1Txt></OtherOrganizationName>
  <TransactionTypeTxt>C</TransactionTypeTxt><InvolvedAmt>80</InvolvedAmt>
  <MethodOfAmountDeterminationTxt>Cash</MethodOfAmountDeterminationTxt>
</TransactionsRelatedOrgGrp>
<UnrelatedOrgTxblPartnershipGrp>
  <BusinessName><BusinessNameLine1Txt>Other</BusinessNameLine1Txt>
    <BusinessNameLine2Txt>Partners</BusinessNameLine2Txt></BusinessName>
  <GeneralOrManagingPartnerInd>1</GeneralOrManagingPartnerInd><PredominateIncomeDesc>Rental</PredominateIncomeDesc>
  <AllPartnersC3SInd>0</AllPartnersC3SInd>
</UnrelatedOrgTxblPartnershipGrp>
</IRS990ScheduleR></ReturnData></Return>"""


def load(main, path):
    with closing(sqlite3.connect(main)) as db:
        loader.build_schema(db)
        loader.ensure_schema_columns(db)
        loader.load_data(db, [path.parent], workers=1, chunksize=1, commit_every=1, append_only=True,
                         selected_files=[str(path)], strict_errors=True)
        loader.rebuild_canonical(db)
        loader.build_views_indexes(db)


@pytest.fixture
def release(tmp_path, monkeypatch):
    main = tmp_path / "source.db"
    monkeypatch.setattr(common, "DB_PATH", main)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    path = tmp_path / "a_public.xml"
    path.write_text(XML, encoding="utf-8")
    load(main, path)
    return main


def check_report():
    options = {"ein_list": "12-3456789", "min_year": "2024", "include_unrelated": "on"}
    headers, rows = report.run(options)
    assert rows == list(report.export_rows({**options, "_limit": 2}))
    assert rows[:2] == report.run({**options, "_limit": 2})[1]
    assert headers == report.META["headers"] and headers[-1] == "filing_id"
    assert len(rows) == 8 and "table_source" not in headers
    assert all(len(row) == len(headers) and row[-1] == "a_public" for row in rows)
    records = {row["related_name"]: row for row in (dict(zip(headers, r)) for r in rows)}
    first = records["First LLC"]
    assert first["related_ein"] == "001234567"
    assert first["direct_controlling_entity"] == "Filer Foundation"
    assert first["end_of_year_assets_amt"] == 0 and first["total_income_amt"] == -10
    assert first["address_line2"] == "Suite 3" and first["postal_code"] == "01234"
    assert first["domicile_state"] == "DE" and first["country"] == "US"
    second = records["Second LLC"]
    assert second["related_ein"] is None and second["total_income_amt"] is None
    assert second["direct_controlling_entity"] == "N/A"
    assert (second["country"], second["domicile_country"], second["postal_code"]) == ("CA", "FR", "H1H 1H1")
    assert records[""]["total_income_amt"] == 0
    assert records["Public Fund"]["direct_controlling_entity"] == "Parent Inc"
    assert records["Trust"]["share_of_eoy_assets_amt"] == 700
    assert records["Trust"]["end_of_year_assets_amt"] is None
    assert records["Investor"]["share_of_total_income_amt"] == -12
    assert records["Investor"]["ownership_pct"] == 0.125
    assert records["Investor"]["ubi_code_v_amt"] == 15
    assert records["Payee"]["method_of_amount_determination"] == "Cash"
    assert records["Other Partners"]["predominant_income_type"] == "Rental"
    assert records["Other Partners"]["controlled_org_ind"] is None
    assert records["Other Partners"]["general_or_managing_partner_ind"] == "1"
    assert len(report.run({"state": "OR", "max_year": 2024})[1]) == 7
    assert not report.run({**options, "state": "CA"})[1]
    assert not report.run({"min_year": 2024})[1]


def test_all_six_parts_and_approved_view(release):
    check_report()
    sql = "SELECT sr.total_income_amt FROM sched_r_related_orgs_expanded sr WHERE sr.related_ein='001234567' LIMIT 1"
    assert ask_database._validate_sql(sql)[0]
    assert ask_database._run_sql_preview(sql)[1] == [(-10,)]
    assert not ask_database._validate_sql(sql.replace("total_income_amt", "invented"))[0]
    assert not ask_database._validate_sql(sql.split(" LIMIT")[0])[0]


def test_migrate_existing_tables_without_losing_entries(tmp_path):
    table = "irs990_schedule_r_id_disregarded_entities_grp"
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(f"""CREATE TABLE {table} (id INTEGER PRIMARY KEY, filing_id TEXT,
            disregarded_entity_name_business_name_line1_txt TEXT,
            disregarded_entity_name_business_name_line2_txt TEXT, primary_activities_txt TEXT)""")
        db.execute(f"INSERT INTO {table} VALUES(1,'older',NULL,NULL,'Original')")
        loader.build_schema(db)
        loader.ensure_schema_columns(db)
        loader.ensure_schema_columns(db)
        assert db.execute(f"SELECT primary_activities_txt,ein,total_income_amt FROM {table}").fetchall() == [
            ("Original", None, None)]
        path = tmp_path / "new_public.xml"
        path.write_text(XML, encoding="utf8")
        loader.load_data(db, [tmp_path], workers=1, chunksize=1, commit_every=1, append_only=True,
                         selected_files=[str(path)], strict_errors=True)
        loader.build_views_indexes(db)
        assert db.execute("""SELECT related_name_line1, total_income_amt FROM sched_r_related_orgs_expanded
                             WHERE filing_id='new_public' AND related_ein='001234567'""").fetchall() == [
            ("First LLC", -10)]


def test_form_roundtrip_preserves_eins_safely():
    html = report.render_fields({"ein_list": "123456789</textarea>", "include_unrelated": "on"})
    assert "123456789&lt;/textarea&gt;" in html
    assert "Part VI" in html and "Part IV" not in html


def test_archived_release_and_monthly_carry_forward(release):
    with closing(sqlite3.connect(release)) as db:
        db.execute("UPDATE irs990_schedule_r_id_disregarded_entities_grp "
                   "SET disregarded_entity_name_business_name_line1_txt=NULL, total_income_amt=NULL")
        db.commit()
    original = release.read_bytes()
    target = schedule_r.history_path(release)
    counts = backfill.build(release, release.parent, 1, target)
    assert counts["IdDisregardedEntitiesGrp"] == 3
    assert release.read_bytes() == original
    manifest = {"files": {k: {"path": str(release), "size": 1} for k in ("main", "grants", "graph")}}
    estimate = monthly_update.space_estimate(release.parent, manifest, {"groups": {"eo_bmf"}, "batches": []}, 1)
    assert estimate["components"]["schedule_r"] == target.stat().st_size
    overview = release_statistics.overview({"main": release, "schedule_r": target})
    assert overview["files"][1]["metrics"] == {
        "Full returns checked": 1, "All Schedule R rows": 8, "Disregarded entities": 3}
    check_report()
    with closing(common.connect_ro(with_schedule_r=True)) as db:
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
        assert db.execute("SELECT min(total_income_amt) FROM sched_r_related_orgs_expanded").fetchone()[0] == -10
        connections = {}
        fraud_risk_dashboard._schedule_r_network(
            db, "123456789", [{"filing_id": "a_public", "tax_year": 2024}], connections)
        assert "001234567" not in connections
        first = connections["name:FIRST LLC"]
        assert first["name"] == "First LLC" and not first["scored_relationships"]
        assert "Unverified reported EIN: 001234567" in first["evidence"][0]
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM schedule_history.sources")
    candidate = release.with_name("next.db")
    candidate.write_bytes(original)
    path = release.with_name("b_public.xml")
    path.write_text(XML.replace("123456789", "333333333"), encoding="utf-8")
    load(candidate, path)
    for _ in range(2):
        assert backfill.advance(release, candidate, [path.parent]) == schedule_r.history_path(candidate)
    with closing(sqlite3.connect(candidate, uri=True)) as db:
        assert schedule_r.attach_history(db, candidate)
        assert db.execute("SELECT count(*) FROM sched_r_related_orgs_expanded").fetchone()[0] == 16
    changed = release.with_name("changed.db")
    changed.write_bytes(original)
    with closing(sqlite3.connect(changed)) as db:
        db.execute("UPDATE returns SET ein='888888888'")
        db.commit()
    with pytest.raises(ValueError, match="Prior filing changed"):
        backfill.advance(release, changed, [path.parent])
    assert not schedule_r.history_path(changed).exists()
    with closing(sqlite3.connect(release)) as db:
        db.execute("CREATE TABLE changed (n)")
    with pytest.raises(ValueError, match="another release"):
        common.connect_ro(with_schedule_r=True)


def test_mismatched_source_never_publishes(release):
    release.with_name("a_public.xml").write_text(XML.replace("123456789", "999999999"), encoding="utf8")
    with pytest.raises(ValueError, match="header differs"):
        backfill.build(release, release.parent, 1, schedule_r.history_path(release))
    assert not schedule_r.history_path(release).exists()
