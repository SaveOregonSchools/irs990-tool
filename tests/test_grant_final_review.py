from unittest.mock import patch

import pytest

from grant_final_review import ai_route, model_result, verify_outgoing
from grant_final_rules import decision


def source():
    records = {e: dict(bmf=[dict(name="RIVER CENTER", place="XX", kind="bmf_name")],
                       returns=[], donors=0) for e in ("a", "b")}
    return dict(input=dict(label="RIVER CENTER", place="XX", eids=list(records), donors=[], target_donors=[]),
                facts=dict(candidates=records, review=dict(dates=dict(candidates={
                    v: dict(hold=False) for v in records})), corroboration=dict(
                        reports=dict(crowded=False, competing=False, verified={}, unverified=[]), filings={})))


def test_optional_threshold_and_evidence():
    row = source()
    original = {"amount": 1000}
    assert ai_route(row, original) == "ai_disabled"
    assert ai_route(row, original, enabled=True, minimum=1001) == "below_threshold"
    assert ai_route(row, original, enabled=True, minimum=1000) == "terra"
    for value in (-1, float("nan"), True):
        with pytest.raises(ValueError):
            ai_route(row, original, enabled=True, minimum=value)
    row["input"]["donors"] = ["a"]
    assert ai_route(row, original, enabled=True) == "single_weak_candidate"
    row["facts"]["corroboration"]["reports"]["verified"]["b"] = [{"donor": "c"}]
    assert ai_route(row, original, enabled=True) == "terra"
    row["facts"]["corroboration"]["reports"]["unverified"] = ["a"]
    assert ai_route(row, original, enabled=True) == "incomplete_or_competing_reports"


def test_never_promote_a_vote_or_override_holds():
    initial = decision("D", "pending")
    assert model_result(initial)["reason"] == "ai_abstained"
    for primary, second, reason in (("A", "B", "challenge_disagreed"), ("A", "", "challenge_abstained"),
                                    ("A", "A", "agreement_needs_source_review")):
        out = model_result(initial, primary=primary, challenged=True, second=second)
        assert out["reason"] == reason and not out["ein"]
    held = model_result(initial, primary="A", challenged=True, second="A", holds=["conflict"])
    assert held["level"] == "E" and not held["ein"]
    for args in (dict(primary="X", referral="Y"), dict(second="X"), dict(challenged=True)):
        with pytest.raises(ValueError):
            model_result(initial, **args)
    with pytest.raises(ValueError):
        model_result(decision("E", "protected"), primary="X")


def test_secondary_packet_cannot_add_personal_information():
    packet = dict(case_id="G1", warnings=["(555) 555-1234"])
    with patch("grant_final_review.present", return_value=packet), pytest.raises(ValueError):
        verify_outgoing([packet], {"G1": source()}, {"G1": {}}, {"G1": decision("D", "pending")})
