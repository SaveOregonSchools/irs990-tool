import sqlite3
from contextlib import closing

import pytest

from grant_dispatch_screen import private_text, review_hold
from grant_recipient_class import classify


def pay(name="Willow Center", **kw):
    return dict(name1=name, name2=None, donor_name="Other Trust", flags=[], **kw)


def group(*rows):
    return {"grants": list(rows)}


@pytest.mark.parametrize("row,category", [
    (pay(irc="501(c)(3)"), "domestic_nonprofit_candidate"),
    (pay("Friends of Light Public Schools", irc="501(c)(3)"), "domestic_nonprofit_candidate"),
    (pay("Jefferson School District"), "public_school"),
    (pay("City of Hope", irc="PC"), "domestic_nonprofit_candidate"),
    (pay("International School", country="US"), "unknown"),
    (pay("County of Hope"), "government"),
    (pay("Housing Group L.L.C.", irc="PC"), "business"),
    (pay("Local Inc"), "unknown"),
    (pay(other_fields={"IRCSectionCd": ["GOVT"]}), "government"),
    (pay(other_fields={"FoundationStatusOfRecipientTxt": ["PC", "I-INDIVIDUAL"]}), "individual"),
    (pay(other_fields={"RecipientFoundationStatus": "SO I"}), "unknown"),
    (pay("See Grants Attachment"), "aggregate"),
    (pay(country="CA"), "foreign"),
    (pay(other_fields={"ForeignAddress": ["unavailable"]}), "foreign"),
    (pay(other_fields={"PersonNm": ["withheld"]}), "individual"),
    (pay(filed_payee_source="no_named_payee"), "aggregate"),
])
def test_distinguishes_sources(row, category):
    result = classify(group(row))
    assert result["category"] == category
    if category not in ("unknown", "domestic_nonprofit_candidate"):
        assert result["hold"]


def test_person_conflict_overrides_organization_without_leaking_pii():
    rows = group(pay(irc="PC"), pay(reported="123456789", recipient_person_nm="Private Name"))
    result = classify(rows)
    assert result["category"] == "individual"
    assert set(result["signals"]) >= {"person", "nonprofit", "mixed_identifier"}
    assert "Private Name" not in str(result) and "123456789" not in str(result)
    assert classify(dict(group(pay()), flags=["named_person"]))["hold"]


def test_source_check_needs_no_answer_column():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("""CREATE TABLE grants(id INTEGER PRIMARY KEY,filing_id,filer_ein,
            filed_payee_source,recipient_person_nm,foreign_country_cd,foreign_address_line1_txt,
            foreign_city_nm,ircsection_desc,foreign_province_or_state_nm,foreign_postal_cd)""")
        db.execute("INSERT INTO grants VALUES(1,'x','a',NULL,'Private',NULL,NULL,NULL,NULL,NULL,NULL)")
        assert classify(group(pay(id=1, filing="x", donor="a")), db)["category"] == "individual"
        with pytest.raises(ValueError):
            classify(group(pay(id=1, filing="wrong", donor="a")), db)


def test_model_privacy():
    assert private_text({"warnings": ["(555) 555-0100"]})
    assert not private_text({"ein": "523456789"})
    original = dict(group(dict(pay(), name2="Special 54321")), flags=[])
    assert review_hold(original, {"candidates": []}) == "number_review"
