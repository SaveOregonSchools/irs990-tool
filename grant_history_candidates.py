"""Supplement the indexed identity directory for supervised review, never for approval."""
from grant_evidence_keys import valid_ein
from grant_review_discovery import discover
from grant_review_purpose import purpose_leads
from grant_review_retrieval import expand
from release_bundle import require


def additional(work, evidence, item, original, *, history=None):
    """Merge independent searches in stable order. Original options cannot be displaced."""
    excluded = set(item["donors"]) | set(item["target_donors"]) | set(item["eids"])
    extra = {}
    if item.get("mismatch") or item.get("noncanonical") or item.get("quarantined_count"):
        return extra
    for result in (expand(work, evidence, item), discover(evidence, item),
                   purpose_leads(work, evidence, item, original)):
        for ein, relation in sorted(result.items()):
            if ein in excluded:
                continue
            require(ein and valid_ein(ein) == ein, "Invalid discovery identifier")
            extra.setdefault(ein, relation)
    for ein in history or {}:
        if ein not in excluded:
            require(ein and valid_ein(ein) == ein, "Invalid historical identifier")
            extra.setdefault(ein, "historical_reports")
    return extra


def prior_veto(old):
    """Moving a conflicting identity inside the ballot cannot clear its original veto."""
    facts = old["facts"]
    if any(facts["omitted"].values()):
        return "incomplete_search"
    if facts["other_reports"]:
        return "opposing_report"
    if facts["nearby"]:
        return "nearby_rival"
    return ""


def refresh(work, evidence, audit, originals, *, selected=None, names=None):
    """Refresh only affected ballots for offline experiments. Drop stale document checks."""
    from copy import deepcopy
    from grant_pilot_packets import request_for
    from grant_pilot_evidence import PilotEvidence

    require(set(originals) == set(audit), "Mismatched original records")
    result = {}
    for key, old in audit.items():
        item = deepcopy(old["input"])
        history = names.search(item) if names else {}
        new = (additional(work, evidence, item, originals[key], history=history)
               if selected is None else selected.get(key, {}))
        if not new:
            continue
        require(all(e and valid_ein(e) == e and e not in item["donors"]
                    and e not in item["target_donors"] and e not in item["eids"]
                    for e in new), "Unsafe or repeated lead")
        item["eids"].extend(new)
        result[key] = dict(input=item, expanded={**old.get("expanded", {}), **new}, history=history,
                           prior_veto=old.get("prior_veto") or prior_veto(old))
        if "intake" in old:
            result[key]["intake"] = deepcopy(old["intake"])
    data = PilotEvidence(evidence, work).enrich_many(request_for(r["input"]) for r in result.values())
    for row, facts in zip(result.values(), data, strict=True):
        row["facts"] = facts
    return result
