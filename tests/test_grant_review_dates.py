"""Only small synthetic XML sources and read-only lookup fixtures."""

import json
import sqlite3
from contextlib import closing

import pytest

import grant_review_dates as dates

DONOR = "411234567"
OWNER = "421234567"
RECIPIENT = "431234567"


@pytest.fixture
def fixture(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        CREATE TABLE returns(filing_id TEXT PRIMARY KEY,source_file,ein,tax_year,period_end,return_type);
        CREATE INDEX idx_returns_ein ON returns(ein);
        CREATE TABLE grants(id INTEGER PRIMARY KEY,filer_ein,filing_id);
        """)

        def add(fid, ein, begin, end, body="", form="990", ids=()):
            path = tmp_path / (fid + ".xml")
            path.write_text(f"""<Return xmlns="urn:irs">
                <ReturnHeader><TaxYr>{begin[:4]}</TaxYr>
                <TaxPeriodBeginDt>{begin}</TaxPeriodBeginDt><TaxPeriodEndDt>{end}</TaxPeriodEndDt>
                <Filer><EIN>{ein}</EIN></Filer></ReturnHeader>
                <ReturnData><IRS{form}>{body}</IRS{form}></ReturnData></Return>""")
            db.execute("INSERT INTO returns VALUES(?,?,?,?,?,?)", (fid, str(path), ein, int(begin[:4]), end, form))
            db.executemany("INSERT INTO grants VALUES(?,?,?)", [(i, ein, fid) for i in ids])
            return path

        add("old", DONOR, "2019-01-01", "2019-12-31", ids=(1, 2))
        add("cross", DONOR, "2019-10-01", "2020-09-30", ids=(3,))
        add("later", DONOR, "2020-08-01", "2021-07-31", ids=(4,))
        yield db, tmp_path, add


def audit(*ids):
    return {"case": {"input": {"ids": list(ids)}, "facts": {"candidates": {OWNER: {}, RECIPIENT: {}}}}}


def test_period_split_short_final_and_transfer_never_reassigned(fixture, monkeypatch):
    db, root, add = fixture
    add("earlier", OWNER, "2020-01-01", "2020-06-30")
    add("last", OWNER, "2020-07-01", "2020-07-01", f"""
      <FinalReturnInd>X</FinalReturnInd></IRS990EZ>
      <IRS990ScheduleN><LiquidationOfAssetsTableGrp><LiquidationOfAssetsDetail>
      <DistributionDt>2020-07-01</DistributionDt><EIN>{RECIPIENT}</EIN>
      </LiquidationOfAssetsDetail></LiquidationOfAssetsTableGrp></IRS990ScheduleN>
      <IRS990EZ>""", "990EZ")
    reads = []
    original = dates._read_header

    def count(stream):
        reads.append(stream.name)
        return original(stream)

    monkeypatch.setattr(dates, "_read_header", count)
    db.execute("PRAGMA query_only=ON")
    inp = audit(1, 2, 3, 4)
    inp["early"] = audit(1)["case"]
    before = json.dumps(inp)
    result = dates.build_dates(db, root, inp)
    assert json.dumps(inp) == before
    assert len(reads) == len(set(reads)) == 5
    case = result["case"]
    row = case["candidates"][OWNER]
    assert row["hold"] and row["reason"] == "split_periods"
    assert row["before_ids"] == [1, 2] and row["overlap_ids"] == [3] and row["after_ids"] == [4]
    assert row["events"][0]["transfers"] == [{"date": "2020-07-01", "ein": RECIPIENT}]
    assert not result["early"]["candidates"][OWNER]["hold"]
    assert dates.date_warning(result["early"], OWNER) == ""
    warning = dates.date_warning(case, OWNER)
    assert "separately" in warning and not any(n.isdigit() for n in warning)
    assert "last" not in warning and "xml" not in warning
    assert case["candidates"][RECIPIENT]["reason"] == "no_filing_history"


def test_ambiguous_termination_and_later_activity_are_review_only(fixture):
    db, root, add = fixture
    add("possible", OWNER, "2020-01-01", "2020-01-31", "<TerminateOperationsInd>true</TerminateOperationsInd>")
    row = dates.build_dates(db, root, audit(4))["case"]
    assert row["candidates"][OWNER]["hold"]
    assert "Possible" in dates.date_warning(row, OWNER)
    add("amendment", OWNER, "2020-01-01", "2020-01-31", "<TerminateOperationsInd>0</TerminateOperationsInd>")
    revised = dates.build_dates(db, root, audit(4))["case"]
    assert "conflicting_returns" in revised["candidates"][OWNER]["issues"]
    assert "disagree" in dates.date_warning(revised, OWNER)


def test_false_flags_partial_liquidation_and_other_tax_forms_are_not_closures(fixture):
    db, root, add = fixture
    add("open", OWNER, "2019-01-01", "2019-12-31",
        "<PartialLiquidationInd>1</PartialLiquidationInd><FinalReturnInd>0</FinalReturnInd>")
    add("other", OWNER, "2019-01-01", "2019-12-31", "<FinalReturnInd>X</FinalReturnInd>", "990T")
    row = dates.build_dates(db, root, audit(4))["case"]["candidates"][OWNER]
    assert not row["hold"] and not row["events"] and row["filings_checked"] == 1


def test_missing_dates_mismatched_owner_and_stale_files_fail_closed(fixture):
    db, root, add = fixture
    p = add("last", OWNER, "2018-01-01", "2018-12-31", "<FinalReturnInd>1</FinalReturnInd>", "990PF")
    initial = dates.build_dates(db, root, audit(4))["case"]["candidates"][OWNER]
    assert initial["after_ids"] == [4]
    p.write_text(p.read_text().replace(OWNER, RECIPIENT))
    revised = dates.build_dates(db, root, audit(4))["case"]["candidates"][OWNER]
    assert revised["hold"] and revised["issues"] == ["ein_mismatch"]
    assert revised["unknown_ids"] == [4]
    add("bad", DONOR, "2021-06-01", "2020-01-01", ids=(5,))
    case = dates.build_dates(db, root, audit(5, 6))["case"]
    assert case["candidates"][RECIPIENT]["unknown_ids"] == [5, 6]
    assert case["candidates"][RECIPIENT]["hold"]
