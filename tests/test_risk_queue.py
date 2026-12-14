"""Investigator triage, public-source boundaries and export regression tests."""

from contextlib import closing
import sqlite3
from unittest.mock import patch

from queries import _risk_queue as queue
from queries import fraud_risk_dashboard as d
from queries import _risk_filing_rules as rules


def year(y=2024, **fields):
    return {**dict(tax_year=y, filing_id=f"{y}00000000000001_public", ein="123456789", return_type="990",
                   period_start=f"{y}-01-01", period_end=f"{y}-12-31"), **fields}


def issue(y=2024, **fields):
    return {**d._indicator("High", "Governance", "Material diversion or misuse reported",
                           y, "A < B", "Check amount", "Read schedule"), **fields}


def test_queue_groups_only_same_counterparty_and_counts_each_period_once():
    pair = issue(category="Network", network_ein="222222222", network_years=[2021, 2024])
    other = dict(pair, network_ein="333333333")
    score, leads = queue.prepare([pair, pair, other], [year()])
    assert len(leads) == 2 and score == 30
    assert len(leads[0]["history"]) == 1
    assert score == sum(i["points"] for i in leads)
    assert {i["network_ein"] for i in leads} == {"222222222", "333333333"}
    assert all(i["years"] == [2024, 2021] for i in leads)
    assert queue.score([issue(), issue()])[0] == 20
    assert queue.score([issue(), issue(2023)])[0] == 22


def test_summary_does_not_hide_one_high_and_every_track_is_exported_safely():
    rows = [year()]
    observations = [issue(track=lane, title="=Bad <script>" if lane=="Research" else "Review") for lane in queue.TRACKS]
    score, leads = queue.prepare(observations, rows)
    report = dict(ein="123456789", org_name="+Formula", risk_score=score, years=rows, leads=leads,
                  counts=dict(High=1, Low=0, Medium=0), indicators=observations)
    report["source_status"] = queue.coverage({
        rows[0]["filing_id"]: dict(available=True, source="stored", tax_year=2024, amended=True),
    })
    html = d._render_report(report)
    printed = d._render_report(report, print_mode=True)
    assert ">2024 amended</a>" in html and ">2024 amended</a>" in printed
    assert score == 20 and "High Review Priority" in html and "takes precedence" in html
    assert "A &lt; B" in html and "=Bad <script>" not in html
    assert html.index("Investigator queue") < html.index('id="risk-years"')
    with patch.object(d, "_report", return_value=report):
        headers = d.export_headers({})
        exported = list(d.export_rows({}))
    assert len(exported) == len(leads) == 4
    assert all(len(row) == len(headers) for row in exported)
    assert all(row[1] == "'+Formula" for row in exported)
    assert exported[1][headers.index("title")].startswith("'=")
    for row, lead in zip(exported, leads):
        assert lead["lead_id"] in html and lead["lead_id"] in printed
        assert row[headers.index("evidence_version")] == lead["evidence_version"]
        assert "/123456789/202400000000000001/full" in row[headers.index("sources")]
    assert not queue.source_url("123456789", "file://local")


def test_amendment_changes_digest_and_preserves_identity():
    _, original = queue.prepare([issue()], [year()])
    _, amended = queue.prepare([issue(evidence="Corrected amount")], [year()])
    assert original[0]["lead_id"] == amended[0]["lead_id"]
    assert original[0]["evidence_version"] != amended[0]["evidence_version"]


def test_political_disclosure_and_detail_get_one_weight():
    items = [issue(category="Lobbying / Political", title=title)
             for title in ("Political campaign activity flag", "Schedule C political or section 527 expenditures")]
    queue.add_context(items, [year()], {}, {})
    assert len(items) == 2 and queue.score(items)[0] == 20


def test_annual_change_zero_unknown_trivial_gap_and_bad_dates():
    def trend(before, after, **fields):
        return [i for i in d._financial_indicators([year(total_revenue=after, **fields),
                                                  year(2023, total_revenue=before)]) if i["category"] == "Trend"]
    assert not trend(1, 2)
    assert not trend(5_000_000, None)
    assert not trend(5_000_000, 0, period_start=None)
    assert not trend(5_000_000, 0, period_start="2024-01-02")
    assert not trend(5_000_000, 0, return_type="990EZ")
    zero = trend(5_000_000, 0)
    assert len(zero) == 1 and "$0" in zero[0]["evidence"] and len(zero[0]["filing_ids"]) == 2


def test_ez_uses_only_consistent_available_closing_pair():
    for debt, net, warning in [(90, 10, True), (90, 60, False), (None, 10, False), (10, 90, False)]:
        row = year(return_type="990EZ", total_assets_eoy=100, total_liabilities_eoy=debt, net_assets_eoy=net,
                   total_assets_boy=10, total_liabilities_boy=0, net_assets_boy=10)
        items = d._financial_indicators([row])
        queue.add_context(items, [row], {row["filing_id"]: dict(available=True)}, {})
        assert any(i["title"] == "High liability-to-asset ratio" for i in items) == warning
        assert any(queue.track(i) == "Data quality" for i in items) == (debt is None or net == 60)


def test_affiliate_compensation_and_vendor_names_are_context_only():
    r = year(total_expenses=1_000_000, available=True,
             officer_pay=[dict(name="Taylor Sample", director=True, title="Trustee")])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE officers (filing_id, person_name, title_txt, comp_from_org, comp_from_related, other_compensation);
            CREATE TABLE vw_contractors (filing_id, contractor_name, business_name_line1_txt,
                                         business_name_line2_txt, compensation_amt);
        """)
        db.execute("INSERT INTO officers VALUES (?, 'Taylor Sample','Trustee',0,300000,0)", [r["filing_id"]])
        db.executemany("INSERT INTO vw_contractors VALUES (?, 'Taylor Sample','Taylor Sample',?,120000)",
                       [(r["filing_id"], "Consulting LLC"), ("earlier", None)])
        evidence = {r["filing_id"]: r}
        assert not d._officer_vendor_candidates(db, evidence)
        db.execute("INSERT INTO vw_contractors VALUES (?, 'Taylor Sample',NULL,NULL,120000)", [r["filing_id"]])
        vendors = d._officer_vendor_candidates(db, evidence)
        pay = d._compensation_indicators(db, [r])
        assert len(vendors) == len(pay) == 1
        assert "affiliate" in pay[0]["evidence"] and "Trustee" in vendors[0]["evidence"]
        assert queue.score(pay + vendors)[0] == 0


def test_part_ix_individuals_without_part_iii_survives_superficial_tie():
    items = []
    rules._grant_detail(items, year(grants_paid=100_000, grants_domestic_individual=50_000),
                        {2024: dict(detail_total=100_000)})
    assert len(items) == 1 and queue.track(items[0]) == "Data quality"
    assert "no rows" in items[0]["evidence"] and "$50,000" in items[0]["evidence"]


def test_fac_secondary_ein_and_bounded_lda_never_score_or_link_wrong_year():
    report = dict(ein_match="additional_ein", report_id="PRIVATE",
                  general=dict(audit_year=2021, is_public=False, is_material_noncompliance_disclosed=True),
                  findings=[dict(reference_number="77", award_reference="A3", is_repeat_finding=True)])
    filing = dict(filing_year="2022", expenses=12_000, filing_document_url="https://lda.gov/filings/7",
                  filing_period="Q4", filing_type="Original")
    data = dict(fac=dict(status="ok", reports=[report]), lda=dict(status="ok", clients=[
        dict(name="Example", more_filings=True, filings=[filing, dict(filing, filing_type="Amended",
             filing_document_url="https://lda.gov.evil.invalid/file")])]))
    items = d._external_indicators(data, [year()])
    score, leads = queue.prepare(items, [year()])
    assert score == 0 and len(leads) == 2
    assert not any(l["filing_ids"] or 2024 in l["years"] for l in leads)
    assert "award A3" in items[0]["evidence"] and "77" in items[0]["evidence"]
    assert leads[0]["sources"] == [] and leads[1]["sources"] == [filing["filing_document_url"]]
    html = d._external_candidate_sections(data)
    assert "evil.invalid" not in html and "$24,000" not in html and html.count("$12,000") == 2
    assert "Amended" in html and "omitted" in html
    report["ein_match"] = "primary_ein"
    assert queue.score(d._external_indicators(data, [year()]))[0] == 20


def test_screening_is_dated_to_source_and_principal_limits_are_visible():
    revocation = dict(dataset_key="irs_auto_revocation", status="automatically_revoked", status_date="2020-04-18")
    with closing(sqlite3.connect(":memory:")) as db:
        y = year()
        db.execute("CREATE TABLE officers (filing_id, person_name)")
        db.executemany("INSERT INTO officers VALUES (?, ?)", [(y["filing_id"], f"Test Principal {i}") for i in range(10)])
        def lookup(name, **kw):
            if kw["entity_type"] == "individual":
                raise RuntimeError("unavailable")
            return dict(available=True, results=[dict(dataset_key="ofac_sdn")])
        with patch.object(d, "lookup_irs_status", return_value=dict(available=True, results=[revocation])), \
             patch.object(d, "lookup_name_candidates", side_effect=lookup):
            screening = d._screen_subjects(db, "123456789", [y], None)
    assert "10 eligible · 8 attempted · 8 unavailable · 2 skipped" in d._screening_panel(screening)
    items = d._screening_indicators(screening, [y])
    _, leads = queue.prepare(items, [y])
    assert {tuple(l["years"]) for l in leads} == {(), (2020,)}
    assert all(not l["filing_ids"] for l in leads)


def test_peer_comparison_fails_closed_without_matching_release_index():
    with closing(sqlite3.connect(":memory:")) as db:
        result = queue.compare_peers(db, year(total_revenue=1, total_expenses=1, state="OR"),
                                     {"ntee_cd":"P80", "subsection":"03"}, "org_identity")
        assert "unavailable" in result["message"] and not result.get("metrics")


def test_two_comparable_later_filings_reduce_stale_metrics_only():
    recent = [year(y, revenue_less_expenses=100_000) for y in (2024, 2023)]
    deficit = issue(2021, title="Operating deficit", severity="Medium", category="Financial")
    items = [dict(deficit), issue(2021)]
    queue.add_context(items, recent + [year(2021)], {}, {})
    assert queue.track(items[0]) == "Research" and queue.track(items[1]) == "Investigate"
    assert queue.score(items)[0] == 20
    recent[0]["revenue_less_expenses"] = None
    queue.add_context([deficit], recent + [year(2021)], {}, {})
    assert queue.track(deficit) == "Investigate"


def grant_table(db, r, entries):
    db.execute("CREATE TABLE grants_compat_v1(filing_id,recipient_ein,recipient_name,cash_amount,noncash_amount)")
    db.executemany("INSERT INTO grants_compat_v1 VALUES (?, ?, '', ?, NULL)",
                   [(r["filing_id"], ein, amount) for ein, amount in entries])


def test_unidentified_or_pending_recipients_cannot_form_a_concentration():
    r = year(grants_paid=500_000)
    with closing(sqlite3.connect(":memory:")) as db, patch.object(d.review_query, "staging", return_value=False):
        grant_table(db, r, [("000000000", 200_000), ("000000000", 200_000),
                            ("001234567", 50_000), (None, 50_000)])
        item, = d._grant_indicators(db, [r])
        assert queue.track(item) == "Data quality" and "$500,000" in item["evidence"]
        db.execute("UPDATE grants_compat_v1 SET recipient_ein='843721223'")
        db.execute("UPDATE grants_compat_v1 SET recipient_ein='84-3721223' WHERE rowid<=2")
        item, = d._grant_indicators(db, [r])
        assert item["event_key"] == "concentration-843721223" and "$500,000" in item["evidence"]
        db.execute('''CREATE TEMP VIEW grant_recipient_resolved_plus_ai_v1 AS
                      SELECT filing_id, '843721223' final_resolved_ein, '338739311' grantor_ein,
                             rowid=1 pending, .935 final_confidence, cash_amount, noncash_amount,
                             CASE WHEN rowid=1 THEN 'historical'
                                  ELSE 'reported_ein_from_filing_unverified' END final_match_source
                        FROM main.grants_compat_v1''')
        with patch.object(d.review_query, "staging", return_value=True):
            item, = d._grant_indicators(db, [r])
            assert queue.track(item) == "Data quality" and "$500,000" in item["evidence"]


def test_reviewed_registry_exception_is_distinct_from_unverified_zero_prefix():
    r = year(grants_paid=500_000)
    with closing(sqlite3.connect(":memory:")) as db:
        grant_table(db, r, [("000029215", 450_000), ("000000000", 50_000)])
        db.execute('''CREATE TEMP VIEW grant_recipient_resolved_plus_ai_v1 AS
                      SELECT filing_id, recipient_ein final_resolved_ein, '338739311' grantor_ein,
                             0 pending, 1 final_confidence, 'historical' final_match_source,
                             cash_amount, noncash_amount
                        FROM main.grants_compat_v1''')
        with patch.object(d.review_query, "staging", return_value=False):
            assert d._grant_detail_consistency(db, [r])[2024]["unidentified_amount"] == 500_000
        with patch.object(d.review_query, "staging", return_value=True):
            summary = d._grant_detail_consistency(db, [r])[2024]
            assert (summary["largest_ein"], summary["unidentified_amount"]) == ("000029215", 50_000)


def test_schedule_r_placeholders_are_preserved_without_joining_unrelated_entities():
    r = year()
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("""CREATE TABLE sched_r_related_orgs_expanded (
            filing_id,related_ein,related_name_line1,related_name_line2,relationship_category,
            controlled_organization_ind,transaction_type_txt,involved_amt)""")
        db.executemany("""INSERT INTO sched_r_related_orgs_expanded
            VALUES (?,?,?,NULL,'Related Tax-Exempt Org',1,NULL,NULL)""", [
            (r["filing_id"], "999999999", "First organization"),
            (r["filing_id"], "999999999", "Second organization"),
            (r["filing_id"], "84-3721223", "Third organization"),
        ])
        network = {}
        d._schedule_r_network(db, r["ein"], [r], network)
        assert len(network) == 3 and "999999999" not in network
        assert network.pop("843721223")["scored_relationships"] == {"Schedule R"}
        for node in network.values():
            assert not node["ein"] and not node["scored_relationships"]
            assert "Unverified reported EIN: 999999999" in node["evidence"][0]


def test_explicit_zero_versus_unknown_grants_paid_with_positive_detail():
    r = year(grants_paid=0)
    with closing(sqlite3.connect(":memory:")) as db, patch.object(d.review_query, "staging", return_value=False):
        grant_table(db, r, [("843721223", 200_000), ("843721223", 300_000)])
        summary = d._grant_detail_consistency(db, [r])[2024]
        assert summary["inflated"] and summary["difference"] == 500_000
        warning, = d._grant_indicators(db, [r])
        assert queue.track(warning) == "Data quality" and "excluded" in warning["evidence"]
        r["grants_paid"] = None
        summary = d._grant_detail_consistency(db, [r])[2024]
        assert not summary["inflated"] and summary["difference"] is None and summary["core_total"] is None
        assert queue.score(d._grant_indicators(db, [r]))[0] == 0


def test_part_ii_excess_not_masked_by_part_i_tie():
    r = year(grants_paid=500_000, grants_domestic_org=300_000, grants_domestic_individual=200_000,
             schedule_i_org_total=500_000, individual_aid=[dict(cash=200_000)], available=True)
    with closing(sqlite3.connect(":memory:")) as db, patch.object(d.review_query, "staging", return_value=False):
        grant_table(db, r, [("843721223", 200_000), ("843721223", 300_000)])
        evidence = {r["filing_id"]: r}
        summary = d._grant_detail_consistency(db, [r], evidence=evidence)
        assert summary[2024]["inflated"] and not summary[2024]["material_mismatch"]
        items = d._grant_indicators(db, [r], detail_consistency=summary)
        rules.apply(items, [r], evidence, grant_consistency=summary)
        alert, = items
        assert alert["track"] == "Data quality" and "excluded" in alert["evidence"]
        assert "-$200,000" in alert["evidence"] and "$300,000" in alert["evidence"]
        assert queue.score(items)[0] == 0
