"""Indexed recipient lookups and query columns shared by the NGO grant reports."""

import marshal
import sqlite3
from contextlib import closing, nullcontext

import common
from queries import _filters, _org_names
from grant_recipient_source_reviews import TABLE, exists as has_filed_review


AUDIT_HEADERS = [
    "match_reliability_bucket",
    "match_needs_spot_check",
    "grant_id",
    "reported_recipient_ein",
    "reported_recipient_name",
    "reported_recipient_address1",
    "reported_recipient_address2",
    "reported_recipient_city",
    "reported_recipient_state",
    "reported_recipient_zip",
    "reported_recipient_country",
    "final_match_source",
    "final_confidence",
    "deterministic_match_status",
    "deterministic_match_method",
    "deterministic_confidence",
    "deterministic_name_score",
    "deterministic_address_score",
    "deterministic_warning_flags",
    "ai_model",
    "ai_decision",
    "ai_selected_candidate_id",
    "ai_confidence",
    "ai_reason_codes",
    "ai_explanation",
    "ai_needs_human_review",
    "ai_auto_accept",
    "ai_validation_status",
    "ai_validation_error",
]

ENHANCED_REQUIRED_OBJECTS = [
    "grant_recipient_resolved",
    "grant_recipient_ai_applied",
    "grant_recipient_ai_decision",
    "grant_recipient_resolved_plus_ai_v1",
]


_CORRECTIONS = (
    "effective_recipient_name", "effective_input_ein", "effective_recipient_address1",
    "effective_recipient_address2", "name_routing", "address_routing", "correction_mask",
    "review_reason", "review_hold", "pending", "reported_person_field",
)


def open_report():
    """Allow large ORDER BY operations to spill and close the source on cancellation."""
    return closing(common.connect_ro(disk_temp=True))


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


def _truthy(form, key: str, default: bool = False) -> bool:
    f = form or {}
    val = f.get(key)
    return default if val is None else val in (True, "true", "on", "1", "yes", "y")

def checked(form, key: str, default: bool = False) -> str:
    return "checked" if _truthy(form, key, default) else ""

def resolved(form):
    return _truthy(form, "use_resolved_grants", reviewed_default(form or {}))


def filters(form):
    return_all, state, lo, hi = _filters.basic(form)
    return return_all, resolved(form), state, lo, hi


def _object_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=? LIMIT 1",
        (name,),
    ).fetchone()
    return bool(row)


def ensure_enhanced_objects(conn) -> None:
    if staging():
        return  # connect_ro verified the release and its projected columns.
    missing = [name for name in ENHANCED_REQUIRED_OBJECTS if not _object_exists(conn, name)]
    if missing:
        raise RuntimeError(
            "Enhanced grant matching was selected, but required object(s) are missing: "
            + ", ".join(missing)
            + ". Run the grant resolver and then `python grant_ai_assist_v1.py apply-decisions --full-refresh`."
        )


_ENHANCED_AUDIT_SELECT = """
  CASE
    WHEN {alias}.final_match_source = 'ai_adjudicated' THEN 'ai_adjudicated_accepted_spot_check'
    WHEN {alias}.final_match_source = 'deterministic_rule' THEN 'deterministic_rule_high_confidence'
    WHEN {alias}.final_match_source LIKE 'reported_ein%' THEN 'reported_ein_based'
    WHEN {alias}.final_match_source = 'deterministic' AND COALESCE({alias}.final_confidence,0) >= 0.95 THEN 'deterministic_high_confidence'
    WHEN {alias}.final_match_source = 'deterministic' THEN 'deterministic_lower_confidence'
    ELSE COALESCE({alias}.final_match_source, 'unknown')
  END AS match_reliability_bucket,
  CASE
    WHEN {alias}.final_match_source = 'ai_adjudicated' THEN 'YES'
    WHEN COALESCE({alias}.final_confidence,0) < 0.95 THEN 'YES'
    WHEN COALESCE({alias}.ai_needs_human_review,0) = 1 THEN 'YES'
    ELSE 'NO'
  END AS match_needs_spot_check,
  {alias}.grant_id                  AS grant_id,
  {alias}.recipient_reported_ein    AS reported_recipient_ein,
  {alias}.recipient_reported_name   AS reported_recipient_name,
  {address1} AS reported_recipient_address1,
  {address2} AS reported_recipient_address2,
  {alias}.recipient_city            AS reported_recipient_city,
  {alias}.recipient_state           AS reported_recipient_state,
  {alias}.recipient_zip             AS reported_recipient_zip,
  CASE
    WHEN NULLIF(TRIM(g.foreign_country_cd),'') IS NOT NULL THEN g.foreign_country_cd
    WHEN COALESCE(NULLIF(TRIM(g.us_state_abbreviation_cd), ''), NULLIF(TRIM({alias}.recipient_state), '')) IS NOT NULL THEN 'US'
    ELSE g.foreign_country_cd
  END AS reported_recipient_country,
  {alias}.final_match_source        AS final_match_source,
  {alias}.final_confidence          AS final_confidence,
  {alias}.match_status              AS deterministic_match_status,
  {alias}.match_method              AS deterministic_match_method,
  {alias}.deterministic_confidence  AS deterministic_confidence,
  {alias}.name_score                AS deterministic_name_score,
  {alias}.address_score             AS deterministic_address_score,
  {alias}.warning_flags             AS deterministic_warning_flags,
  {alias}.ai_model                  AS ai_model,
  {alias}.ai_decision               AS ai_decision,
  {alias}.ai_selected_candidate_id  AS ai_selected_candidate_id,
  {alias}.ai_confidence             AS ai_confidence,
  {alias}.ai_reason_codes           AS ai_reason_codes,
  {alias}.ai_explanation            AS ai_explanation,
  {alias}.ai_needs_human_review     AS ai_needs_human_review,
  {alias}.ai_auto_accept            AS ai_auto_accept,
  {alias}.ai_validation_status      AS ai_validation_status,
  {alias}.ai_validation_error       AS ai_validation_error{extra}
"""

def audit_select(alias):
    return _ENHANCED_AUDIT_SELECT.format(alias=alias, **report_fields(alias))


_ENHANCED_TARGETED_CTE = """
WITH gsrc AS (
  -- Applied AI/rule matches, searched by selected_ein.
  SELECT
    rr.grant_id,
    rr.filing_id,
    rr.recipient_reported_ein,
    rr.recipient_reported_name,
    rr.recipient_city,
    rr.recipient_state,
    rr.recipient_zip,
    rr.cash_amount,
    rr.noncash_amount,
    rr.purpose,
    aa.selected_ein AS final_resolved_ein,
    aa.selected_name AS final_resolved_org_name,
    CASE
      WHEN aa.model='rule:reported_ein_identity_lookup' THEN 'reported_ein_identity_lookup'
      WHEN aa.model='rule:reported_ein_address_location' THEN 'reported_ein_address_location'
      WHEN aa.model='rule:reported_ein_from_filing_unverified' THEN 'reported_ein_from_filing_unverified'
      WHEN aa.model LIKE 'rule:reported_ein%' THEN 'reported_ein_rule'
      WHEN aa.model LIKE 'rule:%' THEN 'deterministic_rule'
      ELSE 'ai_adjudicated'
    END AS final_match_source,
    aa.ai_confidence AS final_confidence,
    rr.match_status,
    rr.match_method,
    rr.confidence AS deterministic_confidence,
    rr.name_score,
    rr.address_score,
    rr.warning_flags,
    aa.model AS ai_model,
    d.decision AS ai_decision,
    d.selected_candidate_id AS ai_selected_candidate_id,
    d.confidence AS ai_confidence,
    d.reason_codes_json AS ai_reason_codes,
    d.explanation AS ai_explanation,
    d.needs_human_review AS ai_needs_human_review,
    d.auto_accept AS ai_auto_accept,
    d.validation_status AS ai_validation_status,
    d.validation_error AS ai_validation_error
  FROM grant_recipient_ai_applied aa
  JOIN grant_recipient_resolved rr ON rr.grant_id = aa.grant_id
  LEFT JOIN grant_recipient_ai_decision d ON d.signature_hash = aa.signature_hash
  WHERE aa.selected_ein IN ({placeholders})
  {extra}

  UNION ALL

  -- Deterministic matches that were not replaced by an applied AI/rule match.
  SELECT
    rr.grant_id,
    rr.filing_id,
    rr.recipient_reported_ein,
    rr.recipient_reported_name,
    rr.recipient_city,
    rr.recipient_state,
    rr.recipient_zip,
    rr.cash_amount,
    rr.noncash_amount,
    rr.purpose,
    rr.resolved_ein AS final_resolved_ein,
    rr.resolved_org_name AS final_resolved_org_name,
    'deterministic' AS final_match_source,
    rr.confidence AS final_confidence,
    rr.match_status,
    rr.match_method,
    rr.confidence AS deterministic_confidence,
    rr.name_score,
    rr.address_score,
    rr.warning_flags,
    CAST(NULL AS TEXT) AS ai_model,
    CAST(NULL AS TEXT) AS ai_decision,
    CAST(NULL AS TEXT) AS ai_selected_candidate_id,
    CAST(NULL AS NUMERIC) AS ai_confidence,
    CAST(NULL AS TEXT) AS ai_reason_codes,
    CAST(NULL AS TEXT) AS ai_explanation,
    CAST(NULL AS INTEGER) AS ai_needs_human_review,
    CAST(NULL AS INTEGER) AS ai_auto_accept,
    CAST(NULL AS TEXT) AS ai_validation_status,
    CAST(NULL AS TEXT) AS ai_validation_error
  FROM grant_recipient_resolved rr
  LEFT JOIN grant_recipient_ai_applied aa ON aa.grant_id = rr.grant_id
  WHERE aa.grant_id IS NULL
    AND rr.resolved_ein IN ({placeholders})
  {extra}
)
"""


def _year_clause(lo, hi):
    if lo is None or hi is None:
        return "", []
    return "WHERE c.tax_year BETWEEN ? AND ?", [lo, hi]


def received_sql(template, return_all, eins, state, lo, hi, *, alias=None, reviewed=False):
    """Use the recipient for geography and the canonical grantor for the tax year."""
    years, year_params = _year_clause(lo, hi)
    if alias is None:
        clauses, params = [], []
        if not return_all:
            if eins:
                clauses.append("g.recipient_ein IN (" + ",".join("?" for _ in eins) + ")")
                params.extend(eins)
            else:
                clauses.append("1=0")
        if state:
            clauses.append("g.state = ?")
            params.append(state)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        return template.format(g_where_clause=where, c_where_clause=years), params + year_params

    if reviewed:
        cte, params = received_cte(return_all, eins, state)
    elif return_all or not eins:
        where, params = "", []
        if not return_all:
            where = " WHERE 1=0"
        elif state:
            where, params = " WHERE rr.recipient_state = ?", [state]
        cte = "WITH gsrc AS (" + projection() + where + ")\n"
    else:
        cte = _ENHANCED_TARGETED_CTE.format(
            placeholders=",".join("?" for _ in eins),
            extra="AND rr.recipient_state = ?" if state else "",
        )
        params = (list(eins) + ([state] if state else [])) * 2
    return cte + template.format(c_where_clause=years, audit_select=audit_select(alias)), params + year_params


def subsets(return_all, eins):
    if return_all:
        yield []
    else:
        for i in range(0, len(eins), 300):
            yield eins[i:i + 300]


BATCH_SIZE = 512


def _dedup_key(row):
    # Local SQLite scalars only, never deserialized. Format 2 encodes by value
    # without tracking object references. Preserve 1 == 1.0 and NULL == NULL.
    values = tuple(int(v) if isinstance(v, float) and v.is_integer() else v for v in row)
    return marshal.dumps(values, 2)


def stream(conn, statements, headers, *, prefix="filer_", recipients=False,
           project=True, limit=None, max_rows=None, dedupe=False, stats=None):
    """Consume a shared raw row budget before deduplication and name projection.

    The combined report counts unique rows beyond the preview for its footer.
    An unnamed temporary database keeps exact deduplication off the source
    connection and bounds Python memory even for a million-row CSV.
    """
    remaining = max_rows if max_rows is not None else limit
    raw = unique = 0
    lookup = _org_names.NameLookup(conn) if project else None
    temporary = closing(sqlite3.connect("")) if dedupe else nullcontext()
    with temporary as seen:
        if seen is not None:
            # Keep the temporary B-tree hot for typical exports. Larger sets
            # spill to the private temporary file without changing the source DB.
            seen.execute("PRAGMA cache_size=-16384")
            seen.execute("CREATE TABLE seen (value BLOB PRIMARY KEY) WITHOUT ROWID")
        for sql, params in statements:
            if remaining is not None:
                if remaining <= 0:
                    break
                sql += "\nLIMIT ?"
                params = [*params, remaining]
            with closing(conn.execute(sql, params)) as cursor:
                while batch := cursor.fetchmany(BATCH_SIZE):
                    raw += len(batch)
                    if remaining is not None:
                        remaining -= len(batch)
                    if seen is not None:
                        batch = [r for r in batch if seen.execute(
                            "INSERT OR IGNORE INTO seen VALUES (?)", (_dedup_key(r),)
                        ).rowcount]
                    count = len(batch)
                    if limit is not None:
                        batch = batch[:max(0, limit - unique)]
                    unique += count
                    if project and batch:
                        _org_names.project_rows(conn, headers, batch, prefix=prefix,
                                                recipients=recipients, lookup=lookup)
                    yield from batch
    if stats is not None:
        stats.update(last_rowcount=unique, capped=max_rows is not None and raw >= max_rows,
                     deduped=raw != unique)
