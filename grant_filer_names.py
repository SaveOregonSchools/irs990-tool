"""Use the filed legal name and explicit DBA when their XML provenance is available."""

import re
import grant_filing_disclosures as disclosures

TABLE = "grant_filer_name_source"
FACTS = "grant_filer_identity_evidence"
DBA_TAGS = {"DoingBusinessAsName", "DoingBusinessAsNm", "DoingBusinessAs", "DBAName", "DBANm"}
FORMS = {"IRS990", "IRS990EZ", "IRS990PF", "IRS990T"}


def _tag(node):
    return node.tag.rsplit("}", 1)[-1]


def filer_name_owners(root):
    for section in root:
        if _tag(section) == "ReturnHeader":
            yield from (child for child in section if _tag(child) == "Filer")
        elif _tag(section) == "ReturnData":
            yield from (child for child in section if _tag(child) in FORMS)


def filed_subsection(root):
    values = set()
    for form in filer_name_owners(root):
        if _tag(form) not in FORMS:
            continue
        for child in form:
            tag, value = _tag(child), (child.text or "").strip().lower()
            if tag in ("Organization501c3Ind", "Organization501c3", "Section501c3OrganizationInd",
                       "TaxExemptUnder501c3Ind") and value in ("1", "x", "true"):
                values.add(3)
            elif tag in ("Organization501cInd", "Organization501c", "Organization501cTypeTxt", "AttrOrganization501cTypeTxt"):
                subtype = next((v for k, v in child.attrib.items() if k.lower().endswith("organization501ctypetxt")), "")
                if not subtype and tag in ("Organization501cTypeTxt", "AttrOrganization501cTypeTxt"):
                    subtype = value
                match = re.fullmatch(r"(?:501\W*)?c?\W*([1-9]\d?)\W*", subtype, re.I)
                if match:
                    values.add(int(match[1]))
    return values.pop() if len(values) == 1 else None


def create_schema(conn):
    disclosures.create_schema(conn)
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (filing_id TEXT PRIMARY KEY,
        ein TEXT NOT NULL, legal_name TEXT NOT NULL, dba_name TEXT NOT NULL)""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {FACTS}(
        filing_id TEXT PRIMARY KEY, ein TEXT NOT NULL, subsection INTEGER, xml_sha256 TEXT NOT NULL)""")


def matching_names(header):
    return tuple(header.get("grant_matching_names") or (header["org_name"], header["dba_name"]))


def store(conn, header, *, replacing=True):
    names = matching_names(header)
    if "grant_filed_disclosures" in header:
        rows = header["grant_filed_disclosures"]
        if rows is not None:
            disclosures.store(conn, header["filing_id"], header["grant_xml_sha256"], rows)
        elif replacing:
            for table in (disclosures.NAMES, disclosures.SOURCES):
                conn.execute(f"DELETE FROM {table} WHERE filing_id=?", (header["filing_id"],))
    if header.get("grant_xml_sha256") and names[0] and header.get("ein"):
        conn.execute(f"INSERT OR REPLACE INTO {FACTS}(filing_id,ein,subsection,xml_sha256) VALUES(?,?,?,?)",
                     (header["filing_id"], header["ein"], header["grant_filed_subsection"], header["grant_xml_sha256"]))
    elif replacing:
        conn.execute(f"DELETE FROM {FACTS} WHERE filing_id=?", (header["filing_id"],))
    if names != (header["org_name"], header["dba_name"]) and names[0]:
        conn.execute(f"INSERT OR REPLACE INTO {TABLE} VALUES (?,?,?,?)",
                     (header["filing_id"], header["ein"], names[0], names[1] or ""))
    elif replacing:
        conn.execute(f"DELETE FROM {TABLE} WHERE filing_id=?", (header["filing_id"],))


def org_input_sql(conn, *, legacy=False, include_provenance=False, include_facts=False):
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
    if include_facts:
        has_facts = conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?", (FACTS,)).fetchone()
        if has_facts:
            join += f" LEFT JOIN main.{FACTS} cert ON cert.filing_id=r.filing_id AND cert.ein=r.ein"
        provenance += (", cert.filing_id AS verified_filer,cert.subsection AS filed_subsection" if has_facts
                       else ", NULL AS verified_filer,NULL AS filed_subsection")
    return f"""SELECT r.ein, {names}, r.city, r.state, r.zip, r.us_address_line1,
        r.filing_id, coalesce(c.tax_year,r.tax_year) AS tax_year {provenance}
        FROM main.returns r LEFT JOIN main.canonical_by_ein_year c ON c.filing_id=r.filing_id
        {join} WHERE r.ein IS NOT NULL AND trim(r.ein)<>'' AND r.org_name IS NOT NULL AND trim(r.org_name)<>''"""
