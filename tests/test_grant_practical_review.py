"""Regression coverage for the practical staging adjudication entry points."""
import pytest

import grant_review_acceptance as acceptance
import grant_review_identity as identity
from grant_final_review import ai_route


def test_vote_handling_uses_concrete_competition(monkeypatch, tmp_path):
    chosen, donor = "823456789", "732314567"
    item = dict(ids=[1], filings=["grant"], target_donors=[donor], donors=[donor], eids=[chosen])
    record = dict(input=item, intake={"holds": []}, facts={})
    original = dict(verified=True, amount=20, xml_amount=20, grants=[dict(id=1, donor=donor)])
    case = dict(case_id="G1", candidates=[dict(id="C1", ein=chosen)])
    ballot = dict(case_id="G1", choice="C1", confidence="medium", reason="identity")
    monkeypatch.setattr(acceptance, "present", lambda *args: case)
    monkeypatch.setattr(acceptance, "check_choice", lambda *args: "source_review")
    monkeypatch.setattr(acceptance, "check_proposal", lambda *args: {"holds": ["shared_site_related_identity"]})
    finding = dict(passed=True, issues=[], grounds=[{"kind": "bmf_name"}], challenge_reasons=[])
    monkeypatch.setattr(identity, "evaluate", lambda *args, **kw: finding)
    def review(**kwargs):
        return acceptance.review_selection(None, None, None, tmp_path, record, original, case, ballot, **kwargs)

    assert review()["passed"] and review(second="")["passed"]
    assert "conflicting_votes" in review(second="523764321")["issues"]
    assert "manual" in review(holds=["manual"])["issues"]
    finding["challenge_reasons"] = ["competing_recipient_role"]
    assert review()["needs_second"]
    assert not review(second="")["passed"] and not review(second="")["needs_second"]
    assert review(second=chosen)["passed"]
    finding.update(passed=False, issues=["competing_recipient_identity"])
    assert not review(second=chosen)["passed"]
    assert not review()["needs_second"]
    with pytest.raises(ValueError):
        review(policy="unknown")


def test_sole_candidate_with_matching_registered_name_and_zip_can_reach_terra():
    owner = "823456789"
    entry = dict(kind="bmf_name", name="PORTLAND WILDLIFE TRUST", place="OR97210|PORTLAND|12 OAK ST")
    item = dict(label=entry["name"], place="OR97210|PORTLAND|50 OAK ST", eids=[owner],
                donors=[], target_donors=[])
    facts = dict(candidates={owner: dict(bmf=[entry], returns=[], donors=0)},
                 review=dict(dates=dict(candidates={owner: {"hold": False}})),
                 corroboration=dict(reports=dict(crowded=False, competing=False, verified={}, unverified=[]),
                                    filings={}))
    assert ai_route(dict(input=item, facts=facts), {"amount": 200000}, enabled=True, minimum=100000) == "terra"
    entry["place"] = "ME04101|PORTLAND|50 OAK ST"
    assert ai_route(dict(input=item, facts=facts), {"amount": 200000}, enabled=True) == "single_weak_candidate"
