"""Staging entry point. Source connections must be read-only. Model execution is separate."""
from collections import Counter

from grant_final_review import route_all
from grant_final_rules import decision, intake
from grant_pilot_checks import protected
from grant_review_journal import binding, journal, record_result, revisit
from grant_review_stage import assess, enrich, verify_documents
from grant_review_supervision import prepare
from grant_review_validation import evaluate
from release_bundle import require
from stage_grant_pilot import build


def merge_headers(headers, extra):
    for code, row in extra.items():
        require(code not in headers or headers[code] == row, "Conflicting source verification")
        headers[code] = row


def prepare_batch(main, work, evidence, root, originals, names, model, *, manual=(),
                  enabled=False, minimum=0):
    """One ordered group per signature. Keep every diversion in the denominator."""
    require(originals and set(manual) <= originals.keys(), "Unknown manual hold")
    out, checks, eligible = {}, {}, {}
    ids = set()
    for key, original in originals.items():
        rows = original["grants"]
        require(original["verified"] and original["amount"] == original["xml_amount"]
                and sorted(original["ids"]) == sorted(g["id"] for g in rows)
                and all(g["verified"] and g["xml_sha256"] for g in rows)
                and len(set(original["ids"])) == len(rows)
                and not ids.intersection(original["ids"]), "Unverified or duplicate input")
        ids.update(original["ids"])
        kind, result = intake(original, main)
        if key in manual:
            result = decision("E", "manual_hold")
        if result:
            # A is the donor's assertion only, never update an existing link.
            out[key] = dict(recipient=kind, **result)
            checks[key] = dict(route=result["reason"], lead="", protection="")
        else:
            require(original["signature"], "Missing live signature")
            eligible[key] = original
    records, headers, ranks = {}, {}, {}
    if eligible:
        inputs = [dict(ids=x["ids"], signature=x["signature"]) for x in eligible.values()]
        raw = build(evidence, main, work, inputs, quarantine_invalid=True)
        base = dict(zip(eligible, raw.values(), strict=True))
        records, headers = enrich(main, work, evidence, root, base, eligible, names=names)
        verify_documents(main, root, records)
        gates = assess(evidence, main, work, records, headers)
        more = evaluate(evidence, main, work, root, records, names, model,
                        originals=eligible, checks=gates)
        records.update(more["delta"])
        merge_headers(headers, more["headers"])
        expanded = prepare(evidence, main, work, root, records, eligible, more["checks"], names, model)
        merge_headers(headers, expanded["headers"])
        records, ranks = expanded["records"], expanded["ranks"]
        for key, row in records.items():
            require(expanded["checks"][key]["protection"] == protected(evidence, main, work, row["input"]),
                    "Changed protection")
        results, routes = route_all(main, evidence, root, records, eligible, expanded["checks"],
                                    headers, enabled=enabled, minimum=minimum)
        out.update(results)
        checks.update(routes)
    return dict(records=records, checks=checks, decisions=out, ranks=ranks, headers=headers)


def pending(directory, originals, stage, policy):
    """Rebuild evidence for affected signatures and omit unchanged records before paid work."""
    require(originals.keys() == stage["decisions"].keys() == stage["checks"].keys(),
            "Incomplete staging decisions")
    stamps, reasons = {}, {}
    with journal(directory) as db:
        for key, original in originals.items():
            stamps[key] = binding(original["signature"], original, stage["records"].get(key),
                                  [stage["checks"][key], stage["decisions"][key]], policy=policy)
            why = revisit(db, stamps[key])
            if why:
                reasons[key] = why
    require(len({v["subject"] for v in stamps.values()}) == len(stamps), "Duplicate review subject")
    return stamps, reasons


def finish(directory, run, stamps, reasons, outcomes):
    """A single transaction. Pending or incomplete votes cannot be sealed as abstentions."""
    require(outcomes.keys() == reasons.keys() and outcomes.keys() <= stamps.keys(),
            "Missing or unexpected outcomes")
    with journal(directory) as db:
        for key, outcome in outcomes.items():
            require(reasons[key] == revisit(db, stamps[key]), "Stale review")
            record_result(db, run, stamps[key], outcome)
    return dict(Counter(row["reason"] for row in outcomes.values()))
