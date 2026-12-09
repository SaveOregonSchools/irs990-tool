"""Offline comparisons using indexed fixtures and literal donor/recipient XML."""
from contextlib import closing
from copy import deepcopy
import hashlib
import sqlite3

import pytest

import grant_review_scale as scale


DONOR, EIN, OTHER = "923456780", "931234567", "941234567"
LABEL = "AB RIVER PROGRAM"
PLACE = "OR97301|SALEM|27 MAIN ST"
ADDRESS = ("<USAddress><AddressLine1Txt>27 Main St</AddressLine1Txt><CityNm>Salem</CityNm>"
           "<StateAbbreviationCd>OR</StateAbbreviationCd><ZIPCd>97301</ZIPCd></USAddress>")


def _name(field, label):
    return f"<{field}><BusinessNameLine1Txt>{label}</BusinessNameLine1Txt></{field}>"


def _doc(ein, year, name, body):
    return (f'<Return xmlns="http://www.irs.gov/efile"><ReturnHeader><TaxYr>{year}</TaxYr>'
            f'<Filer><EIN>{ein}</EIN>{_name("BusinessName", name)}</Filer></ReturnHeader>'
            f'<ReturnData>{body}</ReturnData></Return>').encode()


def _grant(cash):
    return (f'<RecipientTable>{_name("RecipientBusinessName", LABEL)}{ADDRESS}'
            f'<CashGrantAmt>{cash}</CashGrantAmt><NonCashAssistanceAmt>10</NonCashAssistanceAmt>'
            '<PurposeOfGrantTxt>Operating support</PurposeOfGrantTxt></RecipientTable>')


def _donation(office=True):
    explanation = ("This program is managed by an Alpha Beta entity (River Program Office). "
                   "We provided grants to cover the operating expenses of the River Program Office.")
    return ("<IRS990/><IRS990ScheduleI>" + _grant(50) + _grant(50)
            + "<SupplementalInformationDetail><ExplanationTxt>" + (explanation if office else "")
            + "</ExplanationTxt></SupplementalInformationDetail></IRS990ScheduleI>")


def _recipient(root, body, ein=EIN, year=2024):
    (root / "recipient.xml").write_bytes(_doc(ein, year, "River Program Network United States", body))


@pytest.fixture
def sample(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE grants(id INTEGER PRIMARY KEY,filing_id);
            CREATE TABLE returns(filing_id TEXT PRIMARY KEY,source_file,ein,tax_year);
            CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id,PRIMARY KEY(ein,tax_year)) WITHOUT ROWID;
            INSERT INTO grants VALUES (1,'grantor'),(2,'grantor');
        """)
        for fid, ein in [("grantor", DONOR), ("recipient", EIN), ("missing", OTHER)]:
            db.execute("INSERT INTO returns VALUES (?,?,?,2024)", (fid, str(tmp_path/(fid+".xml")), ein))
            db.execute("INSERT INTO canonical_by_ein_year VALUES (?,2024,?)", (ein, fid))
        db.execute("PRAGMA query_only=ON")
        bits = _doc(DONOR, 2024, "Example Grantmaker", _donation())
        (tmp_path / "grantor.xml").write_bytes(bits)
        record = dict(input=dict(label=LABEL, place=PLACE, ids=[1, 2], years=[2024],
                                 donors=[DONOR], target_donors=[DONOR], filings=["grantor"],
                                 eids=[DONOR, EIN, EIN, OTHER, "000000000"]),
                      facts=dict(candidates={DONOR: {}, EIN: {}, OTHER: {}}))
        grants = [dict(id=i, year=2024, ordinal=i, donor=DONOR, verified=True,
                       filing="grantor", canonical="grantor", cash=50, noncash=10,
                       group="RecipientTable", xml_sha256=hashlib.sha256(bits).hexdigest())
                  for i in (1, 2)]
        original = dict(verified=True, ids=[1, 2], amount=120, xml_amount=120, grants=grants)
        yield db, tmp_path, record, original


@pytest.mark.parametrize("body, expected", [
    ("<IRS990><CYTotalRevenueAmt>119</CYTotalRevenueAmt>"
     "<CYContributionsGrantsAmt>0</CYContributionsGrantsAmt></IRS990>",
     [scale.REVENUE, scale.CONTRIBUTIONS]),
    ("<IRS990EZ><TotalRevenueAmt>120</TotalRevenueAmt>"
     "<ContributionsGiftsGrantsEtcAmt>119</ContributionsGiftsGrantsEtcAmt></IRS990EZ>",
     [scale.CONTRIBUTIONS]),
    ("<IRS990PF><AnalysisOfRevenueAndExpenses><TotalRevAndExpnssAmt>95</TotalRevAndExpnssAmt>"
     "<ContriPaidRevAndExpnssAmt>3</ContriPaidRevAndExpnssAmt></AnalysisOfRevenueAndExpenses></IRS990PF>",
     [scale.REVENUE]),
    ("<IRS990PF><AnalysisOfRevenueAndExpenses><ContriRcvdRevAndExpnssAmt>95</ContriRcvdRevAndExpnssAmt>"
     "</AnalysisOfRevenueAndExpenses></IRS990PF>", [scale.CONTRIBUTIONS]),
    ("<IRS990><CYTotalRevenueAmt>120</CYTotalRevenueAmt>"
     "<PYContributionsGrantsAmt>1</PYContributionsGrantsAmt></IRS990>", []),
    ("<IRS990><RevenueAmt>1</RevenueAmt></IRS990>", []),
    ("<IRS990><CYTotalRevenueAmt>1</CYTotalRevenueAmt><CYTotalRevenueAmt>2</CYTotalRevenueAmt></IRS990>", []),
    ("<IRS990><CYTotalRevenueAmt>NaN</CYTotalRevenueAmt></IRS990>", []),
])
def test_only_current_year_dated_totals_with_cash_and_property(sample, body, expected):
    db, root, record, original = sample
    _recipient(root, body)
    before = deepcopy((record, original))
    assert scale.context(*sample) == ({EIN: sorted(expected)} if expected else {})
    assert (record, original) == before
    for sql, args in [(scale._RETURN, (EIN, 2024)), (scale._PAYMENT, (1,))]:
        plan = list(db.execute("EXPLAIN QUERY PLAN " + sql, args))
        assert plan and all("SEARCH" in r[-1] for r in plan)


@pytest.mark.parametrize("field,value", [
    ("id", 1), ("id", 99), ("ordinal", 1), ("ordinal", 3), ("year", 2021),
    ("cash", 55), ("noncash", 40), ("canonical", "amendment"), ("donor", OTHER),
    ("reported", OTHER), ("xml_sha256", "bad"), ("verified", False),
])
def test_unverified_or_duplicated_payments_cannot_produce_a_partial_sum(sample, field, value):
    db, root, record, original = sample
    _recipient(root, "<IRS990><CYTotalRevenueAmt>1</CYTotalRevenueAmt></IRS990>")
    original["grants"][1][field] = value
    if field == "id":
        record["input"]["ids"][1] = value
    if field in ("cash", "noncash"):
        original["amount"] = original["xml_amount"] = sum(g["cash"] + g["noncash"] for g in original["grants"])
    assert scale.context(*sample) == {}


def test_unavailable_or_wrong_filing_is_not_evidence(sample, monkeypatch):
    db, root, _, _ = sample
    small = "<IRS990><CYTotalRevenueAmt>1</CYTotalRevenueAmt></IRS990>"
    for identity, year in ((OTHER, 2024), (EIN, 2023)):
        _recipient(root, small, ein=identity, year=year)
        assert not scale.context(*sample)
    _recipient(root, small)
    assert scale.context(*sample) == {EIN: [scale.REVENUE]}
    assert not scale.context(db, root / "missing", *sample[2:])
    monkeypatch.setattr(scale, "_MAX_BYTES", 8)
    assert not scale.context(*sample)


def test_never_sum_across_years_or_borrow_another_years_candidate_return(sample):
    db, root, record, original = sample
    db.execute("PRAGMA query_only=OFF")
    bits = _doc(DONOR, 2023, "Example Grantmaker", _donation())
    path = root / "earlier.xml"
    path.write_bytes(bits)
    db.execute("INSERT INTO returns VALUES ('earlier',?,?,2023)", (str(path), DONOR))
    db.execute("INSERT INTO canonical_by_ein_year VALUES (?,2023,'earlier')", (DONOR,))
    db.execute("UPDATE grants SET filing_id='earlier' WHERE id=2")
    db.execute("PRAGMA query_only=ON")
    original["grants"][1].update(filing="earlier", canonical="earlier", year=2023,
                                 xml_sha256=hashlib.sha256(bits).hexdigest())
    record["input"].update(years=[2023, 2024], filings=["earlier", "grantor"])
    _recipient(root, "<IRS990><CYTotalRevenueAmt>70</CYTotalRevenueAmt></IRS990>")
    assert not scale.context(*sample)
    _recipient(root, "<IRS990><CYTotalRevenueAmt>59</CYTotalRevenueAmt></IRS990>")
    assert scale.context(*sample) == {EIN: [scale.REVENUE]}


def test_office_needs_both_affirmative_same_year_roles(sample):
    _, root, _, original = sample
    body = ("<IRS990><ActivityOrMissionDesc>River Program Network United States is a forum for "
            "US based signatory organizations</ActivityOrMissionDesc></IRS990>")
    _recipient(root, body.replace("signatory", "public"))
    assert not scale.context(*sample)
    _recipient(root, body)
    assert scale.context(*sample) == {EIN: [scale.OFFICE]}
    bits = _doc(DONOR, 2024, "Example Grantmaker", _donation(office=False))
    (root / "grantor.xml").write_bytes(bits)
    for r in original["grants"]:
        r["xml_sha256"] = hashlib.sha256(bits).hexdigest()
    assert not scale.context(*sample)


def test_distinct_tax_exempt_affiliate_must_share_full_label_and_site(sample):
    _, root, _, _ = sample
    body = ("<IRS990/><IRS990ScheduleR><IdRelatedTaxExemptOrgGrp>"
            f"{_name('DisregardedEntityName', LABEL)}{ADDRESS}<EIN>{OTHER}</EIN>"
            "</IdRelatedTaxExemptOrgGrp></IRS990ScheduleR>")
    _recipient(root, body)
    assert scale.context(*sample) == {EIN: [scale.AFFILIATE]}
    for doc in (body.replace(OTHER, EIN), body.replace(OTHER, DONOR),
                body.replace("27 Main St", "29 Main St"), body.replace(LABEL, LABEL + " FOUNDATION"),
                body.replace("IdRelatedTaxExemptOrgGrp", "IdDisregardedEntitiesGrp")):
        _recipient(root, doc)
        assert not scale.context(*sample)
