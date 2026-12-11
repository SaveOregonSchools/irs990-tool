from copy import deepcopy

import pytest

import grant_dispatch_screen as admission
from grant_review_stage import check_choice
from grant_review_supervision import follow_up


def row():
    grant = dict(id=1, verified=True, name1="Town Arts", name2=None, donor_name="Local Fund", flags=[])
    original = dict(grants=[grant], flags=[], verified=True, amount=1, xml_amount=1)
    context = dict(reports=dict(verified={}, competing=False, crowded=False),
                   filings={"A": []}, conflicts={}, period_gaps={})
    facts = dict(corroboration=context, candidates={"A": dict(bmf=[dict(kind="bmf_name")], returns=[])},
                 review=dict(dates=dict(candidates={"A": {"hold": False}})))
    record = dict(input=dict(ids=[1], eids=["A"], donors=[], target_donors=[], label="TOWN ARTS"),
                  facts=facts, intake=dict(holds=[]))
    gate = dict(route="terra", protection="", lead="")
    return record, original, gate


@pytest.mark.parametrize("text", [
    "See Grants Attachment", "ATTACHMENT A", "Statement Attacment 4", "Various Scholarships",
    "Community Matching Gifts to CollegesUniversities via Portal", "Scholarship account #1234",
    "Contact admin@example.org", "Clearing reference #123", "Fund (223456)",
])
def test_original_lines_can_veto_a_clean_display_name(text):
    _, original, _ = row()
    original["grants"].append(dict(original["grants"][0], id=2, name1=text))
    assert admission.review_hold(original, {"candidates": []})


def test_private_packet_or_mixed_roles_held():
    _, original, _ = row()
    packet = dict(candidates=[dict(ein="123456789", legal="Arts", site="01234")])
    assert not admission.review_hold(original, packet)
    packet["candidates"][0]["alias"] = ["Arts 1234567"]
    assert admission.review_hold(original, packet) == "number_review"
    original["grants"][0]["flags"] = ["acting_for_another"]
    assert admission.review_hold(original, {"candidates": []}) == "acting_for_another"


def test_membership_and_prior_holds(monkeypatch):
    record, original, gate = row()
    monkeypatch.setattr(admission, "present", lambda *args: {"candidates": []})

    def route():
        return admission.screen({"k": record}, {"k": original}, {"k": gate})["k"]["route"]

    assert route() == "terra"
    untouched = deepcopy(gate)
    record["facts"]["corroboration"]["reports"]["verified"]["A"] = [
        dict(kind="expanded", label="TOWN ARTS FOUNDATION")]
    assert route() == "expanded_role" and gate == untouched
    record["input"]["ids"] = [2]
    with pytest.raises(ValueError):
        route()
    gate["route"] = "protected"
    assert route() == "protected"


def test_optional_donor_time_gaps_do_not_block_a_choice():
    record, _, _ = row()
    record["facts"]["corroboration"]["period_gaps"] = {"A": [2015, 2019]}
    assert check_choice(record, "A") == "source_review"


@pytest.mark.parametrize("issue,expected", [
    ("conflicts", "source_conflict"), ("filings", "period_review")])
def test_source_veto_survives_selection_and_follow_up(monkeypatch, issue, expected):
    record, original, gate = row()
    context = record["facts"]["corroboration"]
    context["reports"]["verified"]["A"] = [{"kind": "exact"}] * 2
    context[issue]["A"] = [{"kind": "formed_later"}]
    assert check_choice(record, "A") == expected
    assert not follow_up({"k": record}, {"k": {"choice": ""}})
    monkeypatch.setattr(admission, "present", lambda *args: {"candidates": []})
    result = admission.screen({"k": record}, {"k": original}, {"k": gate})
    assert result["k"]["route"] == "no_clear_period_or_role"
