"""Check filing-based review leads independently of the release or live API keys."""

import json
from xml.etree import ElementTree as ET

import pytest

from queries import _risk_filing_rules as rules, _risk_queue as queue
import risk_filing_evidence


def record(year=2024, **kw):
    return {**dict(filing_id=f"{year}_public", tax_year=year, ein="123456789", available=True,
                   period_start=f"{year}-01-01", period_end=f"{year}-12-31", return_type="990"), **kw}


def run(*records, initial=(), consistency=None):
    items = [dict(i) for i in initial]
    years = [dict(ein=r["ein"], tax_year=r["tax_year"], filing_id=r["filing_id"], org_name="Community Inc")
             for r in records]
    rules.apply(items, years, {r["filing_id"]: r for r in records}, grant_consistency=consistency)
    return items


def test_amendment_and_recurring_control_findings_link_versions():
    owner = dict(name="Rental LLC", ein="123456780", controller="Community Inc", assets=2_000_000, income=1_000)
    original = record(2023, filing_id="earlier", disregarded_entity=True,
                      ownership=[dict(owner, income=50_000)], grants_paid=50_000,
                      officer_pay=[dict(name="A Person", from_org=100_000)])
    revised = record(2023, amended=True, prior=[original], disregarded_entity=False,
                     ownership=[owner], grants_paid=200_000, amendment_summary="Lines revised",
                     officer_pay=[dict(name="A Person", from_org=150_000)])
    latest = record(ownership=[owner], assets=4_000_000, disregarded_entity=False,
                    related_entity=False, controlled_entity=True)
    items = run(latest, revised, initial=[dict(title=rules._AMENDMENT, tax_year=2023)])
    assert len(items) == 2
    comparison, lead = items
    assert comparison["track"] == "Research"
    for phrase in ("$50,000 to $1,000", "$50,000 to $200,000", "A Person", "Schedule O"):
        assert phrase in comparison["evidence"]
    assert lead["priority_override"] and lead["severity"] == "High"
    assert lead["entity_ein"] == owner["ein"]
    assert lead["evidence_years"] == [2023, 2024]
    assert set(lead["filing_ids"]) == {"earlier", "2023_public", "2024_public"}
    for phrase in ("50.0%", "changed from Yes to No", "35a", "Rental LLC"):
        assert phrase in lead["evidence"]
    assert queue.score(items)[0] == 20
    assert run(dict(latest, disregarded_entity=None, related_entity=None)) == []
    different = dict(latest, ownership=[dict(owner, ein="555555555")])
    assert run(different, revised)[-1]["severity"] == "Medium"
    for wrong in (dict(available=False), dict(period_start="2023-01-02"), dict(ein="234567890")):
        assert not run(dict(revised, prior=[dict(original, **wrong)], disregarded_entity=True))


def test_board_and_audit_reconcile_without_assuming_absence():
    row = record(separate_audit=False, consolidated_audit=True, audited=True,
                 audit_basis="separate", directors=3, voting_members=5, independent_members=5,
                 officer_pay=[dict(director=False)])
    leads = {i["event_key"]: i for i in run(row)}
    assert leads["audit-scope"]["severity"] == "Medium"
    assert "basis separate" in leads["audit-scope"]["evidence"]
    assert leads["board-counts"]["track"] == "Research"
    assert not run(dict(row, audit_basis="consolidated", directors=5))
    assert not run(dict(row, audit_basis="both", separate_audit=True, directors=6))
    assert not run(dict(row, audit_basis=None, directors=None))
    assert run(dict(row, audited=False, directors=5))[0]["event_key"] == "audit-scope"
    small_gap = dict(row, audit_basis="consolidated", directors=4)
    assert not run(small_gap)
    recurring, = run(small_gap, record(2023, voting_members=5, directors=4, officer_pay=[dict(officer=True)]))
    assert recurring["track"] == "Research" and recurring["evidence_years"] == [2023, 2024]
    independent, = run(record(voting_members=4, independent_members=5))
    assert independent["track"] == "Investigate"


def test_schedule_o_preserves_filer_context_without_automatic_closure():
    row = record(narratives=[
        dict(reference="PART VI, LINE 15B", text="Other officers"),
        dict(reference="PART VIII, LINE 5", text="Other section"),
        dict(reference="FORM 990, PART VI, SECTION B, LINE 15a", text="Board reviews pay."),
        dict(reference="PART VI, LINE 5", text="Insurance claim filed."),
    ])
    initial = [dict(tax_year=2024, title=title, severity=priority, evidence="Main form.", next_step="Verify.")
               for title, priority in (("Governance policies reported absent", "Low"),
                                       ("Material diversion or misuse reported", "High"))]
    policy, diversion = run(row, initial=initial)
    assert "Board reviews pay." in policy["evidence"] and "recusals" in policy["next_step"]
    assert "Insurance claim filed." in diversion["evidence"] and diversion["severity"] == "High"
    assert "Other" not in policy["evidence"] + diversion["evidence"]


def test_funding_screen_is_specific_and_has_zero_weight():
    row = record(government_grants=1_000_000, revenue=2_000_000, lobbying=False, is_501c3=True, schedule_c=False)
    item, = run(row)
    assert "Community Inc" in item["next_step"] and "50.0%" in item["evidence"]
    assert item["track"] == "Research" and queue.score([item])[0] == 0
    for change in (dict(government_grants=999_999), dict(revenue=2_000_001), dict(revenue=0),
                   dict(lobbying=None), dict(is_501c3=False), dict(is_501c3=None), dict(return_type="990EZ")):
        assert run(dict(row, **change)) == []
    fee, = run(dict(row, lobbying_fees=1000))
    assert fee["event_key"] == "lobby-fees" and fee["track"] == "Investigate"
    attachment, = run(dict(row, lobbying=True))
    assert attachment["track"] == "Data quality"
    assert not run(dict(row, lobbying=True, schedule_c=True))


@pytest.mark.parametrize("kind", ["990", "990EZ"])
def test_placeholder_questions_vs_content_and_corrections(kind):
    initial = [dict(tax_year=2024, title=rules._EXCESS, severity="High", placeholder_candidate=True)]
    line = dict(corrected=False, placeholder=True)
    row = record(return_type=kind, excess_transactions=[line] * 6, excess_current=False,
                 excess_prior=False if kind == "990" else None)
    assert run(row, initial=initial) == []
    for change in (dict(available=False), dict(excess_current=None)):
        warning, = run(dict(row, **change), initial=initial)
        assert warning["track"] == "Data quality" and queue.score([warning])[0] == 0
    for rows in ([], [line]):
        conflict, = run(dict(row, excess_current=True, excess_transactions=rows), initial=initial)
        assert conflict["priority_override"] and conflict["event_key"] == "excess-detail"
    for corrected in (False, True):
        detail = dict(business="Example Company", corrected=corrected, placeholder=False)
        item, = run(dict(row, excess_transactions=[line, detail]), initial=initial)
        assert item["severity"] == ("Medium" if corrected else "High")
        assert "Example Company" in item["evidence"] and "1 substantive" in item["evidence"]


def test_grants_equal_including_noncash_org_and_individual():
    initial = [dict(tax_year=2024, title=rules._MISMATCH)]
    row = record(grants_paid=200_000, grants_domestic_org=110_000, schedule_i_org_total=110_000,
                 grants_domestic_individual=90_000, individual_aid=[dict(cash=75_000, noncash=15_000)])
    totals = {2024: dict(detail_total=110_000)}
    item, = run(row, initial=initial, consistency=totals)
    assert item["track"] == "Resolved" and "$15,000" in item["evidence"]
    assert queue.score([item])[0] == 0
    for change in (dict(grants_paid=180_000), dict(grants_domestic_individual=20_000),
                   dict(grants_foreign=10_000), dict(schedule_i_org_total=109_999)):
        warning, = run(dict(row, **change), initial=initial, consistency=totals)
        assert warning["track"] == "Data quality" and "Remaining difference" in warning["evidence"]
    assert run(row, initial=initial, consistency={2024: dict(inflated=True)}) == initial
    assert run(dict(row, available=False), initial=initial) == initial
    assert run(dict(row, return_type="990EZ"), initial=initial) == initial
    domestic = dict(row, grants_paid=90_000, grants_domestic_org=None, schedule_i_org_total=None)
    resolved, = run(domestic, initial=[dict(tax_year=2024, title=rules._NO_GRANTS)])
    assert resolved["track"] == "Resolved"


def test_repeat_aid_compares_different_periods_and_shows_recordkeeping_improvement():
    aid = [dict(recipients=23, cash=64_143, category="Program aid")]
    old = record(2023, filing_id="original", individual_aid=aid)
    revised = record(2023, individual_aid=aid, prior=[old], amended=True)
    assert run(revised) == []
    first = dict(revised, grant_records=False, grants_paid=64_143)
    latest = record(individual_aid=aid, grant_records=True)
    items = run(latest, first)
    assert {i["event_key"] for i in items} == {"grant-records", "repeated-aid"}
    assert queue.score(items)[0] == 0
    assert "Subsequent Yes" in items[-1]["evidence"]
    assert "original" in items[0]["filing_ids"]


def test_interest_parties_loans_and_compared_periods():
    loan = dict(person="A Person", original=50_000, purpose="operations", balance=25_000, from_org=True)
    old = record(2023, loans=[loan])
    latest = record(loans=[dict(loan, balance=45_000, default=True, written=False)])
    item, = run(latest, old)
    assert item["evidence_years"] == [2023, 2024]
    assert all(word in item["evidence"] for word in ("A PERSON", "default", "rose", "no written"))
    assert run(record(loans=[dict(loan, balance=45_000, from_org=False)]), old) == []
    vendor = record(officer_pay=[dict(name="A Person", director=True)],
                    business_transactions=[dict(person="A PERSON", amount=100_000)])
    overlap, = run(vendor)
    assert overlap["track"] == "Research" and queue.score([overlap])[0] == 0
    assert run(dict(vendor, officer_pay=[])) == []


def test_loan_totals_do_not_double_score_and_empty_lines_do_not_count():
    placeholder = dict(approved=False, written=False, placeholder=True)
    row = record(loans=[placeholder], insider_assistance=[placeholder], business_transactions=[placeholder])
    baseline = [dict(tax_year=2024, title=t, evidence="Imported records", track="Investigate")
                for t in ("Loans involving interested persons", "Grants or assistance to interested persons",
                          "Business transactions with interested persons")]
    assert not run(row, initial=baseline)
    party = dict(person="A Person", approved=False, balance=35_000)
    totals, terms = run(dict(row, loans=[placeholder, party]), initial=baseline)
    assert totals["track"] == "Research" and "A Person" in totals["evidence"]
    assert "1 substantive" in totals["evidence"] and "$35,000" in totals["evidence"]
    assert terms["track"] == "Investigate" and "approval" in terms["evidence"]


def test_adjustment_screen_does_not_treat_reclassification_as_a_loss():
    old = record(2023, prior_adjustment=-60_000, assets=5_000_000)
    latest = record(prior_adjustment=100_000, assets=5_000_000)
    assert not run(latest)
    assert not run(dict(latest, period_start="2024-02-01"), old)
    for inputs in ((latest, old), (dict(latest, assets=1_000_000),)):
        item, = run(*inputs)
        assert item["event_key"] == "prior-adjustments" and queue.score([item])[0] == 0


def test_program_comparison_excludes_incomplete_or_discontinuous_periods():
    old = record(2023, program_expenses=600_000, management_expenses=100_000, fundraising_expenses=0)
    latest = record(program_expenses=300_000, management_expenses=200_000, fundraising_expenses=0)
    assert run(latest, old)[0]["event_key"] == "program-costs"
    for change in (dict(fundraising_expenses=None), dict(period_start="2024-02-01"),
                   dict(period_end="2024-03-01"), dict(program_expenses=575_000)):
        assert not run(old, dict(latest, **change))


def test_officer_raise_during_program_decline_uses_like_calendar_years_and_payers():
    officer = dict(name="A Person", officer=True, title="ED", from_org=100_000, from_related=50_000)
    raise_ = dict(officer, name="A  PERSON", title="ed", from_org=125_000, from_related=0)
    old = record(2023, program_expenses=250_000, officer_pay=[officer])
    latest = record(program_expenses=200_000, officer_pay=[raise_])
    item, = run(latest, old)
    assert item["track"] == "Research" and queue.score([item])[0] == 0
    assert item["evidence_years"] == [2023, 2024] and "A PERSON" in item["evidence"]
    assert "$125,000" in item["evidence"] and "$100,000" in item["evidence"]
    for change in (dict(officer=False), dict(former=True), dict(name="Another Person"),
                   dict(title="CEO"), dict(title=None), dict(from_org=124_999, from_related=500_000)):
        assert not run(old, dict(latest, officer_pay=[dict(raise_, **change)]))
    assert not run(old, dict(latest, officer_pay=[raise_, officer]))
    assert not run(old, dict(latest, program_expenses=200_001))
    assert not run(dict(old, period_start="2023-07-01", period_end="2024-06-30"),
                   dict(latest, period_start="2024-07-01", period_end="2025-06-30"))


def test_xml_to_queue_preserves_source_versions_without_runtime_database():
    root = ET.fromstring("""<Return xmlns="http://www.irs.gov/efile">
      <ReturnHeader><Filer><EIN>123456789</EIN></Filer><TaxYr>2024</TaxYr><ReturnTypeCd>990</ReturnTypeCd></ReturnHeader>
      <ReturnData><IRS990>
        <DisregardedEntityInd>0</DisregardedEntityInd>
        <EngagedInExcessBenefitTransInd>0</EngagedInExcessBenefitTransInd>
        <PYExcessBenefitTransInd>0</PYExcessBenefitTransInd>
        <CYGrantsAndSimilarPaidAmt>88000</CYGrantsAndSimilarPaidAmt>
        <GrantsToDomesticIndividualsGrp><TotalAmt>88000</TotalAmt></GrantsToDomesticIndividualsGrp>
      </IRS990><IRS990ScheduleL><DisqualifiedPersonExBnftTrGrp>
        <TransactionCorrectedInd>false</TransactionCorrectedInd></DisqualifiedPersonExBnftTrGrp></IRS990ScheduleL>
      <IRS990ScheduleR><IdDisregardedEntitiesGrp><EIN>222222222</EIN>
        <DisregardedEntityName><BusinessNameLine1Txt>Property LLC</BusinessNameLine1Txt></DisregardedEntityName>
      </IdDisregardedEntitiesGrp></IRS990ScheduleR>
      <IRS990ScheduleI><GrantsOtherAsstToIndivInUSGrp><CashGrantAmt>87000</CashGrantAmt>
        <NonCashAssistanceAmt>1000</NonCashAssistanceAmt></GrantsOtherAsstToIndivInUSGrp></IRS990ScheduleI>
      </ReturnData></Return>""")
    row = risk_filing_evidence.extract(root, "202500000000000001_public", "synthetic")
    row = dict(json.loads(json.dumps(row)), available=True)
    items = run(row, initial=[dict(title=t, tax_year=2024) for t in (rules._NO_GRANTS, rules._EXCESS)])
    total, leads = queue.prepare(items, [row])
    assert len(leads) == 2 and total == 9
    assert leads[0]["entity_ein"] == "222222222" and leads[1]["track"] == "Resolved"
    assert all("202500000000000001" in lead["sources"][0] for lead in leads)
