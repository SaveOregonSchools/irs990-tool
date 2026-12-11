from contextlib import closing
from dataclasses import replace
import sqlite3

import pytest

import resolve_grant_recipients as old
from grant_evidence_keys import site
from grant_legacy_review_guard import legacy_hold, resolve_staged, site_eins_for_year
from grant_pilot_evidence import MAX_SITE

OWNER = "564321234"
RIVAL = "473219876"
DONOR = "491231234"
NAME = "RIVER VALLEY SCHOOL"
ADDRESS = ["17 Pine Street", "", "BEND", "OR", "97701"]
PLACE = site(*ADDRESS)


def source():
    return dict(id=23, year=2022, filing="T", canonical="T", verified=True, name1=NAME, name2="",
                reported="", donor=DONOR, address=ADDRESS, place=PLACE, flags=[], ordinal=3)


def decision():
    return dict(level="B", ein=OWNER, proof={"2022": dict(level="B", filings=["F"], donors=[54])})


def payment():
    return dict(grant_id=23, tax_year=2022, filing_id="T", grantor_ein=DONOR, grantor_name="PINE ESTATE",
                return_type="990", business_name_line1_txt=NAME, business_name_line2_txt="", recipient_ein="",
                recipient_state="OR", recipient_city="BEND", recipient_zip="97701",
                recipient_address1=ADDRESS[0], cash_grant_amt=350, non_cash_assistance_amt=None,
                purpose_of_grant_txt="Field trips")


def index(name=NAME, city="BEND", street=ADDRESS[0], zipcode="97701", state="OR"):
    idx = old.OrgIndex(enable_fuzzy=False)
    idx.add(old.OrgCandidate(OWNER, name, "", city, state, zipcode, street, 2022, "F",
                             old.normalize_name(name), old.normalize_address(street)))
    return idx


@pytest.fixture
def evidence():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""CREATE TABLE profile(place,ein,yr,kind,active);
                            CREATE INDEX profile_site ON profile(place) WHERE place<>'';""")
        db.execute("INSERT INTO profile VALUES(?,?,2022,'return',1)", (PLACE, OWNER))
        db.execute("PRAGMA query_only=ON")
        yield db


def stage(db, idx, **changes):
    opts = dict(original=source(), decision=decision(), evidence=db, protection="")
    return resolve_staged(payment(), idx, old.parse_args([]), **{**opts, **changes})


def test_same_name_in_another_city_or_state_cannot_win(evidence):
    for state, method in [("OR", "name_state_exact"), ("WA", "name_unique_national_exact")]:
        idx = index(city="LONGVIEW", state=state, street="540 Oak Road", zipcode="98632")
        before = old.resolve_with_options(payment(), idx, old.parse_args([]))
        assert before.match_method == method and before.resolved_ein == OWNER
        result = stage(evidence, idx)
        assert "location_conflict" in result.warning_flags
        assert result.match_status == "unresolved" and result.match_method == "none"
        assert not any((result.resolved_ein, result.resolved_filing_id, result.resolved_org_name,
                        result.resolved_city, result.resolved_state, result.resolved_zip, result.confidence))
        assert result.grant_id == before.grant_id and result.total_amount == before.total_amount
        assert old.resolve_with_options(payment(), idx, old.parse_args([])).resolved_ein == OWNER


def test_same_city_and_zip_do_not_make_different_streets_interchangeable(evidence):
    idx = index(street="220 Oak Road")
    assert old.resolve_with_options(payment(), idx, old.parse_args([])).match_method == "name_zip_exact"
    assert "location_conflict" in stage(evidence, idx).warning_flags
    address = ["17 Pine Street", "Suite 2", *ADDRESS[2:]]
    different = dict(source(), address=address, place=site(*address))
    assert "site_not_verified" in stage(evidence, index(), original=different).warning_flags
    moved = dict(source(), address=["19 Pine Street", *ADDRESS[1:]])
    moved["place"] = site(*moved["address"])
    assert "source_identity_changed" in stage(evidence, index(), original=moved).warning_flags


def test_school_cannot_be_replaced_with_its_foundation(evidence):
    idx = index(name=NAME + " FOUNDATION")
    assert old.resolve_with_options(payment(), idx, old.parse_args([])).match_method == "address_zip_unique"
    result = stage(evidence, idx)
    assert not result.resolved_ein and "name_or_role_conflict" in result.warning_flags


def test_exact_location_and_legal_name_still_need_independent_decision(evidence):
    idx = index()
    assert stage(evidence, idx).resolved_ein == OWNER
    registry = dict(level="C", ein=OWNER, proof={"2022": dict(level="C", donors=[12, 13], active_registry=True)})
    assert stage(evidence, idx, decision=registry).resolved_ein == OWNER
    for vote in (None, dict(decision(), level="D"), dict(decision(), ein=RIVAL), dict(decision(), proof={}),
                 dict(registry, proof={"2022": dict(level="C", donors=[12, 12], active_registry=True)}),
                 dict(decision(), proof={"2022": dict(level="B", filings=["T"], donors=[23])})):
        assert not stage(evidence, idx, decision=vote).resolved_ein


def test_skip_existing_records_before_resolving():
    for raw, reason in [(payment(), "prior_review"), (payment(), None), (dict(payment(), recipient_ein=RIVAL), ""),
                        (dict(payment(), final_match_source="filed_recipient_confirmed"), ""),
                        (dict(payment(), ai_resolved_ein=OWNER), "")]:
        assert resolve_staged(raw, None, None, original=source(), decision=None,
                              evidence=None, protection=reason) is None


def test_compare_effective_fields_and_source_identity():
    initial = old.resolve_with_options(payment(), index(), old.parse_args([]))
    gate = dict(decision=decision(), site_eins={OWNER})
    assert not legacy_hold(initial, source(), **gate)
    assert legacy_hold(initial, dict(source(), canonical="X"), **gate) == "source_identity_changed"
    assert legacy_hold(initial, dict(source(), reported=RIVAL), **gate) == "preserve_source"
    assert legacy_hold(dict(vars(initial), final_resolved_ein=""), source(), **gate) == "no_current_inference"
    assert legacy_hold(dict(vars(initial), final_match_source="ai_assisted"), source(), **gate) == "preserve_source"
    assert legacy_hold(replace(initial, resolved_ein=DONOR), source(), **gate) == "self_link"
    assert legacy_hold(initial, source(), decision=decision()) == "site_not_verified"
    assert legacy_hold(initial, source(), decision=decision(), site_eins={OWNER, RIVAL}) == "shared_site"


def test_bounded_site_lookup_includes_other_legal_occupants(evidence):
    evidence.execute("PRAGMA query_only=OFF")
    for identity in [(2017, "return", 1), (None, "bmf_sort_name", 1), (None, "bmf_name", 0)]:
        evidence.execute("INSERT INTO profile VALUES(?,?,?,?,?)", (PLACE, RIVAL, *identity))
    assert site_eins_for_year(evidence, source()) == {OWNER}
    evidence.execute("INSERT INTO profile VALUES(?,?,NULL,'bmf_name',1)", (PLACE, RIVAL))
    assert "shared_site" in stage(evidence, index()).warning_flags
    evidence.executemany("INSERT INTO profile VALUES(?,?,2021,'return',1)", [(PLACE, OWNER)] * MAX_SITE)
    assert site_eins_for_year(evidence, source()) is None
    assert not stage(evidence, index()).resolved_ein
