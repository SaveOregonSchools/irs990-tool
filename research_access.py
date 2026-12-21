"""HTTP permissions for IRS plugins. New queries and new actions start Admin-only."""
from flask import abort, request

from access.web import is_admin

_YEARS = "ein_list min_year max_year state return_all "
_GRANTS = _YEARS + "review_mode_shown use_resolved_grants "
_PROFILE = "ein ein_list org_search _action "
_PAYMENTS = ("scope mode category type_class purpose min_amount f_nums union_name union_ein "
             "affiliation union_state payee_name recipient_ein recipient_state min_year max_year")
RESEARCH = {
    "ask_database": "question context continue start end subjects job run_id sql_mode manual_sql generate_only",
    "federal_lobbying": "ein organization_name action selected_id selected_name selected_role",
    "filings_by_eins": "ein_list",
    "fraud_risk_dashboard": _PROFILE + "external_mode compare_peers",
    "investigative_discovery": (
        "state min_year max_year match discovery_snapshot rule_diversion rule_diversion_change rule_audit_incomplete "
        "rule_no_independent rule_excess rule_loan_default rule_loan_approval rule_loan_written "
        "rule_grant_records rule_fees rule_fundraising_total rule_program_share rule_lobbying_fees "
        "rule_political rule_public_funding rule_fac_weakness rule_fac_questioned rule_fac_repeat rule_fac_combined"
    ),
    "lobbying_political_activity": _YEARS + "min_amount activity_mode",
    "ngo_core_data_lookup": _YEARS,
    "ngo_contractors_out": _YEARS,
    "ngo_ein_by_name": ("names q state min_year max_year max_names include_alt distinct_ein "
                        "fuzzy_enabled fuzzy_threshold max_hits_per_name max_total_rows"),
    "ngo_grants_in": _GRANTS,
    "ngo_grants_out": _GRANTS,
    "ngo_grants_io": _GRANTS + "dedupe mode filer_state recipient_state max_rows",
    "ngo_related_orgs_sched_r": _YEARS + "include_unrelated",
    "nonprofit_deep_dive": _PROFILE,
    "olms_counterparty_explorer": "name city state ein counterparty_id _action",
    "olms_filing_compliance": "affiliation f_nums include_terminated max_year min_days min_year org_name scope state status",
    "olms_grants_paid": _PAYMENTS,
    "olms_irs_match_audit": "affiliation ein f_num min_confidence scope state status",
    "olms_import_audit": "table year",
    "olms_union_deep_dive": _PROFILE + "f_num",
    "olms_vendors_paid": _PAYMENTS,
    "people_lookup_v2": "fuzzy_match max_rows max_year min_year person_name state",
}
# Prefilled links from Ask supply the same filter set across several modules.
_LINKS = set("ein_list ein union_ein scope person_name activity_mode min_year max_year state external_mode".split())
_ACTIONS = {
    "olms_counterparty_explorer": {"search"},
    "nonprofit_deep_dive": {"search_org", "analyze"},
    "fraud_risk_dashboard": {"search_org", "analyze"},
    "olms_union_deep_dive": {"search_org"},
}


def allowed(key):
    return is_admin() or key in RESEARCH


def validate():
    endpoint = request.endpoint
    fields = request.form if request.method == "POST" else request.args
    if endpoint == "ask_status":
        if set(fields) - {"csrf_token", "job", "cancel"} or fields.get("cancel", "0") not in ("0", "1"):
            abort(403)
        return
    if endpoint not in {"query_page", "query_results", "private_results", "private_prefill",
                        "select", "run", "export", "export_pdf", "download_filings"}:
        return
    key = request.view_args.get("qkey") or fields.get("qkey")
    if not key and request.method != "POST":
        return
    validate_fields(key, fields, prefill=endpoint == "query_page" and request.method != "POST")


def validate_fields(key, fields, *, prefill=False):
    """Also check server-restored filters using the current actor's permissions."""
    if not allowed(key) or fields.get("qkey", key) != key:
        abort(403)
    # Older controls interpolate numbers and JS EIN lists into HTML.
    for field in ("min_year", "max_year", "max_rows", "min_amount", "max_hits_per_name",
                  "max_names", "max_total_rows", "fuzzy_threshold", "ein_list"):
        if any(char in fields.get(field, "") for char in '<>"'):
            abort(400)
    if not is_admin() or key == "ask_database":
        permitted = {"qkey", "csrf_token", "_limit"}
        if key in RESEARCH:
            permitted.update(RESEARCH[key].split())
        if prefill and key != "ask_database":
            permitted.update(_LINKS)
        if is_admin():
            permitted.update(("model", "query_complexity"))
        if set(fields) - permitted:
            abort(403)
        if "_action" in fields and fields["_action"] not in _ACTIONS.get(key, ()):
            abort(403)
        if "action" in fields and fields["action"] != "load_filings":
            abort(403)
