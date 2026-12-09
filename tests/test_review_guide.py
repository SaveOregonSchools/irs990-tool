"""Fixture-only policy sealing, offline replay and compatibility checks."""

from hashlib import sha256
from types import SimpleNamespace
import json
import sqlite3

import pytest

import grant_pilot_packets as packets
import grant_pilot_run as run
import grant_pilot_transport as transport
import grant_review_guide as guide
from grant_review_trial import plan
from release_bundle import load, write
from review_grant_pilot import decisions


# The pre-versioned pilot signed this exact original instruction text.
ORIGINAL_HASH = "37999da97557b783352739b016476ffc8e8eac4e1ed6dde92e64008e9a0fef07"


def sample(empty=False):
    place = "OR97301|SALEM|114 MAIN ST"
    candidates = {} if empty else {"451823476": dict(
        bmf=[dict(kind="bmf_name", name="WILLOW SCHOOL", place=place)],
        returns=[], reports=[], donors=0)}
    return dict(input=dict(name="WILLOW SCHOOL", label="WILLOW SCHOOL", place=place,
                           display_place=place, years=[2023], eids=list(candidates), aliases={},
                           mismatch=False, crowded=False, noncanonical=False, target_donors=["730892401"],
                           reported_ein="PRIVATE_REFERENCE"),
                facts=dict(candidates=candidates, other_reports=[], nearby=[]))


def sealed(folder, **options):
    audit = {"G7": sample(), "G9": sample(empty=True)}
    cases = [packets.present(k, x["input"], x["facts"]) for k, x in audit.items()]
    return packets.freeze(folder, cases, audit, {}, **options)


def test_original_manifest_and_prompt_stay_byte_compatible(tmp_path):
    old, explicit, new = (tmp_path / k for k in ("old", "explicit", "v2"))
    seal = sealed(old)
    assert seal == sealed(explicit, policy="original")
    assert "policy" not in seal and seal["prompt"] == ORIGINAL_HASH
    assert (old / "manifest.json").read_bytes() == (explicit / "manifest.json").read_bytes()
    updated = sealed(new, policy="review-v2")
    assert updated["policy"] == "review-v2"
    assert updated["prompt"] == sha256(guide.GUIDE.encode()).hexdigest() != ORIGINAL_HASH
    assert updated["cases"] == seal["cases"] and updated["audit"] == seal["audit"]
    cases = run.checked_cases(old)
    assert cases == run.checked_cases(new)
    for model in (transport.NEMOTRON, transport.TERRA, transport.SOL):
        original, = run.requests(cases, model)
        current, = run.requests(cases, model, policy="review-v2")
        assert original.prompt == transport.prepare(model, cases[:1], packets.PROMPT,
                                                    num_ctx=original.num_ctx).prompt
        assert current.prompt == guide.GUIDE + original.prompt[len(packets.PROMPT):]
        assert "PRIVATE_REFERENCE" not in current.prompt
        assert current.case_ids == ("G7",) and current.prompt_sha256 != original.prompt_sha256


@pytest.mark.parametrize("policy", [None, "", "nonexistent-policy", "REVIEW-V2"])
def test_unknown_policy_never_falls_back_to_original(tmp_path, policy):
    with pytest.raises(ValueError, match="Unknown adjudication policy"):
        sealed(tmp_path, policy=policy)
    assert not (tmp_path / "manifest.json").exists()


def test_policy_removal_substitution_and_changed_text_fail_closed(tmp_path, monkeypatch):
    original = sealed(tmp_path, policy="review-v2")
    for override in ({"policy": "original"}, {"prompt": ORIGINAL_HASH}, {}):
        manifest = dict(original, **override)
        if not override:
            del manifest["policy"]
        write(tmp_path / "manifest.json", manifest)
        with pytest.raises(ValueError, match="Changed decision policy"):
            run.checked_cases(tmp_path)
    write(tmp_path / "manifest.json", original)
    monkeypatch.setattr(guide, "GUIDE", guide.GUIDE + " ")
    with pytest.raises(ValueError, match="Changed decision policy"):
        run.checked_cases(tmp_path)


@pytest.mark.parametrize("policy", ["original", "review-v2"])
def test_local_replay_checks_policy_prompt_and_exact_vote_set(tmp_path, monkeypatch, policy):
    root, dest = tmp_path / "input", tmp_path / "local"
    sealed(root, policy=policy)
    sent = []

    def fake(request, **kwargs):
        sent.append(request)
        return dict(results=[dict(case_id="G7", choice="", confidence="low", reason="insufficient")],
                    usage=dict(input_tokens=101, output_tokens=20, cached_input_tokens=0),
                    elapsed_seconds=.1)

    monkeypatch.setattr(transport, "invoke", fake)
    monkeypatch.setattr(run.shutil, "disk_usage", lambda _: SimpleNamespace(free=300 * 2**30))
    opts = dict(workers=1, budget=0, ollama_url="http://localhost:11434/api/chat")
    run.trial(root, dest, transport.NEMOTRON, **opts)
    request, = sent
    assert request.prompt.startswith(guide.instructions(policy, packets.PROMPT) + "\n")
    cases, votes, _ = decisions(root, dest)
    assert len(cases) == 2 and set(votes) == {"G7"} and votes["G7"]["choice"] == ""
    assert load(dest / "plan.json")["empty"] == ["G9"]
    other = "original" if policy == "review-v2" else "review-v2"
    sealed(tmp_path / "different", policy=other)
    with pytest.raises(ValueError, match="Different pilot input"):
        decisions(tmp_path / "different", dest)
    with pytest.raises(ValueError, match="mix runs"):
        run.trial(tmp_path / "different", dest, transport.NEMOTRON, **opts)
    assert len(sent) == 1
    old_plan = load(dest / "plan.json")
    wrong, = run.requests(cases, transport.NEMOTRON, policy=other)
    write(dest / "plan.json", dict(old_plan, prompts=[wrong.prompt_sha256]))
    with pytest.raises(ValueError, match="Prompt or batch mismatch"):
        decisions(root, dest)
    write(dest / "plan.json", old_plan)
    with sqlite3.connect(dest / "usage.sqlite") as db:
        db.execute("UPDATE attempts SET results=?", (json.dumps([dict(votes["G7"], choice="C9")]),))
    with pytest.raises(ValueError, match="outside this case"):
        decisions(root, dest)
    with sqlite3.connect(dest / "usage.sqlite") as db:
        db.execute("DELETE FROM attempts")
    with pytest.raises(ValueError, match="Incomplete trial"):
        decisions(root, dest)


def test_existing_supervised_queue_cannot_change_policy(tmp_path):
    args = (tmp_path, "terra", {"G7": sample()},
            {"G7": dict(route="terra", protection="", finding={})}, {}, {})
    folder, _ = plan(*args, ceiling=1, policy="review-v2")
    assert load(folder / "manifest.json")["policy"] == "review-v2"
    with pytest.raises(ValueError, match="Unexpected policy"):
        plan(*args, ceiling=1)
