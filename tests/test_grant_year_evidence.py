"""Coverage across nonconsecutive years, competing candidates and case-local exclusions."""
from contextlib import closing

import pytest
import sqlite3

from grant_pilot_headers import confirm_year_headers
from grant_year_evidence import expand_years


EIN = "301234567"
RIVAL = "401234567"


@pytest.fixture
def main():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("""CREATE TABLE canonical_by_ein_year(
            ein TEXT, tax_year INTEGER, filing_id TEXT, PRIMARY KEY(ein,tax_year)) WITHOUT ROWID""")
        db.execute("CREATE TABLE returns(filing_id TEXT PRIMARY KEY,source_file,ein,tax_year)")
        yield db


def case(years, *owners, excluded=()):
    return dict(input=dict(years=years, filings=list(excluded)),
                facts=dict(candidates={e: dict(returns=[], bmf=[], omitted={}) for e in owners}))


def refs(row, owner=EIN):
    return row["facts"]["candidates"][owner]["returns"]


def test_nonconsecutive_years_expand_all_candidates_without_cross_case_leakage(main):
    main.executemany("INSERT INTO canonical_by_ein_year VALUES(?,?,?)", [
        (e, y, f"{e}-{y}") for e in (EIN, RIVAL) for y in range(2014, 2026)
    ])
    main.execute("PRAGMA query_only=ON")
    one = case([2023, 2015, 2015], EIN, RIVAL, excluded=[f"{EIN}-2015", f"{RIVAL}-2023"])
    two = case([2015, 2016], EIN)
    records = {"A": one, "B": two}
    assert expand_years(main, records) == 14
    assert [r["year"] for r in refs(one)] == [2014, 2016, 2022, 2023, 2024]
    assert [r["year"] for r in refs(one, RIVAL)] == [2014, 2015, 2016, 2022, 2024]
    assert [r["year"] for r in refs(two)] == [2014, 2015, 2016, 2017]
    assert expand_years(main, records) == 0


def test_preserves_sampled_alias_superseded_return_and_existing_omissions(main):
    main.executemany("INSERT INTO canonical_by_ein_year VALUES(?,?,?)",
                     [(EIN, 2019, "earlier"), (EIN, 2020, "replacement")])
    row = case([2020], EIN)
    c = row["facts"]["candidates"][EIN]
    c["omitted"]["unverified_headers"] = 2
    sample = [dict(filing="earlier", year=2019, kind="returns_org_name"),
              dict(filing="earlier", year=2019, kind="returns_dba_name"),
              dict(filing="original", year=2020, kind="returns_org_name")]
    c["returns"] = sample.copy()
    assert expand_years(main, {"A": row}) == 1
    assert refs(row) == sample + [dict(filing="replacement", year=2020)]
    assert c["omitted"] == {"unverified_headers": 2}


def test_existing_excluded_reference_fails_closed(main):
    row = case([2020], EIN, excluded=["target", "withheld"])
    refs(row).append(dict(filing="withheld", year=2019))
    with pytest.raises(ValueError, match="Excluded filing"):
        expand_years(main, {"A": row})


def test_expanded_reference_requires_matching_xml(main, tmp_path):
    row = case([2021], EIN)
    for name, year in (("left", 2020), ("right", 2022)):
        path = tmp_path / (name + ".xml")
        main.execute("INSERT INTO canonical_by_ein_year VALUES(?,?,?)", (EIN, year, name))
        main.execute("INSERT INTO returns VALUES(?,?,?,?)", (name, str(path), EIN, year))
    (tmp_path / "left.xml").write_text(f"""<Return><ReturnHeader>
        <TaxYr>2020</TaxYr><Filer><EIN>{EIN}</EIN><BusinessName>
        <BusinessNameLine1Txt>Earlier organization</BusinessNameLine1Txt>
        </BusinessName></Filer></ReturnHeader><ReturnData/></Return>""", encoding="utf-8")
    records = {"x": row}
    checked = confirm_year_headers(main, tmp_path, records)
    assert not checked["left"]["issue"] and checked["right"]["issue"] == "missing_xml"
    assert [r["name"] for r in refs(row)] == ["Earlier organization"]
    assert row["facts"]["candidates"][EIN]["omitted"]["unverified_headers"] == 1


def test_bounded_indexed_lookup_shared_across_groups(main):
    queries = []
    main.set_trace_callback(queries.append)
    owners = [f"{v:09}" for v in range(100000000, 100000100)]
    records = {k: case([2020], *owners) for k in ("a", "b", "c")}
    assert expand_years(main, records) == 0
    main.set_trace_callback(None)
    assert len(queries) == 2
    plan = [r[-1] for r in main.execute("EXPLAIN QUERY PLAN " + queries[0])]
    assert any("SEARCH c USING PRIMARY KEY" in line for line in plan)
    assert not any("SCAN c" in line for line in plan)
