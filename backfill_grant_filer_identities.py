"""Read retained organization returns for competing grant EINs into a staging release."""

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from xml.etree import ElementTree

import grant_filer_names as names
import grant_identity_conflicts as conflicts
import grant_nonspecific_recipients as nonspecific
from scan_xml_sources import portable_path_hint, resolve_relative_path


SOURCE_COLUMNS = ("filing_id", "ein", "tax_year", "return_type", "org_name", "dba_name",
                  "us_address_line1", "us_address_line2", "city", "state", "zip")


def conflict_query(conn):
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='grant_recipient_resolved'").fetchone():
        return None
    sql = """SELECT grant_id,recipient_reported_ein,resolved_ein,warning_flags FROM grant_recipient_resolved
        WHERE match_status IN ('conflicting_ein_match','possible_bad_ein_corrected')"""
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='grant_resolver_checkpoint'").fetchone():
        prior = conn.execute("SELECT policy FROM grant_resolver_checkpoint WHERE id=1").fetchone()
        if prior and json.loads(prior[0])[0] in ("nonfuzzy_v3_filed_conflicts", *nonspecific.LABEL_POLICIES, nonspecific.POLICY):
            sql += f""" UNION ALL SELECT grant_id,recipient_reported_ein,resolved_ein,warning_flags FROM grant_recipient_resolved
                WHERE match_method IN {conflicts.FILED_METHODS_SQL}"""
    return sql


def competing_pairs(conn):
    sql = conflict_query(conn)
    if sql:
        for gid, reported, resolved, warnings in conn.execute(sql):
            if not reported or not re.fullmatch(r"[0-9]{9}", reported):
                continue
            rivals = set(re.findall(r"(?:competing_ein|compared_filed_ein)=([0-9]{9})\b", warnings or ""))
            if resolved and re.fullmatch(r"[0-9]{9}", resolved):
                rivals.add(resolved)
            for alternate in sorted(rivals - {reported}):
                yield gid, reported, alternate


def conflict_eins(conn):
    return {ein for _, reported, alternate in competing_pairs(conn) for ein in (reported, alternate)}


def create_comparison_schema(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {conflicts.COMPARISONS}(
        reported TEXT, name TEXT, street TEXT, city TEXT, state TEXT, zip5 TEXT, alternate TEXT,
        example_grant_id INTEGER NOT NULL, example_filing_id TEXT NOT NULL,
        PRIMARY KEY(reported,name,street,city,state,zip5,alternate)) WITHOUT ROWID""")


def capture_comparisons(conn, *, source=None):
    import resolve_grant_recipients as resolver
    create_comparison_schema(conn)
    source = conn if source is None else source
    for gid, reported, alternate in competing_pairs(source):
        raw = source.execute(f"SELECT g.filing_id,{resolver.RECIPIENT_LOOKUP_COLUMNS} FROM grants g WHERE g.id=?", (gid,)).fetchone()
        if raw and resolver.digits9(raw["recipient_ein"]) == reported:
            key = resolver.comparison_key(raw)
            if key[1]:
                conn.execute(f"INSERT OR IGNORE INTO {conflicts.COMPARISONS} VALUES (?,?,?,?,?,?,?,?,?)",
                             (*key, alternate, gid, raw["filing_id"]))
    return {ein for row in conn.execute(f"SELECT reported,alternate FROM {conflicts.COMPARISONS}") for ein in row}


def source_path(root, value, filing_id):
    hint = portable_path_hint(value)
    if not hint:
        return None
    parts = Path(hint).parts
    if Path(parts[-1]).stem != filing_id:
        raise ValueError(f"Stored XML filename differs from filing ID {filing_id}")
    path = Path(value)
    if path.is_absolute() and path.is_relative_to(root):
        return resolve_relative_path(root, path.relative_to(root))
    # Preserve the full portable relative path or the archive directory and filename on relocated installations.
    for relative in (hint, "/".join(parts[-2:])):
        found = resolve_relative_path(root, relative)
        if found.is_file():
            return found
    return None


def original_return(row, root):
    import rebuild_irs990_slim_clean as loader
    path = source_path(root, row["source_file"], row["filing_id"])
    if path is None or not path.is_file():
        return None, None
    data = path.read_bytes()
    xml = ElementTree.fromstring(data)
    header = loader.header_extract(xml, path)
    if not header or any((header[key] or "") != (row[key] or "") for key in SOURCE_COLUMNS):
        raise ValueError(f"Original filer differs from installed return {row['filing_id']}.")
    header["grant_xml_sha256"] = hashlib.sha256(data).hexdigest()
    return xml, header


def refresh_disclosures(conn, root, check_space, *, filings=None):
    from grant_filer_names import disclosures
    import grant_review_evidence as evidence
    import rebuild_irs990_slim_clean as loader
    counts = Counter()
    if filings is None:
        sql = conflict_query(conn)
        if not sql:
            return counts
        filings = {r[0] for r in conn.execute(f"""SELECT DISTINCT g.filing_id FROM ({sql}) d
            CROSS JOIN grants g ON g.id=d.grant_id""")}
    for i, fid in enumerate(sorted(filings)):
        if i % 250 == 0:
            check_space()
        if conn.execute(f"SELECT 1 FROM {disclosures.SOURCES} WHERE filing_id=?", (fid,)).fetchone():
            counts["donors_previously_verified"] += 1
            continue
        row = conn.execute(f"SELECT source_file,{','.join(SOURCE_COLUMNS)} FROM returns WHERE filing_id=?", (fid,)).fetchone()
        xml, header = original_return(row, root)
        if xml is None:
            counts["donors_missing"] += 1
            continue
        entries = disclosures.extract(xml)
        if entries:
            original = loader.extract_paid_grants(loader.find_groups(xml, loader.GROUP_TAGS["grants"]), header)
            available = Counter(evidence.raw_digest(row) for row in original)
            installed = Counter(evidence.raw_digest(row) for row in conn.execute(
                f"SELECT {','.join(evidence.RAW_FIELDS)} FROM grants WHERE filing_id=?", (fid,)))
            if not installed or installed - available:
                counts["donors_with_unverified_grants"] += 1
                continue
        disclosures.store(conn, fid, header["grant_xml_sha256"], entries)
        counts["donors_verified"] += 1
        counts["donor_named_relationships"] += len(entries)
    return counts


def refresh(conn, xml_root, *, eins=None, check_space=lambda: None, comparison_source=None):
    """Run inside the caller's transaction. Missing XML cannot certify an identity."""
    root = Path(xml_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("The original XML root must be a directory.")
    include_donors = eins is None
    eins = capture_comparisons(conn, source=comparison_source) if include_donors else set(eins)
    names.create_schema(conn)
    counts = Counter(organizations=len(eins))
    for ein in sorted(eins):
        rows = conn.execute(f"""SELECT r.source_file,{','.join('r.'+k for k in SOURCE_COLUMNS)},
            f.xml_sha256 FROM returns r LEFT JOIN {names.FACTS} f ON f.filing_id=r.filing_id AND f.ein=r.ein
            WHERE r.ein=?""", (ein,))
        for row in rows:
            counts["filings"] += 1
            if counts["filings"] % 250 == 1:
                check_space()
            if row["xml_sha256"]:
                counts["previously_verified"] += 1
                continue
            _, header = original_return(row, root)
            if header is None:
                counts["missing"] += 1
                continue
            names.store(conn, header)
            counts["verified"] += 1
            counts["explicit_subsection"] += header["grant_filed_subsection"] is not None
    if include_donors:
        counts.update(refresh_disclosures(conn, root, check_space))
    check_space()
    return dict(counts)


class FilingDiscoveries:
    """Collect new competing parties and donor filings before certifying this release."""

    def __init__(self, conn, root, check_space):
        self.root = Path(root).resolve(strict=True) if root is not None else None
        if self.root is not None and not self.root.is_dir():
            raise ValueError("The original XML root must be a directory.")
        self.conn = conn
        self.check_space = check_space
        self.leads = {}
        self.donors = set()
        self.checked_donors = set()
        if self.root is not None:
            names.create_schema(conn)

    def observe(self, row, result, index):
        warnings = result.warning_flags
        if "competing_ein=" not in warnings and "compared_filed_ein=" not in warnings and conflicts.CHECK_DONOR not in warnings:
            return
        import resolve_grant_recipients as resolver
        key = resolver.comparison_key(row)
        if not key[1]:
            return
        known = index.comparisons.get(key, ())
        for alternate in re.findall(r"(?:competing_ein|compared_filed_ein)=([0-9]{9})\b", warnings):
            if alternate != key[0] and alternate not in known:
                self.leads.setdefault((*key, alternate), (result.grant_id, result.filing_id))
        donor = result.filing_id
        if self.root is not None and donor not in self.checked_donors:
            self.checked_donors.add(donor)
            if not self.conn.execute(f"SELECT 1 FROM {names.disclosures.SOURCES} WHERE filing_id=?", (donor,)).fetchone():
                self.donors.add(donor)

    def apply(self):
        self.check_space()
        eins = {ein for key in self.leads for ein in (key[0], key[-1])}
        create_comparison_schema(self.conn)
        self.conn.executemany(f"INSERT OR IGNORE INTO {conflicts.COMPARISONS} VALUES (?,?,?,?,?,?,?,?,?)",
                              ((*key, *example) for key, example in self.leads.items()))
        counts = {}
        if self.root is not None:
            if eins:
                counts = refresh(self.conn, self.root, eins=eins, check_space=self.check_space)
            counts.update(refresh_disclosures(self.conn, self.root, self.check_space, filings=self.donors))
        print(f"Rechecking {len(self.leads):,} new competing recipient identities and {len(self.donors):,} grant-maker filings: {counts}", flush=True)
        self.leads.clear()
        self.donors.clear()
