from contextlib import closing
import sqlite3
from xml.etree import ElementTree as ET

import pytest

from grant_dispatch_screen import review_hold
from grant_field_release import open_review
from grant_field_stage import (
    FIELDS, VERSION, effective_signature, foreign_choice, prepare_payee, separate_street,
)
from grant_final_rules import intake
from rebuild_irs990_slim_clean import build_schema, ensure_schema_columns, extract_paid_grants


def test_foreign_second_line_migrates_once_without_overwriting_old_address():
    with closing(sqlite3.connect(":memory:")) as db:
        build_schema(db)
        db.execute("ALTER TABLE grants DROP COLUMN foreign_address_line2_txt")
        db.execute("INSERT INTO grants(filing_id,us_address_line2_txt) VALUES('f','Original line')")
        ensure_schema_columns(db)
        ensure_schema_columns(db)
        assert db.execute("SELECT us_address_line2_txt,foreign_address_line2_txt FROM grants").fetchone() == (
            "Original line", None)


def test_common_address_tags_respect_their_own_container():
    groups = ET.fromstring("""<Root xmlns="urn:irs"><RecipientTable>
      <RecipientForeignAddress><AddressLine1Txt>40 Queen St</AddressLine1Txt>
        <AddressLine2Txt>Unit 5</AddressLine2Txt><CityNm>Toronto</CityNm>
        <CountryCd>CA</CountryCd></RecipientForeignAddress>
      <USAddress><AddressLine1Txt>100 Pine St</AddressLine1Txt><CityNm>Seattle</CityNm></USAddress>
      <CashGrantAmt>100</CashGrantAmt></RecipientTable></Root>""")
    row, = extract_paid_grants(list(groups), dict(filing_id="r", ein="1", org_name="Donor"))
    assert row["foreign_address_line1_txt"] == "40 Queen St"
    assert row["foreign_address_line2_txt"] == "Unit 5"
    assert row["foreign_city_nm"] == "Toronto"
    assert row["foreign_country_cd"] == "CA"
    assert row["us_address_line1_txt"] == "100 Pine St"
    assert row["us_address_line2_txt"] is None and row["us_city_nm"] == "Seattle"


def test_sourced_migration_composes_with_routing_and_preserves_raw():
    raw = dict(foreign_country_cd="CA", us_address_line1_txt="C/O Trust",
               us_address_line2_txt="40 Queen St", us_city_nm="Toronto")
    row = prepare_payee(raw, verified_foreign=7, route_address=True)
    assert row["foreign_address_line1_txt"] == "40 Queen St" and row["address_routing"] == "C/O Trust"
    assert row["us_address_line1_txt"] is None and row["us_city_nm"] is None
    assert raw["us_city_nm"] == "Toronto" and raw["us_address_line1_txt"] == "C/O Trust"
    assert effective_signature(row) != effective_signature(dict(row, foreign_address_line2_txt="Unit 7"))
    with pytest.raises(ValueError):
        prepare_payee(row, verified_foreign=7)


def test_only_corroborated_person_and_routing_changes():
    raw = {"recipient_person_nm": "Town Arts"}
    assert prepare_payee(raw)["recipient_person_nm"] == "Town Arts"
    assert prepare_payee(raw, organization=True)["business_name_line1_txt"] == "Town Arts"
    with pytest.raises(ValueError):
        prepare_payee(dict(raw, business_name_line1_txt="X"), organization=True)
    row = dict(business_name_line1_txt="Town Arts", business_name_line2_txt="ATTN Finance")
    assert prepare_payee(row, route_name=True)["name_routing"] == "ATTN Finance"
    for second in ("Foundation", "Endowment Fund"):
        assert prepare_payee(dict(row, business_name_line2_txt=second), route_name=True)["name_routing"] is None
    same = dict.fromkeys(row, "Care Of Our Town")
    assert prepare_payee(same, route_name=True)["name_routing"] is None
    assert not separate_street("C/O Finance 14", "5 Main Street")
    assert not separate_street("ATTN 20 State St", "14 Main St")


def test_international_match_is_exclusive_and_never_dispatched():
    a, b, donor = "120000001", "120000002", "120000003"
    assert not foreign_choice(donor, a, owners_at_site=[])
    assert foreign_choice(donor, a, owners_at_site=[], confirmed_filed=True) == a
    assert not foreign_choice(donor, a, owners_at_site=[b])
    assert not foreign_choice(donor, "", owners_at_site=[a, b])
    assert not foreign_choice(donor, donor, owners_at_site=[donor])
    assert foreign_choice(donor, "", owners_at_site=[a]) == a
    grant = dict(name1="North Museum", reported=a, flags=[], donor_name="Trust")
    group = dict(grants=[grant, dict(grant, foreign_country_cd="CA")], flags=[])
    assert intake(group)[1]["reason"] == review_hold(group, {}) == "foreign_recipient"
    for flag in ("foreign_address_line2_txt", "RecipientForeignAddressGrp"):
        group["grants"][-1] = dict(grant, **{flag: "Suite"})
        assert review_hold(group, {}) == "foreign_recipient"


def test_sparse_read_does_not_reinstate_a_reopened_link(tmp_path):
    base, prior, raw, review = [tmp_path / f"{n}.db" for n in range(4)]
    for path, sql in [
        (base, """CREATE TABLE payment(id PRIMARY KEY,sig,yr,amount,recipient_ein);
            INSERT INTO payment VALUES(1,'a',2020,500,'120000001'),(2,'b',2021,400,'120000002');"""),
        (prior, """CREATE TABLE supervised_member(id PRIMARY KEY,chosen);
            INSERT INTO supervised_member VALUES(1,'120000003');"""),
        (raw, """CREATE TABLE grants(id PRIMARY KEY,recipient_ein,filed_payee_source,
            foreign_country_cd,foreign_address_line1_txt,foreign_city_nm,foreign_province_or_state_nm,
            foreign_postal_cd,us_city_nm);
            INSERT INTO grants VALUES(1,'120000001',NULL,'CA',NULL,NULL,NULL,NULL,'Toronto'),
            (2,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'Detroit');"""),
        (review, f"""CREATE TABLE metadata(version);
            INSERT INTO metadata VALUES('{VERSION}');
            CREATE TABLE effective(id PRIMARY KEY,sig,chosen,input_ein,reason,hold,applied,{','.join(FIELDS)});
            INSERT INTO effective(id,sig,chosen,input_ein,reason,hold,applied,foreign_city_nm)
            VALUES(1,'new','','120000001','unconfirmed',1,1,'Toronto');"""),
    ]:
        with closing(sqlite3.connect(path)) as d:
            d.executescript(sql)
    with closing(open_review(base, prior, raw, review)) as d:
        assert [tuple(x) for x in d.execute("SELECT id,recipient_ein FROM staged_payments ORDER BY id")] == [
            (1, ""), (2, "120000002")]
        row = d.execute("SELECT * FROM staged_grants WHERE id=1").fetchone()
        assert row["reported_recipient_ein"] == "120000001" and row["matched_recipient_ein"] == ""
        assert row["us_city_nm"] is None and row["foreign_city_nm"] == "Toronto"
        assert [r[0] for r in d.execute("SELECT id FROM domestic_match_inputs")] == [2]
        with pytest.raises(sqlite3.OperationalError):
            d.execute("DELETE FROM main.payment")
