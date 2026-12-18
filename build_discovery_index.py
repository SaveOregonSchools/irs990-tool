"""Build a replaceable, read-only investigative search index from existing snapshots."""

import argparse
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from itertools import islice
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid
import zlib

import common
import fac_bulk
import risk_filing_evidence as evidence
from queries import _discovery as data
from queries import _risk_filing_rules as rules
from release_bundle import stamp


def _audit_records(path):
    """Keep only a unique current primary auditee and exact fiscal period."""
    if path is None:
        return {}, ""
    with closing(fac_bulk.connect_fac_readonly(path)) as db:
        as_of = db.execute("SELECT value FROM fac_metadata WHERE key='source_as_of_date'").fetchone()
        if not as_of or not as_of[0]:
            raise ValueError("The FAC snapshot has no source date.")
        available = {name for name, in db.execute("""
            SELECT logical_table FROM fac_source_files WHERE source_era='current' AND row_count>0""")}
        if not {"general", "findings"} <= available:
            raise ValueError("Current FAC general and findings files are required. Use --no-fac for IRS only.")
        findings = {}
        for rid, ref, weakness, costs, repeat in db.execute("""
                SELECT report_id, reference_number, is_material_weakness, is_questioned_costs,
                       is_repeat_finding FROM fac_findings
                WHERE is_material_weakness=1 OR is_questioned_costs=1 OR is_repeat_finding=1"""):
            flags = findings.setdefault(rid, {})
            ref = " ".join(str(ref or "").split())
            if ref.upper() in {"", "N/A", "NA", "NONE", "GSA_MIGRATION"}:
                ref = "reference unavailable"
            reference = f"FAC {rid}, finding {ref}"
            if weakness == 1:
                flags.setdefault("fac_weakness", reference + " · material weakness")
            if costs == 1:
                flags.setdefault("fac_questioned", reference + " · questioned costs")
            if repeat == 1:
                flags.setdefault("fac_repeat", reference + " · repeat")
                if costs == 1 or weakness == 1:
                    detail = "questioned costs" if costs == 1 else "material weakness"
                    flags.setdefault("fac_combined", reference + " · repeat and " + detail)
        matched = {}
        seen = set()
        for rid, ein, start, end, weakness in db.execute("""
                SELECT report_id, auditee_ein, fy_start_date, fy_end_date,
                       is_internal_control_material_weakness_disclosed
                FROM fac_reports WHERE source_era='current' AND resubmission_status='most_recent'"""):
            if not (ein and start and end):
                continue
            key = (ein, start, end)
            if key in seen:
                matched.pop(key, None)
                continue
            seen.add(key)
            flags = findings.get(rid, {})
            if weakness == 1:
                flags.setdefault("fac_weakness", f"FAC {rid} · financial statement controls")
            if flags:
                matched[key] = flags
        if not seen:
            raise ValueError("No eligible current FAC reports. Use --no-fac for IRS only.")
    return matched, as_of[0]


def _decode(blob, fid, ein, year, kind, end, ts, digest):
    try:
        row = json.loads(zlib.decompress(blob))
    except (TypeError, ValueError, zlib.error):
        return None
    meta = dict(filing_id=fid, ein=ein, tax_year=year, return_type=kind,
                period_end=end, return_ts=ts, xml_sha256=digest)
    return row if evidence._matches(row, meta) else None


def _change(db, row, answer, digest_join, digest_field):
    if not (row.get("period_start") and row.get("period_end") and isinstance(answer, bool)):
        return None
    earlier = None
    # Follow risk_filing_evidence.load's version ordering, even on timestamp ties.
    for fid, ts, blob, digest in db.execute(f"""
        SELECT r.filing_id, r.return_ts, e.payload, {digest_field}
        FROM returns r JOIN risk_filing_evidence e ON e.filing_id=r.filing_id
        {digest_join}
        WHERE r.ein=? AND r.tax_year=? AND r.return_type='990' AND r.period_end=? AND e.version=?
        ORDER BY r.return_ts, COALESCE(r.amended_return_ind,'0'), r.filing_id""",
        (row["ein"], row["tax_year"], row["period_end"], evidence.VERSION)):
        if fid == row["filing_id"]:
            return earlier
        prior = _decode(blob, fid, row["ein"], row["tax_year"], "990", row["period_end"], ts, digest)
        if prior and prior.get("period_start") == row["period_start"]:
            before = (prior.get("governance") or {}).get("material_diversion")
            if isinstance(before, bool) and before != answer:
                earlier = f"VI 5 · {fid} {'Yes' if before else 'No'} → selected {'Yes' if answer else 'No'}"
    return None


def _filing_flags(row, fees, summary, political):
    flags = {}
    full = row["return_type"] == "990"
    if row.get("excess_current") is True or (full and row.get("excess_prior") is True):
        lines = [line for key, line in (("excess_current", "25a"), ("excess_prior", "25b"))
                 if row.get(key) is True]
        flags["excess"] = "IV " + " and ".join(lines) + " · Yes" if full else "990-EZ 40b · Yes"
    if row.get("loans"):
        parties = [p for p in row["loans"] if not p.get("placeholder")
                   and (p.get("person") or p.get("business"))]
        for key, field, value, label in (
            ("loan_default", "default", True, "default Yes"),
            ("loan_approval", "approved", False, "approval No"),
            ("loan_written", "written", False, "written agreement No"),
        ):
            count = sum(p.get(field) is value for p in parties)
            if count:
                flags[key] = f"Schedule L II · {label} on {count} named loan row(s)"
    if not full:
        return flags, None
    gov = row.get("governance") or {}
    if gov.get("material_diversion") is True:
        flags["diversion"] = "VI 5 · Yes"
    if gov.get("federal_grant_audit_required") is True and gov.get("federal_grant_audit_performed") is False:
        flags["audit_incomplete"] = "XII 3a Yes · 3b No"
    if (gov.get("voting_members") or 0) > 0 and gov.get("independent_members") == 0:
        flags["no_independent"] = f"VI 1a · {gov['voting_members']:,} voting · 1b · 0 independent"
    if row.get("grant_records") is False and (row.get("grants_paid") or 0) > 0:
        flags["grant_records"] = f"Schedule I, Part I 1 · No · I 13 grants ${row['grants_paid']:,}"
    grants, revenue = row.get("government_grants"), row.get("revenue")
    if grants is not None and grants >= 1_000_000 and revenue and revenue > 0 and grants * 2 >= revenue:
        flags["public_funding"] = f"VIII 1e · ${grants:,} government grants · I 12 · ${revenue:,} revenue"
    if row.get("is_501c3") is not True:
        return flags, None
    if row.get("lobbying") is False and (row.get("lobbying_fees") or 0) > 0:
        flags["lobbying_fees"] = f"IV 4 · No · IX 11d · ${row['lobbying_fees']:,}"
    if str(political).strip().lower() in ("1", "true", "x", "y", "yes", "t"):
        flags["political"] = "IV 3 · Yes · filed as 501(c)(3)"
    items = []
    rules._fundraising(items, row, dict(professional_fundraising_fees=fees, total_fundraising_expenses=summary))
    for item in items:
        key = "fundraising_total" if item["event_key"] == "fundraising-total" else "fees"
        flags[key] = item["evidence"]
    costs = (row.get("program_expenses"), row.get("management_expenses"), row.get("fundraising_expenses"))
    if all(map(rules._reported_cost, costs)) and sum(costs) and sum(costs) == row.get("expenses"):
        return flags, (costs[0], row["expenses"])
    return flags, None


def _chunks(db, path, size=40000):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    joins = ("LEFT JOIN grant_filer_identity_evidence g ON g.filing_id=r.filing_id", "g.xml_sha256") \
        if "grant_filer_identity_evidence" in tables else ("", "NULL")
    lo = ""
    for (hi,) in islice(db.execute("SELECT filing_id FROM canonical_by_ein_year ORDER BY filing_id"),
                        size, None, size):
        yield path, lo, hi, joins
        lo = hi
    yield path, lo, None, joins


def _project(chunk):
    path, lo, hi, (digest_join, digest_field) = chunk
    clause = "AND e.filing_id < ?" if hi is not None else ""
    args = (evidence.VERSION, lo, hi) if hi is not None else (evidence.VERSION, lo)
    # Walk compressed evidence in physical key order. Keep the joins on indexed filing IDs.
    sql = f"""
        SELECT e.payload, e.filing_id, c.ein, c.tax_year, r.return_type, r.period_end, r.return_ts,
               {digest_field}, r.state, r.org_name, i.cytotal_prof_fndrsng_expns_amt,
               i.cytotal_fundraising_expense_amt, i.political_campaign_acty_ind
        FROM risk_filing_evidence e
        CROSS JOIN canonical_by_ein_year c ON c.filing_id=e.filing_id
        CROSS JOIN returns r ON r.filing_id=e.filing_id AND c.ein=r.ein AND c.tax_year=r.tax_year
            AND c.return_type=r.return_type
        LEFT JOIN irs990_root i ON i.filing_id=e.filing_id
        {digest_join}
        WHERE e.version=? AND e.filing_id >= ? {clause} AND c.return_type IN ('990','990EZ')"""
    records = []
    counts = {}
    with closing(data.read_only(path)) as db:
        db.execute("PRAGMA cache_size=-65536")
        for blob, fid, ein, year, form, end, ts, digest, state, name, fees, summary, political in db.execute(sql, args):
            row = _decode(blob, fid, ein, year, form, end, ts, digest)
            if row is None or not ein or not year:
                continue
            counts[year] = counts.get(year, 0) + 1
            flags, costs = _filing_flags(row, fees, summary, political)
            if form == "990" and row.get("amended"):
                change = _change(db, row, (row.get("governance") or {}).get("material_diversion"),
                                 digest_join, digest_field)
                if change:
                    flags["diversion_change"] = change
            start = row.get("period_start")
            if flags or costs or (start and end):
                records.append((fid, ein, year, form, start, end, state, name, flags, costs))
    return counts, records


def _projections(db, path, workers):
    chunks = _chunks(db, path)
    if workers == 1:
        yield from map(_project, chunks)
        return
    with ProcessPoolExecutor(max_workers=workers) as pool:
        # Bound queued output on Python versions predating Executor.map(buffersize).
        while batch := list(islice(chunks, workers * 2)):
            yield from pool.map(_project, batch)


def _insert(out, fid, ein, year, form, state, name, flags):
    mask = sum(data.BITS[key] for key in flags)
    out.execute("INSERT INTO leads VALUES (?,?,?,?,?,?,?,?)",
                (fid, ein, year, form, state, name, mask, json.dumps(flags, ensure_ascii=False)))


def _rolling(out):
    window = deque(maxlen=3)
    for ein, year, start, end, program, total, fid, state, name in out.execute("""
        SELECT * FROM program ORDER BY ein, year"""):
        window.append(dict(ein=ein, year=year, period_start=start, period_end=end, program=program,
                           total=total, fid=fid))
        if len(window) != 3 or window[0]["ein"] != ein or window[0]["year"] != year - 2:
            continue
        programs, expenses = sum(x["program"] for x in window), sum(x["total"] for x in window)
        if 10 * programs >= 3 * expenses or not all(rules._adjacent(a, b) for a, b in zip(window, list(window)[1:])):
            continue
        sources = ", ".join(x["fid"] for x in window)
        detail = (f"{year-2}–{year} · IX 25(B) ${programs:,} of I 18 ${expenses:,} · "
                  f"under 30% · {sources}")
        row = out.execute("SELECT evidence FROM leads WHERE fid=?", (fid,)).fetchone()
        if row:
            flags = json.loads(row[0])
            flags["program_share"] = detail
            out.execute("UPDATE leads SET mask=mask|?, evidence=? WHERE fid=?",
                        (data.BITS["program_share"], json.dumps(flags, ensure_ascii=False), fid))
        else:
            _insert(out, fid, ein, year, "990", state, name, {"program_share": detail})


def _populate(out, db, path, audits, workers):
    expected = db.execute("""SELECT count(*) FROM canonical_by_ein_year
                             WHERE return_type IN ('990','990EZ')""").fetchone()[0]
    out.executescript("""
        PRAGMA cache_size=-131072;
        PRAGMA temp_store=FILE;
        CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE leads (fid TEXT PRIMARY KEY, ein TEXT, year INTEGER, form TEXT, state TEXT,
                            name TEXT, mask INTEGER NOT NULL, evidence TEXT NOT NULL);
        CREATE TEMP TABLE program (ein TEXT, year INTEGER, start TEXT, end TEXT, program INTEGER,
                                   total INTEGER, fid TEXT, state TEXT, name TEXT);
    """)
    years = set()
    filings = 0
    for n, (counts, records) in enumerate(_projections(db, path, workers), 1):
        filings += sum(counts.values())
        years.update(counts)
        program = []
        for fid, ein, year, form, start, end, state, name, flags, costs in records:
            audit = audits.get((ein, start, end))
            if audit:
                flags.update(audit)
            if flags:
                _insert(out, fid, ein, year, form, state, name, flags)
            if costs:
                program.append((ein, year, start, end, *costs, fid, state, name))
        out.executemany("INSERT INTO program VALUES (?,?,?,?,?,?,?,?,?)", program)
        if n % 10 == 0:
            print(f"Screened {filings:,} of {expected:,} selected filings", flush=True)
    if not 0 < filings <= expected:
        raise ValueError("No usable evidence or inconsistent canonical filing counts.")
    print("Checking three-year spending windows", flush=True)
    _rolling(out)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='grant_filer_name_source'").fetchone():
        for fid, ein, name in db.execute("SELECT filing_id,ein,legal_name FROM grant_filer_name_source"):
            if name:
                out.execute("UPDATE leads SET name=? WHERE fid=? AND ein=?", (name, fid, ein))
    out.executescript("""
        CREATE INDEX leads_year ON leads(year DESC, ein, mask);
        CREATE INDEX leads_state ON leads(state, year DESC, ein, mask);
        ANALYZE main;
    """)
    return dict(filings=filings, skipped=expected-filings, years=sorted(years, reverse=True),
                leads=out.execute("SELECT count(*) FROM leads").fetchone()[0])


def build(db_path, fac_path, output, *, workers=1, replace=False):
    path, output = Path(db_path).resolve(), Path(output).resolve()
    fac = Path(fac_path).resolve() if fac_path else None
    if output in (path, fac) or (output.exists() and any(
            output.samefile(p) for p in (path, fac) if p)):
        raise ValueError("The index cannot overwrite a source.")
    original = None
    if output.exists():
        if not replace:
            raise FileExistsError("An index already exists. Pass --replace to rebuild it.")
        original = stamp(output)
        with closing(data.read_only(output)) as old:
            if not old.execute("SELECT 1 FROM metadata WHERE key='rules'").fetchone():
                raise ValueError("Unrecognized discovery index.")
    if not 1 <= workers <= 16:
        raise ValueError("Use 1 to 16 workers.")
    sources = [path] + ([fac] if fac else [])
    stamps = [stamp(p) for p in sources]
    output.parent.mkdir(parents=True, exist_ok=True)
    print("Loading exact-period federal audit records" if fac else "Building IRS-only index", flush=True)
    audits, as_of = _audit_records(fac)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix="_discovery_tmp_") as directory:
        target = Path(directory) / "discovery.db"
        with closing(data.read_only(path)) as db, closing(sqlite3.connect(target)) as out:
            info = _populate(out, db, path, audits, workers)
            info.update(version=data.VERSION, rules=list(data.RULES), sources=stamps, fac_as_of=as_of,
                        build_id=uuid.uuid4().hex,
                        built=datetime.now(timezone.utc).date().isoformat())
            out.executemany("INSERT INTO metadata VALUES (?,?)", [(k, json.dumps(v)) for k, v in info.items()])
            out.commit()
            if out.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("Discovery index failed validation.")
        if stamps != [stamp(p) for p in sources]:
            raise ValueError("A source changed during the build.")
        if original is not None:
            if stamp(output) != original:
                raise ValueError("The existing discovery index changed during the build.")
            os.replace(target, output)
        elif os.name == "nt":
            os.rename(target, output)  # Windows rename fails if another builder published first.
        else:
            os.link(target, output)  # Atomic create without overwriting another build.
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=common.DB_PATH)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--fac", type=Path, default=data._fac_path())
    group.add_argument("--no-fac", action="store_true")
    parser.add_argument("--output", type=Path, default=data.index_path())
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--replace", action="store_true")
    args = parser.parse_args()
    info = build(args.db, None if args.no_fac else args.fac, args.output, workers=args.workers, replace=args.replace)
    print(f"{info['filings']:,} screened, {info['skipped']:,} skipped, {info['leads']:,} matching filings. "
          f"Index size {args.output.stat().st_size:,} bytes.")


if __name__ == "__main__":
    main()
