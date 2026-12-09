"""Small read-only source fixtures for post-selection DAF disclosure warnings."""

from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest

from grant_sponsor_review import review


EIN = "723561948"
OTHER = "417259631"


def payment(label="Example Fund DAF", **changes):
    return dict(dict(id=1, filing="grant", canonical="grant", verified=True,
                     year=2024, name1=label, name2=None), **changes)


def documents(*rows):
    return (dict(input=dict(ids=[1, 2, 3], filings=["grant"], eids=[EIN, OTHER])),
            dict(verified=True, grants=list(rows)))


@pytest.fixture
def sources(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        CREATE TABLE returns(filing_id TEXT PRIMARY KEY,source_file,ein,tax_year);
        CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id,PRIMARY KEY(ein,tax_year));
        """)

        def add(fid="canonical", flag="0", year=2024, ein=EIN, schedule="", extra="",
                canonical=True, header_ein=None, header_year=None, doctype=""):
            xml = tmp_path / (fid + ".xml")
            signal = "" if flag is None else f"<DonorAdvisedFundInd>{flag}</DonorAdvisedFundInd>"
            xml.write_text(f"""{doctype}<Return xmlns="urn:irs">
                <ReturnHeader><TaxYr>{header_year or year}</TaxYr>
                <Filer><EIN>{header_ein or ein}</EIN></Filer></ReturnHeader>
                <ReturnData><IRS990>{signal}</IRS990>
                <IRS990ScheduleD>{schedule}</IRS990ScheduleD>{extra}</ReturnData></Return>""")
            db.execute("INSERT INTO returns VALUES(?,?,?,?)", (fid, xml.name, ein, year))
            if canonical:
                db.execute("INSERT INTO canonical_by_ein_year VALUES(?,?,?)", (ein, year, fid))
            return xml

        yield db, tmp_path, add


@pytest.mark.parametrize("label,line2", [
    ("Example DAF", None), ("Example (daf)", None), ("Example donor-advised fund", None),
    ("Example DONOR", "ADVISED FUND"), ("Example", "Donor advised funds"),
])
def test_only_selected_canonical_legal_owner_and_same_year_are_checked(sources, label, line2):
    db, root, add = sources
    add(flag="false")
    add("old", flag="true", canonical=False)
    add("other", flag="1", ein=OTHER, schedule="<DonorAdvisedFundsHeldCnt>81</DonorAdvisedFundsHeldCnt>")
    add("later", flag="1", year=2025)
    db.execute("PRAGMA query_only=ON")
    args = documents(payment(label, name2=line2))
    before = deepcopy(args)
    result = review(db, root, *args, EIN)
    assert result == {"hold": "daf_sponsor_conflict", "evidence": [
        dict(filing="canonical", year=2024, indicator=False, schedule_positive=[], issue="")]}
    assert args == before and OTHER not in str(result)
    assert not review(db, root, *args, OTHER)["hold"]


@pytest.mark.parametrize("row", [
    payment("Daffodil Fund"), payment("WILLOWDAF"), payment("DAF12"), payment("Donor advised services"),
    payment("Community Foundation", purpose="support through a donor-advised fund"),
    payment(verified=False), payment(canonical="superseded"), payment(id=900),
    payment(filing="foreign", canonical="foreign"),
])
def test_no_database_lookup_from_unrelated_text_or_unverified_grants(row):
    assert review(None, None, *documents(row), EIN) == {"hold": "", "evidence": []}


def test_absent_selection_or_unverified_group_is_not_a_vote():
    record, original = documents(payment())
    assert not review(None, None, record, original, "")["hold"]
    assert not review(None, None, record, dict(original, verified=False), EIN)["hold"]


@pytest.mark.parametrize("field", [
    "DonorAdvisedFundsHeldCnt", "DonorAdvisedFundsContriAmt",
    "DonorAdvisedFundsGrantsAmt", "DonorAdvisedFundsVlEOYAmt",
])
def test_positive_schedule_d_beside_negative_indicator_has_distinct_hold(sources, field):
    db, root, add = sources
    add(schedule=f"<{field}>2100</{field}>")
    result = review(db, root, *documents(payment()), EIN)
    assert result["hold"] == "daf_disclosure_conflict"
    assert result["evidence"][0]["schedule_positive"] == [field]


def test_other_funds_and_schedule_i_do_not_contradict_the_main_answer(sources):
    db, root, add = sources
    add(schedule="<DonorAdvisedFundsHeldCnt>0</DonorAdvisedFundsHeldCnt>"
                 "<OtherSimilarFundsHeldCnt>7</OtherSimilarFundsHeldCnt>",
        extra="<IRS990ScheduleI><DonorAdvisedFundsGrantsAmt>100</DonorAdvisedFundsGrantsAmt>"
              "<DonorAdvisedFundInd>true</DonorAdvisedFundInd></IRS990ScheduleI>")
    assert review(db, root, *documents(payment()), EIN)["hold"] == "daf_sponsor_conflict"


@pytest.mark.parametrize("setup,issue", [
    (dict(flag=None), "missing_indicator"), (dict(flag="unknown"), "ambiguous_indicator"),
    (dict(header_year=2023), "year_mismatch"), (dict(header_ein=OTHER), "ein_mismatch"),
    (dict(doctype="<!DOCTYPE Return>"), "unexpected_dtd"),
])
def test_missing_or_mismatched_sources_are_not_negative_answers(sources, setup, issue):
    db, root, add = sources
    add(**setup)
    result = review(db, root, *documents(payment()), EIN)
    assert not result["hold"] and result["evidence"][0]["indicator"] is None
    assert result["evidence"][0]["issue"] == issue


def test_one_entry_per_affected_year_and_no_substitution_of_adjacent_years(sources):
    db, root, add = sources
    add("earlier", year=2022)
    add("main", flag="true")
    docs = documents(payment(year=2023), payment(id=2, year=2023), payment("Ordinary Gift", id=3, year=2022))
    result = review(db, root, *docs, EIN)
    assert result == dict(hold="", evidence=[dict(filing="", year=2023, indicator=None,
                                                  schedule_positive=[], issue="no_canonical_return")])
    mixed = documents(payment(year=2022), payment(id=2, year=2024))
    result = review(db, root, *mixed, EIN)
    assert result["hold"] == "daf_sponsor_conflict"
    assert [v["year"] for v in result["evidence"]] == [2022, 2024]


def test_untrusted_path_is_rejected_before_parsing(sources):
    db, root, add = sources
    add()
    subdir = root / "restricted"
    subdir.mkdir()
    db.execute("UPDATE returns SET source_file='../canonical.xml'")
    result = review(db, subdir, *documents(payment()), EIN)
    assert not result["hold"] and result["evidence"][0]["issue"] == "unexpected_xml_path"
