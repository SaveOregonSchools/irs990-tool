"""Indexed recipient lookups and query columns shared by the NGO grant reports."""

import common
from grant_recipient_source_reviews import TABLE, exists as has_filed_review


_CORRECTIONS = (
    "effective_recipient_name", "effective_input_ein", "effective_recipient_address1",
    "effective_recipient_address2", "name_routing", "address_routing", "correction_mask",
    "review_reason", "review_hold", "pending", "reported_person_field",
)


def staging():
    return common.GRANT_REVIEW_DB_PATH is not None


def exists(conn):
    return staging() or has_filed_review(conn)


def reviewed_default(form):
    # Browsers omit an unchecked box. Keep that explicit choice in downloads.
    return staging() and not form.get("review_mode_shown")


def form_note():
    if not staging():
        return ""
    return ('<input type="hidden" name="review_mode_shown" value="1">'
            '<p>Enhanced matching uses reviewed grant payments. Uncheck enhanced matching '
            'to search and export original filed values.</p>')


def report_headers(base, audit, resolved):
    if resolved:
        return base + audit + (list(_CORRECTIONS) if staging() else [])
    if staging():
        return ["reported_" + name if name.startswith("recipient_") else name for name in base]
    return base


def report_fields(alias):
    if alias not in ("j", "gsrc"):
        raise ValueError("Unknown grant projection")
    if staging():
        return dict(address1=f"{alias}.original_address1", address2=f"{alias}.original_address2",
                    extra=", " + ", ".join(f"{alias}.{key}" for key in _CORRECTIONS))
    return dict(address1="COALESCE(g.us_address_line1_txt, g.foreign_address_line1_txt)",
                address2="g.us_address_line2_txt", extra="")


def candidate_ids():
    return f"""SELECT grant_id FROM grant_recipient_ai_applied WHERE selected_ein IN (SELECT ein FROM wanted)
        UNION SELECT grant_id FROM grant_recipient_resolved WHERE resolved_ein IN (SELECT ein FROM wanted)
        UNION SELECT grant_id FROM {TABLE} WHERE selected_ein IN (SELECT ein FROM wanted)"""


def projection(*, reviewed=False, paid=False, targeted=False):
    source = "grant_recipient_resolved_plus_ai_v1" if reviewed else "grant_recipient_resolved"
    joined = "JOIN candidate_grants cg ON cg.grant_id = rr.grant_id" if paid else ""
    if reviewed and staging():
        # No stale model evidence from the old production tables. An indexed
        # payment lookup supplies both new links and explicit withdrawals.
        return f"""SELECT rr.*,rr.confidence AS deterministic_confidence,
            NULL ai_model,NULL ai_decision,NULL ai_selected_candidate_id,NULL ai_confidence,
            NULL ai_reason_codes,NULL ai_explanation,NULL ai_needs_human_review,NULL ai_auto_accept,
            NULL ai_validation_status,NULL ai_validation_error
            FROM temp.grant_recipient_resolved_plus_ai_v1 rr {joined}"""
    if targeted:
        source = "eligible CROSS JOIN grant_recipient_resolved_plus_ai_v1"
        joined = "ON rr.grant_id = eligible.grant_id"
    selected = "coalesce(aa.selected_ein,'') <> ''"
    outcome = f"""CASE
        WHEN {selected} AND aa.model IN ('rule:reported_ein_identity_lookup','rule:reported_ein_address_location',
            'rule:reported_ein_from_filing_unverified') THEN substr(aa.model,6)
        WHEN {selected} AND aa.model LIKE 'rule:reported_ein%' THEN 'reported_ein_rule'
        WHEN {selected} AND aa.model LIKE 'rule:%' THEN 'deterministic_rule'
        WHEN {selected} THEN 'ai_adjudicated' ELSE 'deterministic' END"""
    if reviewed:
        ein, name, confidence = "rr.final_resolved_ein", "rr.final_resolved_org_name", "rr.final_confidence"
        outcome = f"CASE WHEN rr.final_match_source IN ('ai_assisted','reported_ein_rule') THEN ({outcome}) ELSE rr.final_match_source END"
    else:
        ein = f"CASE WHEN {selected} THEN aa.selected_ein ELSE rr.resolved_ein END"
        name = f"CASE WHEN {selected} THEN aa.selected_name ELSE rr.resolved_org_name END"
        confidence = f"CASE WHEN {selected} THEN aa.ai_confidence ELSE rr.confidence END"
    return f"""SELECT rr.grant_id,rr.filing_id,rr.recipient_reported_ein,rr.recipient_reported_name,
        rr.recipient_city,rr.recipient_state,rr.recipient_zip,rr.cash_amount,rr.noncash_amount,rr.purpose,
        {ein} AS final_resolved_ein,{name} AS final_resolved_org_name,{outcome} AS final_match_source,
        {confidence} AS final_confidence,rr.match_status,rr.match_method,rr.confidence AS deterministic_confidence,
        rr.name_score,rr.address_score,rr.warning_flags,aa.model AS ai_model,d.decision AS ai_decision,
        d.selected_candidate_id AS ai_selected_candidate_id,d.confidence AS ai_confidence,
        d.reason_codes_json AS ai_reason_codes,d.explanation AS ai_explanation,
        d.needs_human_review AS ai_needs_human_review,d.auto_accept AS ai_auto_accept,
        d.validation_status AS ai_validation_status,d.validation_error AS ai_validation_error
        FROM {source} rr {joined}
        LEFT JOIN grant_recipient_ai_applied aa ON aa.grant_id = rr.grant_id
        LEFT JOIN grant_recipient_ai_decision d ON d.signature_hash = aa.signature_hash"""


def received_cte(return_all, eins, state):
    conditions, params = [], []
    if staging() and not return_all and eins:
        prefix = "WITH"
        body = projection(reviewed=True)
        conditions.append("rr.final_resolved_ein IN (" + ",".join("?" for _ in eins) + ")")
        params.extend(eins)
    elif return_all or not eins:
        prefix = "WITH"
        body = projection(reviewed=True)
        if not return_all:
            conditions.append("0")
    else:
        values = ",".join("(?)" for _ in eins)
        prefix = f"WITH wanted(ein) AS (VALUES {values}), eligible(grant_id) AS ({candidate_ids()}),"
        body = projection(reviewed=True, targeted=True)
        conditions.append("rr.final_resolved_ein IN (SELECT ein FROM wanted)")
        params.extend(eins)
    if state:
        conditions.append("rr.recipient_state=?")
        params.append(state)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    return f"{prefix} gsrc AS ({body}{where}) ", params
