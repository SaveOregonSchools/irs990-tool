"""Presentation helpers for the research console."""
from queries._links import query_url
from access import web
from secrets import token_urlsafe
from pathlib import Path

from flask import has_request_context, request
from jinja2 import Environment, FileSystemLoader

import common
from queries import _ask_runs as runs
from queries._ask_plan import TOPICS, capability_status

_TEMPLATES = Environment(loader=FileSystemLoader(Path(__file__).resolve().parents[1] / "templates"),
                         autoescape=True, trim_blocks=True, lstrip_blocks=True)

EXAMPLES = {
    "Funding & lobbying": "What share of revenue came from government grants for 27-2581852 in 2020–2024, and did it report lobbying?",
    "Pending grants": "Which grants received by 59-2885199 in 2023 are pending payee review?",
    "Schedule R": "List the disregarded entities for 23-7315673 in 2024.",
    "Federal audits": "Show federal audit findings for 04-2103580 in 2023.",
    "Oregon rankings": "Show the top 10 Oregon nonprofits receiving more than $5 million in government grants in 2024.",
}


def scope(plan):
    subjects = plan.get("eins") or []
    parts = []
    if subjects:
        parts.append(", ".join(e[:2] + "-" + e[2:] for e in subjects[:3])
                     if len(subjects) <= 3 else f"{len(subjects)} EINs")
    if plan.get("state"):
        parts.append(plan["state"])
    years = list(dict.fromkeys(str(plan[k]) for k in ("start", "end") if plan.get(k)))
    if years and not (plan.get("start") and plan.get("end")):
        parts.append(("From " if plan.get("start") else "Through ") + years[0])
    else:
        parts.append("–".join(years) if years else "Available periods")
    for name, label, prefix, suffix in (("grants", "Government grants", "$", ""), ("share", "Share", "", "%")):
        amount = plan.get("min_" + name)
        if amount is not None:
            op = ">" if plan.get(name + "_strict") else "≥"
            parts.append(f"{label} {op} {prefix}{amount:,}{suffix}")
    if plan.get("lobbying"):
        parts.append("Lobbying " + plan["lobbying"])
    if plan.get("pending_only"):
        parts.append("Pending only")
    if plan.get("disregarded_only"):
        parts.append("Disregarded entities only")
    if plan.get("limit", 500) < 500:
        parts.append(f"Limit {plan['limit']}")
    if plan.get("person"):
        parts.append(plan["person"])
    for key, value in plan.items():
        if (key.endswith("_detail") or key == "executive_role") and value:
            parts.append(value.replace("_", " ").capitalize())
    if plan.get("questioned_costs"):
        parts.append("Questioned costs")
    return " · ".join(parts)


_LABELS = {"org_name": "Organization", "ein": "EIN", "filing_id": "Filing ID",
           "government_share_pct": "Govt. share", "donor_tax_year": "Donor year",
           "amended_return_ind": "Amended", "end_of_year_assets_amt": "Year-end assets",
           "related_name_line1": "Related organization", "related_name_line2": "Name continuation",
           "grant_id": "Payment ID", "comp_from_org": "Pay from organization",
           "comp_from_related": "Pay from related organizations"}
_MONEY = set(("government_grants total_revenue total_expenses contributions grants_paid net_assets_eoy "
              "lobbying_expense total_amount total_income_amt end_of_year_assets_amt involved_amt "
              "comp_from_org comp_from_related other_compensation compensation_amt receipts "
              "investment_income membership_dues program_service_revenue "
              "amount_expended total_amount_expended itemized_amount non_itemized_amount amount "
              "disbursements assets liabilities").split())


def label(name):
    return _LABELS.get(name, name.replace("_", " ").capitalize().replace("ein", "EIN"))


def display(name, value, sql):
    if value is None or value == "":
        return "Blank"
    if not sql and isinstance(value, (float, int)):
        if name in _MONEY:
            return f"${value:,.0f}" if int(value) == value else f"${value:,.2f}"
        if name == "government_share_pct":
            return f"{value:g}%"
    return value


def style(name, value, sql):
    if value is None or value == "":
        return "ask-blank"
    if not sql and value == "Pending":
        return "ask-warning"
    if name.endswith(("ein", "_id")):
        return "ask-id"
    if isinstance(value, (float, int)):
        return "ask-number"
    return "ask-long" if len(str(value)) > 38 else ""


def followups(result):
    plan = result.plan
    topic = plan.get("topic")
    if topic == "ranking" and result.answer.cohort:
        return {"At least 75%": "Narrow that to at least 75% of revenue from government grants",
                "No lobbying": "Which ones reported no lobbying activity?",
                "Audit findings": "Check those organizations for federal audit findings"}
    if not plan.get("eins"):
        return {}
    options = {"financials": ("Annual finances", "Show annual revenue and government grants"),
               "received": ("Grants received", "Show grants received"),
               "executives": ("Officer pay", "Show their highest-paid executives"),
               "audits": ("Audit findings", "Show federal audit findings")}
    return dict(pair for key, pair in options.items() if topic != key)


_TEMPLATES.globals.update(display=display, label=label, style=style, scope=scope)


def render_fields(form):
    from queries import ask_database as ask
    plan = {}
    if form.get("context"):
        try:
            plan = runs.lookup(form["context"])[2]
        except ValueError:
            pass
    if has_request_context():
        runs.owner()
    availability = capability_status() if has_request_context() else {}
    example_topics = ("financials", "received", "related", "audits", "ranking")
    examples = {label: EXAMPLES[label] for label, topic in zip(EXAMPLES, example_topics)
                if not availability.get(topic) and (topic != "received" or common.GRANT_REVIEW_DB_PATH)}
    return _TEMPLATES.get_template("ask_fields.html").render(
        form=form, plan=plan, examples=examples, topics=TOPICS,
        can_configure=not has_request_context() or web.is_admin(),
        root=request.script_root if has_request_context() else "",
        availability=availability,
        options=ask.COMPLEXITY_OPTIONS, default_model=ask.OLLAMA_MODEL,
        default_complexity=ask.DEFAULT_COMPLEXITY, job=token_urlsafe(20),
        reviewed=common.GRANT_REVIEW_DB_PATH is not None)


def _focus(result):
    """Keep the requested evidence visible without hiding other export columns permanently."""
    plan = result.plan
    topic = plan.get("topic")
    fields = {
        "financials": "tax_year government_grants total_revenue government_share_pct lobbying_activity lobbying_expense amended_return_ind",
        "paid": "donor_tax_year total_amount attribution recipient_ein recipient_name recipient_reported_name",
        "received": "donor_tax_year total_amount attribution grantor_name recipient_reported_name match_method",
        "related": "filer_tax_year relationship_category related_name related_ein primary_activities end_of_year_assets_amt involved_amt",
        "audits": "audit_year auditee_name reference_number is_questioned_costs finding_excerpt total_amount_expended gaap_results federal_program_name amount_expended",
        "risk": "priority title years confidence next_step",
        "executives": "tax_year person_name title comp_from_org comp_from_related other_compensation",
    }
    if topic not in fields or not result.answer.rows:
        return set()
    focus = set(fields[topic].split())
    if topic == "financials":
        question = result.history[-1].lower() if result.history else ""
        for term, field in (("assets", "net_assets_eoy"), ("expense", "total_expenses"),
                            ("contribution", "contributions"), ("paid", "grants_paid")):
            if term in question:
                focus.add(field)
    if len(plan.get("eins", [])) != 1:
        focus.update(("ein", "org_name", "filer_ein", "grantor_ein", "recipient_ein"))
    return set(result.answer.headers) - focus


def render_results(form, headers, rows):
    result = rows.report
    link, title = "", ""
    module, plan = result.answer.module, result.plan
    ranking = plan.get("topic") == "ranking"
    eins = result.answer.cohort if ranking else plan.get("eins", [])
    if module and (eins or not ranking) and len(eins) <= 25 and (len(eins) <= 1 or module != "fraud_risk_dashboard"):
        title = {"ngo_core_data_lookup": "Core Data", "ngo_grants_in": "Grants Received",
                 "ngo_grants_out": "Grants Paid", "ngo_related_orgs_sched_r": "Schedule R",
                 "fraud_risk_dashboard": "Fraud & Risk Indicators", "filings_by_eins": "Filings",
                 "ngo_contractors_out": "Contractors", "people_lookup_v2": "People Lookup"}.get(
                     module, module.replace("_", " ").title().replace("Olms", "OLMS"))
        ein = eins[0] if len(eins) == 1 else ""
        years = dict(min_year=str(plan.get("start") or ""), max_year=str(plan.get("end") or ""))
        if module == "people_lookup_v2" and plan.get("person") and web.principal():
            from navigation import private_prefill_url

            link = private_prefill_url(module, person_name=plan["person"], state=plan.get("state", ""), **years)
        else:
            link = query_url(module, ein_list=",".join(eins), ein=ein, union_ein=ein, scope="all",
                             activity_mode="all_rows", state=plan.get("state", ""), external_mode="local", **years)
    return _TEMPLATES.get_template("ask_results.html").render(
        link=link, link_title=title, suggestions=followups(result), secondary=_focus(result),
        root=request.script_root if has_request_context() else "",
        csrf_field=web.csrf_field, result=result, answer=result.answer, preview=result.answer.rows[:len(rows)])
