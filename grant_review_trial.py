"""Supervised Terra trial and selective Sol referrals. No decision importer."""
from pathlib import Path
import json
import math

from grant_pilot_packets import present
from grant_pilot_run import checked_cases, trial
from grant_pilot_transport import SOL, TERRA
from grant_review_stage import check_choice, seal_queue
from release_bundle import digest, load, require, write
from review_grant_pilot import decisions, review
from stage_grant_pilot import checked_findings


def referrals(cases, votes):
    require({r["case_id"] for r in cases} == votes.keys(), "Incomplete Terra trial")
    return [r["case_id"] for r in cases if not votes[r["case_id"]]["choice"]
            and (len(r["candidates"]) == 1 or any(c["donors"] for c in r["candidates"]))]


def reconcile(folder, key):
    folder = Path(folder)
    results = folder / key
    model = {"terra": TERRA, "sol": SOL}[key]
    require(load(results / "plan.json")["model"] == model, "Unexpected model")
    cases, votes, billing = decisions(folder, results)
    usage = load(results / "progress.json")
    require(not billing["unreported_attempts"] and not usage["unknown"]
            and usage["saved"] == usage["requests"] and usage["groups"] == len(cases)
            and math.isclose(usage["credits"], billing["estimated_credits"]), "Check usage receipts")
    rows, _ = review(folder, results)
    audit = load(folder / "audit.json")
    require(not any(r["verify_originals"] or r["prior_hold"] for r in rows), "Unexpected clearance")
    for row in rows:
        row["disposition"] = check_choice(audit[row["case_id"]], row["suggested"])
    return cases, votes, usage, rows


def plan(root, key, records, checks, receipt, headers, *, ceiling, policy="original"):
    """Only use the remaining group budget for a reconciled Terra abstention."""
    root = Path(root)
    require(key in ("terra", "sol") and math.isfinite(ceiling) and ceiling > 0, "Invalid plan")
    # Live findings use tuples for proof. Sealed JSON reads them back as lists.
    checks = json.loads(json.dumps(checks))
    tags = [k for k in records if checks[k]["route"] == "terra"]
    budget = ceiling
    if key == "sol":
        plan(root, "terra", records, checks, receipt, headers, ceiling=ceiling, policy=policy)
        first, votes, usage, _ = reconcile(root / "primary", "terra")
        if policy == "review-v3":
            from grant_review_supervision import follow_up
            tags = follow_up(records, votes)
        else:
            tags = referrals(first, votes)
        budget -= usage["credits"]
    if not tags:
        return None
    require(budget > 0, "No remaining pilot budget")
    folder = root / ("primary" if key == "terra" else "referrals")
    if not folder.exists():
        seal_queue(folder, tags, records, checks, receipt, headers, policy=policy)
    require(load(folder / "manifest.json").get("policy", "original") == policy, "Unexpected policy")
    require(checked_findings(folder) == {k: checks[k] for k in tags}
            and load(folder / "manifest.json")["release"] == receipt
            and load(folder / "audit.json") == {k: records[k] for k in tags}
            and load(folder / "headers.json") == headers, "Changed trial audit")
    cases = checked_cases(folder)
    require(cases == [present(k, records[k]["input"], records[k]["facts"]) for k in tags],
            "Changed trial evidence")
    route = dict(provider=key, tags=tags, budget=budget, manifest=digest(folder / "manifest.json"),
                 preflight=digest(folder / "preflight.json"))
    path = folder / "route.json"
    if not path.exists():
        write(path, route)
    require(load(path) == route, "Changed trial terms")
    return folder, budget


def execute(root, key, records, checks, receipt, headers, *, ceiling, policy="original"):
    """Explicit opt-in. Staging only, with four workers and at most five groups per request."""
    stage = plan(root, key, records, checks, receipt, headers, ceiling=ceiling, policy=policy)
    if stage is None:
        return None
    folder, budget = stage
    trial(folder, folder / key, TERRA if key == "terra" else SOL, workers=4, budget=budget,
          width=5, max_attempts=2, reserve_gib=200, stop_on_unknown=True)
    _, _, usage, rows = reconcile(folder, key)
    require(usage["credits"] <= budget, "Pilot budget exceeded")
    write(folder / "review.json", rows)
    return usage
