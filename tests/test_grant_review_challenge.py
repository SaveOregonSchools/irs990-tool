"""No live models, databases or source files are accessed by the challenge fixtures."""

from copy import deepcopy
from hashlib import sha256
import json
import sys
from types import SimpleNamespace

import pytest

import grant_review_challenge as challenge
from release_bundle import digest, load, write


A, B = "731652894", "574862193"
SITE = "OR97301|SALEM|14 MAIN ST"
RELEASE = {"logic": "fixture"}
SECRET = "PRIVATE_LOCAL_REFERENCE"


def vote(choice="C1", key="G7", confidence="high", reason="identity"):
    return dict(case_id=key, choice=choice, confidence=confidence, reason=reason)


def record(competing=True):
    labels = {A: "WILLOW SCHOOL", B: "WILLOW SCHOOL FOUNDATION"}
    eids = [A, B] if competing else [A]
    item = dict(name=labels[A], label=labels[A], place=SITE, display_place=SITE,
                eids=eids, target_donors=["713624956"], aliases={}, years=[2024],
                mismatch=False, noncanonical=False, crowded=False, ids=[6409132],
                signature_hash=SECRET)
    candidates = {e: dict(returns=[], reports=[], donors=0,
                          bmf=[dict(kind="bmf_name", name=labels[e], place=SITE)])
                  for e in eids}
    review = dict(expanded={}, documents={}, dates=dict(candidates={e: {"hold": False} for e in eids}))
    return dict(input=item, intake=dict(holds=[]), facts=dict(
        candidates=candidates, other_reports=[], nearby=[], review=review))


def present(row, key="G7"):
    return challenge.present(key, row["input"], row["facts"])


def test_risk_screens_only_actual_selections_and_preserves_all_reasons():
    clean = present(record(False))
    assert challenge.risk(clean, vote(), 999_999, rank={"lead": A}) == []
    assert challenge.risk(clean, vote(), 1_000_000) == ["amount"]
    assert challenge.risk(clean, vote(reason="ambiguous"), 1) == ["uncertain"]
    assert challenge.risk(clean, vote(), 1, rank={"lead": B}) == ["rank"]
    case = present(record())
    case["warnings"].append("Shared building")
    assert challenge.risk(case, vote(confidence="medium"), 1_000_001, rank={"lead": B}) == [
        "amount", "uncertain", "evidence", "competition", "rank"]
    assert challenge.risk(case, vote(""), 3_000_000, rank={"lead": B}) == []
    clean["candidates"][0]["site"] += " STE 400"
    assert challenge.risk(clean, vote(), 1) == ["evidence"]
    clean["candidates"][0].update(site=SITE, legal="")
    assert challenge.risk(clean, vote(), 1) == ["evidence"]


@pytest.mark.parametrize("amount", [-1, float("nan"), float("inf"), True, "5000"])
def test_invalid_amount_rejected(amount):
    with pytest.raises(ValueError, match="Invalid challenge amount"):
        challenge.risk(present(record()), vote(), amount)


@pytest.mark.parametrize("choice,outcome", [("C1", "agree_review"), ("C2", "disagree"), ("", "abstained")])
def test_even_matching_votes_are_review_only(choice, outcome):
    row = record()
    old = deepcopy(row)
    assert challenge.compare(present(row), vote(), vote(choice), row) == outcome
    assert row == old


@pytest.mark.parametrize("reason", ["grantor", "dated", "missing_legal"])
def test_agreement_cannot_clear_prior_identity_checks(reason):
    row = record()
    case = present(row)
    if reason == "grantor":
        row["input"]["target_donors"] = [A]
    elif reason == "dated":
        row["facts"]["review"]["dates"]["candidates"][A]["hold"] = True
    else:
        row["facts"]["candidates"][A]["bmf"] = []
    assert challenge.compare(case, vote(), vote(), row) == "ineligible"


def test_comparison_requires_a_primary_pick_and_valid_same_case_ballots():
    row = record()
    for left, right in [(vote(""), vote()), (None, vote()), (vote(), vote("C3")),
                        (vote(), vote(key="G99")), (vote(), None)]:
        with pytest.raises(ValueError):
            challenge.compare(present(row), left, right, row)


@pytest.fixture
def study(tmp_path, monkeypatch):
    root = tmp_path / "primary"
    dest = tmp_path / "independent"
    records = {"G7": record(), "G9": record(False)}
    cases = [present(row, k) for k, row in records.items()]
    votes = {"G7": vote(), "G9": vote("", key="G9")}
    originals = {"G7": dict(verified=True, amount=500, xml_amount=500, grants=[{"id": 6409132}])}
    bill = {"unreported_attempts": 0, "estimated_credits": .02}
    calls = []
    challenge.freeze(root, cases, records, RELEASE)
    write(root / "terra/plan.json", {"model": challenge.TERRA})

    def narrative(xml_root, row, original):
        assert row == records["G7"] and original == originals["G7"]
        calls.append("source")
        return ["The filed purpose names a school."]

    def scale(main, xml_root, row, original):
        assert row == records["G7"] and original == originals["G7"]
        calls.append("scale")
        return {A: ["Amount within reported scale."], B: ["Different grant period."]}

    def ballots(folder, results):
        if folder == root:
            return cases, votes, bill
        assert folder == dest and results == dest / "sol"
        return challenge.checked_cases(dest), {"G7": vote()}, bill

    def fake_trial(folder, results, model, **kwargs):
        assert folder == dest and results == dest / "sol" and model == challenge.SOL
        assert kwargs["stop_on_unknown"] and kwargs["budget"] == 1
        calls.append("trial")

    monkeypatch.setitem(sys.modules, "grant_review_role", SimpleNamespace(context=narrative))
    monkeypatch.setitem(sys.modules, "grant_review_scale", SimpleNamespace(context=scale))
    import grant_review_acceptance as acceptance
    monkeypatch.setattr(acceptance, "review_selection", lambda *a, **kw: {"needs_second": True})
    monkeypatch.setattr(challenge, "protected", lambda *_: "")
    monkeypatch.setattr(challenge, "decisions", ballots)
    monkeypatch.setattr(challenge, "trial", fake_trial)
    args = dest, root, None, None, None, None, originals, RELEASE
    return SimpleNamespace(args=args, root=root, dest=dest, records=records, cases=cases,
                           votes=votes, bill=bill, originals=originals, calls=calls)


def test_dated_name_variant_routes_even_without_initial_risk_flags(study, monkeypatch):
    import grant_review_acceptance as acceptance
    monkeypatch.setattr(challenge, "selective_reasons", lambda *args, **kw: [])
    monkeypatch.setattr(acceptance, "review_selection", lambda *a, **kw: {
        "needs_second": True, "challenge_reasons": ["dated_name_variant"]})
    receipt = challenge.prepare(*study.args)
    assert receipt["reasons"] == {"G7": ["dated_name_variant"]}
    assert [case["case_id"] for case in challenge.checked_cases(study.dest)] == ["G7"]


def test_independent_context_blind_to_primary_rank_and_vote(study):
    s = study
    receipt = challenge.prepare(*s.args, ranks={"G7": {"lead": B}})
    assert s.calls == ["source", "scale"]
    assert receipt["reasons"] == {"G7": ["competing_identity", "rank"]}
    assert receipt["votes"] == sha256(json.dumps(s.votes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert receipt["seal"] == digest(s.dest / "manifest.json")
    blind, = challenge.checked_cases(s.dest)
    assert blind["candidates"] == s.cases[0]["candidates"]
    assert blind["warnings"] == ["The filed purpose names a school.",
                                 "C1 — Amount within reported scale.", "C2 — Different grant period."]
    request, = challenge.requests([blind], challenge.SOL, policy=challenge.POLICY)
    assert request.prompt_sha256 == receipt["prompts"][0]
    payload = json.loads(request.prompt.split("\n<case-data>\n")[1].split("\n</case-data>")[0])
    assert payload == [blind]
    assert not any(x in json.dumps(payload) for x in
                   (SECRET, "6409132", "confidence", "choice", "competition", "rank", "G9"))
    assert load(s.root / "audit.json") == s.records
    rows, _ = challenge.execute(s.dest, s.root, budget=1)
    assert s.calls == ["source", "scale", "trial"]
    assert rows == {"G7": dict(first=A, second=A, outcome="agree_review")}
    assert load(s.dest / "comparison.json") == rows


@pytest.mark.parametrize("source", ["wrong_model", "wrong_release", "unknown_cost", "protected",
                                     "wrong_amount", "unverified", "missing_grant", "veto", "intake"])
def test_unexpected_or_protected_primary_stops_before_research(study, monkeypatch, source):
    s = study
    if source == "wrong_model":
        write(s.root / "terra/plan.json", {"model": challenge.SOL})
    elif source == "wrong_release":
        write(s.root / "manifest.json", {"release": {}})
    elif source == "unknown_cost":
        s.bill["unreported_attempts"] = 1
    elif source == "protected":
        monkeypatch.setattr(challenge, "protected", lambda *_: "prior_decision")
    elif source == "wrong_amount":
        s.originals["G7"]["amount"] += 1
    elif source == "unverified":
        s.originals["G7"]["verified"] = False
    elif source == "missing_grant":
        s.originals["G7"]["grants"] = []
    else:
        if source == "veto":
            s.records["G7"]["prior_veto"] = "competing_eins"
        else:
            s.records["G7"]["intake"]["holds"] = ["attachment"]
        write(s.root / "audit.json", s.records)
    with pytest.raises(ValueError):
        challenge.prepare(*s.args)
    assert not s.calls and not s.dest.exists()


@pytest.mark.parametrize("change", ["valid_pick", "confidence", "model", "manifest", "primary", "cost", "prompts"])
def test_replay_rejects_changes_before_any_second_model(study, change):
    s = study
    challenge.prepare(*s.args)
    if change == "valid_pick":
        s.votes["G7"] = vote("C2")
    elif change == "confidence":
        s.votes["G7"] = vote(confidence="low")
    elif change == "model":
        write(s.root / "terra/plan.json", {"model": challenge.SOL})
    elif change in ("manifest", "primary"):
        path = (s.dest if change == "manifest" else s.root) / "manifest.json"
        write(path, dict(load(path), release={"logic": "changed"}))
    elif change == "cost":
        s.bill["unreported_attempts"] = 1
    else:
        path = s.dest / "screen.json"
        write(path, dict(load(path), prompts=["altered"]))
    with pytest.raises(ValueError):
        challenge.execute(s.dest, s.root, budget=1)
    assert "trial" not in s.calls and not (s.dest / "comparison.json").exists()


def test_failed_evidence_self_or_hard_hold_never_spends_on_a_challenge(study, monkeypatch):
    import grant_review_acceptance as acceptance
    monkeypatch.setattr(acceptance, "review_selection", lambda *a, **kw: {"needs_second": False})
    assert challenge.prepare(*study.args) is None
    assert challenge.prepare(*study.args, holds={"G7": ["manual"]}, all_picks=True) is None
    study.records["G7"]["input"]["target_donors"] = [A]
    write(study.root / "audit.json", study.records)
    assert challenge.prepare(*study.args, all_picks=True) is None
    assert not study.calls and not study.dest.exists()


def test_selective_challenge_considers_real_competitors_not_result_count():
    r = record()
    other = r["facts"]["candidates"][B]
    other["bmf"][0].update(name="TOWN GARDENS")
    assert challenge.selective_reasons(present(r), vote(), r) == []
    other["returns"].append(dict(kind="returns_org_name", name="TOWN GARDENS", year=2024, place=SITE))
    assert challenge.selective_reasons(present(r), vote(), r) == ["competing_site"]
    r["facts"]["candidates"][A]["returns"] = [dict(other["returns"][0], name="WILLOW SCHOOL")]
    assert challenge.selective_reasons(present(r), vote(), r) == []
    other["bmf"][0].update(name="WILLOW SCHOOL", place="NY10001|NEW YORK|1 AVE")
    assert challenge.selective_reasons(present(r), vote(), r) == ["competing_identity"]
    r["input"]["target_donors"] = [B]
    assert challenge.selective_reasons(present(r), vote(), r) == []
    assert challenge.selective_reasons(present(r), vote(confidence="medium"), r) == ["uncertain"]


def test_abstentions_never_trigger_a_challenge_even_in_all_picks_mode(study):
    study.votes["G7"] = vote("")
    assert challenge.prepare(*study.args, all_picks=True) is None
    assert not study.calls and not study.dest.exists()
