"""Filing evidence used only while building the OLMS crosswalk."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

import risk_filing_evidence


def columns(db, table):
    # All table names here are internal schema constants.
    return {c[1] for c in db.execute(f"PRAGMA table_info({table})")}


def _words(value):
    text = unicodedata.normalize("NFKD", value or "").upper()
    return re.sub("[^A-Z0-9 ]", "", text).split()


def _person(first, last):
    first, last = _words(first), _words(last)
    if first and last and len(first[0]) > 1 and len(last[-1]) > 1:
        return first[0], last[-1]


def _officer(name):
    parts = _words(name)
    while parts and parts[-1] in {"JR", "SR", "II", "III", "IV", "ESQ", "CPA", "PHD",
                                  "MD", "RN", "JD", "EDD", "MBA", "MPH", "MS", "DDS", "DO"}:
        parts.pop()
    if len(parts) > 1:
        return _person(parts[0], parts[-1])


def _period(start, end):
    try:
        if date.fromisoformat(start) < date.fromisoformat(end):
            return start, end
    except (TypeError, ValueError):
        pass
    return None


@dataclass(frozen=True)
class Evidence:
    periods: int = 0
    confirmed: int = 0
    report: int | None = None
    filing: str | None = None
    shared: int = 0
    amounts: str = ""

    def audit(self):
        return self.periods, self.confirmed, self.report, self.filing, (
            self.shared if self.periods else None), self.amounts or None


def _irs_period_sql(irs):
    """Avoid any fallback to calendar years or competing amended returns."""
    ret = columns(irs, "returns")
    canonical = columns(irs, "canonical_by_ein_year")
    if not ({"ein", "filing_id", "period_end", "tax_year"} <= ret
            and {"ein", "filing_id", "tax_year"} <= canonical):
        return None
    joins = ["JOIN canonical_by_ein_year c ON c.ein=r.ein AND c.tax_year=r.tax_year "
             "AND c.filing_id=r.filing_id"]
    if "period_start" in ret:
        start = "r.period_start"
    elif {"filing_id", "tax_period_begin_dt"} <= columns(irs, "return_header_all"):
        start = "h.tax_period_begin_dt"
        joins.append("JOIN return_header_all h ON h.filing_id=r.filing_id")
    else:
        return None

    fields = set()
    # Legacy 990-EZ rows may contain cash instead of assets and liabilities.
    # Do not use unverified balances to corroborate a crosswalk candidate.
    ez_key = risk_filing_evidence.ez_totals_key(irs, "r")
    for table, alias in (("irs990_root", "g"), ("irs990_ez_form990_total_assets_grp", "a"),
                         ("irs990_ez_sum_of_total_liabilities_grp", "l"), ("core_hot", "t")):
        cols = columns(irs, table)
        if "filing_id" in cols:
            key = ez_key if alias in ("a", "l") else "r.filing_id"
            joins.append(f"LEFT JOIN {table} {alias} ON {alias}.filing_id={key}")
            fields.update({f"{alias}.{col}" for col in cols})
    values = [col if col in fields else "NULL" for col in (
        "g.total_assets_eoyamt", "a.eoyamt", "g.total_liabilities_eoyamt", "l.eoyamt",
        "t.total_revenue", "t.total_expenses", "t.net_assets_eoy")]
    ga, ea, gl, el, rev, exp, net = values
    return f"""SELECT r.filing_id,{start},r.period_end,COALESCE({ga},{ea}),
                      COALESCE({gl},{el}),{rev},{exp},{net}
               FROM returns r {' '.join(joins)} WHERE r.ein=?"""


def period_lookup(olms, irs):
    """Use indexed candidate lookups. Caches live for one crosswalk build only."""
    if (irs is None or not {"f_num", "period_start", "period_end", "latest_rpt_id"}
            <= columns(olms, "filing_periods") or not {"f_num", "rpt_id"} <= columns(olms, "filings")):
        return lambda *_: Evidence()
    sql = _irs_period_sql(irs)
    if not sql:
        return lambda *_: Evidence()
    columns_filed = columns(olms, "filings")
    totals = ",".join("f." + col if col in columns_filed else "NULL" for col in
                      ("ttl_assets", "ttl_liabilities", "ttl_receipts", "ttl_disbursements"))
    officers = []
    for table, field in (("officers", "person_name"),
                         ("irs990_ez_officer_director_trustee_empl_grp", "person_nm")):
        if {"filing_id", field} <= columns(irs, table):
            officers.append(f"SELECT {field} FROM {table} WHERE filing_id=?")
    payroll = {"rpt_id", "first_name", "last_name"} <= columns(olms, "disbursements_employee_officer")

    @lru_cache(maxsize=1024)
    def returns(ein):
        return list(irs.execute(sql, (ein,)))

    @lru_cache(maxsize=512)
    def reports(f_num):
        result = {}
        for rid, start, end, assets, liabilities, receipts, spent in olms.execute(f"""
                SELECT p.latest_rpt_id,p.period_start,p.period_end,{totals}
                FROM filing_periods p JOIN filings f ON f.rpt_id=p.latest_rpt_id AND f.f_num=p.f_num
                WHERE p.f_num=?""", (f_num,)):
            period = _period(start, end)
            if period:
                net = assets - liabilities if assets is not None and liabilities is not None else None
                result[period] = rid, (assets, liabilities, receipts, spent, net)
        return result

    @lru_cache(maxsize=1024)
    def staff(rid):
        return {_person(*r) for r in olms.execute(
            "SELECT first_name,last_name FROM disbursements_employee_officer WHERE rpt_id=?", (rid,)
        )} - {None}

    @lru_cache(maxsize=1024)
    def leaders(fid):
        return {_officer(r[0]) for query in officers for r in irs.execute(query, (fid,))} - {None}

    @lru_cache(maxsize=4096)
    def evidence(f_num, ein):
        periods = {}
        for fid, start, end, *amounts in returns(ein):
            period = _period(start, end)
            if period not in reports(f_num):
                continue
            rid, totals = reports(f_num)[period]
            shared = len(leaders(fid) & staff(rid)) if payroll and officers else 0
            items = [f"{key}={val}" for key, val, other in zip(
                ("assets", "liabilities", "receipts/revenue", "disbursements/expenses", "net assets"),
                amounts, totals) if isinstance(val, (int, float)) and val > 0 and val == other]
            both = shared >= 2 and bool(items)
            # Never add a name hit on one filing to an amount hit on another.
            rank = (both, shared >= 2, bool(items), end, shared, fid)
            if period not in periods or rank > periods[period][0]:
                periods[period] = (rank, rid, fid, shared, ", ".join(items))
        if not periods:
            return Evidence()
        best = max(periods.values())
        return Evidence(len(periods), sum(p[0][0] for p in periods.values()), *best[1:])

    return evidence


def charity_lookup(irs):
    """A return with a missing subsection cannot clear evidence elsewhere for the EIN."""
    if irs is None:
        return lambda _: False
    queries = []
    if {"filing_id", "ein", "subsection"} <= columns(irs, "grant_filer_identity_evidence"):
        queries.append("SELECT 1 FROM returns r JOIN grant_filer_identity_evidence v "
                       "ON v.filing_id=r.filing_id AND v.ein=r.ein "
                       "WHERE r.ein=:ein AND CAST(v.subsection AS INTEGER)=3")
    for table in ("irs990_root", "irs990_ez_root"):
        if {"filing_id", "organization501c3_ind"} <= columns(irs, table):
            queries.append(f"""SELECT 1 FROM returns r JOIN {table} v ON v.filing_id=r.filing_id
                WHERE r.ein=:ein AND UPPER(TRIM(v.organization501c3_ind)) IN ('1','TRUE','T','YES','Y','X')""")
    if "filing_id" not in columns(irs, "returns"):
        queries.clear()
    if any(r[1] == "grant_work" for r in irs.execute("PRAGMA database_list")):
        bmf = {r[1] for r in irs.execute("PRAGMA grant_work.table_info(org_identity)")}
        if {"ein", "source", "subsection"} <= bmf:
            queries.append("""SELECT 1 FROM grant_work.org_identity WHERE ein=:ein
                AND source IN ('bmf_name','bmf_sort_name') AND CAST(subsection AS INTEGER)=3""")
    sql = " UNION ALL ".join(queries) + " LIMIT 1"

    @lru_cache(maxsize=4096)
    def check(ein):
        return bool(queries) and irs.execute(sql, {"ein": ein}).fetchone() is not None

    return check


def suffix_hits(conn, irs):
    """Keep the actual address witnesses for suffix matches, separate from raw payer data."""
    conn.execute("DROP TABLE IF EXISTS irs_suffix_evidence")
    conn.execute("""CREATE TABLE irs_suffix_evidence (
        counterparty_id TEXT, ein TEXT, filing_id TEXT, rpt_id INTEGER,
        PRIMARY KEY(counterparty_id,ein)) WITHOUT ROWID""")
    if (irs is None or not {"filing_id", "ein", "us_address_line1", "state", "zip"} <= columns(irs, "returns")
            or not {"counterparty_id", "payer_payee_row_id"} <= columns(conn, "counterparty_assignments")
            or not {"row_id", "street", "state", "zip", "rpt_id"} <= columns(conn, "payer_payee")):
        return

    from grant_evidence_keys import street_key, ZIP

    line2 = "us_address_line2" if "us_address_line2" in columns(irs, "returns") else "NULL"

    def address(first, second, state, postal):
        digit = ZIP.fullmatch((postal or "").strip())
        street = street_key(first, second)
        if street and state and digit and digit[1] != "00000":
            return street, state.strip().upper(), digit[1]

    @lru_cache(maxsize=2048)
    def recorded(fid, ein):
        row = irs.execute(f"""SELECT us_address_line1,{line2},state,zip FROM returns
                             WHERE filing_id=? AND ein=?""", (fid, ein)).fetchone()
        return address(*row) if row else None

    def city(value):
        return re.sub(r"^FT\.? +", "FORT ", (value or "").strip().upper())

    last_hit = None
    for cp, ein, fid, town, filed_town in conn.execute("""
            SELECT cp.counterparty_id,c.ein,c.filing_id,cp.city,c.irs_city
            FROM irs_identity_candidates c JOIN counterparties cp ON cp.canonical_name_norm=c.name_norm
            WHERE c.source_kind='SUFFIX_NAME' AND c.irs_zip=cp.zip5 AND cp.zip5<>''
              AND UPPER(cp.state)=c.irs_state AND cp.state<>''
              AND cp.city<>'' AND cp.match_status IN ('UNMATCHED','MATCHED_HIGH_CONFIDENCE')
            ORDER BY cp.counterparty_id,c.ein,c.filing_id DESC"""):
        if last_hit == (cp, ein) or not city(town) or city(town) != city(filed_town):
            continue
        expected = recorded(fid, ein)
        if not expected:
            continue
        for rid, street, state, postal in conn.execute("""
                SELECT p.rpt_id,p.street,p.state,p.zip FROM counterparty_assignments a
                JOIN payer_payee p ON p.row_id=a.payer_payee_row_id
                WHERE a.counterparty_id=? ORDER BY p.rpt_id DESC""", (cp,)):
            if rid and address(street, None, state, postal) == expected:
                conn.execute("INSERT OR IGNORE INTO irs_suffix_evidence VALUES (?,?,?,?)",
                             (cp, ein, fid, rid))
                last_hit = cp, ein
                break
