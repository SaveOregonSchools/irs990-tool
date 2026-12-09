"""A second independent review for primary selections. All outcomes remain provisional."""
from copy import deepcopy
from pathlib import Path
from hashlib import sha256
import json
import math

from grant_pilot_checks import protected
from grant_pilot_packets import freeze, present
from grant_pilot_run import checked_cases, requests, trial
from grant_pilot_transport import SOL, TERRA
from grant_review_metrics import selected
from grant_review_stage import check_choice
from release_bundle import digest, load, require, write
from review_grant_pilot import decisions

POLICY = "challenge-v1"


def _binding(votes):
    return sha256(json.dumps(votes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def risk(case, vote, amount, *, threshold=1_000_000, rank=None):
    """Screen every primary selection. Rank disagreement is only a reason for scrutiny."""
    require(type(amount) in (float, int) and math.isfinite(amount) and amount >= 0
            and type(threshold) is int and threshold >= 0, "Invalid challenge amount")
    owner = selected(case, vote)
    if not owner:
        return []
    row = next(c for c in case["candidates"] if c["ein"] == owner)
    flags = []
    if amount >= threshold:
        flags.append("amount")
    if vote["confidence"] != "high" or vote["reason"] != "identity":
        flags.append("uncertain")
    if case["warnings"] or not row["legal"] or not case["site"] or case["site"] != row["site"]:
        flags.append("evidence")
    if len(case["candidates"]) != 1:
        flags.append("competition")
    if rank is not None and rank["lead"] != owner:
        flags.append("rank")
    return flags


def prepare(folder, primary, main, evidence, work, xml_root, originals, release, *,
            threshold=1_000_000, ranks=None, all_picks=False):
    from grant_review_role import context as narrative
    from grant_review_scale import context as scale

    primary, folder = Path(primary), Path(folder)
    require(load(primary / "terra" / "plan.json")["model"] == TERRA and
            load(primary / "manifest.json")["release"] == release, "Unexpected primary source")
    cases, votes, usage = decisions(primary, primary / "terra")
    require(not usage["unreported_attempts"], "Unreconciled primary usage")
    records = load(primary / "audit.json")
    packets, screened, subset = [], {}, {}
    for case in cases:
        key = case["case_id"]
        vote = votes[key]
        if not vote["choice"]:
            continue
        original = originals[key]
        record = deepcopy(records[key])
        item = record["input"]
        require(not protected(evidence, main, work, item) and not record["intake"]["holds"]
                and not record.get("prior_veto") and original["verified"]
                and original["xml_amount"] == original["amount"]
                and sorted(item["ids"]) == sorted(g["id"] for g in original["grants"])
                and "challenge" not in record["facts"], "Protected or unverified challenge")
        flags = risk(case, vote, original["amount"], threshold=threshold,
                     rank=ranks[key] if ranks is not None else None)
        if not flags and not all_picks:
            continue
        screened[key] = flags
        # Both extractors run for every selected group, with no access to the primary vote.
        record["facts"]["challenge"] = dict(source=narrative(xml_root, record, original),
                                              scale=scale(main, xml_root, record, original))
        blind = present(key, item, record["facts"])
        require(blind["candidates"] == case["candidates"], "Changed candidate order")
        packets.append(blind)
        subset[key] = record
    if not packets:
        return None
    jobs = list(requests(packets, SOL, policy=POLICY))
    require({k for j in jobs for k in j.case_ids} == set(subset), "Incomplete challenge")
    receipt = dict(primary=digest(primary / "manifest.json"), reasons=screened,
                   prompts=[j.prompt_sha256 for j in jobs])
    fresh = not folder.exists()
    if fresh:
        freeze(folder, packets, subset, release, policy=POLICY)
    receipt.update(votes=_binding(votes), seal=digest(folder / "manifest.json"))
    if fresh:
        write(folder / "screen.json", receipt)
    require(checked_cases(folder) == packets and load(folder / "screen.json") == receipt
            and load(folder / "manifest.json").get("policy") == POLICY
            and load(folder / "manifest.json")["release"] == release
            and load(folder / "audit.json") == subset, "Changed independent review")
    return receipt


def compare(case, primary, challenge, record):
    first, second = selected(case, primary), selected(case, challenge)
    require(first, "No primary selection")
    if check_choice(record, first) != "source_review":
        return "ineligible"
    if not second:
        return "abstained"
    if second != first:
        return "disagree"
    return "agree_review"


def execute(folder, primary, *, budget):
    folder, primary = Path(folder), Path(primary)
    screen = load(folder / "screen.json")
    require(screen["primary"] == digest(primary / "manifest.json")
            and screen["seal"] == digest(folder / "manifest.json")
            and load(folder / "manifest.json").get("policy") == POLICY, "Different review")
    first, v1, bill = decisions(primary, primary / "terra")
    cases = checked_cases(folder)
    by_id = {c["case_id"]: c for c in first}
    require(_binding(v1) == screen["votes"] and not bill["unreported_attempts"]
            and load(primary / "terra/plan.json")["model"] == TERRA
            and {z["case_id"] for z in cases} == set(screen["reasons"])
            and all(by_id[z["case_id"]]["candidates"] == z["candidates"]
                    and v1[z["case_id"]]["choice"] for z in cases)
            and [j.prompt_sha256 for j in requests(cases, SOL, policy=POLICY)] == screen["prompts"],
            "Changed primary ballot")
    trial(folder, folder / "sol", SOL, workers=4, budget=budget, max_attempts=2, stop_on_unknown=True)
    _, v2, usage = decisions(folder, folder / "sol")
    require(not usage["unreported_attempts"] and usage["estimated_credits"] <= budget, "Check usage")
    records = load(folder / "audit.json")
    rows = {}
    for z in cases:
        k = z["case_id"]
        rows[k] = dict(first=selected(z, v1[k]), second=selected(z, v2[k]),
                       outcome=compare(z, v1[k], v2[k], records[k]))
    write(folder / "comparison.json", rows)
    return rows, usage
