"""Shared definitions and read-only access to the investigative discovery index."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3

import common
from queries import _filters, _risk_queue
from release_bundle import stamp

VERSION = "1"
HEADERS = ["ein", "org_name", "state", "tax_year", "return_type", "matches",
           "criteria", "evidence", "filing_id", "source_url", "rule_version"]
DEFAULTS = ("diversion", "excess", "loan_default", "audit_incomplete")

# Order fixes the mask persisted in the sidecar. Also validate the key list at open.
RULES = {
    "diversion": ("Governance", "Diversion reported", "Part VI line 5 is Yes. The filer may be the victim."),
    "diversion_change": ("Governance", "Diversion answer changed", "A same-period amendment switches between explicit Yes and No answers."),
    "audit_incomplete": ("Governance", "Required federal audit incomplete", "Part XII line 3a is Yes and 3b is No. Check later submissions."),
    "no_independent": ("Governance", "No independent voting members", "Part VI reports voting members and an explicit zero independent members."),
    "excess": ("Interested persons", "Excess benefit disclosed", "Part IV line 25a or 25b, or EZ line 40b, is Yes. Check corrections and prior years."),
    "loan_default": ("Interested persons", "Loan in default", "Schedule L, Part II reports a named party and default."),
    "loan_approval": ("Interested persons", "Loan approval marked No", "Schedule L, Part II names a party and reports no board or committee approval."),
    "loan_written": ("Interested persons", "No written loan agreement", "Schedule L, Part II names a party and marks the written agreement question No."),
    "grant_records": ("Spending and fundraising", "Grant records marked No", "Positive grants paid and No on Schedule I, Part I line 1."),
    "fees": ("Spending and fundraising", "Fees above fundraising expenses", "501(c)(3) professional fundraising fees exceed matching totals in Parts I and IX."),
    "fundraising_total": ("Spending and fundraising", "Fundraising totals disagree", "501(c)(3) Part I line 16b differs from Part IX line 25(D). Check the source figures."),
    "program_share": ("Spending and fundraising", "Program share below 30%", "Combined share over three consecutive annual 501(c)(3) filings ending in the result year. Research benchmark only."),
    "public_funding": ("Public funding and advocacy", "Government grants ≥ $1M and ≥ 50% of revenue", "Requires positive total revenue. Includes nonfederal funds. A way to find public funding, independent of any concern."),
    "lobbying_fees": ("Public funding and advocacy", "Lobbying fees with a No answer", "501(c)(3) Part IX line 11d is positive but Part IV line 4 is No."),
    "political": ("Public funding and advocacy", "Campaign activity reported", "A 501(c)(3) filer answered Yes on Part IV line 3. Verify the original and Schedule C."),
    "fac_weakness": ("Federal audits", "Material weakness", "Auditor reported a material weakness in financial controls or a federal finding."),
    "fac_questioned": ("Federal audits", "Questioned costs", "A finding has a questioned-cost flag. This does not quantify loss."),
    "fac_repeat": ("Federal audits", "Repeat finding", "Auditor marked at least one finding as a repeat. Verify resolution separately."),
    "fac_combined": ("Federal audits", "Repeat with costs or weakness", "One finding record combines a repeat with questioned costs or a material weakness."),
}
BITS = {key: 1 << i for i, key in enumerate(RULES)}


def index_path():
    return Path(os.environ.get("IRS_DISCOVERY_DB_PATH") or
                common.APP_ROOT / "db" / "investigative_discovery.db").expanduser().resolve()


def _fac_path():
    from fac_bulk import DEFAULT_FAC_DB_PATH
    return Path(os.environ.get("FAC_DB_PATH") or DEFAULT_FAC_DB_PATH).expanduser().resolve()


def read_only(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA query_only=ON")
    return common.interruptible_read(db)


_UNAVAILABLE = ("Investigative Discovery needs an index built from the configured databases. "
                "Ask the administrator to run build_discovery_index.py.")


@contextmanager
def _open():
    try:
        path = index_path()
        stamp(path)
        with closing(read_only(path)) as db:
            info = {k: json.loads(v) for k, v in db.execute("SELECT key, value FROM metadata")}
            current = [stamp(common.DB_PATH)]
            if info["fac_as_of"]:
                current.append(stamp(_fac_path()))
            if (info["version"] != VERSION or info["rules"] != list(RULES)
                    or info["sources"] != current or not info["years"] or not info["build_id"]):
                raise ValueError("Incompatible discovery index.")
            db.execute("SELECT fid, ein, year, form, state, name, mask, evidence FROM leads LIMIT 0")
            yield db, dict(info, error="")
    except (KeyError, TypeError, OSError, sqlite3.Error, ValueError) as exc:
        if isinstance(exc, _FilterError):
            raise
        raise ValueError(_UNAVAILABLE) from exc


def availability():
    try:
        with _open() as (_, info):
            return info
    except ValueError as exc:
        return dict(error=str(exc), filings=0, skipped=0, years=[], fac_as_of="", built="")


class _FilterError(ValueError):
    pass


def _selection(form, info):
    if "discovery_snapshot" in form and form["discovery_snapshot"] != info["build_id"]:
        raise _FilterError("The discovery index changed. Run the search again before exporting.")
    state = str(form.get("state") or "").strip().upper()
    if state not in _filters.US_STATES:
        raise _FilterError("Select a listed state or leave it blank.")
    years = []
    for key in ("min_year", "max_year"):
        value = str(form.get(key) or "").strip()
        if value:
            if not re.fullmatch(r"[0-9]{4}", value) or int(value) not in info["years"]:
                raise _FilterError("Select an indexed tax year.")
            years.append(int(value))
    lo, hi = (years[0], years[-1]) if years else (min(info["years"]), max(info["years"]))
    if lo > hi:
        raise _FilterError("The first tax year must be on or before the last.")
    match = form.get("match", "any")
    if match not in ("any", "all"):
        raise _FilterError("Select any or all criteria.")
    if any(key.startswith("rule_") and (key[5:] not in RULES or form[key] != "1") for key in form):
        raise _FilterError("Select only listed criteria.")
    chosen = [key for key in RULES if form.get("rule_" + key) == "1"]
    if not chosen:
        raise _FilterError("Select at least one investigative criterion.")
    if not info["fac_as_of"] and any(k.startswith("fac_") for k in chosen):
        raise _FilterError("Federal audit data is unavailable for this index.")
    mask = sum(BITS[key] for key in chosen)
    # Both counts and previews use the same covering index for the chosen scope.
    scope = "leads INDEXED BY leads_state WHERE state=? AND " if state else "leads INDEXED BY leads_year WHERE "
    args = [state] if state else []
    scope += "year BETWEEN ? AND ? AND (mask & ?) " + ("= ?" if match == "all" else "!= 0")
    args.extend([lo, hi, mask])
    if match == "all":
        args.append(mask)
    return scope, args, chosen


def _rows(db, scope, args, chosen, limit=None):
    sql = f"""SELECT ein, name, state, year, form, fid, evidence FROM {scope}
              ORDER BY year DESC, ein"""
    if limit is not None:
        sql += " LIMIT ?"
        args = [*args, limit]
    for ein, name, state, year, form, fid, evidence in db.execute(sql, args):
        flags = json.loads(evidence)
        keys = [k for k in chosen if k in flags]
        labels = "\n".join(RULES[k][1] for k in keys)
        details = "\n".join(" ".join(flags[k].splitlines()) for k in keys)
        yield (ein, name or "", state or "", year, form, len(keys), labels, details, fid,
               _risk_queue.source_url(ein, fid), VERSION)


def search(form):
    with _open() as (db, info):
        scope, args, chosen = _selection(form, info)
        limit = _filters.integer(form.get("_limit") or 100)
        if not limit or limit < 1:
            raise _FilterError("Enter a positive preview size.")
        total = db.execute(f"SELECT count(*) FROM {scope}", args).fetchone()[0]
        return list(_rows(db, scope, args, chosen, min(500, limit))), total, info["build_id"]


def prepare_export(form):
    with _open() as (_, info):
        _selection(form, info)


def export_rows(form):
    with _open() as (db, info):
        for row in _rows(db, *_selection(form, info)):
            yield tuple(_risk_queue._safe_cell(v) for v in row)
