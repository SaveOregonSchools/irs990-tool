"""Offline, synthetic recipient evidence. No models or deployment databases."""
import json
import sqlite3
from pathlib import Path

import pytest

import grant_review_documents as documents


EIN = "362167757"
DONOR = "913432164"
PAYEE = "Glenn Hills Charitable Trust"
SITE = "OR97301|SALEM|310 MAIN ST"


def named(tag, text):
    return f"<{tag}><BusinessNameLine1Txt>{text}</BusinessNameLine1Txt></{tag}>"


def address(tag="USAddress", street="310 Main Street"):
    return (f"<{tag}><AddressLine1Txt>{street}</AddressLine1Txt><CityNm>Salem</CityNm>"
            f"<StateAbbreviationCd>OR</StateAbbreviationCd><ZIPCd>97301</ZIPCd></{tag}>")


def source(ein, legal, body, street="310 Main Street", extra="", year=2023):
    return (f'<Return xmlns="http://www.irs.gov/efile"><ReturnHeader><TaxYr>{year}</TaxYr>'
            f'<Filer><EIN>{ein}</EIN>{named("BusinessName", legal)}{address(street=street)}{extra}'
            f'</Filer></ReturnHeader><ReturnData>{body}</ReturnData></Return>')


def contributor(business="Private Giving Corporation", amount=97834):
    return (f'<ContributorInformationGrp>{named("ContributorBusinessName", business)}'
            f'<TotalContributionsAmt>{amount}</TotalContributionsAmt></ContributorInformationGrp>')


def recipient(name=PAYEE, amount=97834):
    return (f'<GrantOrContributionPdDurYrGrp>{named("RecipientBusinessName", name)}'
            f'{address("RecipientUSAddress")}<Amt>{amount}</Amt></GrantOrContributionPdDurYrGrp>')


@pytest.fixture
def fixture(tmp_path):
    db = sqlite3.connect(":memory:")
    db.executescript("""
      CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id,PRIMARY KEY(ein,tax_year)) WITHOUT ROWID;
      CREATE TABLE returns(filing_id TEXT PRIMARY KEY,source_file,ein,tax_year);
      CREATE TABLE grants(id INTEGER PRIMARY KEY,filing_id,business_name_line1_txt,business_name_line2_txt,
        us_address_line1_txt,us_address_line2_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd,
        cash_grant_amt,non_cash_assistance_amt,recipient_ein);
    """)
    for fid, ein in (("payee", EIN), ("funder", DONOR)):
        db.execute("INSERT INTO canonical_by_ein_year VALUES (?,2023,?)", (ein, fid))
        db.execute("INSERT INTO returns VALUES (?,?,?,2023)", (fid, str(tmp_path / (fid + ".xml")), ein))
    db.execute("INSERT INTO grants VALUES (721,'funder',?,NULL,'310 Main Street',NULL,'Salem','OR','97301',97834,NULL,NULL)", (PAYEE,))
    db.execute("PRAGMA query_only=ON")
    item = dict(label=PAYEE.upper(), place=SITE, eids=[EIN, DONOR, EIN], years=[2023], donors=[DONOR],
                target_donors=[DONOR], ids=[721], filings=["funder"])
    (tmp_path/"funder.xml").write_text(source(DONOR, "Private Giving Corporation",
         f'<IRS990PF><SupplementaryInformationGrp>{recipient()}</SupplementaryInformationGrp></IRS990PF>'))
    (tmp_path/"payee.xml").write_text(source(EIN, PAYEE, f'<IRS990ScheduleB>{contributor()}</IRS990ScheduleB>'))
    yield db, tmp_path, {"G1": {"input": item, "facts": {"candidates": {EIN: {}}}}}
    db.close()


def test_receipt_requires_both_sides_and_deduplicates(fixture, monkeypatch):
    db, root, audit = fixture
    audit["G2"] = audit["G1"]
    loaded = []
    load = documents._load
    def observed(*args):
        loaded.append(args[2])
        return load(*args)
    monkeypatch.setattr(documents, "_load", observed)
    result = documents.build_documents(*fixture)
    assert loaded.count(EIN) == 1
    assert set(result["G1"]) == {EIN}
    proof, = result["G1"][EIN]["receipts"]
    assert proof["grant_id"] == 721 and proof["donor_name_exact"] and proof["amount_exact"]
    message = documents.document_warning(result["G1"], EIN)
    assert "corroborate" in message and documents.document_warning({}, EIN) == ""
    assert all(s not in message for s in ("721", "Private Giving", "97834", "funder", EIN, DONOR))
    assert all(s not in json.dumps(result) for s in ("Private Giving", "97834"))
    assert all("SEARCH" in row[-1] for row in db.execute("EXPLAIN QUERY PLAN " + documents._YEAR_SQL, (EIN, 2022, 2024)))
    assert all("SEARCH" in row[-1] for row in db.execute("EXPLAIN QUERY PLAN " + documents._GRANT_SQL, (721,)))


@pytest.mark.parametrize("rows,legal,street", [
    (contributor("Other Corporation") + contributor(amount=234), PAYEE, "310 Main Street"),
    (contributor() * 2, PAYEE, "310 Main Street"),
    (contributor(), "Cornelia Hills Charitable Trust", "310 Main Street"),
    (contributor(), PAYEE, "310 Main Street Suite 2"),
])
def test_no_borrowing_amount_name_site_or_related_identity(fixture, rows, legal, street):
    _, root, _ = fixture
    (root/"payee.xml").write_text(source(EIN, legal, f'<IRS990ScheduleB>{rows}</IRS990ScheduleB>', street))
    assert not documents.build_documents(*fixture)["G1"][EIN]["receipts"]


@pytest.mark.parametrize("payment", [recipient(amount=1), recipient("Other Trust"), recipient()*2])
def test_original_grant_must_be_unique_and_agree(fixture, payment):
    _, root, _ = fixture
    (root/"funder.xml").write_text(source(DONOR, "Private Giving Corporation", f"<IRS990PF>{payment}</IRS990PF>"))
    assert not documents.build_documents(*fixture)["G1"][EIN]["receipts"]


def test_schedule_h_requires_a_named_licensed_facility(fixture):
    _, root, audit = fixture
    audit["G1"]["input"]["label"] = "HILLS HOSPITAL"
    for label, licensed, street, expected in [
        ("Hills Hospital", "X", "310 Main St NE", True),
        ("Hills Hospital", "", "310 Main St", False),
        ("Hills Hospital Foundation", "X", "310 Main St", False),
        ("Hills Hospital", "X", "310 Main St Suite 500", False),
    ]:
        sched = (f'<IRS990ScheduleH><HospitalFacilitiesGrp>{named("BusinessName", label)}'
                 f'{address(street=street)}<LicensedHospitalInd>{licensed}</LicensedHospitalInd>'
                 '</HospitalFacilitiesGrp></IRS990ScheduleH>')
        (root/"payee.xml").write_text(source(EIN, "Valley Medical Group", sched, "320 Other St"))
        result = documents.build_documents(*fixture)["G1"]
        assert bool(result[EIN]["facilities"]) == expected
        assert ("compass" in documents.document_warning(result, EIN)) == expected


def test_program_must_link_academic_parent_and_qualified_narrative(fixture):
    _, root, audit = fixture
    audit["G1"]["input"]["label"] = "UNIVERSITY OF EASTON VETERINARY SCHOOL"
    for legal, line, expected in [
        ("Trustees of the University of Easton", "Form 990, Part III", True),
        ("University of Easton Foundation", "Form 990, Part III", False),
        ("University of Easton", "Part VI", False),
        ("Weston University", "Part III", False),
    ]:
        sched = (f'<IRS990ScheduleO><SupplementalInformationDetail><FormAndLineReferenceDesc>{line}</FormAndLineReferenceDesc>'
                 '<ExplanationTxt>Our School of Veterinary Medicine trains students.</ExplanationTxt>'
                 '</SupplementalInformationDetail></IRS990ScheduleO>')
        (root/"payee.xml").write_text(source(EIN, legal, sched))
        result = documents.build_documents(*fixture)["G1"]
        assert bool(result[EIN]["programs"]) == expected
        assert ("unproven" in documents.document_warning(result, EIN)) == expected


def test_form_body_dba_belongs_only_to_the_filer(fixture):
    _, root, _ = fixture
    alias = named("DoingBusinessAsName", PAYEE)
    (root/"payee.xml").write_text(source(EIN, "Other Trust", f"<IRS990>{alias}</IRS990>"))
    result = documents.build_documents(*fixture)["G1"][EIN]
    assert result["aliases"] and result["historical_sites"]
    assert not result["receipts"]
    body = f"<IRS990><RelatedOrg>{alias}</RelatedOrg></IRS990><IRS990ScheduleR>{alias}</IRS990ScheduleR>"
    (root/"payee.xml").write_text(source(EIN, "Other Trust", body))
    assert not documents.build_documents(*fixture)["G1"][EIN]["aliases"]


def test_alias_and_former_names_scoped_to_filer(fixture):
    _, root, _ = fixture
    extra = named("DoingBusinessAsNm", PAYEE)
    (root/"payee.xml").write_text(source(EIN, "New Family Trust", f'<IRS990>{named("FormerName", PAYEE)}</IRS990>', extra=extra))
    hit = documents.build_documents(*fixture)["G1"][EIN]
    assert hit["aliases"] and hit["former_names"] and hit["historical_sites"]
    (root/"payee.xml").write_text(source(EIN, "Other Family Trust", f'<IRS990ScheduleR>{extra}{named("FormerName", PAYEE)}</IRS990ScheduleR>'))
    assert not documents.document_warning(documents.build_documents(*fixture)["G1"], EIN)


@pytest.mark.parametrize("ein,year", [(DONOR, 2023), (EIN, 2021)])
def test_unverified_identity_never_counted(fixture, ein, year):
    _, root, _ = fixture
    (root/"payee.xml").write_text(source(ein, PAYEE, "", year=year))
    hit = documents.build_documents(*fixture)["G1"][EIN]
    assert not hit["checked"] and hit["limited"] and not hit["historical_sites"]


def test_large_candidate_pool_is_bounded_and_prefers_independent_support(fixture):
    _, _, audit = fixture
    case = audit["G1"]
    case["input"]["eids"] = [str(351200000+i) for i in range(2000)] + [EIN]
    case["facts"]["candidates"][EIN]["donors"] = 2
    docs = documents.build_documents(*fixture)["G1"]
    assert len(docs) == documents.MAX_EINS and docs[EIN]["receipts"] and docs[EIN]["limited"]
