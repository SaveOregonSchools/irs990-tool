"""Independent supported-organization and related-organization declarations in the grant maker's own return."""

from collections import defaultdict
import hashlib
import json
import re
from itertools import groupby

SOURCES = "grant_filing_disclosure_source"
NAMES = "grant_filing_disclosure_name"
EIN_FIELDS = {"EIN", "EINOfRelatedOrganization", "RelatedOrganizationEIN", "SupportedOrganizationEIN"}
NAME_FIELDS = {"SupportedOrganizationName", "SupportedOrganizationNm", "NameOfSupportedOrganization",
               "DisregardedEntityName", "RelatedOrganizationName", "RelatedOrganizationNm",
               "NameOfRelatedOrganization", "BusinessName"}


def local(node):
    return node.tag.rsplit("}", 1)[-1]


def extract(root):
    results = set()
    for data in root:
        if local(data) != "ReturnData":
            continue
        for schedule in data:
            form = local(schedule)
            if form not in {"IRS990ScheduleA", "IRS990ScheduleR"}:
                continue
            for entry in schedule.iter():
                kind = local(entry)
                if form == "IRS990ScheduleA":
                    if kind not in {"SupportedOrgInformationGrp", "SupportedOrganizationInformation",
                                    "SupportedOrganization", "SupportedOrgInfoGrp"}:
                        continue
                elif not kind.startswith(("IdRelated", "IdentificationOfRelated", "RelatedTaxExempt", "RelatedOrganizationTaxExempt")):
                    continue
                eins = {re.sub(r"[\s-]", "", c.text or "") for c in entry if local(c) in EIN_FIELDS}
                names = {" ".join(" ".join(c.itertext()).split()) for c in entry if local(c) in NAME_FIELDS}
                if len(eins) == 1 and len(names) == 1:
                    ein, name = eins.pop(), names.pop()
                    if re.fullmatch(r"[0-9]{9}", ein) and name:
                        results.add((ein, name, kind))
    return sorted(results)


def create_schema(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {SOURCES}(filing_id TEXT PRIMARY KEY,
        xml_sha256 TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, entries INTEGER NOT NULL)""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {NAMES}(filing_id TEXT,ein TEXT,name TEXT,kind TEXT,
        PRIMARY KEY(filing_id,ein,name,kind)) WITHOUT ROWID""")


def names_digest(rows):
    data = json.dumps(sorted(rows), ensure_ascii=False, separators=(",", ":")).encode("utf8")
    return hashlib.sha256(data).hexdigest()


def store(conn, filing, xml_sha256, rows):
    conn.execute(f"INSERT OR REPLACE INTO {SOURCES} VALUES(?,?,?,?)",
                 (filing, xml_sha256, names_digest(rows), len(rows)))
    conn.execute(f"DELETE FROM {NAMES} WHERE filing_id=?", (filing,))
    conn.executemany(f"INSERT INTO {NAMES} VALUES(?,?,?,?)", ((filing,*r) for r in rows))


def snapshot(conn):
    if not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name=?", (SOURCES,)).fetchone():
        return {}
    sources = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(f"SELECT * FROM {SOURCES} WHERE entries>0")}
    seen = set()
    rows = conn.execute(f"SELECT filing_id,ein,name,kind FROM {NAMES} ORDER BY filing_id,ein,name,kind")
    for fid, group in groupby(rows, key=lambda r: r[0]):
        entries = [tuple(r[1:]) for r in group]
        if fid not in sources or sources[fid][1:] != (names_digest(entries), len(entries)):
            raise ValueError(f"Stored grant maker disclosures differ from the verified source for {fid}.")
        seen.add(fid)
    if seen != sources.keys():
        raise ValueError("A verified grant maker disclosure is missing.")
    return sources


def reader(conn, normalize):
    from functools import lru_cache
    if not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name=?", (NAMES,)).fetchone():
        return lambda filing: {}

    @lru_cache(maxsize=2048)
    def by_filing(filing):
        names = defaultdict(set)
        source = conn.execute(f"SELECT evidence_sha256,entries FROM {SOURCES} WHERE filing_id=?", (filing,)).fetchone()
        entries = [tuple(r) for r in conn.execute(f"SELECT ein,name,kind FROM {NAMES} WHERE filing_id=?", (filing,))]
        if (entries and source is None) or (source and tuple(source) != (names_digest(entries), len(entries))):
            raise ValueError(f"Stored grant maker declarations differ from their source for {filing}.")
        for ein, label, _ in entries:
            names[ein].add(normalize(label))
        return names
    return by_filing
