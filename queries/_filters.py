"""Bound parameters and common console filters for canonical IRS filings."""

from common import normalize_eins


US_STATES = [
    "", "AL","AK","AZ","AR","CA","CO","CT","DE","DC","FL","GA","HI","ID","IL","IN","IA",
    "KS","KY","LA","ME","MD","MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ","NM","NY",
    "NC","ND","OH","OK","OR","PA","RI","SC","SD","TN","TX","UT","VT","VA","WA","WV","WI","WY"
]


def eins(form):
    return normalize_eins((form or {}).get("ein_list", ""))


def checked(form, key="return_all"):
    return (form or {}).get(key) in (True, "true", "on", "1")


def state(form, key="state"):
    value = ((form or {}).get(key) or "").strip().upper()
    return value if value and value in US_STATES else None


def integer(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def years(form):
    f = form or {}
    lo, hi = integer(f.get("min_year")), integer(f.get("max_year"))
    if lo and not hi:
        hi = lo
    elif hi and not lo:
        lo = hi
    return (hi, lo) if lo and hi and lo > hi else (lo, hi)


def basic(form):
    return checked(form), state(form), *years(form)


def filing_clauses(eins, state, min_year, max_year, *, core=False):
    """The caller decides which identifiers are required for its search."""
    clauses, params = [], []
    filing, address = ("t", "t") if core else ("c", "r")
    if eins:
        placeholders = ",".join("?" for _ in eins)
        clauses.append(f"{filing}.ein IN ({placeholders})")
        params.extend(eins)
    if state:
        clauses.append(f"{address}.state = ?")
        params.append(state)
    if min_year is not None and max_year is not None:
        clauses.append(f"{filing}.tax_year BETWEEN ? AND ?")
        params.extend([min_year, max_year])
    return clauses, params


def filing_where(return_all, eins, state, min_year, max_year, *, core=False):
    if not return_all and not eins:
        return "WHERE 1=0", []
    clauses, params = filing_clauses([] if return_all else eins, state, min_year, max_year, core=core)
    return ("WHERE " + " AND ".join(clauses) if clauses else ""), params


def filing_source(conn, state, lo, hi, *, targeted=False, optional=False):
    """Narrow statewide queries on the raw index, then check canonical IDs and years.

    The importer selects the canonical year from the same returns row. Older
    databases without the state/year index retain the original filing join.
    The caller still applies the normal bound filters, including canonical year.
    """
    if state and not targeted and lo is not None and hi is not None and conn.execute(
        "SELECT 1 FROM main.sqlite_schema WHERE type='index' AND tbl_name='returns' "
        "AND name='idx_returns_state_year'"
    ).fetchone():
        return ("FROM returns r INDEXED BY idx_returns_state_year "
                "CROSS JOIN canonical_by_ein_year c ON c.filing_id=r.filing_id "
                "AND r.tax_year BETWEEN ? AND ?", [lo, hi])
    join = "LEFT JOIN" if optional else "JOIN"
    return f"FROM canonical_by_ein_year c {join} returns r ON r.filing_id = c.filing_id", []
