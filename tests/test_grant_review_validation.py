from copy import deepcopy

import pytest

import grant_review_validation as stage
import grant_review_research as research


def record():
    return dict(input=dict(rebuilt=True, ids=[1], excluded_ids=[1], filings=["F1"], donors=["932275548"],
                           eids=["932275549"], name="Larch County Library", noncanonical=0,
                           mismatch=False, display_place="OR97005|BEAVERTON|1 MAIN ST"),
                facts=dict(candidates={"932275549": {"reports": []}}))


def test_masked_safety_and_quarantine(monkeypatch):
    masked = record()
    monkeypatch.setattr(stage, "sweep", lambda *args: ({}, {}))
    monkeypatch.setattr(stage, "assess_ranks", lambda *args: {})
    assert not stage.exclude(masked)
    assert stage.evaluate(None, None, None, None, {"G1": masked}, None, {})["checks"] == {}
    masked["input"]["excluded_ids"] = []
    with pytest.raises(ValueError):
        stage.evaluate(None, None, None, None, {"G1": masked}, None, {})
    masked["input"]["name"] = "SEE ATTACHED STATEMENT 1"
    assert stage.exclude(masked)
    masked["input"]["name"] = "SCHOOL EIN 93-2275549"
    assert stage.exclude(masked) == "embedded_number"


def test_sweep_retains_each_lead_once_and_excludes_donor(monkeypatch):
    item = dict(record()["input"], target_donors=["932275547"])
    monkeypatch.setattr(research, "lookup", lambda *a: [{"ein": e} for e in (
        "932275548", "932275549", "932275547", "932275550")])
    rows, new = research.sweep(None, item, None)
    assert list(rows) == list(research.ACTIONS)
    assert new == {"932275550": "research_name"}


def test_reassessment_only_for_changed_and_never_clears_a_hold(monkeypatch):
    records = {k: dict(record(), intake={"holds": []}) for k in ("G1", "G2", "G3")}
    gates = {k: dict(route=route, protection="", lead="") for k, route in zip(
        records, ["terra", "protected", "no_eligible_identity"])}
    orig = dict.fromkeys(records)
    monkeypatch.setattr(stage, "sweep", lambda *a: ({}, {"932275550": "research_name"}))
    monkeypatch.setattr(stage, "assess_ranks", lambda *a: {})
    monkeypatch.setattr(stage, "verify_documents", lambda *a: None)
    monkeypatch.setattr(stage, "confirm_headers", lambda *a: {})
    monkeypatch.setattr(stage, "assess", lambda *a: {"G1": {"route": "period_review"},
                                                     "G3": {"route": "terra"}})

    def refresh(_, __, base, sources, **kwargs):
        assert set(base) == set(sources) == {"G1", "G3"}
        result = deepcopy(base)
        for row in result.values():
            row["input"]["eids"].append("932275550")
            row["facts"]["candidates"]["932275550"] = {"reports": []}
        return result

    monkeypatch.setattr(stage, "refresh", refresh)
    result = stage.evaluate(None, None, None, None, records, None, {}, originals=orig, checks=gates)
    assert [v["route"] for v in result["checks"].values()] == [
        "period_review", "protected", "no_eligible_identity"]
    assert len(records["G1"]["input"]["eids"]) == 1
    assert gates["G1"]["route"] == "terra"
    with pytest.raises(ValueError):
        stage.evaluate(None, None, None, None, records, None, {}, originals={}, checks=gates)
