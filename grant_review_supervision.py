"""Optional supervised review of ambiguous payments with source-verified site evidence."""
from collections import Counter
from copy import deepcopy

from grant_history_candidates import refresh
from grant_pilot_headers import confirm_year_headers as confirm_headers
from grant_rank_training import assess_ranks
from grant_review_corroboration import collect as corroborate, messages
from grant_review_footprint import collect as footprint
from grant_review_recovery import discover
from grant_review_stage import assess, verify_documents
from grant_review_validation import exclude
from grant_source_screen import screen
from release_bundle import require

_NOTES = {
    "former_site": "A historical filing at this site precedes a later change of address.",
    "historical_name_site": "The legal filing matched both the reported name and delivery site.",
    "contact_site": "A filing lists the target address as an operating contact.",
    "books_site": "A filing lists this address for its books. This alone does not establish ownership.",
    "formed_later": "The reported formation year is after an earlier grant. Do not assign across years.",
    "supporting_organization": "The candidate reports a supporting-organization role. Do not substitute it for its supported entity.",
}
_CONFLICTS = {
    "check_historical_subsection": "Donor and registry tax classifications disagree. Do not select before historical review.",
    "inconsistent_filed_subsections": "Donor filings report different tax classifications. Hold the group for review.",
    "daf_sponsor_conflict": "The named fund requires a sponsor but this candidate denied maintaining donor-advised funds.",
    "daf_disclosure_conflict": "The candidate has internally conflicting donor-advised fund disclosures.",
}


def public(context, candidates):
    """Never send neutral ranking, protected records, source IDs or prior answers."""
    yield from messages(context["reports"], candidates)
    for choice in candidates:
        ein, cid = choice["ein"], choice["id"]
        by_kind = {}
        for fact in context["filings"].get(ein, ()):
            by_kind.setdefault(fact["kind"], set()).add(fact["year"])
        for kind in sorted(by_kind):
            years = ", ".join(str(y) for y in sorted(by_kind[kind]))
            yield f"{cid} ({years}) " + _NOTES[kind]
        if ein in context.get("period_gaps", {}):
            days = ", ".join(map(str, context["period_gaps"][ein]))
            yield (cid + " Lacks nearby dated site evidence for " + days +
                   ". Do not extend a later remittance link to earlier grants without support.")
        for conflict in context["conflicts"].get(ein, ()):
            yield cid + " " + _CONFLICTS[conflict]


def _owners(record, evidence, ranking):
    item = record["input"]
    blocked = set(item["target_donors"]) | set(item["donors"])
    candidates = record["facts"]["candidates"]
    verified = evidence["verified"]
    eligible = set(item["eids"]) - blocked
    legit = {e for e in eligible if any(z["kind"] in ("bmf_name", "returns_org_name")
              for z in candidates[e]["bmf"] + candidates[e]["returns"])}
    rev = record["facts"]["review"]["dates"]["candidates"]
    legal = legit - {e for e in legit if rev[e]["hold"]}
    # Retain the base list order, using source pointers to allocate a bounded document review.
    ordered = list(dict.fromkeys([*sorted(verified, key=lambda e: (-len(verified[e]), e)),
                                  *ranking["order"], *item["eids"]]))
    return [e for e in ordered if e in legal][:4], legal


def supplement(evidence, main, root, row, original, pointers, ranking):
    reports = corroborate(evidence, main, root, row, pointers)
    owners, legal = _owners(row, reports, ranking)
    filings = footprint(main, root, row, owners)
    conflicts = {}
    for owner in owners:
        check = screen(main, root, row, original, owner)
        if check["holds"]:
            conflicts[owner] = check["holds"]
    gaps = {}
    for e, rows in reports["verified"].items():
        dates = {r["year"] for r in rows}
        dates.update(f["year"] for f in filings.get(e, []) if f["kind"] in
                     ("contact_site", "former_site", "historical_name_site"))
        missing = [y for y in row["input"]["years"] if all(abs(y - d) > 2 for d in dates)]
        if missing:
            gaps[e] = missing
    context = dict(reports=reports, filings=filings, conflicts=conflicts, period_gaps=gaps)
    # A donor can document an EIN for a government office or church missing
    # from both directories. An unrelated nearby organization cannot fill that gap.
    verified = set(reports["verified"])
    if verified and not (verified & legal):
        return context, "outside_reports_only"
    if not legal:
        return context, "no_eligible_identity"
    if verified and (verified & legal) <= set(conflicts):
        return context, "source_conflict"
    if not (legal - set(conflicts)):
        return context, "source_conflict"
    if len(verified) > 1 or verified - set(row["input"]["eids"]):
        return context, "competing_donors"
    return context, "terra"


def promoted_review(evidence, main, root, key, row, original, gate, names, ranking):
    """Admit a challenged deterministic proposal using the actual outgoing ballot."""
    from grant_dispatch_screen import screen as admission

    item = row["input"]
    require(gate["route"] == "rules_review" and gate["lead"] in item["eids"],
            "Expected a challenged rule candidate")
    result = dict(gate, route="terra", lead="")
    hold = gate["protection"] or row.get("prior_veto") or next(iter(row["intake"]["holds"]), "") or exclude(row)
    if hold:
        return row, dict(result, route=hold)
    require(original["verified"] and original["amount"] == original["xml_amount"]
            and original["grants"] and all(g["verified"] for g in original["grants"])
            and sorted(item["ids"]) == sorted(g["id"] for g in original["grants"]),
            "Source membership changed")
    pointers = {}
    extras = discover(evidence, item, names, proof=pointers)
    if set(extras) - set(item["eids"]):
        # The existing proposal and its challenge were resolved on this ballot.
        # A newly discovered rival must participate in a fresh candidate review.
        return row, dict(result, route="candidate_set_changed")
    context, route = supplement(evidence, main, root, row, original, pointers, ranking)
    updated = dict(row, facts=dict(row["facts"], corroboration=context))
    result["route"] = route
    result = admission({key: updated}, {key: original}, {key: result})[key]
    return updated, result


def prepare(evidence, main, work, root, records, originals, checks, names, model):
    """Preserve existing holds. Return a new audit, routing and private proof for this run."""
    require(records and set(records) == set(originals) == set(checks), "Missing supervised records")
    gates = deepcopy(checks)
    pointers, extras, eligible = {}, {}, {}
    for key, record in records.items():
        gate = gates[key]
        if gate["route"] != "terra":
            continue
        require(not (gate["lead"] or gate["protection"] or record["intake"]["holds"]
                     or record.get("prior_veto") or exclude(record)), "Ineligible primary record")
        src = originals[key]
        require(src["verified"] and src["amount"] == src["xml_amount"]
                and sorted(record["input"]["ids"]) == sorted(r["id"] for r in src["grants"]),
                "Source membership changed")
        pointers[key] = {}
        new = discover(evidence, record["input"], names, proof=pointers[key])
        if new:
            extras[key] = new
        eligible[key] = record
    changed = {k: records[k] for k in extras}
    delta = refresh(work, evidence, changed, {k: originals[k] for k in changed},
                    names=names, selected=extras) if changed else {}
    headers = confirm_headers(main, root, delta) if delta else {}
    if delta:
        verify_documents(main, root, delta)
        gates.update(assess(evidence, main, work, delta, headers))
    result = {**records, **delta}
    ranks = assess_ranks(result, model)
    for key in eligible:
        if gates[key]["route"] != "terra":
            continue
        row = deepcopy(result[key])
        context, route = supplement(evidence, main, root, row, originals[key], pointers[key], ranks[key])
        row["facts"]["corroboration"] = context
        result[key] = row
        gates[key]["route"] = route
    from grant_dispatch_screen import screen as admission
    gates = admission(result, originals, gates)
    return dict(records=result, headers=headers, checks=gates, ranks=ranks, additions=extras,
                routes=dict(Counter(v["route"] for v in gates.values())))


def follow_up(records, votes):
    """A second look at an abstention needs affirmative source evidence."""
    tags = []
    for key, vote in votes.items():
        if vote["choice"]:
            continue
        row = records[key]
        context = row["facts"]["corroboration"]
        reports = context["reports"]
        if reports["competing"] or reports["crowded"]:
            continue
        for ein, facts in context["filings"].items():
            if (ein in context["conflicts"] or ein in context.get("period_gaps", {})
                    or any(f["kind"] == "formed_later" for f in facts)):
                continue
            if (len(reports["verified"].get(ein, [])) >= 2 or
                    any(f["kind"] in ("historical_name_site", "contact_site") for f in facts)):
                tags.append(key)
                break
    return tags
