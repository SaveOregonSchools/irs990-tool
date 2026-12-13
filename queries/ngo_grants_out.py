# queries/ngo_grants_out.py
# Modeled after ngo_core_data_v4, but focused on "grants paid" from the most recent filing per EIN.
# Uses: canonical_by_ein_year, returns, grants
#
# Behavior:
# - If "Return all Non-Profits" is checked, EIN list is ignored and we consider all filers,
#   optionally filtered by filer state and/or tax year range.
# - Otherwise, we consider only the provided EINs.
# - From the resulting candidate (EIN, tax_year) rows, we pick the most recent filing per EIN
#   (max tax_year; tiebreak on return_ts), then list every grant row tied to that filing_id.
#
# Fields referenced (per schema):
# canonical_by_ein_year: ein, tax_year, filing_id, return_type, return_ts, period_end
# returns: filing_id, ein, org_name, dba_name, city, state, zip
# grants_compat_v1: filing_id, recipient_ein, recipient_name, city, state, country, cash_amount, noncash_amount, purpose
#
# Optional enhanced mode keeps filer-EIN search semantics, but displays final
# resolved grant-recipient identity and match audit fields.

from typing import List, Tuple, Iterable
from queries import _filters
from common import preview_limit
from queries import _grant_review_query as review_query
from queries._grant_review_query import open_report as connect_ro

META = {
    "key": "ngo_grants_out",
    "name": "Grants Paid (all filings with grants)",
    "description": (
        "Enter one or more EINs (comma/semicolon/space/newline separated), "
        "or check 'Return all Non-Profits' to ignore EINs. "
        "Optionally filter by filer state (2-letter code) and/or a tax-year range. "
        "For each relevant EIN and tax year, lists every grant paid (from the grants_compat_v1 view)."
    ),
}

BASE_HEADERS = [
    # Filer (grant maker)
    "filer_ein", "filer_org_name", "filer_dba_name",
    "filer_city", "filer_state", "filer_zip",
    "tax_year", "return_type", "period_end", "filing_id",
    # Recipient (grantee)
    "recipient_ein", "recipient_name",
    "recipient_city", "recipient_state", "recipient_country",
    "cash_amount", "noncash_amount", "total_amount",
    "purpose",
]

ENHANCED_AUDIT_HEADERS = review_query.AUDIT_HEADERS
HEADERS = BASE_HEADERS
META["headers"] = HEADERS


def _val_js(val: str) -> str:
    # Safe JS string (basic)
    return repr(val)

def render_fields(form) -> str:
    f = form or {}
    val_eins = f.get("ein_list", "")
    return_all = "checked" if f.get("return_all") in (True, "true", "on", "1") else ""
    use_resolved = review_query.checked(f, "use_resolved_grants", review_query.reviewed_default(f))
    state_val = (f.get("state") or "").upper()
    min_year = str(f.get("min_year") or "")
    max_year = str(f.get("max_year") or "")

    state_options = ["<option value=\"\">(All states)</option>"]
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
          If checked, the EIN list is ignored; results are optionally filtered by filer state and/or tax year. For each EIN, the most recent filing is used.
        </div>
      </div>
      <div style="flex:0 1 260px;">
        {review_query.form_note()}
        <label><input type="checkbox" id="use_resolved_grants" name="use_resolved_grants" {use_resolved}>
          <b>Use enhanced grant-recipient matching</b>
        </label>
        <div style="color:#666; font-size: 90%; margin-top:4px;">
          When checked, recipient columns use resolved grant-recipient matches and exports include match audit fields.
        </div>
      </div>
      <div style="flex:0 1 200px;">
        <label for="state"><b>Filer state filter</b> (2-letter):</label><br>
        <select id="state" name="state" style="min-width:180px;">{state_html}</select>
        <div style="color:#666; font-size: 90%; margin-top:4px;">
          Leave blank for all states.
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
      <label for="ein_list"><b>EIN(s):</b></label><br>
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

# Build the core SQL using CTEs so we can pick the most recent filing per EIN (within filtered candidates).
_SQL_BASE = """
WITH candidates AS (
  SELECT
    c.ein,
    c.tax_year,
    c.filing_id,
    c.return_type,
    c.return_ts,
    c.period_end
  {filing_source}
  {where_clause}
),
candidates_with_grants AS (
  SELECT DISTINCT c.*
  FROM candidates c
  JOIN main.grants_compat_v1 g ON g.filing_id = c.filing_id
)
SELECT
  rf.ein              AS filer_ein,
  rf.org_name         AS filer_org_name,
  rf.dba_name         AS filer_dba_name,
  rf.city             AS filer_city,
  rf.state            AS filer_state,
  rf.zip              AS filer_zip,
  c.tax_year          AS tax_year,
  c.return_type       AS return_type,
  c.period_end        AS period_end,
  c.filing_id         AS filing_id,
  g.recipient_ein     AS recipient_ein,
  g.recipient_name    AS recipient_name,
  g.city              AS recipient_city,
  g.state             AS recipient_state,
  g.country           AS recipient_country,
  g.cash_amount       AS cash_amount,
  g.noncash_amount    AS noncash_amount,
  (COALESCE(g.cash_amount,0) + COALESCE(g.noncash_amount,0)) AS total_amount,
  g.purpose           AS purpose
FROM candidates_with_grants c
JOIN returns rf
  ON rf.filing_id = c.filing_id
JOIN main.grants_compat_v1 g
  ON g.filing_id = c.filing_id
ORDER BY rf.ein, c.tax_year DESC, total_amount DESC, g.recipient_name, g.recipient_ein
"""

_SQL_ENHANCED_TEMPLATE = """
WITH candidates AS (
  SELECT
    c.ein,
    c.tax_year,
    c.filing_id,
    c.return_type,
    c.return_ts,
    c.period_end
  {filing_source}
  {where_clause}
),
candidate_grants AS (
  SELECT DISTINCT
    c.ein,
    c.tax_year,
    c.filing_id,
    c.return_type,
    c.return_ts,
    c.period_end,
    rr.grant_id
  FROM candidates c
  JOIN grant_recipient_resolved rr
    ON rr.grantor_ein = c.ein
   AND rr.filing_id = c.filing_id
),
gsrc AS (
{grant_source}
)
SELECT
  rf.ein              AS filer_ein,
  rf.org_name         AS filer_org_name,
  rf.dba_name         AS filer_dba_name,
  rf.city             AS filer_city,
  rf.state            AS filer_state,
  rf.zip              AS filer_zip,
  c.tax_year          AS tax_year,
  c.return_type       AS return_type,
  c.period_end        AS period_end,
  c.filing_id         AS filing_id,
  gsrc.final_resolved_ein AS recipient_ein,
  COALESCE(NULLIF(gsrc.final_resolved_org_name,''), NULLIF(gsrc.recipient_reported_name,'')) AS recipient_name,
  gsrc.recipient_city AS recipient_city,
  gsrc.recipient_state AS recipient_state,
  CASE
    WHEN NULLIF(TRIM(g.foreign_country_cd),'') IS NOT NULL THEN g.foreign_country_cd
    WHEN COALESCE(NULLIF(TRIM(g.us_state_abbreviation_cd), ''), NULLIF(TRIM(gsrc.recipient_state), '')) IS NOT NULL THEN 'US'
    ELSE g.foreign_country_cd
  END AS recipient_country,
  gsrc.cash_amount    AS cash_amount,
  gsrc.noncash_amount AS noncash_amount,
  (COALESCE(gsrc.cash_amount,0) + COALESCE(gsrc.noncash_amount,0)) AS total_amount,
  gsrc.purpose        AS purpose,
  {audit_select}
FROM candidate_grants c
JOIN returns rf ON rf.filing_id = c.filing_id
JOIN gsrc       ON gsrc.grant_id = c.grant_id
LEFT JOIN main.grants g ON g.id = gsrc.grant_id
ORDER BY rf.ein, c.tax_year DESC, total_amount DESC, recipient_name, recipient_ein
"""


_SQL_ENHANCED = _SQL_ENHANCED_TEMPLATE.replace("{grant_source}", review_query.projection(paid=True))

def headers_for_form(form) -> List[str]:
    return review_query.report_headers(BASE_HEADERS, ENHANCED_AUDIT_HEADERS, review_query.resolved(form))

def export_headers(form) -> List[str]:
    return headers_for_form(form)

def _rows(form, *, project=True, limit=None):
    with connect_ro() as conn:
        return_all, resolved, state, lo, hi = review_query.filters(form)
        template = _SQL_BASE
        if resolved:
            review_query.ensure_enhanced_objects(conn)
            template = _SQL_ENHANCED
            if review_query.exists(conn):
                template = _SQL_ENHANCED_TEMPLATE.replace("{grant_source}", review_query.projection(paid=True, reviewed=True))

        source, prior = _filters.filing_source(conn, state, lo, hi, targeted=not return_all)

        def statements():
            for subset in review_query.subsets(return_all, _filters.eins(form)):
                where, params = _filters.filing_where(return_all, subset, state, lo, hi)
                yield template.format(filing_source=source, where_clause=where,
                                      audit_select=review_query.audit_select("gsrc")), prior + params

        yield from review_query.stream(conn, statements(), BASE_HEADERS, recipients=resolved, project=project, limit=limit)


def profile_rows(ein):
    # Deep Dive ranks the raw payment labels before completing only its top five.
    form = {"ein_list": ein, "use_resolved_grants": "on"}
    return headers_for_form(form), _rows(form, project=False)


def run(form):
    return headers_for_form(form), list(_rows(form, limit=preview_limit(form)))


def export_rows(form) -> Iterable[Tuple]:
    return _rows(form)
