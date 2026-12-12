# queries/ngo_grants_in.py
# Lists grants RECEIVED by orgs.
#
# Drop-in replacement with an optional enhanced matching mode.
#
# v1.28 audit update:
# - Enhanced mode now exposes explicit reported-recipient address/location fields.
# - Enhanced mode joins grant_recipient_ai_decision so exports show AI model,
#   selected candidate id, reason codes, explanation, validation status, and
#   auto_accept.
# - Adds match_reliability_bucket and match_needs_spot_check so AI-adjudicated
#   matches can be filtered and spot-checked downstream.
#
# Legacy mode (default):
#   Uses grants_compat_v1.recipient_ein exactly as before.
#
# Enhanced mode:
#   Uses the grant-recipient resolution layer built by resolve_grant_recipients.py
#   + grant_ai_assist.py apply-decisions. Searches by final resolved recipient EIN
#   rather than only the EIN reported in the source filing.
#
# Required enhanced objects:
#   grant_recipient_resolved
#   grant_recipient_ai_applied
#   grant_recipient_resolved_plus_ai_v1
#
# Behavior:
# - If "Return all Non-Profits" is checked, EIN list is ignored.
#   Optionally filter by RECIPIENT state and/or tax-year range.
# - Otherwise, legacy mode matches provided EINs to g.recipient_ein.
# - Otherwise, enhanced mode matches provided EINs to final_resolved_ein.
# - Shows ALL filings/years with grants (no latest-only compression).

from typing import Iterable, List, Tuple
from queries import _filters
from common import preview_limit
from queries import _grant_review_query as review_query
from queries._grant_review_query import open_report as connect_ro

META = {
    "key": "ngo_grants_in",
    "name": "Grants Received (all filings with grants)",
    "description": (
        "Enter one or more recipient EINs (comma/semicolon/space/newline separated), "
        "or check 'Return all Non-Profits' to ignore EINs. "
        "Optionally filter by RECIPIENT state and/or a tax-year range. "
        "Default mode uses the original grant recipient EIN reported in the filing. "
        "Enhanced mode uses the resolved grant-recipient matching layer, including "
        "deterministic, reported-EIN, and accepted AI-assisted matches."
    ),
}

BASE_HEADERS = [
    # Recipient (grantee)
    "recipient_ein", "recipient_name",
    "recipient_city", "recipient_state", "recipient_country",
    # Grantmaker (filer)
    "grantor_ein", "grantor_org_name", "grantor_dba_name",
    "grantor_city", "grantor_state", "grantor_zip",
    # Filing context
    "tax_year", "return_type", "period_end", "filing_id",
    # Amounts and purpose
    "cash_amount", "noncash_amount", "total_amount",
    "purpose",
]

ENHANCED_AUDIT_HEADERS = review_query.AUDIT_HEADERS
HEADERS = BASE_HEADERS
META["headers"] = HEADERS


def _val_js(val: str) -> str:
    return repr(val)


def render_fields(form) -> str:
    f = form or {}
    val_eins = f.get("ein_list", "")
    return_all = review_query.checked(f, "return_all")
    use_resolved = review_query.checked(f, "use_resolved_grants", review_query.reviewed_default(f))
    state_val = (f.get("state") or "").upper()
    min_year = str(f.get("min_year") or "")
    max_year = str(f.get("max_year") or "")

    state_options = ["<option value=\"\">(All recipient states)</option>"]
    for s in _filters.US_STATES:
        if not s:
            continue
        sel = " selected" if s == state_val else ""
        state_options.append(f"<option value=\"{s}\"{sel}>{s}</option>")
    state_html = "\n".join(state_options)

    return f"""
    <div class="row" style="display:flex; gap:16px; flex-wrap:wrap;">
      <div style="flex:1 1 320px;">
        <label><input type="checkbox" id="return_all" name="return_all" {return_all}>
          <b>Return all Non-Profits</b>
        </label>
        <div style="color:#666; font-size: 90%; margin-top:4px;">
          If checked, the EIN list is ignored; results are optionally filtered by <b>recipient</b> state and/or tax year.
        </div>
      </div>
      <div style="flex:0 1 260px;">
        {review_query.form_note()}
        <label><input type="checkbox" id="use_resolved_grants" name="use_resolved_grants" {use_resolved}>
          <b>Use enhanced grant-recipient matching</b>
        </label>
        <div style="color:#666; font-size: 90%; margin-top:4px;">
          When checked, searches by <code>final_resolved_ein</code> from <code>grant_recipient_resolved_plus_ai_v1</code>.
          When unchecked, uses the original reported <code>recipient_ein</code> from <code>grants_compat_v1</code>.
        </div>
      </div>
      <div style="flex:0 1 220px;">
        <label for="state"><b>Recipient state filter</b> (2-letter):</label><br>
        <select id="state" name="state" style="min-width:200px;">{state_html}</select>
        <div style="color:#666; font-size: 90%; margin-top:4px;">
          Leave blank for all states. In enhanced mode this filters on the recipient location reported in the grant row.
        </div>
      </div>
      <div style="flex:0 1 160px;">
        <label for="min_year"><b>Min tax year</b>:</label><br>
        <input id="min_year" name="min_year" type="number" inputmode="numeric" value="{min_year}" placeholder="e.g. 2019" style="width:140px;">
      </div>
      <div style="flex:0 1 160px;">
        <label for="max_year"><b>Max tax year</b>:</label><br>
        <input id="max_year" name="max_year" type="number" inputmode="numeric" value="{max_year}" placeholder="e.g. 2023" style="width:140px;">
      </div>
    </div>

    <div class="row" style="margin-top:12px;">
      <label for="ein_list"><b>Recipient EIN(s):</b></label><br>
      <textarea id="ein_list" name="ein_list" rows="6" placeholder="e.g. 131624102, 941156365; 52-6043385
123456789"></textarea>
      <script>
        (function() {{
          var el = document.getElementById('ein_list');
          el.value = {_val_js(val_eins)};
          function toggleEins() {{
            var checked = document.getElementById('return_all').checked;
            el.disabled = checked;
            el.style.backgroundColor = checked ? '#f3f3f3' : 'white';
          }}
          document.getElementById('return_all').addEventListener('change', toggleEins);
          toggleEins();
        }})();
      </script>
      <div style="color:#666; font-size: 90%; margin-top:4px;">
        Separate by commas, semicolons, spaces, or new lines. Non-digits ignored; valid 9-digit EINs are kept.
      </div>
    </div>
    """


# ---------------------------------------------------------------------------
# Legacy SQL: original grants_compat_v1 behavior.
# ---------------------------------------------------------------------------

_SQL_LEGACY = """
WITH gsrc AS (
  SELECT
    g.filing_id,
    g.recipient_ein,
    g.recipient_name,
    g.city    AS recipient_city,
    g.state   AS recipient_state,
    g.country AS recipient_country,
    g.cash_amount,
    g.noncash_amount,
    g.purpose
  FROM main.grants_compat_v1 g
  {g_where_clause}
)
SELECT
  -- Recipient
  gsrc.recipient_ein         AS recipient_ein,
  gsrc.recipient_name        AS recipient_name,
  gsrc.recipient_city        AS recipient_city,
  gsrc.recipient_state       AS recipient_state,
  gsrc.recipient_country     AS recipient_country,

  -- Grantmaker (filer)
  rf.ein                     AS grantor_ein,
  rf.org_name                AS grantor_org_name,
  rf.dba_name                AS grantor_dba_name,
  rf.city                    AS grantor_city,
  rf.state                   AS grantor_state,
  rf.zip                     AS grantor_zip,

  -- Filing context
  c.tax_year                 AS tax_year,
  c.return_type              AS return_type,
  c.period_end               AS period_end,
  c.filing_id                AS filing_id,

  -- Amounts & purpose
  gsrc.cash_amount           AS cash_amount,
  gsrc.noncash_amount        AS noncash_amount,
  (COALESCE(gsrc.cash_amount,0) + COALESCE(gsrc.noncash_amount,0)) AS total_amount,
  gsrc.purpose               AS purpose

FROM gsrc
JOIN canonical_by_ein_year c ON c.filing_id = gsrc.filing_id
JOIN returns rf              ON rf.filing_id = c.filing_id
{c_where_clause}
ORDER BY recipient_ein, c.tax_year DESC, total_amount DESC, grantor_org_name, grantor_ein
"""


# ---------------------------------------------------------------------------
# Enhanced SQL: final resolved recipient EIN/name.
#
# For specific EIN searches, use a UNION that can take advantage of indexes on:
#   grant_recipient_ai_applied(selected_ein)
#   grant_recipient_resolved(resolved_ein)
#
# For Return All mode, use one scan over the resolved/apply layer.
# ---------------------------------------------------------------------------

_ENHANCED_SELECT = """
SELECT
  -- Final recipient identity used for searching/reporting
  gsrc.final_resolved_ein AS recipient_ein,
  COALESCE(NULLIF(gsrc.final_resolved_org_name,''), NULLIF(gsrc.recipient_reported_name,'')) AS recipient_name,
  gsrc.recipient_city AS recipient_city,
  gsrc.recipient_state AS recipient_state,
  CASE
    WHEN NULLIF(TRIM(g.foreign_country_cd),'') IS NOT NULL THEN g.foreign_country_cd
    WHEN COALESCE(NULLIF(TRIM(g.us_state_abbreviation_cd), ''), NULLIF(TRIM(gsrc.recipient_state), '')) IS NOT NULL THEN 'US'
    ELSE g.foreign_country_cd
  END AS recipient_country,

  -- Grantmaker (filer)
  rf.ein                     AS grantor_ein,
  rf.org_name                AS grantor_org_name,
  rf.dba_name                AS grantor_dba_name,
  rf.city                    AS grantor_city,
  rf.state                   AS grantor_state,
  rf.zip                     AS grantor_zip,

  -- Filing context
  c.tax_year                 AS tax_year,
  c.return_type              AS return_type,
  c.period_end               AS period_end,
  c.filing_id                AS filing_id,

  -- Amounts & purpose
  gsrc.cash_amount           AS cash_amount,
  gsrc.noncash_amount        AS noncash_amount,
  (COALESCE(gsrc.cash_amount,0) + COALESCE(gsrc.noncash_amount,0)) AS total_amount,
  gsrc.purpose               AS purpose,

  -- Enhanced match audit columns
  {audit_select}
FROM gsrc
JOIN canonical_by_ein_year c ON c.filing_id = gsrc.filing_id
JOIN returns rf              ON rf.filing_id = c.filing_id
LEFT JOIN main.grants g      ON g.id = gsrc.grant_id
{c_where_clause}
ORDER BY recipient_ein, c.tax_year DESC, total_amount DESC, grantor_org_name, grantor_ein
"""

def headers_for_form(form) -> List[str]:
    return review_query.report_headers(BASE_HEADERS, ENHANCED_AUDIT_HEADERS, review_query.resolved(form))


def export_headers(form) -> List[str]:
    return headers_for_form(form)


def _build_enhanced_sql(return_all, eins, state, min_year, max_year, *, reviewed=False):
    return review_query.received_sql(
        _ENHANCED_SELECT, return_all, eins, state, min_year, max_year, alias="gsrc", reviewed=reviewed
    )


def _rows(form, *, project=True, limit=None):
    with connect_ro() as conn:
        return_all, resolved, state, lo, hi = review_query.filters(form)
        eins = _filters.eins(form)
        if resolved:
            review_query.ensure_enhanced_objects(conn)
            statement = _build_enhanced_sql(return_all, eins, state, lo, hi, reviewed=review_query.exists(conn))
        else:
            statement = review_query.received_sql(_SQL_LEGACY, return_all, eins, state, lo, hi)
        yield from review_query.stream(conn, [statement], BASE_HEADERS, prefix="grantor_",
                                   recipients=resolved, project=project, limit=limit)


def profile_rows(ein):
    # Deep Dive ranks the raw payment labels before completing only its top five.
    form = {"ein_list": ein, "use_resolved_grants": "on"}
    return headers_for_form(form), list(_rows(form, project=False))


def run(form):
    return headers_for_form(form), list(_rows(form, limit=preview_limit(form)))


def export_rows(form) -> Iterable[Tuple]:
    return _rows(form)
