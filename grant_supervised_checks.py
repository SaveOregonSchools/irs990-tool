"""Review the actual selected identity even if it was outside preflight's bounded search."""
from grant_pilot_checks import protected
from grant_recipient_triage import check_recipient
from grant_review_footprint import collect
from grant_review_intake import inspect_payments
from grant_review_stage import check_choice
from grant_source_screen import screen
from release_bundle import require


def examine(main, work, evidence, root, record, original, candidate, *, previous_hold=""):
    """Return audit evidence and stops only. No score or agreement clears a hold."""
    item = record["input"]
    ein = candidate["ein"]
    require(ein in item["eids"], "Unoffered candidate")
    intake = inspect_payments(item, original)
    context = record["facts"]["corroboration"]
    prior = previous_hold or protected(evidence, main, work, item)
    report = screen(main, root, record, original, ein, previous_hold=prior)
    status = check_choice(record, ein)
    stops = list(intake["holds"])
    if status != "source_review":
        stops.append(status)
    if report["status"] != "source_review":
        stops.extend(report["holds"] or [report["status"]])
    if ein in set(item["donors"]) | set(item["target_donors"]):
        stops.append("grantmaker")
    role = check_recipient(original, candidate["legal"])
    if role:
        stops.append(role)
    extra = collect(main, root, record, [ein]).get(ein, [])
    if any(f["kind"] == "formed_later" for f in extra):
        stops.append("formed_later")
    reports = context["reports"]
    if reports["competing"] or (set(reports["verified"]) - {ein}):
        stops.append("different_reported_identity")
    if reports["crowded"]:
        stops.append("bounded_search")
    return dict(ein=ein, holds=sorted(set(stops)), filings=extra, screen=report,
                previously_checked=ein in context["filings"],
                independent_donors=len({v["donor"] for v in reports["verified"].get(ein, [])}))
