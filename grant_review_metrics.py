"""Score sealed ballots against separate references without conflating absence with abstention."""
from collections import Counter
from pathlib import Path

from grant_pilot_transport import NEMOTRON
from release_bundle import digest, load, require
from review_grant_pilot import decisions


def selected(case, vote):
    candidates = {c["id"]: c["ein"] for c in case["candidates"]}
    if not candidates:
        require(vote is None, "Vote on empty list")
        return ""
    require(vote is not None and vote["case_id"] == case["case_id"]
            and (vote["choice"] == "" or vote["choice"] in candidates), "Wrong or missing vote")
    return candidates.get(vote["choice"], "")


def score(cases, votes, references, *, exclude=()):
    """Count literal agreements, retaining every missed retrieval in the denominator."""
    tags = {c["case_id"] for c in cases}
    require(len(tags) == len(cases) and tags == set(references) and set(exclude) <= tags,
            "Reference universe changed")
    require(votes.keys() == {c["case_id"] for c in cases if c["candidates"]}, "Ballot mismatch")
    counts = Counter()
    for case in cases:
        key = case["case_id"]
        answer = references[key]
        require(isinstance(answer, str) and answer.isascii() and answer.isdigit() and len(answer) == 9,
                "Expected a nine digit reference")
        pick = selected(case, votes.get(key))
        if key in exclude:
            counts["excluded"] += 1
            continue
        counts["n"] += 1
        if not case["candidates"]:
            counts["empty"] += 1
            continue
        counts["queried"] += 1
        listed = answer in {z["ein"] for z in case["candidates"]}
        label = "available" if listed else "absent"
        counts[label] += 1
        if pick == answer:
            counts["agree"] += 1
        elif pick:
            counts[label + "_different"] += 1
        else:
            counts[label + "_blank"] += 1
    return dict(counts)


def paired_local(original, revised, references, *, exclude=()):
    """Freeze every input except the instructions, then replay both provider receipts."""
    plans, ballots, outcomes = [], [], []
    for folder in map(Path, (original, revised)):
        plan = load(folder / "local" / "plan.json")
        require(plan["model"] == NEMOTRON, "Unexpected local model")
        plans.append((plan["context"], plan["transport"], digest(folder / "audit.json")))
        cases, votes, usage = decisions(folder, folder / "local")
        require(not usage["unreported_attempts"], "Unknown local attempt")
        ballots.append(cases)
        outcomes.append(score(cases, votes, references, exclude=exclude))
    require(plans[0] == plans[1] and ballots[0] == ballots[1], "Changed evidence or provider")
    return outcomes
