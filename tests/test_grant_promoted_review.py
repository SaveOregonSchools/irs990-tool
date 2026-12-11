import pytest

import grant_dispatch_screen as dispatch
import grant_final_review as review
import grant_review_supervision as supervised
from grant_final_rules import decision


@pytest.mark.parametrize("enabled,extra,source_route,outgoing_hold,expected", [
    (True, {}, "terra", "", "terra"),
    (False, {}, "terra", "", "ai_disabled"),
    (True, {"new_ein": "reported_site"}, "terra", "", "candidate_set_changed"),
    (True, {}, "competing_donors", "", "competing_donors"),
    (True, {}, "terra", "expanded_role", "expanded_role"),
])
def test_challenged_rules_ballot_has_the_same_admission_checks_as_terra(
        monkeypatch, enabled, extra, source_route, outgoing_hold, expected):
    place = "OR97301|SALEM|1 OAK ST"
    candidates = ["410807590", "237299793", "410917938", "416080063"]
    item = dict(name="Museum", label="MUSEUM", place=place, display_place=place, years=[2020],
                ids=[7], eids=candidates, donors=["411112222"], target_donors=["411112222"],
                noncanonical=False, mismatch=False)
    facts = dict(candidates={e: dict(bmf=[dict(kind="bmf_name", name="Museum", place=place)], donors=0, returns=[])
                             for e in candidates},
                 review=dict(dates=dict(candidates={e: dict(hold=False) for e in candidates})))
    record = dict(input=item, facts=facts, intake=dict(holds=[]))
    records = {"G1": record}
    originals = {"G1": dict(grants=[dict(id=7, verified=True)], amount=58000, xml_amount=58000, verified=True)}
    gate = dict(route="rules_review", lead=candidates[0], protection="")
    proof = dict(owner=candidates[0], challenge_reasons=["competing_recipient_role"])
    monkeypatch.setattr(review, "resolve", lambda *a, **kw: ("organization", decision("D", "needs_adjudication", proof=proof)))
    observed = []

    def discover(evidence, packet, names, *, proof):
        assert packet is item and names == "names" and proof == {}
        observed.append("discovery")
        return extra

    def supplement(evidence, main, root, row, original, pointers, ranking):
        assert row is record and original is originals["G1"] and ranking["order"] == candidates
        observed.append("evidence")
        return dict(reports=dict(verified={}, crowded=False, competing=False, unverified=[]), filings={}), source_route

    def present(key, packet, outgoing_facts):
        assert key == "G1" and packet is item and "corroboration" in outgoing_facts and "owner" not in outgoing_facts
        observed.append("outgoing")
        return {"case_id": key}

    monkeypatch.setattr(supervised, "discover", discover)
    monkeypatch.setattr(supervised, "supplement", supplement)
    monkeypatch.setattr(dispatch, "present", present)
    monkeypatch.setattr(dispatch, "review_hold", lambda *a: outgoing_hold)
    decisions, gates = review.route_all(None, None, None, records, originals, {"G1": gate}, {},
                                       names="names", ranks={"G1": {"order": candidates}},
                                       enabled=enabled, minimum=50000)
    result = decisions["G1"]
    assert (result["proof"], result["ein"], gates["G1"]["route"]) == (proof, "", expected)
    assert gate["route"] == "rules_review" and item["eids"] == candidates
    assert ("evidence" in observed) == (not extra)
    assert ("outgoing" in observed) == (not extra and source_route == "terra")
    if expected in ("terra", "ai_disabled"):
        assert review.ai_route(records["G1"], originals["G1"], enabled=True, minimum=50000) == "terra"
