"""A second independent review for primary selections. All outcomes remain provisional."""
from copy import deepcopy
from pathlib import Path
from hashlib import sha256
import json
import math

from grant_evidence_keys import name_key, relationship
from grant_evidence_verify import related_label
from grant_pilot_evidence import _shared_institution
from grant_pilot_checks import protected
from grant_pilot_packets import freeze, present
from grant_pilot_run import checked_cases, requests, trial
from grant_pilot_transport import SOL, TERRA
from grant_review_metrics import selected
from grant_review_stage import check_choice
from release_bundle import digest, load, require, write
from review_grant_pilot import decisions

POLICY = "challenge-v1"
_CLOSE = {"exact", "spacing", "abbreviation"}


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


def selective_reasons(case, vote, record, *, rank=None):
    """Decide whether to ask Sol using only Terra and the evidence available to Terra.

    A second vote cannot waive a source hold. Count plausible alternatives,
    not the size of the search results, the grant amount or routine warnings.
    """
    owner = selected(case, vote)
    if not owner:
        return []
    item = record["input"]
    blocked = set(item["target_donors"]) | set(item.get("donors", ()))
    if owner in blocked:
        return []
    entries = record["facts"]["candidates"]
    require(owner in entries and {c["ein"] for c in case["candidates"]} == set(entries),
            "Changed challenge candidates")
    flags = []
    if vote["confidence"] != "high" or vote["reason"] != "identity":
        flags.append("uncertain")
    if rank and rank.get("lead") and rank["lead"] != owner:
        flags.append("rank")
    label, place = item["label"], item["place"]
    chosen = next(c for c in case["candidates"] if c["ein"] == owner)
    if not place or relationship(label, name_key(chosen["legal"])) not in _CLOSE:
        flags.append("identity_variation")
    years = set(item["years"])
    def locations(ein):
        return {r["year"] for r in entries[ein]["returns"]
                if r["kind"] == "returns_org_name" and r["year"] in years
                and place and r["place"] == place}

    own_sites = locations(owner)
    for other in case["candidates"]:
        ein = other["ein"]
        if ein == owner or ein in blocked:
            continue
        title = name_key(other["legal"])
        other_sites = locations(ein)
        local = bool(place and (other["site"] == place or other_sites))
        if relationship(label, title) in _CLOSE or (
                local and (related_label(label, title) or _shared_institution(label, title))):
            flags.append("competing_identity")
        # A different organization occupies the grant address during the
        # payment year and the selected recipient has no filing there.
        if other_sites - own_sites:
            flags.append("competing_site")
    return sorted(set(flags))


def prepare(folder, primary, main, evidence, work, xml_root, originals, release, *,
            threshold=None, ranks=None, all_picks=False, holds=None, dated_main=None, dated_evidence=None):
    from grant_review_acceptance import review_selection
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
        rank = ranks[key] if ranks is not None else None
        if holds is not None and holds[key]:
            from grant_review_acceptance import PRACTICAL_SITE_NOTES
            if set(holds[key]) - PRACTICAL_SITE_NOTES:
                continue
        if selected(case, vote) in set(item["target_donors"]) | set(item.get("donors", ())):
            continue
        flags = selective_reasons(case, vote, record, rank=rank)
        if threshold is not None:  # Explicit legacy broad-screen override.
            flags = risk(case, vote, original["amount"], threshold=threshold, rank=rank)
        if threshold is not None and not flags and not all_picks:
            continue
        if threshold is None and not all_picks:
            preflight = review_selection(main, work, evidence, xml_root, record, original, case, vote,
                                         holds=holds[key] if holds is not None else (), rank=rank,
                                         dated_main=dated_main, dated_evidence=dated_evidence)
            if not preflight["needs_second"]:
                continue
            flags = preflight.get("challenge_reasons", flags)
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
