"""Reconcile one sealed benchmark with provider receipts. No decision import."""

from contextlib import closing
from pathlib import Path
import json
import math

from grant_pilot_checks import Finding, screen
from grant_pilot_run import checked_cases, requests
from grant_pilot_transport import credits, validate_results
from release_bundle import digest, load, require, ro
from stage_grant_pilot import checked_findings


def decisions(folder, results, *, width=5):
    """Reconstruct the actual prompts before mapping any choice to an EIN."""
    folder, results = Path(folder), Path(results)
    cases = checked_cases(folder)
    plan = load(results / "plan.json")
    require(plan["seal"] == digest(folder / "manifest.json"), "Different pilot input")
    policy = load(folder / "manifest.json").get("policy", "original")
    jobs = list(requests(cases, plan["model"], width, plan["context"], policy=policy))
    require([q.prompt_sha256 for q in jobs] == plan["prompts"], "Prompt or batch mismatch")
    by_prompt = {job.prompt_sha256: job for job in jobs}
    require(len(by_prompt) == len(jobs), "Repeated prompt")
    cost = 0
    unknown = 0
    votes = {}
    with closing(ro(results / "usage.sqlite")) as db:
        for key, state, charged, used, raw in db.execute(
            "SELECT prompt,state,charged,usage,results FROM attempts"
        ):
            require(key in by_prompt, "Unrecognized prompt")
            if charged is None:
                unknown += 1
            else:
                measured = credits(plan["model"], json.loads(used))
                require(math.isclose(measured, charged), "Usage estimate mismatch")
                cost += measured
            if state == "saved":
                require(charged is not None, "Missing token usage")
                for vote in validate_results(by_prompt[key], {"results": json.loads(raw)}):
                    require(vote["case_id"] not in votes, "Duplicate response")
                    votes[vote["case_id"]] = vote
    expected = {case["case_id"] for case in cases if case["candidates"]}
    require(votes.keys() == expected, "Incomplete trial")
    return cases, votes, {"estimated_credits": cost, "unreported_attempts": unknown}


def review(folder, results, *, width=5):
    """Report protected cases separately from the counterfactual blind-test outcome."""
    checks = checked_findings(folder)
    cases, votes, billing = decisions(folder, results, width=width)
    require(set(checks) == {r["case_id"] for r in cases}, "Missing safeguard findings")
    rows = []
    for case in cases:
        key = case["case_id"]
        check = checks[key]
        finding = Finding(**check["finding"])
        vote = votes.get(key)
        choice = vote["choice"] if vote else ""
        selected = next((z["ein"] for z in case["candidates"] if z["id"] == choice), "")
        simulated = screen(case, vote, finding, "")
        operational = screen(case, vote, finding, check["protection"])
        rows.append(dict(case_id=key, suggested=selected, confidence=vote["confidence"] if vote else "",
                         evidence=finding.category, blind_check=simulated.ein,
                         prior_hold=check["protection"], next_step=operational.category,
                         reason=operational.reason, verify_originals=operational.ein))
    return rows, billing


def compare(rows, references):
    """A missing reference is an error. An explicit empty reference is a known negative."""
    require(len(rows) == len(references) and {r["case_id"] for r in rows} == set(references),
            "Unpaired or repeated answers")
    result = {}
    for field in ("suggested", "blind_check", "verify_originals"):
        stats = dict(correct=0, incorrect=0, abstained=0, negative_held=0)
        for row in rows:
            truth = references[row["case_id"]]
            require(isinstance(truth,str) and (not truth or (truth.isascii() and truth.isdigit() and len(truth)==9)),
                    "Invalid reference")
            if row[field]:
                stats["correct" if row[field] == truth else "incorrect"] += 1
            else:
                stats["abstained" if truth else "negative_held"] += 1
        result[field] = stats
    return result
