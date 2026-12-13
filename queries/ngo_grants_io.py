# queries/ngo_grants_io.py
# Combined "grants paid" + "grants received" with:
#  - UI max rows (default 1,048,000), cap enforced across chunks
#  - Rowcount summary exposed via META["post_query_html"]
#  - latest_filer_org_name (most recent org_name for the filer EIN in result scope)
#  - NEW: "Remove duplicate rows" toggle (ON by default). Dedupe keeps first occurrence.
#
# Uses: canonical_by_ein_year, returns, grants_compat_v1
# Aligns with separate "in" and "out" modules' semantics.  (See your originals)
# Optional enhanced mode uses the resolved grant-recipient matching layer for
# recipient identity and for received-side EIN matching.
#
from typing import List, Tuple, Iterable
from queries import _filters
from common import preview_limit
from flask import has_request_context
from queries import _grant_review_query as review_query
from queries._grant_review_query import open_report as connect_ro

META = {
    "key": "ngo_grants_io",
    "name": "Grants Paid/Received (combined, with dedupe)",
    "description": (
        "Enter EINs (comma/semicolon/space/newline), choose Paid / Received / Both, "
        "or check 'Return all Non-Profits' to ignore EINs. Filters: filer state (Paid), "
        "recipient state (Received), tax-year range, Max rows, optional enhanced grant-recipient matching, "
        "and an option to remove duplicate rows. "
        "Adds latest_filer_org_name (from the filer's most-recent filing within result scope) and shows row count."
    ),
}

BASE_HEADERS = [
    # Filer (grant maker) — outs order, with latest_filer_org_name after filer_org_name
    "filer_ein", "filer_org_name", "latest_filer_org_name", "filer_dba_name",
    "filer_city", "filer_state", "filer_zip",
    "tax_year", "return_type", "period_end", "filing_id",
    # Recipient (grantee)
    "recipient_ein", "recipient_name",
    "recipient_city", "recipient_state", "recipient_country",
    # Amounts & purpose
    "cash_amount", "noncash_amount", "total_amount",
    "purpose",
]

ENHANCED_AUDIT_HEADERS = review_query.AUDIT_HEADERS
HEADERS = BASE_HEADERS
META["headers"] = HEADERS


DEFAULT_MAX_ROWS = 1_048_000

def _val_js(val: str) -> str:
    return repr(val)

def render_fields(form) -> str:
    f = form or {}
    val_eins = f.get("ein_list", "")
    return_all = "checked" if f.get("return_all") in (True, "true", "on", "1") else ""
    use_resolved = review_query.checked(f, "use_resolved_grants", review_query.reviewed_default(f))

    # Mode
    mode = (f.get("mode") or "both").lower()
    def _sel(x): return " selected" if mode == x else ""

    # Filters
    filer_state_val = (f.get("filer_state") or "").upper()
    recipient_state_val = (f.get("recipient_state") or "").upper()
    min_year = str(f.get("min_year") or "")
    max_year = str(f.get("max_year") or "")

    # Max rows
    max_rows_val = str(f.get("max_rows") or DEFAULT_MAX_ROWS)

    # Dedupe toggle
    dedupe_checked = "checked" if f.get("dedupe") not in ("false", "", None) else ""  # default ON

    def _state_options(selected: str) -> str:
        opts = ['<option value="">(All)</option>']
        for s in _filters.US_STATES:
            if not s: continue
            sel = " selected" if s == selected else ""
            opts.append(f'<option value="{s}"{sel}>{s}</option>')
        return "\n".join(opts)

    return f"""
    <div class="row" style="display:flex; gap:16px; flex-wrap:wrap;">
      <div style="flex:1 1 320px;">
        <label><input type="checkbox" id="return_all" name="return_all" {return_all}>
          <b>Return all Non-Profits</b>
        </label>
        <div style="color:#666; font-size: 90%; margin-top:4px;">
          If checked, the EIN list is ignored. Use the state/year filters below.
        </div>
      </div>

      <div style="flex:0 1 220px;">
        <label for="mode"><b>Show grants</b>:</label><br>
        <select id="mode" name="mode" style="min-width:200px;">
          <option value="paid"{_sel("paid")}>Paid (grants issued by filer EINs)</option>
          <option value="received"{_sel("received")}>Received (grants received by recipient EINs)</option>
          <option value="both"{_sel("both")}>Both</option>
        </select>
        <div style="color:#666; font-size: 90%; margin-top:4px;">Applies to how EINs are matched.</div>
      </div>

      <div style="flex:0 1 260px;">
        {review_query.form_note()}
        <label><input type="checkbox" id="use_resolved_grants" name="use_resolved_grants" {use_resolved}>
          <b>Use enhanced grant-recipient matching</b>
        </label>
        <div style="color:#666; font-size: 90%; margin-top:4px;">
          Received mode searches by final resolved recipient EIN; paid mode displays resolved recipient identity.
        </div>
      </div>

      <div style="flex:0 1 180px;">
        <label for="filer_state"><b>Filer state</b> (Paid mode):</label><br>
        <select id="filer_state" name="filer_state" style="min-width:160px;">{_state_options(filer_state_val)}</select>
      </div>

      <div style="flex:0 1 200px;">
        <label for="recipient_state"><b>Recipient state</b> (Received mode):</label><br>
        <select id="recipient_state" name="recipient_state" style="min-width:180px;">{_state_options(recipient_state_val)}</select>
      </div>

      <div style="flex:0 1 140px;">
        <label for="min_year"><b>Min tax year</b>:</label><br>
        <input id="min_year" name="min_year" type="number" inputmode="numeric" value="{min_year}" placeholder="e.g. 2019" style="width:120px;">
      </div>

      <div style="flex:0 1 140px;">
        <label for="max_year"><b>Max tax year</b>:</label><br>
        <input id="max_year" name="max_year" type="number" inputmode="numeric" value="{max_year}" placeholder="e.g. 2023" style="width:120px;">
      </div>

      <div style="flex:0 1 180px;">
        <label for="max_rows"><b>Max rows</b>:</label><br>
        <input id="max_rows" name="max_rows" type="number" inputmode="numeric" value="{max_rows_val}" style="width:160px;">
        <div style="color:#666; font-size: 90%; margin-top:4px;">Default {DEFAULT_MAX_ROWS:,} (Excel-ish limit).</div>
      </div>

      <div style="flex:0 1 240px; align-self:flex-end;">
        <label><input type="checkbox" id="dedupe" name="dedupe" {dedupe_checked}>
          <b>Remove duplicate rows</b> (default)
        </label>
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

def _parse_filters(form):
    f = form or {}
    return_all = _filters.checked(f)
    mode = (f.get("mode") or "both").lower()
    if mode not in ("paid", "received", "both"):
        mode = "both"
    use_resolved = review_query.resolved(f)

    filer_state = _filters.state(f, "filer_state")
    recipient_state = _filters.state(f, "recipient_state")
    min_year, max_year = _filters.years(f)
    max_rows = _filters.integer(f.get("max_rows")) or DEFAULT_MAX_ROWS
    if max_rows <= 0:
        max_rows = DEFAULT_MAX_ROWS

    dedupe = f.get("dedupe") not in ("false", "", None)
    return return_all, mode, use_resolved, filer_state, recipient_state, min_year, max_year, max_rows, dedupe

def headers_for_form(form) -> List[str]:
    return review_query.report_headers(BASE_HEADERS, ENHANCED_AUDIT_HEADERS, review_query.resolved(form))

def export_headers(form) -> List[str]:
    return headers_for_form(form)

# ---- SQL templates ----
# For performance: compute latest org_name only for EINs that actually appear in the current result.
_SQL_PAID = """
WITH candidates AS (
  SELECT c.ein, c.tax_year, c.filing_id, c.return_type, c.period_end, c.return_ts
  {filing_source}
  {where_clause}
),
candidates_with_grants AS (
  SELECT DISTINCT c.*
  FROM candidates c
  JOIN main.grants_compat_v1 g ON g.filing_id = c.filing_id
),
ein_pool AS (
  SELECT DISTINCT rf.ein AS ein
  FROM candidates_with_grants c
  JOIN returns rf ON rf.filing_id = c.filing_id
),
latest_names AS (
  SELECT ln_ein, ln_org_name FROM (
    SELECT
      c2.ein AS ln_ein,
      rf2.org_name AS ln_org_name,
      ROW_NUMBER() OVER (PARTITION BY c2.ein ORDER BY c2.tax_year DESC, c2.return_ts DESC) AS rn
    FROM canonical_by_ein_year c2
    JOIN returns rf2 ON rf2.filing_id = c2.filing_id
    JOIN ein_pool ep ON ep.ein = c2.ein
  ) t WHERE rn = 1
)
SELECT
  rf.ein              AS filer_ein,
  rf.org_name         AS filer_org_name,
  ln.ln_org_name      AS latest_filer_org_name,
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
JOIN returns rf         ON rf.filing_id = c.filing_id
JOIN main.grants_compat_v1 g ON g.filing_id = c.filing_id
JOIN latest_names ln    ON ln.ln_ein    = rf.ein
ORDER BY rf.ein, c.tax_year DESC, total_amount DESC, g.recipient_name, g.recipient_ein
"""

_SQL_RECEIVED = """
WITH gsrc AS (
  SELECT
    g.filing_id,
    g.recipient_ein,
    g.recipient_name,
    g.city      AS recipient_city,
    g.state     AS recipient_state,
    g.country   AS recipient_country,
    g.cash_amount,
    g.noncash_amount,
    g.purpose
  FROM main.grants_compat_v1 g
  {g_where_clause}
),
joined AS (
  SELECT
    g.*,
    c.tax_year,
    c.return_type,
    c.period_end
  FROM gsrc g
  JOIN canonical_by_ein_year c ON c.filing_id = g.filing_id
  {c_where_clause}
),
ein_pool AS (
  SELECT DISTINCT rf.ein AS ein
  FROM joined j
  JOIN returns rf ON rf.filing_id = j.filing_id
),
latest_names AS (
  SELECT ln_ein, ln_org_name FROM (
    SELECT
      c2.ein AS ln_ein,
      rf2.org_name AS ln_org_name,
      ROW_NUMBER() OVER (PARTITION BY c2.ein ORDER BY c2.tax_year DESC, c2.return_ts DESC) AS rn
    FROM canonical_by_ein_year c2
    JOIN returns rf2 ON rf2.filing_id = c2.filing_id
    JOIN ein_pool ep ON ep.ein = c2.ein
  ) t WHERE rn = 1
)
SELECT
  rf.ein              AS filer_ein,
  rf.org_name         AS filer_org_name,
  ln.ln_org_name      AS latest_filer_org_name,
  rf.dba_name         AS filer_dba_name,
  rf.city             AS filer_city,
  rf.state            AS filer_state,
  rf.zip              AS filer_zip,
  j.tax_year          AS tax_year,
  j.return_type       AS return_type,
  j.period_end        AS period_end,
  j.filing_id         AS filing_id,
  j.recipient_ein     AS recipient_ein,
  j.recipient_name    AS recipient_name,
  j.recipient_city    AS recipient_city,
  j.recipient_state   AS recipient_state,
  j.recipient_country AS recipient_country,
  j.cash_amount       AS cash_amount,
  j.noncash_amount    AS noncash_amount,
  (COALESCE(j.cash_amount,0) + COALESCE(j.noncash_amount,0)) AS total_amount,
  j.purpose           AS purpose
FROM joined j
JOIN returns rf      ON rf.filing_id = j.filing_id
JOIN latest_names ln ON ln.ln_ein    = rf.ein
ORDER BY rf.ein, j.tax_year DESC, total_amount DESC, j.recipient_name, j.recipient_ein
"""

_ENHANCED_PAID_GSRC_CTE_BODY = review_query.projection(paid=True)

_SQL_PAID_ENHANCED = """
WITH candidates AS (
  SELECT c.ein, c.tax_year, c.filing_id, c.return_type, c.period_end, c.return_ts
  {filing_source}
  {where_clause}
),
candidate_grants AS (
  SELECT DISTINCT
    c.ein,
    c.tax_year,
    c.filing_id,
    c.return_type,
    c.period_end,
    c.return_ts,
    rr.grant_id
  FROM candidates c
  JOIN grant_recipient_resolved rr
    ON rr.grantor_ein = c.ein
   AND rr.filing_id = c.filing_id
),
ein_pool AS (
  SELECT DISTINCT rf.ein AS ein
  FROM candidate_grants c
  JOIN returns rf ON rf.filing_id = c.filing_id
),
latest_names AS (
  SELECT ln_ein, ln_org_name FROM (
    SELECT
      c2.ein AS ln_ein,
      rf2.org_name AS ln_org_name,
      ROW_NUMBER() OVER (PARTITION BY c2.ein ORDER BY c2.tax_year DESC, c2.return_ts DESC) AS rn
    FROM canonical_by_ein_year c2
    JOIN returns rf2 ON rf2.filing_id = c2.filing_id
    JOIN ein_pool ep ON ep.ein = c2.ein
  ) t WHERE rn = 1
),
gsrc AS (
{paid_gsrc_cte_body}
)
SELECT
  rf.ein              AS filer_ein,
  rf.org_name         AS filer_org_name,
  ln.ln_org_name      AS latest_filer_org_name,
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
JOIN returns rf      ON rf.filing_id = c.filing_id
JOIN latest_names ln ON ln.ln_ein    = rf.ein
JOIN gsrc            ON gsrc.grant_id = c.grant_id
LEFT JOIN main.grants g ON g.id = gsrc.grant_id
ORDER BY rf.ein, c.tax_year DESC, total_amount DESC, recipient_name, recipient_ein
"""

_SQL_RECEIVED_ENHANCED_SELECT = """
, joined AS (
  SELECT
    gsrc.*,
    c.tax_year,
    c.return_type,
    c.period_end
  FROM gsrc
  JOIN canonical_by_ein_year c ON c.filing_id = gsrc.filing_id
  {c_where_clause}
),
ein_pool AS (
  SELECT DISTINCT rf.ein AS ein
  FROM joined j
  JOIN returns rf ON rf.filing_id = j.filing_id
),
latest_names AS (
  SELECT ln_ein, ln_org_name FROM (
    SELECT
      c2.ein AS ln_ein,
      rf2.org_name AS ln_org_name,
      ROW_NUMBER() OVER (PARTITION BY c2.ein ORDER BY c2.tax_year DESC, c2.return_ts DESC) AS rn
    FROM canonical_by_ein_year c2
    JOIN returns rf2 ON rf2.filing_id = c2.filing_id
    JOIN ein_pool ep ON ep.ein = c2.ein
  ) t WHERE rn = 1
)
SELECT
  rf.ein              AS filer_ein,
  rf.org_name         AS filer_org_name,
  ln.ln_org_name      AS latest_filer_org_name,
  rf.dba_name         AS filer_dba_name,
  rf.city             AS filer_city,
  rf.state            AS filer_state,
  rf.zip              AS filer_zip,
  j.tax_year          AS tax_year,
  j.return_type       AS return_type,
  j.period_end        AS period_end,
  j.filing_id         AS filing_id,
  j.final_resolved_ein AS recipient_ein,
  COALESCE(NULLIF(j.final_resolved_org_name,''), NULLIF(j.recipient_reported_name,'')) AS recipient_name,
  j.recipient_city    AS recipient_city,
  j.recipient_state   AS recipient_state,
  CASE
    WHEN NULLIF(TRIM(g.foreign_country_cd),'') IS NOT NULL THEN g.foreign_country_cd
    WHEN COALESCE(NULLIF(TRIM(g.us_state_abbreviation_cd), ''), NULLIF(TRIM(j.recipient_state), '')) IS NOT NULL THEN 'US'
    ELSE g.foreign_country_cd
  END AS recipient_country,
  j.cash_amount       AS cash_amount,
  j.noncash_amount    AS noncash_amount,
  (COALESCE(j.cash_amount,0) + COALESCE(j.noncash_amount,0)) AS total_amount,
  j.purpose           AS purpose,
{audit_select}
FROM joined j
JOIN returns rf      ON rf.filing_id = j.filing_id
JOIN latest_names ln ON ln.ln_ein    = rf.ein
LEFT JOIN main.grants g ON g.id = j.grant_id
ORDER BY rf.ein, j.tax_year DESC, total_amount DESC, recipient_name, recipient_ein
"""

def _build_received_enhanced_sql(return_all, eins, recipient_state, min_year, max_year, *, reviewed=False):
    return review_query.received_sql(
        _SQL_RECEIVED_ENHANCED_SELECT, return_all, eins, recipient_state,
        min_year, max_year, alias="j", reviewed=reviewed,
    )


def _rows(form, *, limit=None, stats=None):
    return_all, mode, resolved, filer_state, recipient_state, lo, hi, cap, dedupe = _parse_filters(form)
    eins = [] if return_all else _filters.eins(form)
    with connect_ro() as conn:
        if resolved:
            review_query.ensure_enhanced_objects(conn)
        reviewed = resolved and review_query.exists(conn)

        def statements():
            if mode in ("paid", "both"):
                source, prior = _filters.filing_source(conn, filer_state, lo, hi, targeted=not return_all)
                for subset in review_query.subsets(return_all, eins):
                    where, params = _filters.filing_where(return_all, subset, filer_state, lo, hi)
                    if resolved:
                        sql = _SQL_PAID_ENHANCED.format(
                            filing_source=source, where_clause=where,
                            paid_gsrc_cte_body=review_query.projection(paid=True, reviewed=reviewed),
                            audit_select=review_query.audit_select("gsrc"),
                        )
                    else:
                        sql = _SQL_PAID.format(filing_source=source, where_clause=where)
                    yield sql, prior + params
            if mode in ("received", "both"):
                for subset in review_query.subsets(return_all, eins):
                    if resolved:
                        yield _build_received_enhanced_sql(return_all, subset, recipient_state, lo, hi, reviewed=reviewed)
                    else:
                        yield review_query.received_sql(_SQL_RECEIVED, return_all, subset, recipient_state, lo, hi)

        yield from review_query.stream(conn, statements(), BASE_HEADERS, recipients=resolved, limit=limit,
                                   max_rows=cap, dedupe=dedupe, stats=stats)


def run(form) -> Tuple[List[str], List[Tuple]]:
    # The web console displays the preview count only. Direct callers may
    # still request the historical exact footer and raw-cap metadata.
    if has_request_context():
        return headers_for_form(form), list(_rows(form, limit=preview_limit(form)))
    stats = {}
    rows = list(_rows(form, limit=preview_limit(form), stats=stats))
    META.update(stats)
    META["post_query_html"] = (
        f"<div style='margin-top:8px;color:#444;'>Returned <b>{stats['last_rowcount']:,}</b> row(s)"
        f"{' (deduped)' if stats['deduped'] else ''}"
        f"{' (capped)' if stats['capped'] else ''}.</div>"
    )
    return headers_for_form(form), rows


def export_rows(form) -> Iterable[Tuple]:
    return _rows(form)
