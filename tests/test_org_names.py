"""Small release with historical names, an ambiguous first line and a real DBA."""
import sqlite3
from contextlib import closing

import pytest

import common
from queries import (
    _org_names, _org_search, ask_database, federal_lobbying, filings_by_ein,
    fraud_risk_dashboard as risk, ngo_contractors_out, ngo_ein_by_name as bulk,
    people_lookup,
)


IEL = "Institute for Educational Leadership"
PV = "Playa Vista Job Opportunities and Business Services"


@pytest.fixture
def release(tmp_path, monkeypatch):
    path = tmp_path / "filings.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
          CREATE TABLE returns(filing_id TEXT PRIMARY KEY, ein TEXT, org_name TEXT, dba_name TEXT,
            tax_year INTEGER, state TEXT, city TEXT, in_care_of_name TEXT, website TEXT,
            return_type TEXT, period_end TEXT, zip TEXT, us_address_line1 TEXT);
          CREATE INDEX idx_returns_org_name_nocase ON returns(org_name COLLATE NOCASE);
          CREATE INDEX idx_returns_in_care_upper ON returns(UPPER(in_care_of_name));
          INSERT INTO returns(filing_id,ein,org_name,dba_name,tax_year,state,in_care_of_name)
          VALUES ('I','521198450','Institute for Educational','Leadership',2024,'DC','A Person'),
                 ('O','521198450','Institute for Educational','Research',2023,'OR',NULL),
                 ('X','222222222','Institute for Educational','Achievement',2024,'NJ',NULL),
                 ('P','954706948','Playa Vista Job Opportunities and','Business Services',2024,'CA',NULL),
                 ('E','333333333','The Arts & Music, Inc.','AM Group',2024,'OR',NULL),
                 ('B','444444444','Old Center','Potential alias',2023,'OR',NULL);
          CREATE TABLE canonical_by_ein_year (ein TEXT, tax_year INT, filing_id TEXT,
            return_type TEXT, return_ts TEXT, period_end TEXT, PRIMARY KEY(ein,tax_year));
          INSERT INTO canonical_by_ein_year SELECT ein,tax_year,filing_id,'990',NULL,NULL FROM returns;
          CREATE TABLE grant_filer_name_source(filing_id TEXT PRIMARY KEY, ein TEXT, legal_name TEXT, dba_name TEXT);
          INSERT INTO grant_filer_name_source VALUES
            ('I','521198450','Institute for Educational Leadership',''),
            ('O','521198450','Institute for Educational Research',''),
            ('X','222222222','Institute for Educational Achievement',''),
            ('P','954706948','Playa Vista Job Opportunities and Business Services','PVJOBS'),
            ('B','555555555','Wrong EIN must be ignored','Wrong alias');
          CREATE TABLE grant_filer_identity_evidence(filing_id TEXT PRIMARY KEY, ein TEXT);
          INSERT INTO grant_filer_identity_evidence VALUES ('E','333333333');
          CREATE TABLE irs990_contractor_compensation_grp (
            id INTEGER PRIMARY KEY, filing_id, business_name_line1_txt, business_name_line2_txt,
            person_nm, compensation_amt);
          INSERT INTO irs990_contractor_compensation_grp VALUES
            (1,'I','Service Partners of','Oregon',NULL,200),
            (2,'P','Service Partners of','Nevada',NULL,300),
            (3,'X','Service Partners of','Oregon',NULL,400),
            (4,'I','Inter-','State',NULL,100),
            (5,'I','Same','SAME',NULL,50),
            (6,'I',NULL,NULL,'Person Name',40);
          CREATE VIEW vw_contractors AS
            SELECT *, coalesce(business_name_line1_txt,person_nm) AS contractor_name,
              NULL AS services_desc,NULL AS address1,NULL AS address2,NULL AS city,
              NULL AS region,NULL AS postal_code,NULL AS country,NULL AS is_us_address
            FROM irs990_contractor_compensation_grp;
        """)
    monkeypatch.setattr(common, "DB_PATH", path)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    monkeypatch.setattr(common, "GRANT_WORK_DB_PATH", tmp_path / "absent.sqlite")
    monkeypatch.setattr(_org_names.sources, "SOURCE_INVENTORY_DB_PATH", tmp_path / "missing.db")
    monkeypatch.setattr(ask_database, "_GENERATED", ask_database.OrderedDict())
    with closing(common.connect_ro()) as db:
        yield db


def test_bulk_verified_search_is_indexed_and_exact_first(release, monkeypatch):
    monkeypatch.setattr(bulk, "connect_ro", lambda: release)
    traced = []
    release.set_trace_callback(traced.append)
    form = {"names": IEL.lower() + "\n" + PV, "distinct_ein": "on"}
    h, rows = bulk.run(form)
    assert h == bulk.HEADERS and rows == list(bulk.export_rows(form))
    assert {(row[1], row[2], row[7]) for row in rows} == {(IEL, "521198450", 1), (PV, "954706948", 1)}
    queries = [s for s in traced if "r.org_name LIKE" in s]
    assert len(queries) == 2
    for sql in queries:
        plan = [r[-1] for r in release.execute("EXPLAIN QUERY PLAN " + sql)]
        assert any("SEARCH r USING INDEX idx_returns_org_name_nocase" in s for s in plan), plan
        assert not any("SCAN r" in s for s in plan)
    for fragment in ("Institute for Educational", "Leadership", "Business Services"):
        assert not bulk.run({"q": fragment, "include_alt": "on"})[1]
    form = {"names": "Institute for Educational Leadershp\n" + PV, "fuzzy_enabled": "on", "distinct_ein": "on"}
    rows = bulk.run(form)[1]
    assert [(r[1], r[8]) for r in rows] == [(PV, "SIMPLE"), (IEL, "FUZZY")]
    assert bulk.run(dict(form, max_total_rows="1"))[1] == rows[:1]


def test_bulk_alias_filters_normalization_and_history(release):
    for alt, legal in (("PVJOBS", PV), ("A Person", IEL), ("AM Group", "The Arts & Music, Inc.")):
        assert not bulk.run({"q": alt})[1]
        assert bulk.run({"q": alt, "include_alt": "on"})[1][0][1] == legal
    assert bulk.run({"names": "Arts and Music, Inc."})[1][0][2] == "333333333"
    old = "Institute for Educational Research"
    assert bulk.run({"q": old, "state": "OR", "min_year": "2023"})[1][0][5] == 2023
    assert not bulk.run({"q": old, "max_year": "2024"})[1]
    assert not bulk.run({"q": old, "state": "DC"})[1]
    assert _org_search.search(release, old)[0]["org_name"] == old
    assert federal_lobbying._resolve_name_candidates("521198450") == [IEL, old]
    assert federal_lobbying._resolve_name_candidates("954706948") == [PV, "PVJOBS"]
    assert federal_lobbying._resolve_name_candidates("444444444") == ["Old Center"]
    assert federal_lobbying._resolve_name_candidates("333333333") == ["The Arts & Music, Inc.", "AM Group"]


def test_filing_preview_is_bounded_and_exports_all_years(release):
    form = {"ein_list": "521198450", "_limit": "1"}
    headers, rows = filings_by_ein.run(form)
    exported = list(filings_by_ein.export_rows(form))
    assert headers == filings_by_ein.HEADERS
    assert rows == exported[:1]
    assert [r[1] for r in exported] == [IEL, "Institute for Educational Research"]
    lookup = _org_names.NameLookup(release)
    assert lookup.by_filing(["B"])["B"].legal == "Old Center"
    assert lookup.by_year([("521198450", None)])["521198450", None].legal == IEL
    assert not lookup.by_year([("521198450", 2017)])
    assert release.execute("SELECT org_name,dba_name FROM returns WHERE filing_id='I'").fetchone() == (
        "Institute for Educational", "Leadership"
    )


def test_contractor_rows_and_shared_connections_require_complete_names(release):
    form = {"ein_list": "521198450"}
    headers, rows = ngo_contractors_out.run(form)
    assert rows == list(ngo_contractors_out.export_rows(form))
    data = [dict(zip(headers, row, strict=True)) for row in rows]
    assert [r["contractor_name"] for r in data] == ["Service Partners of Oregon", "Inter-State", "Same", "Person Name"]
    assert all(r["filer_org_name"] == IEL and not r["filer_dba_name"] for r in data)
    connections = {}
    assert risk._contractor_network(release, "521198450", connections)["shared_contractors"] == 1
    assert "222222222" in connections and "954706948" not in connections
    for term, role in (("Service Partners of Oregon", "Contractor"), ("A Person", "In Care")):
        form = {"person_name": term}
        headers, rows = people_lookup.run(form)
        assert rows == list(people_lookup.export_rows(form))
        hit = next(dict(zip(headers, row, strict=True)) for row in rows if row[1] == "521198450")
        assert hit["org_name"] == IEL and role in hit["found_in"]
        if role == "Contractor":
            assert term in hit["detail"]


def test_network_preserves_provenance_and_flags_split_contractor_collision(release):
    table = "irs990_contractor_compensation_grp"
    edge = dict(source_ein="954706948", source_name="Playa Vista Job Opportunities and",
                target_name="Service Partners of", target_type="contractor", tax_year=2024,
                provenance_table=table, provenance_row_id="2", filing_id="P",
                focal_provenance_table=table, focal_provenance_row_id="1", focal_filing_id="I",
                shared_target_name="Service Partners of")
    network = {"indexed": {"available": True, "shared_neighbors": [edge]},
               "connections": [{"ein": "521198450", "name": "Institute for Educational", "years": {2024}}]}
    risk._complete_network_names(release, network)
    assert network["connections"][0]["name"] == IEL
    assert edge["source_name"] == PV and edge["provenance_row_id"] == "2"
    assert edge["shared_target_name"] == "Service Partners of Oregon"
    assert edge["target_name"] == "Service Partners of Nevada"
    assert "Contractor names differ" in risk._network_panel(network, IEL, "521198450")


def test_ask_database_view_is_read_only_and_raw_columns_still_available(release):
    sql = """SELECT n.org_name,n.dba_name,r.org_name AS original
             FROM filer_names n JOIN returns r ON r.filing_id=n.filing_id
             WHERE n.first_line LIKE 'Institute for Educational%' AND n.org_name LIKE '%Leadership' LIMIT 5"""
    form = {"sql_mode": "manual", "manual_sql": sql}
    assert ask_database._validate_sql(sql)[0]
    h, rows = ask_database.run(form)
    assert h[1:] == ask_database.export_headers(form)
    assert [r[1:] for r in rows] == list(ask_database.export_rows(form)) == [(IEL, None, "Institute for Educational")]
    for bad in (sql.replace("LIMIT 5", ""), sql.replace("n.org_name", "n.source_file"),
                "DELETE FROM filer_names LIMIT 1", "SELECT * FROM grant_filer_name_source LIMIT 1",
                "SELECT * FROM filer_names LIMIT 10; DROP TABLE returns"):
        assert not ask_database._validate_sql(bad)[0]
    with closing(common.connect_ro(with_filer_names=True)) as db:
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
        assert db.execute("SELECT org_name, dba_name FROM filer_names WHERE filing_id='P'").fetchone() == (PV, "PVJOBS")
        assert db.execute("SELECT org_name, dba_name FROM filer_names WHERE filing_id='B'").fetchone() == ("Old Center", None)
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM returns")
