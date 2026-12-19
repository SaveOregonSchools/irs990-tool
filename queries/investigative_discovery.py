"""Search the local discovery index and hand a selected EIN to the risk dashboard."""

from pathlib import Path

from flask import has_request_context, url_for
from jinja2 import Environment, FileSystemLoader

from access.web import csrf_field
from common import ReportRows
from queries import _discovery as data
from queries._filters import US_STATES
from queries._links import query_url


HEADERS = data.HEADERS
META = {
    "key": "investigative_discovery",
    "name": "Investigative Discovery",
    "description": "Find filings that meet your criteria, then review the evidence for each organization. "
                   "A match alone cannot establish misconduct.",
    "headers": HEADERS,
}
# The index caps the preview. Preserve the exact count when rendering results.
DISABLE_ROW_LIMIT = True
HIDE_PREVIEW_LIMIT = True
INLINE_RUN_BUTTON = True
HIDE_CSV_EXPORT = True  # The results carry a separate form with the applied criteria.

_TEMPLATES = Environment(loader=FileSystemLoader(Path(__file__).resolve().parents[1] / "templates"),
                         autoescape=True, trim_blocks=True, lstrip_blocks=True)


def render_fields(form):
    form = form or {}
    info = data.availability()
    groups = {}
    selected = set()
    for key, (group, label, description) in data.RULES.items():
        unavailable = key.startswith("fac_") and not info.get("fac_as_of")
        checked = form.get("rule_" + key) == "1" if form else key in data.DEFAULTS
        if checked and not unavailable:
            selected.add(key)
        groups.setdefault(group, []).append((key, label, description, unavailable))
    return _TEMPLATES.get_template("discovery_fields.html").render(
        form=form, info=info, states=US_STATES, selected=selected, groups=groups,
        reset_url=query_url(META["key"]),
    )


def run(form):
    try:
        rows, total, snapshot = data.search(form)
    except ValueError as exc:
        return HEADERS, ReportRows([], {"error": str(exc)}, META["key"])
    return HEADERS, ReportRows(rows, {"total": total, "snapshot": snapshot}, META["key"])


def prepare_export(form):
    data.prepare_export(form)


def export_rows(form):
    return data.export_rows(form)


def _filing(headers, values):
    record = dict(zip(headers, values))
    link = record.get("source_url") or ""
    if not link.startswith("https://projects.propublica.org/nonprofits/organizations/"):
        record["source_url"] = ""
    criteria = record["criteria"].splitlines()
    evidence = record["evidence"].splitlines()
    # Preserve the source text without assigning detail to the wrong criterion.
    record["reasons"] = (list(zip(criteria, evidence)) if len(criteria) == len(evidence)
                         else [(record["criteria"], record["evidence"])])
    return record


def render_results(form, headers, rows):
    report = rows.report
    # Keep exports tied to the search shown, even while a new search is being edited.
    filters = {k: form[k] for k in ("state", "min_year", "max_year", "match") if form.get(k)}
    filters["discovery_snapshot"] = report.get("snapshot", "")
    filters.update({"rule_" + key: "1" for key in data.RULES if form.get("rule_" + key) == "1"})
    return _TEMPLATES.get_template("discovery_results.html").render(
        report=report, filters=filters, displayed=len(rows), key=META["key"],
        filings=(_filing(headers, row) for row in rows), csrf_field=csrf_field,
        dashboard=query_url("fraud_risk_dashboard"),
        export=url_for("export") if has_request_context() else "/export",
    )
