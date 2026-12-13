# queries/filings_by_eins.py
from typing import List, Iterable, Tuple
from queries import _filters
from queries._rows import open_report as connect_ro
from queries import _rows
from common import preview_limit

META = {
    "key": "filings_by_eins",
    "name": "Filings by EIN(s)",
    "description": (
        "Enter one or more EINs (comma/semicolon/space/newline separated). "
        "Returns EIN, tax year, filing type, filing_id, and org name."
    ),
}

HEADERS = ["ein", "org_name", "tax_year", "filing_type", "filing_id"]

def render_fields(form) -> str:
    val = (form or {}).get("ein_list", "")
    return f"""
    <div class="row">
      <label for="ein_list"><b>EIN(s):</b></label><br>
      <textarea id="ein_list" name="ein_list" rows="6" placeholder="e.g. 131624102, 941156365; 52-6043385
123456789"></textarea>
      <script>document.getElementById('ein_list').value = {val!r};</script>
      <div style="color:#666; font-size: 90%; margin-top:4px;">
        Separate by commas, semicolons, spaces, or new lines. Non-digits ignored; we’ll keep valid 9-digit EINs.
      </div>
    </div>
    """

_SQL_TEMPLATE = """
    SELECT c.ein,
           r.org_name AS org_name,
           c.tax_year,
           c.return_type AS filing_type,
           c.filing_id
    FROM canonical_by_ein_year c
    LEFT JOIN returns r ON r.filing_id = c.filing_id
    WHERE c.ein IN ({placeholders})
    ORDER BY c.ein, c.tax_year DESC, c.filing_id
"""

def _query(form, *, limit=None):
    eins = _filters.eins(form)
    if not eins:
        return

    def statements():
        for subset in _rows.subsets(False, eins):
            yield _SQL_TEMPLATE.format(placeholders=",".join("?" for _ in subset)), subset

    with connect_ro() as conn:
        yield from _rows.stream(conn, statements(), HEADERS, limit=limit, prefix="")


def run(form) -> Tuple[List[str], List[Tuple]]:
    return HEADERS, list(_query(form, limit=preview_limit(form)))


def export_rows(form) -> Iterable[Tuple]:
    return _query(form)
