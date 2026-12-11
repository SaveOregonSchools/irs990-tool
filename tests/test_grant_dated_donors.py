"""Year-by-year donor proof on a tiny source index and synthetic Schedule I returns."""
from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest

from grant_final_rules import dated_proof
from grant_review_corroboration import collect, collect_dated


OWNER, PAYER = "723561948", "316052847"
DONOR, OTHER = "417259631", "474298152"
NAME = "RIVER VALLEY CHURCH"
PLACE = "OH45219|CINCINNATI|220 WILLIAM HOWARD TAFT RD"


@pytest.fixture
def fixture(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
          CREATE TABLE returns(filing_id PRIMARY KEY,source_file,ein,tax_year);
          CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id,PRIMARY KEY(ein,tax_year));
          CREATE TABLE grants(id INTEGER PRIMARY KEY,filing_id,recipient_ein,filer_ein,
            cash_grant_amt,non_cash_assistance_amt,business_name_line1_txt,business_name_line2_txt,
            us_address_line1_txt,us_address_line2_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd);
          CREATE TABLE witness(id INTEGER PRIMARY KEY,ein,donor,label,yr,place);
          CREATE INDEX witness_site ON witness(place,label) WHERE place<>'';
          CREATE TABLE payment(id INTEGER PRIMARY KEY,filing,donor,yr,reported,name1,name2);
        """)
        item = dict(label=NAME, place=PLACE, years=[2022], noncanonical=False, mismatch=False,
                    donors=[PAYER], target_donors=[PAYER], filings=["target"], ids=[900], excluded_ids=[901])
        candidate = dict(returns=[], bmf=[dict(kind="bmf_name", name=NAME, place=PLACE, status="01")])
        record = dict(input=item, facts=dict(candidates={OWNER: candidate}))

        def add(grant, donor=DONOR, year=2022, owner=OWNER, label=NAME):
            fid = f"source-{donor}-{year}"
            path = tmp_path / (fid + ".xml")
            if not path.exists():
                db.execute("INSERT INTO returns VALUES(?,?,?,?)", (fid, path.name, donor, year))
                db.execute("INSERT INTO canonical_by_ein_year VALUES(?,?,?)", (donor, year, fid))
                path.write_text(f"""<Return><ReturnHeader><TaxYr>{year}</TaxYr>
                    <Filer><EIN>{donor}</EIN></Filer></ReturnHeader><ReturnData>
                    <IRS990ScheduleI></IRS990ScheduleI></ReturnData></Return>""", encoding="utf-8")
            db.execute("INSERT INTO witness VALUES(?,?,?,?,?,?)", (grant, owner, donor, label, year, PLACE))
            db.execute("INSERT INTO payment VALUES(?,?,?,?,?,?,NULL)", (grant, fid, donor, year, owner, label))
            db.execute("""INSERT INTO grants VALUES(?,?,?,?,?,NULL,?,NULL,
                          '220 William Howard Taft Rd',NULL,'Cincinnati','OH','45219')""",
                       (grant, fid, owner, donor, grant, label))
            body = f"""<RecipientTable><RecipientBusinessName>
                <BusinessNameLine1Txt>{label}</BusinessNameLine1Txt></RecipientBusinessName>
                <RecipientEIN>{owner}</RecipientEIN><USAddress>
                <AddressLine1Txt>220 William Howard Taft Rd</AddressLine1Txt>
                <CityNm>Cincinnati</CityNm><StateAbbreviationCd>OH</StateAbbreviationCd>
                <ZIPCd>45219</ZIPCd></USAddress><CashGrantAmt>{grant}</CashGrantAmt></RecipientTable>"""
            xml = path.read_text(encoding="utf-8").replace("</IRS990ScheduleI>", body + "</IRS990ScheduleI>")
            path.write_text(xml, encoding="utf-8")
            return path

        yield db, record, add


@pytest.mark.parametrize("cash,noncash", [(2, -3), (-1, 2), (3, -1)])
def test_mixed_sign_adjustment_is_not_a_payment_witness(fixture, tmp_path, cash, noncash):
    db, record, add = fixture
    path = add(2)
    db.execute("UPDATE grants SET cash_grant_amt=?, non_cash_assistance_amt=? WHERE id=2",
               (cash, noncash))
    amounts = (f"<CashGrantAmt>{cash}</CashGrantAmt>"
               f"<NonCashAssistanceAmt>{noncash}</NonCashAssistanceAmt>")
    path.write_text(path.read_text().replace("<CashGrantAmt>2</CashGrantAmt>", amounts))
    result = collect_dated(db, db, tmp_path, record, OWNER)
    assert result["unverified"] == [OWNER] and not result["verified"]


def test_repeated_donors_supply_every_year_but_count_once_per_year(fixture, tmp_path):
    db, record, add = fixture
    item = record["input"]
    item["years"] = list(range(2015, 2025))
    for year in item["years"]:
        add(2 * year, DONOR, year)
        add(2 * year + 1, OTHER, year)
    db.execute("PRAGMA query_only=ON")
    before = deepcopy(record)
    short = collect(db, db, tmp_path, record, {})
    assert len(short["verified"][OWNER]) == 2
    data = collect_dated(db, db, tmp_path, record, OWNER)
    assert data["attempts"] == 20 and not data["crowded"] and not data["unverified"]
    assert record == before
    proof = dated_proof(db, item, OWNER, record["facts"]["candidates"][OWNER], {}, data["verified"][OWNER])
    assert proof["level"] == "C"
    assert {int(y): v["donors"] for y, v in proof["proof"].items()} == {
        y: [2 * y, 2 * y + 1] for y in item["years"]}


def test_duplicate_payments_prefer_exact_identity_and_do_not_inflate_count(fixture, tmp_path):
    db, record, add = fixture
    add(1, label=NAME + " CINCINNATI")
    add(3)
    add(2)
    add(4, year=2023)
    reports = collect_dated(db, db, tmp_path, record, OWNER)
    assert reports["attempts"] == 4
    assert [r["id"] for r in reports["verified"][OWNER]] == [2, 4]
    assert dated_proof(db, record["input"], OWNER, record["facts"]["candidates"][OWNER],
                       {}, reports["verified"][OWNER]) is None


@pytest.mark.parametrize("cause", ["missing", "superseded", "changed_payment"])
def test_a_good_report_does_not_hide_a_failed_claim_for_same_owner(fixture, tmp_path, cause):
    db, record, add = fixture
    add(1)
    path = add(2, OTHER)
    if cause == "missing":
        path.unlink()
    elif cause == "superseded":
        db.execute("UPDATE canonical_by_ein_year SET filing_id='amended' WHERE ein=?", (OTHER,))
    else:
        db.execute("UPDATE grants SET cash_grant_amt=99 WHERE id=2")
    result = collect_dated(db, db, tmp_path, record, OWNER)
    assert result["unverified"] == [OWNER] and not result["verified"]


def test_independence_excludes_whole_group_and_checks_only_relevant_donor_years(fixture, tmp_path):
    db, record, add = fixture
    add(1, PAYER)
    add(900)
    add(901)
    add(2, year=2020)
    add(3, OTHER, year=2023)
    add(4, OTHER, year=2021)
    record["input"]["filings"].append(f"source-{OTHER}-2023")
    proof = collect_dated(db, db, tmp_path, record, OWNER)
    assert proof["attempts"] == 1
    assert [r["id"] for r in proof["verified"][OWNER]] == [4]


def test_competing_claim_even_beyond_positive_window_blocks_before_io(fixture, tmp_path):
    db, record, add = fixture
    add(1)
    add(2, OTHER, year=2019, owner="475271680")
    proof = collect_dated(db, db, tmp_path, record, OWNER)
    assert proof["competing"] and not proof["verified"] and proof["attempts"] == 0


def test_crowded_site_does_not_become_a_partial_positive(fixture, tmp_path):
    db, record, add = fixture
    add(1)
    db.executemany("INSERT INTO witness SELECT ?,ein,donor,label,yr,place FROM witness WHERE id=1",
                   [(i,) for i in range(2, 386)])
    db.execute("INSERT INTO payment SELECT id,'extra',donor,yr,ein,label,NULL FROM witness WHERE id>1")
    proof = collect_dated(db, db, tmp_path, record, OWNER)
    assert proof["crowded"] and not proof["verified"] and proof["attempts"] == 0


@pytest.mark.parametrize("scenario", ["neutral", "mismatch", "competing", "only", "zero"])
def test_amountless_description_cannot_supply_or_negate_payment_proof(fixture, tmp_path, scenario):
    db, record, add = fixture
    if scenario != "only":
        add(1)
    path = add(2, OTHER, owner="923561948" if scenario == "competing" else OWNER)
    value = 0 if scenario == "zero" else None
    db.execute("UPDATE grants SET cash_grant_amt=? WHERE id=2", (value,))
    if scenario != "mismatch":
        tag = "<CashGrantAmt>0</CashGrantAmt>" if value == 0 else ""
        path.write_text(path.read_text().replace("<CashGrantAmt>2</CashGrantAmt>", tag))
    result = collect_dated(db, db, tmp_path, record, OWNER)
    if scenario == "competing":
        assert result["competing"] and not result["verified"]
    elif scenario in ("mismatch", "zero"):
        assert result["unverified"] == [OWNER] and not result["verified"]
    else:
        assert not result["unverified"]
        assert [r["id"] for r in result["verified"].get(OWNER, [])] == ([] if scenario == "only" else [1])
        assert dated_proof(db, record["input"], OWNER, record["facts"]["candidates"][OWNER],
                           {}, result["verified"].get(OWNER, [])) is None
