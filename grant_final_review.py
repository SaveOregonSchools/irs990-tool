"""Staging policy for shortlisting, supervised model review and final dispositions."""
from math import isfinite

from grant_dispatch_screen import private_text, review_hold
from grant_evidence_keys import name_key, relationship
from grant_final_rules import decision, filing_conflict, resolve, site_issue
from grant_pilot_packets import present
from grant_review_stage import check_choice
from grant_supervised_checks import examine
from release_bundle import require


def ai_route(row, original, *, enabled=False, minimum=0):
    """Only spend on a real choice or a documented candidate versus abstention."""
    require(type(enabled) is bool and type(minimum) in (int, float) and isfinite(minimum)
            and minimum >= 0, "Invalid AI settings")
    amount = original["amount"]
    if not enabled:
        return "ai_disabled"
    if type(amount) not in (int, float) or not isfinite(amount) or amount <= 0:
        return "incomplete_amount"
    if amount < minimum:
        return "below_threshold"
    item, facts = row["input"], row["facts"]
    context = facts["corroboration"]
    reports = context["reports"]
    if reports["crowded"] or reports["competing"] or reports["unverified"]:
        return "incomplete_or_competing_reports"
    plausible = set()
    for eid, r in facts["candidates"].items():
        if eid in set(item["donors"]) | set(item["target_donors"]) or check_choice(row, eid) != "source_review":
            continue
        if reports["verified"].get(eid) or any(t["kind"] in ("contact_site", "historical_name_site")
                for t in context["filings"].get(eid, ())):
            plausible.add(eid)
            continue
        for entry in r["returns"] + r["bmf"]:
            rel = relationship(item["label"], name_key(entry["name"]))
            if ((entry["place"] and entry["place"] == item["place"])
                    or rel in {"exact", "spacing", "abbreviation", "truncated"} or r["donors"]):
                plausible.add(eid)
                break
    if not plausible:
        return "no_credible_candidate"
    if len(plausible) == 1:
        eid = next(iter(plausible))
        entries = facts["candidates"][eid]
        local_name = any(
            entry["place"] and "|" in entry["place"] and item["place"]
            and entry["place"].split("|", 1)[0] == item["place"].split("|", 1)[0]
            and relationship(item["label"], name_key(entry["name"])) in {"exact", "spacing", "truncated", "abbreviation"}
            for entry in entries["returns"] + entries["bmf"])
        if not (local_name or reports["verified"].get(eid)
                or any(t["kind"] in ("historical_name_site", "contact_site")
                       for t in context["filings"].get(eid, ()))):
            return "single_weak_candidate"
    return "terra"


def route_all(main, evidence, root, records, originals, checks, headers, *, manual=(),
              enabled=False, minimum=0, names=None, ranks=None):
    from grant_review_supervision import promoted_review

    require(records and records.keys() == originals.keys() == checks.keys()
            and set(manual) <= set(records), "Incomplete review group")
    output, routes = {}, {}
    for key, row in records.items():
        gate = routes[key] = dict(checks[key])
        kind, result = resolve(main, evidence, root, row, originals[key], gate, headers,
                               manual_hold=key in manual)
        if result["level"] == "D":
            if gate["route"] == "rules_review" and result.get("proof", {}).get("challenge_reasons"):
                ranking = ranks[key] if ranks is not None else {"order": row["input"]["eids"]}
                row, gate = promoted_review(evidence, main, root, key, row, originals[key], gate, names, ranking)
                records[key], routes[key] = row, gate
            route = gate["route"]
            if route == "terra":
                route = ai_route(row, originals[key], enabled=enabled, minimum=minimum)
            if route != "terra":
                result = decision("E", route, proof=result.get("proof"))
        if result["level"] != "D":
            gate["route"] = result["reason"]
        else:
            require(gate["route"] == "terra" and not gate["protection"] and not gate["lead"],
                    "Ineligible dispatch")
        output[key] = dict(recipient=kind, **result)
    return output, routes


def verify_outgoing(cases, records, originals, decisions):
    """Check the actual payload, including any newly added challenge evidence."""
    seen = set()
    for case in cases:
        key = case["case_id"]
        require(key not in seen and decisions[key]["level"] == "D", "Ineligible or repeated case")
        row = records[key]
        require(case == present(key, row["input"], row["facts"])
                and not private_text(case) and not review_hold(originals[key], case),
                "Packet changed or requires private review")
        seen.add(key)
    return seen


def model_result(initial, *, completed, primary="", referral="", challenged=False, second="", holds=()):
    """A provisional proposal never becomes a deterministic approval."""
    require(completed is True, "Unreconciled review")
    require(initial["level"] == "D" and not initial["ein"] and not (primary and referral)
            and (not challenged or primary) and (not second or challenged), "Invalid vote sequence")
    suggestion = primary or referral
    if not suggestion:
        reason = "ai_abstained"
    elif holds:
        reason = "source_conflict"
    elif challenged and not second:
        reason = "challenge_abstained"
    elif challenged and second != primary:
        reason = "challenge_disagreed"
    elif challenged:
        reason = "agreement_needs_source_review"
    else:
        reason = "proposal_needs_source_review"
    return dict(initial, level="D" if reason.endswith("needs_source_review") else "E",
                reason=reason, proposal=suggestion, secondary=second, holds=sorted(set(holds)), completed=True)


def check_proposal(main, work, evidence, root, record, original, case, selected, gate):
    """Recheck the actual proposal against current protections, even outside the initial top four."""
    require(gate["route"] == "terra" and not gate["protection"], "Protected suggestion")
    candidate = next((v for v in case["candidates"] if v["ein"] == selected), None)
    require(candidate and selected, "Unexpected selection")
    result = examine(main, work, evidence, root, record, original, candidate)
    extra = filing_conflict(main, original, selected)
    if extra:
        result["holds"] = sorted(set(result["holds"]) | {extra})
    shared = site_issue(main, evidence, record["input"], selected)
    if shared:
        result["holds"] = sorted(set(result["holds"]) | {shared})
    return result
