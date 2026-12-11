"""Small source-backed fixtures for supervised recipient identity review."""
import sqlite3
from xml.etree import ElementTree as ET

import pytest

import grant_review_identity as identity


OWNER, RIVAL, GRANTOR = "237784515", "240968512", "593651841"
SITE = "OR97205|PORTLAND|810 PINE ST"
PAYEE = "LEWIS ENVIRONMENTAL RESEARCH INSTITUTE"


@pytest.fixture
def db():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE returns(filing_id TEXT PRIMARY KEY, source_file, ein, tax_year);
        CREATE TABLE canonical_by_ein_year(filing_id,ein,tax_year,PRIMARY KEY(ein,tax_year));
        CREATE TABLE profile(k INTEGER PRIMARY KEY, place, label, ein, yr, kind, ref, active);
        CREATE INDEX profile_site ON profile(place,label,ein,yr) WHERE place<>'';
        CREATE INDEX profile_area ON profile(substr(place,1,7),label,ein) WHERE place<>'';
    """)
    yield db
    db.close()


def bmf(db, owner, title, address, active=1):
    db.execute("INSERT INTO profile(place,label,ein,kind,ref,active) VALUES (?,?,?,'bmf_name',?,?)",
               (address, identity.name_key(title), owner, "BMF" + owner, active))
    return dict(bmf=[dict(kind="bmf_name", name=title, place=address, status="01")], returns=[])


def source(tmp_path, db, ein, title, *, alias="", first="", year=2025, street="810 Pine Street"):
    fid = str(year) + ein + "_public"
    doc = ET.Element("Return")
    header = ET.SubElement(doc, "ReturnHeader")
    ET.SubElement(header, "TaxYr").text = str(year)
    filer = ET.SubElement(header, "Filer")
    ET.SubElement(filer, "EIN").text = ein
    ET.SubElement(ET.SubElement(filer, "BusinessName"), "BusinessNameLine1Txt").text = title
    address = ET.SubElement(filer, "USAddress")
    for field, val in (("AddressLine1Txt", street), ("CityNm", "PORTLAND"),
                       ("StateAbbreviationCd", "OR"), ("ZIPCd", "97205")):
        ET.SubElement(address, field).text = val
    form = ET.SubElement(ET.SubElement(doc, "ReturnData"), "IRS990")
    if alias:
        ET.SubElement(ET.SubElement(form, "DoingBusinessAsName"), "BusinessNameLine1Txt").text = alias
    src = tmp_path / (fid + ".xml")
    src.write_bytes(ET.tostring(doc))
    db.execute("insert into returns values(?,?,?,?)", (fid, str(src), ein, year))
    db.execute("insert into canonical_by_ein_year values(?,?,?)", (fid, ein, year))
    db.execute("insert into profile(place,label,ein,yr,kind,ref,active) values(?,?,?,?,'return',?,1)",
               (SITE, first or identity.name_key(title), ein, year, fid))
    return fid


def run(db, root, choices, payee=PAYEE, place=SITE, *, owner=OWNER, witness=None):
    item = dict(place=place, label=identity.name_key(payee), eids=list(choices), years=[2016, 2018],
                donors=[GRANTOR], target_donors=[GRANTOR], filings=["grantor-2016"], ids=[5])
    return identity.evaluate(db, db, root, item, owner, {"facts": {"candidates": choices}},
                             verified_reports=witness)


def test_one_register_record_and_missing_suite(db, tmp_path):
    selected = bmf(db, OWNER, PAYEE, SITE + " STE 520")
    actual = run(db, tmp_path, {OWNER: selected})
    assert actual["passed"] and actual["challenge_reasons"] == [] and actual["filings"] == []
    assert actual["grounds"][0]["location"] == "missing_unit"


def test_indexed_inactive_and_unverified_register_input(db, tmp_path):
    selected = bmf(db, OWNER, PAYEE, SITE, active=0)
    assert not run(db, tmp_path, {OWNER: selected})["passed"]
    db.execute("update profile set active=1,label='SOMEONE ELSE'")
    assert not run(db, tmp_path, {OWNER: selected})["passed"]


def test_later_canonical_dba_is_valid_for_earlier_grants(db, tmp_path):
    fid = source(tmp_path, db, OWNER, "Grey Owl Services", alias=PAYEE, year=2023)
    selected = dict(bmf=[], returns=[])
    outcome = run(db, tmp_path, {OWNER: selected})
    assert outcome["passed"] and outcome["filings"] == [fid]
    assert outcome["grounds"][0]["name"] == PAYEE
    assert run(db, tmp_path, {OWNER: selected}, "Grey Owl Services DBA " + PAYEE)["passed"]


def test_mislabeled_school_parent_organization_and_competing_pta(db, tmp_path):
    parent = bmf(db, OWNER, "Museum School Parent Teacher Organization", SITE)
    bmf(db, RIVAL, "Museum School Foundation", SITE)
    assert run(db, tmp_path, {OWNER: parent}, "Musuem School PTA")["passed"]
    bmf(db, "428741621", "Museum School Parent Teacher Association", SITE)
    outcome = run(db, tmp_path, {OWNER: parent}, "Musuem School PTA")
    assert not outcome["passed"] and outcome["rivals"] == ["428741621"]


def test_club_and_its_charity_at_historical_payment_site(db, tmp_path):
    selected = bmf(db, OWNER, "RIVER CLUB OF PORTLAND", SITE)
    alternate = bmf(db, RIVAL, "PORTLAND RIVER CHARITIES", SITE)
    selected["bmf"][0]["subsection"] = "04"
    alternate["bmf"][0]["subsection"] = "03"
    source(tmp_path, db, OWNER, "River Club of Portland", year=2016)
    source(tmp_path, db, RIVAL, "Portland River Charities", year=2016)
    choices = {OWNER: selected, RIVAL: alternate}
    club = run(db, tmp_path, choices, "River Club of Portland")
    assert not club["passed"] and "charitable_affiliate_same_site" in club["issues"]
    charity = run(db, tmp_path, choices, "Portland River Charities", owner=RIVAL)
    assert charity["passed"] and not charity["challenge_reasons"]


def test_no_wrong_state_or_distinct_unit_match(db, tmp_path):
    selected = bmf(db, OWNER, PAYEE, SITE.replace("OR97205", "ME04101"))
    assert not run(db, tmp_path, {OWNER: selected})["passed"]
    selected = bmf(db, OWNER, PAYEE, SITE + " STE 8")
    assert not run(db, tmp_path, {OWNER: selected}, place=SITE + " STE 7")["passed"]
    alternate = bmf(db, RIVAL, PAYEE, SITE + " STE 9")
    selected = bmf(db, OWNER, PAYEE, SITE)
    a = run(db, tmp_path, {OWNER: selected, RIVAL: alternate}, place=SITE + " STE 7")
    assert a["passed"] and a["challenge_reasons"] and a["rivals"] == [RIVAL]


def test_competing_unlisted_dba_and_distinct_legal_role(db, tmp_path):
    selected = bmf(db, OWNER, PAYEE, SITE)
    source(tmp_path, db, RIVAL, "JOHNSTON CAMPUS GROUP", alias=PAYEE)
    a = run(db, tmp_path, {OWNER: selected})
    assert not a["passed"] and a["rivals"] == [RIVAL]


def test_recheck_truncated_return_title_before_holding(db, tmp_path):
    select = bmf(db, OWNER, "Grey Owl Health Foundation", SITE)
    source(tmp_path, db, RIVAL, "Grey Owl Community Services", first="GREY OWL HEALTH FOUNDATION")
    a = run(db, tmp_path, {OWNER: select}, "Grey Owl Health Foundation")
    assert a["passed"] and not a["rivals"]


def test_short_geographic_name_can_bind_a_verified_street(db, tmp_path):
    selected = bmf(db, OWNER, "YWCA RICHMOND", SITE)
    a = run(db, tmp_path, {OWNER: selected}, "YWCA OF RICHMOND")
    assert a["passed"] and a["grounds"][0]["relation"] == "connecting_word"


def test_verified_donor_can_support_an_address_change(db, tmp_path):
    selected = bmf(db, OWNER, "KTRE ARTS", SITE.replace("97205|PORTLAND","97401|EUGENE"))
    witness = [dict(id=77, year=2011, label="KTRE ARTS")]
    a = run(db, tmp_path, {OWNER: selected}, "KTRE ARTS", witness=witness)
    assert a["passed"] and a["reports"] == [77]
    assert a["grounds"][0]["kind"] == "reported_by_grantmaker"
    assert not run(db, tmp_path, {OWNER: selected}, "KTRE ARTS")["passed"]


def test_donor_link_and_concrete_roles(db, tmp_path):
    donor = bmf(db, GRANTOR, PAYEE, SITE)
    assert not run(db, tmp_path, {GRANTOR: donor}, owner=GRANTOR)["passed"]
    recipient = bmf(db, OWNER, "BROADTOWN UNIVERSITY FOUNDATION", SITE)
    assert not run(db, tmp_path, {OWNER: recipient}, "BROADTOWN UNIVERSITY")["passed"]
    rival = bmf(db, RIVAL, "BROADTOWN UNIVERSITY", SITE)
    a = run(db, tmp_path, {OWNER: recipient, RIVAL: rival}, "BROADTOWN UNIVERSITY FOUNDATION")
    assert a["passed"] and not a["challenge_reasons"]
