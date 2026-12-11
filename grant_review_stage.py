"""Read-only preparation and routing for the supervised recipient trial."""
from copy import deepcopy
from pathlib import Path

from grant_evidence_keys import name_key, relationship, valid_ein
from grant_pilot_checks import protected, support
from grant_pilot_evidence import PilotEvidence
from grant_pilot_headers import confirm_year_headers as confirm_headers
from grant_pilot_packets import freeze, present, request_for
from grant_pilot_run import requests
from grant_pilot_transport import TERRA, SOL
from grant_review_dates import build_dates, date_warning
from grant_review_documents import build_documents, document_warning
from grant_review_intake import inspect_payments
from grant_history_candidates import additional, prior_veto
from release_bundle import digest, require, write
from dataclasses import asdict


def enrich(main, work, evidence, root, original_audit, originals, *, names=None):
    """Rehydrate every candidate, including new search leads, before source checks."""
    require(set(original_audit) == set(originals), "Incomplete source audit")
    records = {}
    for key, old in original_audit.items():
        item = deepcopy(old["input"])
        capture = inspect_payments(item, originals[key])
        history = names.search(item) if names and not capture["holds"] else {}
        additions = (additional(work, evidence, item, originals[key], history=history)
                     if not capture["holds"] else {})
        if capture["common_lead"] and capture["common_lead"] not in item["eids"]:
            additions[capture["common_lead"]] = "embedded_identifier"
        require(all(e and valid_ein(e) == e and e not in item["target_donors"]
                    for e in additions), "Unsafe expansion")
        item["eids"] = list(dict.fromkeys(item["eids"] + list(additions)))
        records[key] = dict(input=item, intake=capture, expanded=additions, history=history,
                            prior_veto=prior_veto(old) if additions else "")
    data = PilotEvidence(evidence, work).enrich_many(request_for(v["input"]) for v in records.values())
    for record, facts in zip(records.values(), data, strict=True):
        item = record["input"]
        for rep in facts["other_reports"] + [r for z in facts["candidates"].values() for r in z["reports"]]:
            require(rep["donor"] not in item["donors"] and rep["id"] not in item["excluded_ids"]
                    and rep["filing"] not in item["filings"], "Excluded donor in evidence")
        record["facts"] = facts
    headers = confirm_headers(main, root, records)
    return records, headers


def verify_documents(main, root, records):
    """Compute private evidence in a single pass over both candidate sets."""
    dates = build_dates(main, root, records)
    docs = build_documents(main, root, records)
    for key, row in records.items():
        row["facts"]["review"] = dict(dates=dates[key], documents=docs[key], expanded=row["expanded"])


def public_notes(review, candidates, donors):
    """Emit only factual fixed labels keyed by local choice ID, never proof text."""
    for row in candidates:
        ein = row["ein"]
        labels = []
        if ein in donors:
            labels.append("This organization is a grantmaker in the group. Do not select it.")
        if review["dates"]["candidates"][ein]["hold"]:
            labels.append(date_warning(review["dates"], ein))
            labels.append("Do not assign this candidate across the group or infer a successor.")
        if review["expanded"].get(ein, "").endswith("_missing_unit"):
            labels.append("An address lacks the unit. Confirm the legal recipient independently.")
        if ein in review["expanded"]:
            labels.append("Additional search lead only. Require independent legal identity evidence.")
        label = document_warning(review["documents"], ein)
        if label:
            labels.append(label)
        if labels:
            yield row["id"] + " — " + " ".join(labels)


def _gate_dates(record, ein):
    """Hold a whole signature if a plausible local identity ceased operating.

    A defunct namesake in an unrelated state cannot rule out other candidates.
    The post-selection check still vetoes that EIN irrespective of distance.
    """
    item = record["input"]
    facts = record["facts"]
    entry = facts["candidates"][ein]
    if not facts["review"]["dates"]["candidates"][ein]["hold"]:
        return False
    if entry["donors"]:
        return True
    for z in entry["bmf"] + entry["returns"]:
        location = z["place"]
        if not location or not item["place"] or location[:7] != item["place"][:7]:
            continue
        label = name_key(z["name"])
        rel = relationship(item["label"], label)
        if rel in {"exact", "spacing", "abbreviation", "truncated"}:
            return True
        if len(item["label"]) >= 10 and (label.startswith(item["label"] + " ")
                                         or item["label"].startswith(label + " ")):
            return True
    return False


def route(row, finding, protection):
    """Return a staging destination. A document lead still requires review."""
    item, intake, facts = row["input"], row["intake"], row["facts"]
    review = facts["review"]
    dates = review["dates"]["candidates"]
    docs = review["documents"]
    require(set(dates) == set(item["eids"]), "Incomplete date check")
    if protection:
        return "protected", ""
    if any(_gate_dates(row, ein) for ein in item["eids"]):
        return "period_review", ""
    if intake["holds"]:
        lead = intake["common_lead"]
        if (lead and intake["holds"] == ["identifier_in_name"] and lead in dates
                and not dates[lead]["hold"] and lead not in item["target_donors"]):
            entry = facts["candidates"][lead]
            if (any(r["kind"] == "returns_org_name" for r in entry["returns"])
                    or any(r["kind"] == "bmf_name" and r["status"] == "01" for r in entry["bmf"])):
                return "embedded_review", lead
        return intake["holds"][0], ""
    if item["noncanonical"] or item["mismatch"]:
        return "inconsistent_sources", ""
    receipts = {ein: {r["grant_id"] for r in v["receipts"]} for ein, v in docs.items() if v["receipts"]}
    if receipts:
        if len(receipts) == 1:
            ein, covered = next(iter(receipts.items()))
            if (covered == set(item["ids"]) and not dates[ein]["hold"]
                    and ein not in item["target_donors"] and (not finding.ein or finding.ein == ein)):
                return "receipt_review", ein
        return "partial_or_conflicting_receipt", ""
    if row.get("prior_veto"):
        return row["prior_veto"], ""
    if finding.category in ("direct", "corroborated"):
        return ("period_review", "") if dates[finding.ein]["hold"] else ("rules_review", finding.ein)
    if finding.reason != "no_exact_legal_site":
        return finding.reason, ""
    if not any(e not in item["target_donors"] and not dates[e]["hold"]
               and (any(z["kind"] == "bmf_name" for z in r["bmf"])
                    or any(z["kind"] == "returns_org_name" for z in r["returns"]))
               for e, r in facts["candidates"].items()):
        return "no_eligible_identity", ""
    return "terra", ""


def check_choice(row, selected):
    """A suggestion can request review only. Recipients are never written."""
    if not selected:
        return "abstained"
    if selected not in row["input"]["eids"]:
        return "unknown_choice"
    if selected in row["input"]["target_donors"]:
        return "self_link"
    if row["facts"]["review"]["dates"]["candidates"][selected]["hold"]:
        return "period_review"
    context = row["facts"].get("corroboration", {})
    if selected in context.get("conflicts", {}):
        return "source_conflict"
    # Gaps in other grantmakers’ reporting are context only. The recipient’s
    # own formation, filing dates and actual conflicts remain binding.
    if any(fact["kind"] == "formed_later" for fact in context.get("filings", {}).get(selected, ())):
        return "period_review"
    candidate = row["facts"]["candidates"][selected]
    if not (any(r["kind"] == "bmf_name" for r in candidate["bmf"])
            or any(r["kind"] == "returns_org_name" for r in candidate["returns"])):
        return "missing_legal_identity"
    return "source_review"


def assess(evidence, main, work, records, headers):
    checks = {}
    for tag, row in records.items():
        finding = support(evidence, main, row, headers)
        protection = protected(evidence, main, work, row["input"])
        action, lead = route(row, finding, protection)
        checks[tag] = dict(finding=asdict(finding), protection=protection, route=action, lead=lead)
    return checks


def seal_queue(folder, keys, records, checks, receipt, headers, *, policy="original"):
    """Create an immutable Terra queue or an authorized subset for referral."""
    folder = Path(folder)
    require(not folder.exists() and keys and len(keys) == len(set(keys)), "Invalid or existing queue")
    require(all(checks[k]["route"] == "terra" and not checks[k]["protection"] for k in keys),
            "Case is ineligible for model review")
    subset = {k: records[k] for k in keys}
    cases = [present(k, r["input"], r["facts"]) for k, r in subset.items()]
    for model in (TERRA, SOL):
        jobs = list(requests(cases, model, policy=policy))
        require({i for job in jobs for i in job.case_ids} == set(keys), "Transport omitted a case")
    freeze(folder, cases, subset, receipt, policy=policy)
    write(folder / "checks.json", {k: checks[k] for k in keys})
    write(folder / "headers.json", headers)
    files = ("checks.json", "manifest.json", "headers.json")
    write(folder / "preflight.json", dict(files={n: digest(folder / n) for n in files}))
