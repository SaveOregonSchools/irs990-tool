import pytest

import grant_review_supervision as stage
from grant_review_guide import instructions


def record():
    all_eins = ["501234567", "501234568", "501234569"]
    facts = {e: dict(bmf=[{"kind": "bmf_name"}] if n else [], returns=[])
             for n, e in enumerate(all_eins)}
    dates = {e: {"hold": False} for e in all_eins}
    return dict(input=dict(eids=all_eins, years=[2015, 2024], donors=["501234569"],
                           target_donors=["501234569"]),
                facts=dict(candidates=facts, review=dict(dates=dict(candidates=dates))))


def setup(monkeypatch, reports):
    monkeypatch.setattr(stage, "corroborate", lambda *a: dict(
        verified=reports, competing=len(reports) > 1, crowded=False))
    monkeypatch.setattr(stage, "footprint", lambda *a: {e: [] for e in a[-1]})
    monkeypatch.setattr(stage, "screen", lambda *a: dict(holds=[]))


def apply(row):
    return stage.supplement(None, None, None, row, None, {}, {"order": row["input"]["eids"]})


def test_unknown_legal_identity_not_redirected_to_a_nearby_name(monkeypatch):
    setup(monkeypatch, {"501234567": [{"year": 2024}]})
    assert apply(record())[1] == "outside_reports_only"


def test_time_gap_is_visible_and_not_referred(monkeypatch):
    setup(monkeypatch, {"501234568": [{"year": 2024, "kind": "exact", "donor": e, "id": 321,
                                      "filing": "private"} for e in ("123456789", "203456789")]})
    row = record()
    context, route = apply(row)
    assert route == "terra"
    assert set(context["filings"]) == {"501234568"}
    row["facts"]["corroboration"] = context
    msgs = " ".join(stage.public(context, [{"id": "C2", "ein": "501234568"}]))
    assert "2015" in msgs and "2024" in msgs and "C2" in msgs
    assert not any(t in msgs for t in ("123456789", "private", "321"))
    assert not stage.follow_up({"G1": row}, {"G1": {"choice": ""}})
    context["period_gaps"] = {}
    assert stage.follow_up({"G1": row}, {"G1": {"choice": ""}}) == ["G1"]
    assert not stage.follow_up({"G1": row}, {"G1": {"choice": "C2"}})


def test_competing_sites_and_sponsor_conflicts(monkeypatch):
    setup(monkeypatch, {"501234567": [{"year": 2024}], "501234568": [{"year": 2024}]})
    assert apply(record())[1] == "competing_donors"
    monkeypatch.setattr(stage, "screen", lambda *a: dict(holds=["daf_sponsor_conflict"]))
    assert apply(record())[1] == "source_conflict"


def test_keeps_prior_holds_and_requires_correct_membership(monkeypatch):
    monkeypatch.setattr(stage, "assess_ranks", lambda *args: {})
    result = stage.prepare(None, None, None, None, {"G": record()}, {"G": {}},
                           {"G": {"route": "protected"}}, None, {})
    assert result["routes"] == {"protected": 1}
    with pytest.raises(ValueError):
        stage.prepare(None, None, None, None, {"G": record()}, {}, {}, None, {})


def test_versioned_policy_and_unchanged_original():
    assert "entire payment group" in instructions("review-v3", "")
    assert instructions("review-v2", "") != instructions("review-v3", "")
    assert instructions("original", "v1") == "v1"
