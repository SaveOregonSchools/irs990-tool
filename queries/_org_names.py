"""Resolve legal names by filing. Never infer a continuation from the legacy DBA field."""
import sqlite3
from contextlib import ExitStack, closing
from itertools import islice
from pathlib import Path
from typing import NamedTuple
from xml.etree import ElementTree as ET
from xml.parsers.expat import ExpatError

import common
from queries import _filing_sources as sources


def business_name_sql(first, second):
    """For explicit business-name lines only. Never pass an ambiguous legacy DBA."""
    a = f"TRIM(COALESCE({first},''))"
    b = f"TRIM(COALESCE({second},''))"
    return f"""CASE WHEN {a}='' THEN {b}
        WHEN {b}='' OR {a}={b} COLLATE NOCASE THEN {a}
        WHEN substr({a},-1)='-' THEN {a} || {b}
        ELSE {a} || ' ' || {b} END"""


def contractor_sql(conn, alias):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(vw_contractors)")}
    if not {"business_name_line1_txt", "business_name_line2_txt"} <= columns:
        return f"{alias}.contractor_name"
    business = business_name_sql(f"{alias}.business_name_line1_txt", f"{alias}.business_name_line2_txt")
    return f"COALESCE(NULLIF({business},''), {alias}.contractor_name)"


def _object_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ? AND type IN ('table','view') LIMIT 1",
        [name],
    ).fetchone()
    return bool(row)


def _form_alias(stream, first):
    """Read only a direct DBA of the filing organization, never a schedule beneficiary."""
    from grant_filer_names import DBA_TAGS, FORMS
    from rebuild_irs990_slim_clean import filer_matching_names

    stack = []
    for event, node in ET.iterparse(stream, events=("start", "end")):
        if event == "start":
            stack.append(node.tag.rsplit("}", 1)[-1])
            continue
        if len(stack) == 4 and stack[:2] == ["Return", "ReturnData"] and stack[2] in FORMS:
            if stack[3] in DBA_TAGS:
                root = ET.Element("Return")
                form = ET.SubElement(ET.SubElement(root, "ReturnData"), stack[2])
                form.append(node)
                return filer_matching_names(root, first)[1]
            node.clear()
        if len(stack) == 3 and stack[:2] == ["Return", "ReturnData"] and stack[2] in FORMS:
            break
        stack.pop()
    return None


def _xml_org_name(inventory, filing_id, ein, first_line, *, main_db=None, include_body=False, records=None):
    """Verify the filer before resolving a legacy continuation or an explicit DBA."""
    from grant_pilot_headers import _read_header, _text
    from rebuild_irs990_slim_clean import filer_matching_names

    try:
        path = sources.preferred_inventory_source(
            records if records is not None else sources.inventory_rows(inventory, filing_id), filing_id, main_db=main_db
        )
        if not path or path.stem != filing_id or path.suffix.lower() != ".xml":
            return None
        with path.open("rb") as stream:
            doc = _read_header(stream)
        filers = doc.findall("ReturnHeader/Filer")
        if len(filers) != 1 or _text(filers[0], "EIN") != ein:
            return None
        first = _text(filers[0], "BusinessName/BusinessNameLine1Txt", "Name/BusinessNameLine1Txt")
        if not first or first != " ".join(first_line.split()):
            return None
        legal, alias = filer_matching_names(doc, first)
        if include_body and not alias:
            with path.open("rb") as stream:
                alias = _form_alias(stream, first)
        return legal, alias
    except (OSError, sqlite3.Error, ValueError, LookupError, ExpatError, ET.ParseError):
        return None


class FiledName(NamedTuple):
    filing_id: str
    ein: str
    first: str
    legal: str
    dba: str | None
    verified: bool

    def complete(self, label):
        """Only expand a matching first line. Preserve reviewed and reported aliases."""
        if self.first and self.legal != self.first and (label or "").strip().casefold() == self.first.strip().casefold():
            return self.legal
        return label


def batches(keys):
    unique = list(dict.fromkeys(keys))
    for start in range(0, len(unique), 300):
        yield unique[start:start + 300]


class NameLookup:
    """One connection's filing evidence. No application-wide name cache or DB writes."""

    def __init__(self, conn, *, source_path=None):
        self.conn = conn
        self.source_path = source_path or common.DB_PATH
        self.columns = {c[1] for c in conn.execute("PRAGMA main.table_info(returns)")}
        self.has_canonical = _object_exists(conn, "canonical_by_ein_year")
        self.has_source = _object_exists(conn, "grant_filer_name_source")
        self.has_facts = _object_exists(conn, "grant_filer_identity_evidence")
        self.available = {"filing_id", "ein", "org_name"} <= self.columns
        self._headers = {}

    def projection(self):
        second = "r.dba_name" if "dba_name" in self.columns else "NULL"
        joins = ""
        legal = alias = "NULL"
        if self.has_source:
            legal, alias = "f.legal_name", "f.dba_name"
            joins += " LEFT JOIN main.grant_filer_name_source f ON f.filing_id=r.filing_id AND f.ein=r.ein"
        # The importer stores corrections sparsely. A certified, unchanged
        # filing can also vouch for an explicit DBA in the original columns.
        if self.has_facts:
            joins += " LEFT JOIN main.grant_filer_identity_evidence v ON v.filing_id=r.filing_id AND v.ein=r.ein"
            legal = f"COALESCE({legal}, CASE WHEN v.filing_id IS NOT NULL THEN r.org_name END)"
            alias = f"COALESCE({alias}, CASE WHEN v.filing_id IS NOT NULL THEN {second} END)"
        # Some returns repeat the first line verbatim. Apply the same rule
        # to stored corrections and XML-derived names, including SQL previews.
        if self.has_source:
            legal = f"""CASE WHEN r.org_name={second} COLLATE NOCASE
                AND f.legal_name=(r.org_name || ' ' || {second}) COLLATE NOCASE
                THEN r.org_name ELSE {legal} END"""
        return second, legal, alias, joins

    def select(self, source, clause, params, extra):
        """Only internal SQL fragments are passed here. All user values are bound."""
        second, legal, alias, joins = self.projection()
        return self.conn.execute(f"""
            SELECT r.filing_id, r.ein, r.org_name, {second}, {legal}, {alias}, {extra}
            FROM {source} {joins} {clause}
        """, params)

    def _inventory(self, stack):
        try:
            main = self.conn.execute("PRAGMA database_list").fetchone()[2]
            if (sources.SOURCE_INVENTORY_DB_PATH == sources.DEFAULT_INVENTORY
                    and (not main or Path(main).resolve() != self.source_path)):
                # Avoid the workstation's XML when using an unrelated DB.
                return False
            return stack.enter_context(closing(sources.open_inventory()))
        except (OSError, sqlite3.Error):
            return False

    def resolve(self, rows):
        """Open the inventory lazily, at most once for the entire result batch."""
        with ExitStack() as stack:
            inventory = None
            rows = iter(rows)
            while batch := list(islice(rows, 300)):
                required = [fid for fid, _, first, second, legal, *_ in batch
                            if fid and not legal and first and second and fid not in self._headers]
                if required and inventory is None:
                    inventory = self._inventory(stack)
                groups = {}
                if required and inventory:
                    try:
                        groups = sources.inventory_groups(inventory, required)
                    except sqlite3.Error:
                        # Retry the individual checks so one unreadable record
                        # cannot suppress another filing's verified legal name.
                        pass
                for fid, ein, first, second, legal, alias, *fields in batch:
                    if fid and not legal and first and second:
                        if fid not in self._headers:
                            if len(self._headers) >= 4096:
                                self._headers.clear()
                            self._headers[fid] = _xml_org_name(
                                inventory, fid, ein, first, main_db=self.conn, records=groups.get(fid)
                            ) if inventory else None
                        if self._headers[fid]:
                            legal, alias = self._headers[fid]
                    if first and second and first.strip().casefold() == second.strip().casefold():
                        if legal and legal.casefold() == f"{first} {second}".casefold():
                            legal = first
                    yield (FiledName(fid, ein, first, legal or first, alias or None, bool(legal)), *fields)

    def by_filing(self, filing_ids):
        if not self.available:
            return {}
        result = {}
        for batch in batches(filing_ids):
            clause = "WHERE r.filing_id IN (" + ",".join("?" for _ in batch) + ")"
            for name, _ in self.resolve(self.select("returns r", clause, batch, "NULL")):
                result[name.filing_id] = name
        return result

    def legacy_aliases(self, eins):
        """Recheck older filings for candidate EINs without scanning the entire XML archive."""
        if not self.available:
            return
        with ExitStack() as stack:
            inventory = self._inventory(stack)
            if not inventory:
                return
            for batch in batches(eins):
                clause = "WHERE r.ein IN (" + ",".join("?" for _ in batch) + ")"
                for fid, ein, first, _, legal, alias, *place in self.select(
                        "returns r", clause, batch, "r.city,r.state,r.zip"):
                    if not fid or not first or legal or alias:
                        continue
                    names = _xml_org_name(inventory, fid, ein, first, main_db=self.conn, include_body=True)
                    if names and names[1]:
                        yield FiledName(fid, ein, first, *names, True), *place

    def by_year(self, keys, *, labels=None):
        """Use the canonical filing for each (EIN, year). None means latest."""
        if not self.available or not self.has_canonical:
            return {}
        result = {}
        for batch in batches(keys):
            values = ",".join("(?,?)" for _ in batch)
            source = f"""(VALUES {values}) AS wanted
                JOIN canonical_by_ein_year c ON c.ein=wanted.column1
                    AND c.tax_year=COALESCE(wanted.column2, (
                        SELECT MAX(y.tax_year) FROM canonical_by_ein_year y WHERE y.ein=wanted.column1
                    ))
                JOIN returns r ON r.filing_id=c.filing_id AND r.ein=c.ein"""
            params = [value for key in batch for value in key]
            rows = self.select(source, "", params, "wanted.column2")
            if labels is not None:
                # Skip XML work for complete names and distinct payee labels.
                rows = (r for r in rows if (r[2] or "").strip().casefold() in labels[r[1], r[-1]])
            for name, year in self.resolve(rows):
                result[name.ein, year] = name
        return result


def complete_labels(conn, targets):
    """Expand labels in report dictionaries after all grouping and ranking."""
    labels = {key: {(item.get(field) or "").strip().casefold() for item, field in entries}
              for key, entries in targets.items()}
    for key, name in NameLookup(conn).by_year(targets, labels=labels).items():
        for item, field in targets[key]:
            item[field] = name.complete(item.get(field))


def install_name_view(conn):
    """Expose only approved fields to Ask Database. Keep raw returns available."""
    lookup = NameLookup(conn)
    second, legal, alias, joins = lookup.projection()
    checked = {}

    def verified(fid, field):
        # Resolve only IDs which actually exist in this release. Neither file
        # paths nor header values are accepted from generated or pasted SQL.
        if fid not in checked:
            if len(checked) >= 500:
                # LIMIT alone does not bound work for WHERE or ORDER BY.
                raise ValueError("Narrow the filing selection before checking XML")
            checked[fid] = lookup.by_filing([fid]).get(fid)
        item = checked[fid]
        if item:
            return item.legal if field == 0 else item.dba

    conn.create_function("verified_filing_name", 2, verified)
    # SQLite evaluates only the selected CASE branch. A normal filing or a
    # database-backed correction needs no Python call or XML access.
    conn.execute(f"""
        CREATE TEMP VIEW filer_names AS
        SELECT r.filing_id, r.ein, r.org_name AS first_line,
               CASE WHEN {legal} IS NOT NULL THEN {legal}
                    WHEN NULLIF({second},'') IS NULL THEN r.org_name
                    ELSE verified_filing_name(r.filing_id, 0) END AS org_name,
               CASE WHEN {legal} IS NOT NULL THEN NULLIF({alias},'')
                    WHEN NULLIF({second},'') IS NOT NULL
                    THEN verified_filing_name(r.filing_id, 1) END AS dba_name,
               r.return_type, r.tax_year, r.period_end, r.city, r.state, r.zip, r.website
        FROM main.returns r {joins}
    """)


def project_rows(conn, headers, rows, *, prefix="", recipients=False, lookup=None):
    """Apply the same projection to preview and CSV, after selection and deduplication."""
    if not rows:
        return rows
    lookup = lookup or NameLookup(conn)
    if not lookup.available:
        return rows
    cols = {key: pos for pos, key in enumerate(headers)}
    fid, ein, org = cols["filing_id"], cols[prefix + "ein"], cols[prefix + "org_name"]
    dba = cols.get(prefix + "dba_name")
    latest = cols.get("latest_filer_org_name")
    if recipients:
        payee, label, year = cols["recipient_ein"], cols["recipient_name"], cols["tax_year"]
    # Bound auxiliary memory on large exports, looking up each distinct
    # filing once per batch, even when it accounts for thousands of grants.
    for start in range(0, len(rows), 2000):
        batch = rows[start:start + 2000]
        filers = lookup.by_filing(row[fid] for row in batch)
        labels = {}
        for r in batch:
            if latest is not None:
                labels.setdefault((r[ein], None), set()).add((r[latest] or "").strip().casefold())
            if recipients and r[payee] and r[label] and r[year]:
                labels.setdefault((r[payee], r[year]), set()).add(r[label].strip().casefold())
        related = lookup.by_year(labels, labels=labels)
        for pos, row in enumerate(batch, start):
            values = list(row)
            name = filers.get(row[fid])
            if name and name.ein == row[ein] and name.verified:
                values[org] = name.legal
                if dba is not None:
                    values[dba] = name.dba
            if latest is not None and (name := related.get((row[ein], None))):
                values[latest] = name.complete(row[latest])
            if recipients and row[year] and (name := related.get((row[payee], row[year]))):
                values[label] = name.complete(row[label])
            rows[pos] = tuple(values)
    return rows
