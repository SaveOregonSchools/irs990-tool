"""Network leads must survive display limits without promoting tentative identities."""

import sqlite3

import pytest

import build_risk_network as builder
import common
from queries import _risk_network as reader
from queries import fraud_risk_dashboard as dashboard
from test_build_risk_network import _all_filings, _create_source


SUBJECT, OTHER = "111111111", "222222222"


@pytest.fixture
def grants(monkeypatch):
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
      CREATE TABLE grant_recipient_resolved (
        grant_id INTEGER PRIMARY KEY, filing_id TEXT, grantor_ein TEXT, grantor_name TEXT,
        tax_year INTEGER, recipient_reported_ein TEXT, recipient_reported_name TEXT,
        total_amount NUMERIC, resolved_ein TEXT, resolved_org_name TEXT, match_status TEXT,
        confidence NUMERIC, warning_flags TEXT, purpose TEXT
      );
      CREATE INDEX by_grantor ON grant_recipient_resolved(grantor_ein);
      CREATE INDEX by_recipient ON grant_recipient_resolved(resolved_ein);
      CREATE TABLE sched_r_related_orgs_expanded (
        filing_id TEXT, related_ein TEXT, related_name_line1 TEXT, related_name_line2 TEXT,
        relationship_category TEXT, controlled_organization_ind TEXT, transaction_type_txt TEXT,
        involved_amt NUMERIC, direct_controlling_entity_name_line1_txt TEXT,
        direct_controlling_entity_name_line2_txt TEXT, total_income_amt NUMERIC, end_of_year_assets_amt NUMERIC
      );
    """)
    try:
        yield conn
    finally:
        conn.close()


def _grant(conn, source, target, amount, year=2016, confidence=1):
    conn.execute("""
      INSERT INTO grant_recipient_resolved VALUES
      (NULL,?,?,'Source',?,?,'Filing name',?,?,'Resolved name','resolved',?,'','Purpose <untrusted>')
    """, (f"{source}_{year}", source, year, target, amount, target, confidence))


def _network(conn, **kwargs):
    years = [{"filing_id": f"{SUBJECT}_{year}", "tax_year": year} for year in (2024, 2021, 2016)]
    network = dashboard._build_network(conn, SUBJECT, years, **kwargs)
    return network, dashboard._network_indicators(network, 2024)


def test_both_flows_below_display_limits_still_form_one_material_lead(grants):
    _grant(grants, SUBJECT, OTHER, 500_000)
    _grant(grants, OTHER, SUBJECT, 500_000)
    for i in range(300):
        _grant(grants, SUBJECT, str(300000000 + i), 1_000_000)
        _grant(grants, str(400000000 + i), SUBJECT, 1_000_000)
    network, leads = _network(grants)
    assert network["metrics"]["grant_counterparties"] == network["metrics"]["connected_entities"] == 601
    assert network["truncated"]
    assert network["metrics"]["grants_received"] == 300_500_000
    lead, = leads
    assert lead["title"] == "Reciprocal grant relationship"
    assert lead["network_ein"] == OTHER
    assert lead["network_years"] == [2016]
    assert lead["filing_ids"] == [f"{SUBJECT}_2016", f"{OTHER}_2016"]
    assert lead["tax_year"] == 2016
    assert "cannot establish payment order" in lead["evidence"]
    assert lead["severity"] == "High"
    html = dashboard._network_panel(network, "Test filer", SUBJECT)
    assert "of 601 connections retained" in html
    assert 'data-ein="222222222"' in html
    assert 'marker-start="url(#risk-arrow)"' in html and 'marker-end="url(#risk-arrow)"' in html
    assert "Purpose &lt;untrusted&gt;" in html
    assert "Purpose <untrusted>" not in html
    assert "Filing name (222222222)" in html and "resolved 222222222" in html
    assert "grant row 1" in html


@pytest.mark.parametrize("amount, confidence, year", [(1, 1, 2016), (9999, 1, 2016), (500_000, .84, 2016),
                                                       (500_000, 1, 2019), (500_000, 1, None)])
def test_weak_undated_trivial_or_distant_pairs_never_score(grants, amount, confidence, year):
    _grant(grants, SUBJECT, OTHER, 500_000)
    _grant(grants, OTHER, SUBJECT, amount, year, confidence)
    network, leads = _network(grants)
    assert not leads
    assert "Plausible return" not in dashboard._grant_path_rows(network["paths"], SUBJECT)
    if amount == 1:
        path, = network["paths"]
        assert not path["chronology_supported"]
        assert "order unknown" in dashboard._grant_path_rows([path], SUBJECT)


def test_materiality_checked_per_window_before_summing_unique_years(grants):
    _grant(grants, SUBJECT, OTHER, 500_000, 2016)
    _grant(grants, OTHER, SUBJECT, 1, 2017)
    _grant(grants, SUBJECT, OTHER, 1, 2023)
    _grant(grants, OTHER, SUBJECT, 500_000, 2024)
    assert not _network(grants)[1]
    _grant(grants, SUBJECT, OTHER, 10_000, 2022)
    lead, = _network(grants)[1]
    assert lead["severity"] == "Medium"
    assert lead["network_years"] == [2022, 2023, 2024]
    assert "paid $10,001" in lead["evidence"]
    assert not _network(grants, grant_consistency={2022: {"inflated": True}})[1]


def test_conflicting_or_missing_identity_status_cannot_drive_lead(grants):
    _grant(grants, SUBJECT, OTHER, 500_000)
    _grant(grants, OTHER, SUBJECT, 500_000)
    for status in ("conflict_in_sources", None, "unresolved_pending"):
        grants.execute("UPDATE grant_recipient_resolved SET match_status=? WHERE grant_id=1", (status,))
        assert not _network(grants)[1]


def test_reverse_applied_selection_has_its_own_provenance(grants):
    _grant(grants, SUBJECT, OTHER, 500_000)
    _grant(grants, OTHER, "999999999", 400_000)
    grants.executescript("""
      CREATE TABLE grant_recipient_ai_applied (grant_id INTEGER PRIMARY KEY,selected_ein,model,ai_confidence);
      INSERT INTO grant_recipient_ai_applied VALUES (2,'111111111','reviewed:approved',0.89);
    """)
    network, leads = _network(grants)
    assert len(leads) == 1
    html = dashboard._network_panel(network, "Subject", SUBJECT)
    assert "reviewed:approved · confidence 0.89" in html
    assert "Filing name (999999999) · resolved 111111111" in html


def test_raw_recipient_fallback_shows_scope_without_scoring(grants):
    grants.executescript("""
      DROP TABLE grant_recipient_resolved;
      CREATE TABLE grants_compat_v1 (filing_id,recipient_ein,recipient_name,cash_amount,noncash_amount);
    """)
    grants.executemany("INSERT INTO grants_compat_v1 VALUES (?,?,?,?,?)", (
        (f"{SUBJECT}_2024", str(300000000 + i), f"Name {i}", 1000, 0) for i in range(251)
    ))
    network, leads = _network(grants)
    assert not leads
    assert "250 of 251 reported recipient groups" in network["metrics"]["grant_coverage"]
    assert all(not item["scored_relationships"] for item in network["connections"])


def test_related_payment_after_old_schedule_r_and_map_caps_remains_reviewable(grants):
    grants.executemany("""INSERT INTO sched_r_related_orgs_expanded VALUES (
      ?,?,'Large entity','', 'Related Tax-Exempt Org',NULL,NULL,NULL,NULL,NULL,NULL,NULL)
    """, ((f"{SUBJECT}_2024", str(300000000 + i)) for i in range(501)))
    grants.execute("""INSERT INTO sched_r_related_orgs_expanded VALUES (?,?,'Peer','Inc',
        'Related Tax-Exempt Org','Y',NULL,NULL,NULL,NULL,NULL,NULL)""", (f"{SUBJECT}_2024", OTHER))
    _grant(grants, SUBJECT, OTHER, 80_000, 2024)
    network, leads = _network(grants)
    assert network["metrics"]["schedule_r_edges"] == 502
    assert network["truncated"]
    lead, = leads
    assert lead["network_ein"] == OTHER


def test_only_related_ein_in_payment_year_scores_and_merges_with_reciprocal(grants):
    _grant(grants, SUBJECT, OTHER, 20_000, 2021)
    for year, category in ((2016, "Related Tax-Exempt Org"), (2024, "Related Tax-Exempt Org"),
                           (2021, "Disregarded Entity"), (2021, "Unrelated Taxable Partnership")):
        grants.execute("""INSERT INTO sched_r_related_orgs_expanded VALUES (?,?,'Peer','Inc',?,'Y',NULL,
            NULL,'Direct','Owner',0,150000)""", (f"{SUBJECT}_{year}", OTHER, category))
    network, leads = _network(grants)
    assert not leads
    assert network["metrics"]["schedule_r_amount"] == 0
    html = dashboard._network_panel(network, "Subject", SUBJECT)
    assert "Direct controller: Direct Owner" in html
    assert "Total income: $0" in html
    assert "Year-end assets: $150,000" in html
    grants.execute("""INSERT INTO sched_r_related_orgs_expanded VALUES (?,?,'Peer','Inc',
        'Related Tax-Exempt Org','Y',NULL,NULL,NULL,NULL,NULL,NULL)""", (f"{SUBJECT}_2021", OTHER))
    lead, = _network(grants)[1]
    assert lead["network_years"] == [2021]
    assert "overlaps" in lead["title"]
    _grant(grants, OTHER, SUBJECT, 15_000, 2021)
    merged, = _network(grants)[1]
    assert "Reciprocal" in merged["title"]
    assert "Schedule R in 2021" in merged["evidence"]


def test_shared_role_years_do_not_invent_continuous_service_or_identity(grants):
    grants.executescript("""
      CREATE TABLE canonical_by_ein_year (filing_id, ein, tax_year);
      CREATE TABLE returns (filing_id, org_name);
      CREATE TABLE officers (filing_id, person_name);
      INSERT INTO canonical_by_ein_year VALUES
        ('a','111111111',2016),('b','111111111',2024),('c','222222222',2021);
      INSERT INTO returns VALUES ('a','Test'),('b','Test'),('c','Peer');
      INSERT INTO officers VALUES ('a','One Person'),('b','One Person'),('c','One Person');
    """)
    _grant(grants, SUBJECT, OTHER, 50_000, 2021)
    net, leads = _network(grants)
    assert not leads
    peer, = net["connections"]
    assert "No shared year established" in peer["evidence"][0]
    grants.execute("UPDATE canonical_by_ein_year SET tax_year=2021 WHERE filing_id='b'")
    net, leads = _network(grants)
    assert not leads
    assert "Shared filing years: 2021" in net["connections"][0]["evidence"][0]


def test_disregarded_attributes_context_toggle_and_index_cutoffs(tmp_path):
    source, target = tmp_path / "fixture.db", tmp_path / "graph.db"
    _create_source(source)
    with sqlite3.connect(source) as conn:
        conn.executescript("""
          CREATE TABLE irs990_schedule_r_id_disregarded_entities_grp (
            id INTEGER PRIMARY KEY, filing_id TEXT, ein TEXT,
            disregarded_entity_name_business_name_line1_txt TEXT,
            direct_controlling_entity_name_line1_txt TEXT, direct_controlling_entity_name_line2_txt TEXT,
            total_income_amt NUMERIC, end_of_year_assets_amt NUMERIC
          );
          CREATE INDEX disregarded_filing ON irs990_schedule_r_id_disregarded_entities_grp(filing_id);
          INSERT INTO irs990_schedule_r_id_disregarded_entities_grp VALUES
            (1,'F1','555555555','Context LLC','Trust &','Company',0,123456);
        """)
    conn.close()
    builder.rebuild_sidecar(source, target, _all_filings(source), builder.BuildConfig())
    params = dict(main_db_path=str(source), outgoing_limit=1, shared_target_limit=1)
    direct = reader.network_for_ein(target, SUBJECT, **params)
    assert direct["truncated"]["outgoing"] and direct["truncated"]["shared_targets"]
    mixed = reader.network_for_ein(target, SUBJECT, include_unscored=True, context_limit=100, **params)
    assert mixed["outgoing"][:1] == direct["outgoing"]
    entity = next(row for row in mixed["outgoing"] if row["target_ein"] == "555555555")
    assert entity["is_scored"] == 0 and entity["amount"] is None
    assert entity["attributes"]["end_of_year_assets_amt"] == 123_456
    html = dashboard._network_panel({"indexed": dict(mixed, available=True)}, "Test", SUBJECT)
    assert 'data-network-context' in html and 'data-context="1" hidden' in html
    assert 'Trust &amp; Company' in html and 'Total income: $0' in html
    assert 'Year-end assets: $123,456' in html and 'outgoing at 1' in html
