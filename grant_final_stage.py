"""Staging entry point. Source connections must be read-only. Model execution is separate."""
from collections import Counter

from grant_dispatch_screen import _HOLD
from grant_final_review import route_all
from grant_final_rules import decision, intake
from grant_pilot_checks import protected
from grant_pilot_packets import check_release
from grant_review_intake import inspect_payments
from grant_review_journal import binding, fingerprint, journal, record_result, snapshot
from grant_review_stage import assess, enrich, verify_documents
from grant_review_supervision import prepare
from grant_review_validation import evaluate
from release_bundle import require
from stage_grant_pilot import _path, build


def merge_headers(headers, extra):
    for code, row in extra.items():
        require(code not in headers or headers[code] == row, "Conflicting source verification")
        headers[code] = row


def _filed_hold(original, kind):
    """Preserving a filed EIN is not a decision to replace an existing match."""
    rows = original["grants"]
    item = dict(ids=original["ids"], filings={r["filing"] for r in rows},
                target_donors={r["donor"] for r in rows})
    holds = set(inspect_payments(item, original)["holds"]) - {"preserve_source"}
    flags = set(original.get("flags", ()))
    for row in rows:
        flags.update(row.get("flags", ()))
    # A delivery-site variation or generic pass-through flag alone does not
    # contradict the EIN explicitly identifying the paid recipient.
    holds.update(flags.intersection(_HOLD) - {"delivery_site_varies", "fiscal_or_pass_through"})
    if "intermediary" in kind["signals"]:
        holds.add("intermediary_review")
    return min(holds, default="")


def _registry_dispute(work, original, ein):
    if work is None:
        return None
    import grant_ai_assist_v1 as matching
    leads = set()
    checked = set()
    for row in original["grants"]:
        street, _, city, state, zipcode = row.get("address") or ("", "", "", "", "")
        key = (matching.normalize_name(" ".join(filter(None, (row.get("name1"), row.get("name2"))))),
               matching.normalize_address(street), matching.norm_upper(city), matching.norm_upper(state),
               matching.zip5(zipcode))
        if key not in checked:
            checked.add(key)
            leads.update(matching.filed_site_rivals(work, "org_identity", ein, *key))
    if leads:
        return decision("E", "filed_identity_conflict", proof={"review_candidates": [
            {"ein": ein, "source": "as_filed"}, *({"ein": e, "source": "name_and_site"} for e in sorted(leads))]})
    return None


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
        elif result and result["level"] == "A":
            hold = _filed_hold(original, kind)
            if hold:
                result = decision("E", hold)
            else:
                result = _registry_dispute(work, original, result["ein"]) or result
        if result:
            # A is the donor's assertion only, never update an existing link.
            out[key] = dict(recipient=kind, **result)
            checks[key] = dict(route=result["reason"], lead="", protection="")
        else:
            require(original["signature"], "Missing live signature")
            eligible[key] = original
    records, headers, ranks = {}, {}, {}
    if eligible:
        receipt = check_release(evidence, _path(main), _path(work))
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
                                    headers, enabled=enabled, minimum=minimum, names=names, ranks=ranks)
        out.update(results)
        checks.update(routes)
        require(check_release(evidence, _path(main), _path(work)) == receipt,
                "Evidence release changed during staging")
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
            stamps[key]["prior_id"], why = snapshot(db, stamps[key])
            stamps[key]["pending"] = bool(why)
            if why:
                reasons[key] = why
    require(len({v["subject"] for v in stamps.values()}) == len(stamps), "Duplicate review subject")
    return stamps, reasons


def review_queue(stage, stamps, reasons):
    """Subset for review-v3 planning only. Empty means no model request is needed."""
    require(stamps.keys() == stage["decisions"].keys() == stage["checks"].keys()
            and reasons.keys() == {k for k, v in stamps.items() if v["pending"]},
            "Incomplete review plan")
    records, checks = {}, {}
    for k, initial in stage["decisions"].items():
        if k not in reasons or initial["level"] != "D":
            continue
        record, gate = stage["records"][k], stage["checks"][k]
        require(stamps[k]["evidence"] == fingerprint([record, [gate, initial]])
                and gate["route"] == "terra" and not gate["protection"], "Changed review plan")
        records[k], checks[k] = record, gate
    return records, checks


def finish(directory, run, stamps, reasons, outcomes):
    """A single transaction. Pending or incomplete votes cannot be sealed as abstentions."""
    require(outcomes.keys() == reasons.keys() == {k for k, v in stamps.items() if v["pending"]},
            "Missing or unexpected outcomes")
    with journal(directory) as db:
        for key, outcome in outcomes.items():
            require((stamps[key]["prior_id"], reasons[key]) == snapshot(db, stamps[key]), "Stale review")
            record_result(db, run, stamps[key], outcome)
    return dict(Counter(row["reason"] for row in outcomes.values()))
