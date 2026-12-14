"""Release-specific statistics. Only prepare() may read large data tables."""
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import common
import query_name_index
import query_substring_index
import release_bundle as bundle
import schedule_r

CACHE = common.APP_ROOT / "cache" / "release-statistics"
NAMES = {
    "main": "IRS filings", "schedule_r": "Schedule R history", "grants": "Grant matching workspace",
    "grant_review": "Reviewed grant payments", "base_graph": "Base risk network",
    "graph": "Risk network", "fac": "Federal Audit Clearinghouse",
    "screening": "Screening datasets", "olms": "Labor organizations",
    "inventory": "XML inventory", "index": "Exact-name index",
    "substrings": "Partial-name index", "receipt": "XML acquisition",
}
# Identifiers are constants. No table or column names come from request data.
COUNTS = {
    "main": {"returns": "Filings", "canonical_by_ein_year": "Selected filer-years",
             "grants": "Imported grant rows", "officers": "Officer records",
             "irs990_contractor_compensation_grp": "Contractor records"},
    "grants": {"grant_recipient_signature": "Signatures", "org_identity": "Identity entries"},
    "grant_review": {"ledger": "Review ledger rows", "payment": "Selected payments"},
    "inventory": {"source_files": "Source files", "loaded_filings": "Loaded filings"},
    "index": {"contractors": "Contractor keys", "recipients": "Recipient keys"},
}
MATCHES = {"MATCHED_HIGH_CONFIDENCE": "Automatic", "MATCHED_MANUAL": "Manual",
           "review": "Review only", "none": "No candidate"}


def configured(main=None, olms=None):
    from fac_bulk import DEFAULT_FAC_DB_PATH
    from queries import _filing_sources, _risk_network, _risk_screening

    paths = dict(main=main or common.DB_PATH, grants=common.GRANT_WORK_DB_PATH,
                 graph=_risk_network.risk_network_path(), fac=DEFAULT_FAC_DB_PATH,
                 screening=_risk_screening.default_screening_db_path(), olms=olms or common.OLMS_DB_PATH)
    history = schedule_r.history_path(paths["main"])
    if history.is_file():
        paths["schedule_r"] = history
    if common.GRANT_REVIEW_DB_PATH or os.getenv("IRS_BASE_GRAPH_DB_PATH"):
        paths.update(grant_review=common.GRANT_REVIEW_DB_PATH,
                     base_graph=os.getenv("IRS_BASE_GRAPH_DB_PATH"))
    paths["inventory"] = _filing_sources.SOURCE_INVENTORY_DB_PATH
    paths["index"] = paths["substrings"] = None
    try:
        if paths["main"] == common.DB_PATH:
            with closing(common.connect_ro()) as db:
                if query_name_index.attach(db):
                    paths["index"] = query_name_index._path(query_name_index._identity(db))
                    if query_substring_index.attach(db):
                        paths["substrings"] = query_substring_index._path(query_substring_index._identity(db))
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        pass
    root = os.getenv("IRS_XML_ACQUISITION_ROOT")
    if root:
        for p in sorted((Path(root) / ".acquisition").glob("*/receipt.sqlite")):
            paths["receipt/" + p.parent.name] = p
    return {k: Path(paths[k]) if paths[k] else None for k in sorted(paths, key=lambda key: list(NAMES).index(key.partition("/")[0]))}


def _cache_path(role, stamp):
    key = hashlib.sha256(json.dumps([1, role, stamp]).encode()).hexdigest()
    return CACHE / (key + ".json")


def _labor(db):
    forms = dict(db.execute("""SELECT coalesce(upper(form_type),'Unknown'),count(*)
                               FROM filings GROUP BY 1"""))
    # An accepted decision takes precedence over all alternative candidates.
    groups = dict(db.execute("""
        WITH review AS (SELECT DISTINCT f_num FROM irs_matches WHERE match_status='CANDIDATE_REVIEW')
        SELECT coalesce(m.match_status,CASE WHEN r.f_num IS NULL THEN 'none' ELSE 'review' END),count(*)
        FROM organizations o LEFT JOIN v_accepted_irs_matches m USING(f_num)
        LEFT JOIN review r USING(f_num) GROUP BY 1"""))
    summary = dict(db.execute("SELECT metric,value FROM olms_stats_cache WHERE bucket=''"))
    counts = {label: groups.get(key, 0) for key, label in MATCHES.items()}
    bundle.require(sum(forms.values()) == summary["total_reports"] and
                   sum(counts.values()) == summary["unique_labor_organizations"] and
                   counts["Automatic"] + counts["Manual"] == summary["irs_high_confidence_matches"],
                   "OLMS forms or accepted identities disagree with the import")
    metrics = {**forms, **counts}
    cols = {row[1] for row in db.execute("PRAGMA table_info(irs_matches)")}
    if "corroborated_periods" in cols:
        metrics["Corroborated links"] = db.execute(
            "SELECT count(*) FROM v_accepted_irs_matches WHERE corroborated_periods>0").fetchone()[0]
    metrics["Linked counterparties"] = db.execute(
        "SELECT count(*) FROM counterparties WHERE matched_ein IS NOT NULL AND matched_ein<>''").fetchone()[0]
    return metrics


def _collect(db, role):
    if role == "olms":
        return _labor(db)
    if role == "receipt":
        return dict(db.execute("SELECT disposition,count(*) FROM files GROUP BY disposition"))
    metrics = {}
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    for table, label in COUNTS[role].items():
        if table in tables:
            metrics[label] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    if role == "grants" and "org_identity" in tables:
        metrics["BMF name rows"] = db.execute(
            "SELECT count(*) FROM org_identity WHERE source='bmf_name'").fetchone()[0]
    if role == "grant_review":
        metrics["Held reviews"] = db.execute("SELECT count(*) FROM effective WHERE hold<>0").fetchone()[0]
        bundle.require(metrics["Selected payments"] == db.execute("SELECT grants FROM summary").fetchone()[0],
                       "Payment count differs from review summary")
    return metrics


def prepare(paths=None):
    """Publish per-file counts atomically. Unchanged files and rollbacks reuse their cache."""
    for key, path in (configured() if paths is None else paths).items():
        role = key.split("/")[0]
        if not path or not path.is_file() or role not in (*COUNTS, "olms", "receipt"):
            continue
        before = bundle.stamp(path)
        target = _cache_path(role, before)
        if _read_counts(role, before):
            continue
        with closing(bundle.ro(path)) as db:
            db.execute("PRAGMA query_only=ON")
            metrics = _collect(db, role)
        bundle.require(bundle.stamp(path) == before, "Source changed during statistics preparation")
        bundle.write(target, dict(stamp=before, metrics=metrics, prepared=bundle.utc()))


def _read_counts(role, stamp):
    try:
        item = bundle.load(_cache_path(role, stamp))
        if item["stamp"] == stamp and isinstance(item["metrics"], dict) and item["prepared"]:
            return item
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return None


def _details(db, role, entry, paths):
    """Read bounded metadata only. No aggregate over source tables on the web path."""
    m = entry["metrics"]
    dates = entry["dates"]
    if role == "main":
        dates["IRS cache"] = dict(db.execute("SELECT key,value FROM app_data_stats_meta")).get("refreshed_at")
        for metric, count in db.execute("""SELECT metric,count FROM app_data_stats
                WHERE section='filings' AND metric IN ('total_filings','distinct_filer_eins')"""):
            key = "Filings" if metric == "total_filings" else "Filer EINs"
            if key in m and m[key] != count:
                entry["warning"] = "Filing totals disagree"
            else:
                m[key] = count
    elif role == "schedule_r":
        [(version, source, scanned, encoded)] = db.execute(
            "SELECT version,source,scanned,counts FROM completion LIMIT 2").fetchall()
        counts = json.loads(encoded)
        bundle.require(version == 1 and json.loads(source) == bundle.stamp(paths["main"])
                       and set(counts) == set(schedule_r.BY_TAG), "Schedule R history mismatch")
        m.update({"Full returns checked": scanned, "All Schedule R rows": sum(counts.values()),
                  "Disregarded entities": counts["IdDisregardedEntitiesGrp"]})
    elif role == "grants":
        row = db.execute("""SELECT completed_at,processed_count FROM grant_recipient_candidate_generation_run
                            WHERE run_status='completed' ORDER BY completed_at DESC LIMIT 1""").fetchone()
        if row:
            dates["Candidate run"], m["Processed in last run"] = row
    elif role == "grant_review":
        from grant_app_review import attach_review
        with closing(bundle.ro(paths["main"])) as source:
            attach_review(source, paths["main"], paths["grant_review"])
        total, linked, dollars, covered, dates["Reviewed"] = db.execute(
            "SELECT grants,linked,dollars,linked_dollars,created FROM summary").fetchone()
        m.update({"Selected payments": total, "Linked": linked, "Unlinked": total-linked,
                  "Total dollars": f"${dollars:,}", "Linked dollars": f"${covered:,}"})
        if total:
            m["Linked share"] = f"{linked/total:.2%}"
    elif role in ("base_graph", "graph"):
        from queries import _risk_network
        meta = dict(db.execute("SELECT key,value FROM risk_network_build_meta"))
        dates["Built"] = meta["built_at"]
        if role == "graph" and not _risk_network.available(str(paths["main"]), {
            bundle.ENV["graph"]: str(paths["graph"]),
            **{env: str(paths[k]) for k, env in bundle.FIELD_ENV.items() if paths.get(k)},
        }):
            entry["warning"] = "Network unavailable or mismatched"
            return
        m["Edges" if role == "graph" else "Baseline edges"] = int(meta["edge_count_written"])
        m["Covered EINs"] = int(meta["covered_ein_count"])
        if "review_grants" in meta:
            edges = db.execute("SELECT rows_written FROM risk_network_source_status WHERE source_name='grants'").fetchone()[0]
            m["Grant edges"] = edges
            m["Outside network"] = int(meta["review_unrepresented"])
            if edges + m["Outside network"] != int(meta["review_grants"]):
                entry["warning"] = "Grant coverage differs from payments"
    elif role == "fac":
        meta = dict(db.execute("SELECT key,value FROM fac_metadata"))
        info = json.loads(meta["coverage_json"])
        dates.update({"Source": meta["source_as_of_date"], "Built": meta["build_completed_at_utc"]})
        if meta["build_status"] != "complete":
            entry["warning"] = "Incomplete import"
        for section in ("historic", "current"):
            d = info[section]
            m[f"Reports {d['min_audit_year']}–{d['max_audit_year']}"] = d["report_count"]
        m.update({"Award rows": info["fac_awards"], "Findings": info["fac_findings"],
                  "Rejected rows": info["fac_rejected_rows"],
                  "Unmatched award rows": info["orphan_detail_rows"]["fac_awards"]})
    elif role == "screening":
        entry["sources"] = list(db.execute("""SELECT title,source_date,retrieved_at,record_count,complete_snapshot
                                             FROM screening_dataset ORDER BY dataset_key"""))
        m["Snapshots"] = len(entry["sources"])
        if not entry["sources"] or any(row[4] != 1 for row in entry["sources"]):
            entry["warning"] = "Incomplete snapshot"
        if entry["sources"]:
            m["Records across sources"] = sum(row[3] for row in entry["sources"])
    elif role == "olms":
        src = dict(db.execute("SELECT key,value FROM olms_meta"))
        dates.update({"DOL through": src.get("data_as_of"), "Import": src.get("latest_build_at")})
        for metric, value, when in db.execute("SELECT metric,value,updated_at FROM olms_stats_cache WHERE bucket=''"):
            label = {"unique_labor_organizations": "Organizations", "total_reports": "Reports",
                     "irs_high_confidence_matches": "Accepted IRS links",
                     "counterparty_identities": "Counterparties"}.get(metric)
            if label:
                m[label] = value
            if metric == "irs_high_confidence_matches":
                dates["Matching"] = when
    elif role == "substrings":
        m["Distinct indexed spellings"] = db.execute("SELECT terms FROM metadata").fetchone()[0]
    elif role == "inventory":
        dates["Scanned"] = dict(db.execute("SELECT key,value FROM scan_meta")).get("last_scanned_at")
    elif role == "receipt":
        meta = dict(db.execute("SELECT name,value FROM metadata WHERE name IN ('batch','completed_at','preflight_verified_at')"))
        dates["Preflight"] = json.loads(meta.get("preflight_verified_at", "null"))
        if (not dates["Preflight"] or not json.loads(meta.get("completed_at", "null"))
                or json.loads(meta.get("batch", "null")) != entry["batch"]):
            entry["warning"] = "Unverified acquisition"


def overview(paths):
    entries, support, seen = [], [], set()
    total = 0
    for key, path in paths.items():
        role, _, batch = key.partition("/")
        label = NAMES[role]
        if role == "graph" and "base_graph" in paths:
            label = "Reviewed risk network"
        item = dict(name=label, batch=batch, metrics={}, dates={}, warning="", sources=[], size=None)
        active = role in bundle.ENV or role in bundle.FIELD_ENV or role == "schedule_r"
        (entries if active else support).append(item)
        if path is None or not path.is_file():
            item["warning"] = "Fallback search" if role in ("index", "substrings") else "Unavailable"
            continue
        try:
            stamp = bundle.stamp(path)
            item["size"] = f"{stamp[2] / 2**30:,.2f} GiB"
            identity = tuple(stamp[:2])
            if active:
                if identity in seen:
                    item["warning"] = "Duplicate file"
                    continue
                seen.add(identity)
                total += stamp[2]
            if role in (*COUNTS, "olms", "receipt"):
                snapshot = _read_counts(role, stamp)
                if snapshot:
                    item["metrics"] = snapshot["metrics"]
                    item["dates"]["Counts prepared (UTC)"] = snapshot["prepared"]
                else:
                    item["warning"] = "Detailed counts pending"
            with closing(bundle.ro(path)) as db:
                db.execute("PRAGMA query_only=ON")
                _details(db, role, item, paths)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, sqlite3.Error):
            item.update(warning="Unavailable or incompatible", metrics={}, sources=[])
    return dict(files=entries, support=support, total=f"{total / 2**30:,.2f} GiB",
                available=len(seen), expected=len(entries))


if __name__ == "__main__":
    prepare()
