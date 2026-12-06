"""Use the filed legal name and explicit DBA when their XML provenance is available."""

TABLE = "grant_filer_name_source"


def create_schema(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (filing_id TEXT PRIMARY KEY,
        ein TEXT NOT NULL, legal_name TEXT NOT NULL, dba_name TEXT NOT NULL)""")


def matching_names(header):
    return tuple(header.get("grant_matching_names") or (header["org_name"], header["dba_name"]))


def store(conn, header, *, replacing=True):
    names = matching_names(header)
    if names != (header["org_name"], header["dba_name"]) and names[0]:
        conn.execute(f"INSERT OR REPLACE INTO {TABLE} VALUES (?,?,?,?)",
                     (header["filing_id"], header["ein"], names[0], names[1] or ""))
    elif replacing:
        conn.execute(f"DELETE FROM {TABLE} WHERE filing_id=?", (header["filing_id"],))


def org_input_sql(conn, *, legacy=False, include_provenance=False):
    """Keep resolution checkpoint columns and row order compatible with older releases."""
    use_filed = not legacy and conn.execute(
        "SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?", (TABLE,)
    ).fetchone() is not None
    names = "r.org_name, r.dba_name"
    join = ""
    provenance = ""
    if use_filed:
        names = "coalesce(f.legal_name,r.org_name) AS org_name, coalesce(f.dba_name,r.dba_name) AS dba_name"
        join = f"LEFT JOIN main.{TABLE} f ON f.filing_id=r.filing_id AND f.ein=r.ein"
    if include_provenance:
        provenance = ", f.filing_id AS filed_names" if use_filed else ", NULL AS filed_names"
    return f"""SELECT r.ein, {names}, r.city, r.state, r.zip, r.us_address_line1,
        r.filing_id, coalesce(c.tax_year,r.tax_year) AS tax_year {provenance}
        FROM main.returns r LEFT JOIN main.canonical_by_ein_year c ON c.filing_id=r.filing_id
        {join} WHERE r.ein IS NOT NULL AND trim(r.ein)<>'' AND r.org_name IS NOT NULL AND trim(r.org_name)<>''"""
