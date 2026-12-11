"""Offline final-stage evaluation. No model calls, operational updates or answer access."""
from copy import deepcopy

from grant_history_candidates import refresh
from grant_pilot_headers import confirm_year_headers as confirm_headers
from grant_rank_training import assess_ranks
from grant_review_intake import group_label, identifier
from grant_review_research import sweep
from grant_review_stage import assess, verify_documents
from release_bundle import require


def exclude(record):
    """Nothing masked for comparison can circumvent the public-input checks."""
    item = record["input"]
    if item["noncanonical"] or item["mismatch"] or item.get("quarantined_count"):
        return "unsafe_source"
    if identifier(item["name"])[0] or identifier(item["display_place"])[0]:
        return "embedded_number"
    return group_label(item["name"]) or ""


def evaluate(evidence, main, work, root, audit, names, model, *, originals=None, checks=None):
    """Reassess only changed dossiers. Previously held groups can never become AI eligible."""
    masked = originals is None
    require(audit and (masked == (checks is None)), "Originals and checks must be paired")
    if masked:
        require(all(row["input"]["rebuilt"] and not row.get("intake")
                    and set(row["input"]["ids"]) <= set(row["input"]["excluded_ids"])
                    for row in audit.values()), "Expected single-purpose masked evidence")
    else:
        require(set(audit) == set(originals) == set(checks), "Review cohort mismatch")
    hits, new, excluded = {}, {}, {}
    for key, row in audit.items():
        reason = exclude(row)
        if reason:
            excluded[key] = reason
            continue
        if not masked:
            gate = checks[key]
            if (gate["protection"] or gate["lead"] or row["intake"]["holds"]
                    or gate["route"] not in ("terra", "no_eligible_identity")):
                continue
        hits[key], extra = sweep(evidence, row["input"], names)
        if extra:
            new[key] = extra
    base = {k: audit[k] for k in new}
    source = {k: None if masked else originals[k] for k in base}
    delta = refresh(work, evidence, base, source, selected=new, names=names) if new else {}
    headers = confirm_headers(main, root, delta) if delta else {}
    for key, row in delta.items():
        item = row["input"]
        require(set(audit[key]["input"]["eids"]) <= set(item["eids"])
                and set(item["eids"]) == set(row["facts"]["candidates"]), "Lost an original option")
        for entry in row["facts"]["candidates"].values():
            for rep in entry["reports"]:
                require(rep["donor"] not in item["donors"] and rep["id"] not in item["excluded_ids"]
                        and rep["filing"] not in item["filings"], "Leaked source in search results")
    final = {} if masked else deepcopy(checks)
    if not masked:
        if delta:
            verify_documents(main, root, delta)
            updated = assess(evidence, main, work, delta, headers)
            for key, gate in updated.items():
                if checks[key]["route"] == "terra" or gate["route"] != "terra":
                    final[key] = gate
        for key, reason in excluded.items():
            if final[key]["route"] == "terra":
                final[key] = dict(final[key], route=reason, lead="")
    augmented = {**audit, **delta}
    return dict(delta=delta, headers=headers, checks=final, excluded=excluded, hits=hits,
                additions=new, ranks=assess_ranks(augmented, model))
