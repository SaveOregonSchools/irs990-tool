# queries/ngo_related_orgs_sched_r.py
# Schedule R: list related orgs for one/more filers (EINs), or for all filers in a State,
# optionally within a tax-year range. Excludes "Unrelated Taxable Partnership" by default.

from contextlib import closing
from html import escape
from typing import List, Tuple, Iterable

import common
import schedule_r
from common import preview_limit
from queries import _filters, _rows
from queries._org_names import business_name_sql

META = {
    "key": "ngo_related_orgs_sched_r",
    "name": "Schedule R: Related Orgs (by EINs or State + Year Range)",
    "description": (
        "Enter one or more EINs (comma/semicolon/space/newline separated), or choose a filer state "
        "and an optional tax-year range. Returns one row per related-organization entry from Schedule R "
        "(Disregarded Entities, Related Tax-Exempt, Related Taxable Corps/Trusts, Related Taxable Partnerships, "
        "and Transactions with Related Orgs). Unrelated taxable partnerships (Part VI) are excluded by default. "
        "Part I income and assets are already included in the filer's totals. Ownership is shown as filed."
    ),
}

# One projection drives both the displayed and exported columns.
_CONTROLLER_NAME = business_name_sql(*(f"sr.{column}" for column in schedule_r.CONTROLLER))
COLUMNS = {
    "filer_ein": "sr.filer_ein",
    "filer_tax_year": "sr.filer_tax_year",
    "relationship_category": "sr.relationship_category",
    "related_ein": "sr.related_ein",
    "related_name": business_name_sql("sr.related_name_line1", "sr.related_name_line2"),
    "primary_activities": "sr.primary_activities_txt",
    "direct_controlling_entity": f"COALESCE(NULLIF({_CONTROLLER_NAME}, ''), sr.direct_controlling_nacd)",
    "ownership_pct": "sr.ownership_pct",
    "controlled_org_ind": "sr.controlled_organization_ind",
    "total_income_amt": "sr.total_income_amt",
    "end_of_year_assets_amt": "sr.end_of_year_assets_amt",
    "share_of_total_income_amt": "sr.share_of_total_income_amt",
    "share_of_eoy_assets_amt": "sr.share_of_eoyassets_amt",
    "transaction_type": "sr.transaction_type_txt",
    "involved_amt": "sr.involved_amt",
    "method_of_amount_determination": "sr.method_of_amount_determination_txt",
    "exempt_code_section": "sr.exempt_code_section_txt",
    "public_charity_status": "sr.public_charity_status_txt",
    "entity_type": "sr.entity_type_txt",
    "general_or_managing_partner_ind": "sr.general_or_managing_partner_ind",
    "disproportionate_allocations_ind": "sr.disproportionate_allocations_ind",
    "all_partners_c3s_ind": "sr.all_partners_c3s_ind",
    "predominant_income_type": "sr.predominant_income_type_txt",
    "ubi_code_v_amt": "sr.ubicode_vamt",
    "address_line1": "sr.address_line1_txt",
    "address_line2": "sr.address_line2_txt",
    "city": "sr.city_nm",
    "state_abbrev": "sr.state_abbreviation_cd",
    "province_or_state": "sr.province_or_state_nm",
    "postal_code": "COALESCE(sr.zipcd, sr.foreign_postal_cd)",
    "country": "COALESCE(sr.country_cd, CASE WHEN sr.state_abbreviation_cd IS NOT NULL THEN 'US' END)",
    "domicile_state": "sr.legal_domicile_state_cd",
    "domicile_country": "sr.legal_domicile_foreign_country_cd",
    "filing_id": "sr.filing_id",
}
HEADERS = list(COLUMNS)
META["headers"] = HEADERS


def connect_ro():
    return closing(common.connect_ro(disk_temp=True, with_schedule_r=True))


def render_fields(form) -> str:
    f = form or {}
    val_eins = str(f.get("ein_list") or "")
    state_val = _filters.state(f)
    min_year = escape(str(f.get("min_year") or ""))
    max_year = escape(str(f.get("max_year") or ""))
    include_unrelated = _filters.checked(f, "include_unrelated")

    state_options = ['<option value="">(All filers’ states)</option>']
    for s in _filters.US_STATES:
        if not s:
            continue
        sel = " selected" if s == state_val else ""
        state_options.append(f'<option value="{s}"{sel}>{s}</option>')
    state_html = "\n".join(state_options)

    checked = "checked" if include_unrelated else ""
    return f"""
    <div class="row" style="display:flex; gap:16px; flex-wrap:wrap;">
      <div style="flex:0 1 220px;">
        <label for="state"><b>Filer state</b> (2-letter):</label><br>
        <select id="state" name="state" style="min-width:200px;">{state_html}</select>
        <div style="color:#666; font-size: 90%; margin-top:4px;">
          Provide a state <i>or</i> EINs. If both are blank, no results will be returned.
        </div>
      </div>
      <div style="flex:0 1 160px;">
        <label for="min_year"><b>Min tax year</b>:</label><br>
        <input id="min_year" name="min_year" type="number" inputmode="numeric" value="{min_year}" placeholder="e.g. 2018" style="width:140px;">
      </div>
      <div style="flex:0 1 160px;">
        <label for="max_year"><b>Max tax year</b>:</label><br>
        <input id="max_year" name="max_year" type="number" inputmode="numeric" value="{max_year}" placeholder="e.g. 2023" style="width:140px;">
      </div>
      <div style="flex:1 1 260px; align-self:flex-end;">
        <label><input type="checkbox" id="include_unrelated" name="include_unrelated" {checked}>
          Include Schedule R <b>Unrelated Taxable Partnerships</b> (Part VI)
        </label>
      </div>
    </div>

    <div class="row" style="margin-top:12px;">
      <label for="ein_list"><b>EIN(s):</b></label><br>
      <textarea id="ein_list" name="ein_list" rows="6" placeholder="e.g. 131624102, 941156365; 52-6043385">{escape(val_eins)}</textarea>
      <div style="color:#666; font-size: 90%; margin-top:4px;">
        Separate by commas, semicolons, spaces, or new lines. Non-digits ignored; valid 9-digit EINs are kept.
      </div>
    </div>
    """


def _parts(conn, include_unrelated):
    # Drive each indexed lookup from the selected filings. Joining a statewide
    # selection to the expanded UNION view can materialize every Schedule R row.
    schemas = {row[1] for row in conn.execute("PRAGMA database_list")}
    schema = "schedule_history" if "schedule_history" in schemas else "main"
    for group in schedule_r.GROUPS:
        if not include_unrelated and group.tag == "UnrelatedOrgTxblPartnershipGrp":
            continue
        columns = {r[1] for r in conn.execute(f"PRAGMA {schema}.table_info({group.table})")}
        projection = schedule_r.projection(group, columns)
        yield f"""SELECT c.ein AS filer_ein, c.tax_year AS filer_tax_year, {projection}
                  FROM candidates c CROSS JOIN {schema}.{group.table} r ON r.filing_id=c.filing_id"""


def _sql(conn, source, include_unrelated):
    parts = "\nUNION ALL\n".join(_parts(conn, include_unrelated))
    fields = ", ".join(f"{value} AS {key}" for key, value in COLUMNS.items())
    return f"""
        WITH candidates AS MATERIALIZED (
            SELECT c.ein, c.tax_year, c.filing_id {source} {{where_clause}}
        ), sr AS ({parts})
        SELECT {fields} FROM sr
        ORDER BY sr.filer_ein, sr.filer_tax_year DESC, sr.relationship_category, related_name
    """


def _parse_filters(form):
    return _filters.state(form), *_filters.years(form), _filters.checked(form, "include_unrelated")


def _build_where_for_candidates(eins, state, min_year, max_year):
    # Schedule R permits a state alone, but never a search by year alone.
    return _filters.filing_where(bool(state and not eins), eins, state, min_year, max_year)


def _query(form, *, limit=None):
    state, lo, hi, include_unrelated = _parse_filters(form)
    eins = _filters.eins(form)
    if not eins and not state:
        return
    with connect_ro() as conn:
        source, prior = _filters.filing_source(conn, state, lo, hi, targeted=bool(eins))

        query = _sql(conn, source, include_unrelated)

        def statements():
            for subset in _rows.subsets(not eins, eins):
                where, params = _build_where_for_candidates(subset, state, lo, hi)
                yield query.format(where_clause=where), prior + params

        yield from _rows.stream(conn, statements(), HEADERS, project=False, limit=limit)


def run(form) -> Tuple[List[str], List[Tuple]]:
    return HEADERS, list(_query(form, limit=preview_limit(form)))


def export_rows(form) -> Iterable[Tuple]:
    return _query(form)
