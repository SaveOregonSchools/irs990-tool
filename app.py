from flask import Flask, abort, jsonify, request, render_template, Response, redirect, url_for
import importlib
from flask import current_app
from access import web
import research_access
import navigation
import pkgutil
import io
import csv
from flask import stream_with_context
import os
import tempfile
import logging
import sys
import zipfile
from pathlib import Path
from common import DB_PATH, OLMS_DB_PATH, connect_olms_ro, connect_ro
import common
import release_statistics
from data_import import ImportManager, ImportOptions, PROJECT_ROOT
from datetime import datetime

# --- Flask ---
DATA_IMPORT_MANAGER = ImportManager()


def _split_large_html(response):
    """Bound individual WSGI writes for large, buffered reports on loopback."""
    # A single multi-megabyte write can lose its tail on Windows at close.
    # Keep the original Content-Length and leave streaming downloads alone.
    if (response.mimetype == "text/html" and not response.direct_passthrough
            and response.is_sequence and len(response.response) == 1):
        body = response.response[0]
        chunk = 16 * 1024
        if isinstance(body, bytes) and len(body) > chunk:
            response.response = (body[i:i + chunk] for i in range(0, len(body), chunk))
    return response


PLUGIN_PACKAGE = "queries"
PLUGIN_DIR = Path(__file__).parent / "queries"

# In-memory registry {key: module}
REGISTRY = {}
PLUGIN_FINGERPRINT = None


def plugin_fingerprint():
    """Return a cheap signature of query plugin files for auto-reload."""
    return tuple(
        sorted(
            (path.name, path.stat().st_mtime_ns)
            for path in PLUGIN_DIR.glob("*.py")
            if not path.name.startswith("_")
        )
    )


def load_plugins():
    """(Re)load all query plugins from queries/ directory."""
    loaded = {}
    if str(Path(__file__).parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).parent))
    for info in pkgutil.iter_modules([str(PLUGIN_DIR)]):
        if info.name.startswith("_"):
            continue
        module_name = f"{PLUGIN_PACKAGE}.{info.name}"
        try:
            if module_name in sys.modules:
                mod = importlib.reload(sys.modules[module_name])
            else:
                mod = importlib.import_module(module_name)
            required = ["META", "render_fields", "run", "export_rows"]
            if all(hasattr(mod, name) for name in required):
                loaded[mod.META["key"]] = mod
        except Exception as e:
            logging.getLogger(__name__).error("Failed to load %s (%s)", module_name, type(e).__name__)
    return loaded


def ensure_registry():
    global REGISTRY, PLUGIN_FINGERPRINT
    current_fingerprint = plugin_fingerprint()
    if not REGISTRY or current_fingerprint != PLUGIN_FINGERPRINT:
        REGISTRY = load_plugins()
        PLUGIN_FINGERPRINT = current_fingerprint


HOME_MENU = [
    (
        "IRS 990 - Most Popular",
        "irs",
        "left",
        [
            (
                "query",
                "nonprofit_deep_dive",
                "Nonprofit Deep Dive",
                "Single-EIN profile with trend charts, yearly summaries, top grantors, and compensation.",
            ),
            (
                "query",
                "ngo_ein_by_name",
                "Find EINs by Organization Name",
                "Look up an EIN (Federal Tax ID) by organization name.",
            ),
            (
                "query",
                "ngo_grants_io",
                "Grants Paid/Received",
                "See grants paid and received by a nonprofit by tax year.",
            ),
            (
                "query",
                "fraud_risk_dashboard",
                "Fraud & Risk Indicators",
                "Single-EIN dashboard of financial, governance, lobbying, grant, contractor, and related-org indicators.",
            ),
            (
                "query",
                "investigative_discovery",
                "Investigative Discovery",
                "Find nonprofits by filing disclosures, financial patterns and federal audit findings.",
            ),
            (
                "query",
                "ngo_contractors_out",
                "Contractors",
                "Show top contractors paid by a nonprofit by tax year.",
            ),
            (
                "query",
                "lobbying_political_activity",
                "Lobbying & Political Activity",
                "Explore Schedule C lobbying, political campaign, 527, dues/proxy-tax, and 990-PF indicators.",
            ),
            (
                "query",
                "federal_lobbying",
                "Federal Lobbyist Registrations & Reports",
                "Find LDA.gov registrations and reports by EIN or organization name.",
            ),
            (
                "query",
                "ask_database",
                "Ask Database",
                "Explore filings, grants, federal audits, union records and risk indicators in plain English.",
            ),
            (
                "query",
                "ngo_related_orgs_sched_r",
                "Schedule R: Related Orgs",
                "Show related organizations, if applicable, by nonprofit and tax year.",
            ),
            (
                "query",
                "people_lookup_v2",
                "Find Filings by Person Name",
                "Find where person names appear in tax filings.",
            ),
        ],
    ),
    (
        "IRS 990 - Other Modules",
        "irs",
        "left",
        [
            (
                "query",
                "ngo_core_data_lookup",
                "Core Data Lookup",
                "High-level info and financials by tax year for one or more nonprofits.",
            ),
            (
                "query",
                "ngo_grants_in",
                "Grants Received",
                "See all grants received by a nonprofit by tax year.",
            ),
            (
                "query",
                "ngo_grants_out",
                "Grants Paid",
                "See all grants paid by a nonprofit by tax year.",
            ),
            (
                "query",
                "filings_by_eins",
                "Filings by EINs",
                "Basic list of available tax filings by EIN.",
            ),
        ],
    ),
    (
        "Labor / OLMS",
        "olms",
        "right",
        [
            (
                "query",
                "olms_union_deep_dive",
                "Union Deep Dive",
                "Single-union identity, trends, filing history, grants, payees, and compensation.",
            ),
            (
                "query",
                "olms_filing_compliance",
                "Filing Compliance / Timeliness",
                "Separate observed late filings from conservative potential-missing filing flags.",
            ),
            (
                "query",
                "olms_grants_paid",
                "Grants / Contributions Paid",
                "Explore code 503 annual payee totals or itemized transactions.",
            ),
            (
                "query",
                "olms_vendors_paid",
                "Vendors / Contractors / Payees",
                "Explore union-reported vendors, consultants, service providers, and other payees.",
            ),
            (
                "query",
                "olms_counterparty_explorer",
                "Grantee / Vendor Explorer",
                "Find a counterparty and see all OLMS unions that reported paying it.",
            ),
            (
                "query",
                "olms_irs_match_audit",
                "OLMS / IRS Match Audit",
                "Review deterministic F_NUM-to-EIN matches and candidates.",
            ),
        ],
    ),
    (
        "Data Maintenance",
        "maintenance",
        "right",
        [
            (
                "stats",
                "stats",
                "Database Statistics",
                "Check coverage, record counts and freshness across the active databases.",
            ),
            (
                "data_import",
                "data_import",
                "Import New IRS Data",
                "Guided XML append, optional EO-BMF installation, and deterministic enhanced grant matching.",
            ),
            (
                "query",
                "olms_import_audit",
                "OLMS Import / Data Quality",
                "Review source hashes, row counts, repairs, quarantines, duplicates, and orphans.",
            ),
        ],
    ),
]


MODULE_LABELS = {
    entry[1]: entry[2] for _, _, _, entries in HOME_MENU for entry in entries
}


def _template_context(**extra):
    ctx = {
        "grant_review_preview": common.GRANT_REVIEW_DB_PATH is not None,
        "toolbox_home_url": os.environ.get("TOOLBOX_HOME_URL", "").strip() if web.is_admin() else None,
        "year": datetime.now().year,
    }
    ctx.update(extra)
    return ctx


def _build_home_sections():
    seen_query_keys = set()
    sections = []
    for title, group, column, entries in HOME_MENU:
        items = []
        for entry in entries:
            item_type, key, label = entry[:3]
            if item_type == "query":
                if key not in REGISTRY or not research_access.allowed(key):
                    continue
                seen_query_keys.add(key)
                href = url_for("query_page", qkey=key)
            elif item_type == "stats" or web.is_admin():
                href = url_for("stats_page" if item_type == "stats" else "data_import_page")
            else:
                continue
            items.append(
                {
                    "icon": key,
                    "label": label,
                    "href": href,
                    "description": entry[3] if len(entry) > 3 else REGISTRY[key].META.get("description", ""),
                }
            )
        if items:
            sections.append(
                {
                    "title": title,
                    "group": group,
                    "column": column,
                    "entries": items,
                }
            )

    extra_items = []
    for key, mod in REGISTRY.items():
        if key in seen_query_keys or not research_access.allowed(key):
            continue
        extra_items.append(
            {
                "icon": "module",
                "label": mod.META["name"],
                "href": url_for("query_page", qkey=key),
                "description": mod.META.get("description", ""),
            }
        )
    if extra_items:
        other_section = next(
            (section for section in sections if section["title"] == "IRS 990 - Other Modules"),
            None,
        )
        if other_section:
            other_section["entries"].extend(extra_items)
        else:
            sections.append(
                {
                    "title": "IRS 990 - Other Modules",
                    "group": "irs",
                    "column": "left",
                    "entries": extra_items,
                }
            )
    return sections


def _query_options():
    return sorted(
        ((key, mod) for key, mod in REGISTRY.items() if research_access.allowed(key)),
        key=lambda item: item[1].META.get("name", item[0]).casefold(),
    )


def _render_home():
    ensure_registry()
    sections = _build_home_sections()
    counts = {"all": 0}
    for section in sections:
        group = section["group"]
        counts[group] = counts.get(group, 0) + len(section["entries"])
        counts["all"] += len(section["entries"])
    return render_template(
        "home.html",
        **_template_context(
            title="IRS 990 & OLMS - Research Console",
            qkey=None,
            home_sections=sections,
            counts=counts,
        ),
    )


def _module_flag(qkey, name):
    return bool(qkey in REGISTRY and getattr(REGISTRY[qkey], name, False))


def _render_query(qkey, form=None, headers=None, rows=None, error=None):
    ensure_registry()
    custom_results_html = None
    if headers and rows is not None and qkey in REGISTRY and hasattr(REGISTRY[qkey], "render_results"):
        custom_results_html = REGISTRY[qkey].render_results(form or {}, headers, rows)
    exports_require_results = _module_flag(qkey, "EXPORTS_REQUIRE_RESULTS")
    export_controls_visible = not exports_require_results or (
        error is None and rows is not None and bool(rows)
    )
    name = MODULE_LABELS.get(qkey, REGISTRY[qkey].META["name"])
    return render_template(
        "query.html",
        **_template_context(
            title=f"{name} - IRS 990 & OLMS",
            heading=name,
            module_icon=qkey if qkey in MODULE_LABELS else "module",
            registry=REGISTRY,
            query_options=_query_options(),
            qkey=qkey,
            form=form,
            headers=headers,
            rows=rows,
            error=error,
            custom_results_html=custom_results_html,
            inline_run_button=_module_flag(qkey, "INLINE_RUN_BUTTON"),
            hide_preview_limit=_module_flag(qkey, "HIDE_PREVIEW_LIMIT"),
            hide_csv_export=_module_flag(qkey, "HIDE_CSV_EXPORT"),
            pdf_export=_module_flag(qkey, "PDF_EXPORT"),
            download_filings=_module_flag(qkey, "DOWNLOAD_FILINGS"),
            export_controls_visible=export_controls_visible,
            run_button_label=getattr(REGISTRY[qkey], "RUN_BUTTON_LABEL", "Run Query") if qkey in REGISTRY else "Run Query",
        ),
    )


def _fmt_int(value):
    if value in (None, ""):
        return ""
    try:
        return f"{int(value):,}"
    except Exception:
        return str(value)


def _fmt_money(value):
    if value in (None, ""):
        return ""
    try:
        return f"${float(value):,.0f}"
    except Exception:
        return str(value)


def _fmt_pct(value):
    if value in (None, ""):
        return ""
    try:
        return f"{float(value):.2f}%"
    except Exception:
        return str(value)




def _row_value(rows, section, metric, bucket=""):
    for row in rows:
        if row["section"] == section and row["metric"] == metric and row["bucket"] == bucket:
            return row
    return None


def _read_stats_cache():
    rows = []
    summary = []
    updated_at = None
    error = None
    conn = None


    try:
        conn = connect_ro()
        stat_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_data_stats' LIMIT 1"
        ).fetchone()
        if not stat_table and common.GRANT_REVIEW_DB_PATH is None:
            return summary, rows, updated_at, None

        meta_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_data_stats_meta' LIMIT 1"
        ).fetchone()
        if meta_table or common.GRANT_REVIEW_DB_PATH is not None:
            meta = conn.execute(
                "SELECT value FROM app_data_stats_meta WHERE key='refreshed_at'"
            ).fetchone()
            if meta:
                updated_at = meta[0]

        cur = conn.execute(
            """
            SELECT section, metric, bucket, count, signatures, grants_represented,
                   total_amount, pct_of_grants, pct_of_section, notes
            FROM app_data_stats
            ORDER BY
              CASE section
                WHEN 'database' THEN 0
                WHEN 'filings' THEN 1
                WHEN 'grant_match_summary' THEN 2
                ELSE 3
              END,
              section, metric, bucket
            """
        )
        columns = [d[0] for d in cur.description]
        for db_row in cur.fetchall():
            item = dict(zip(columns, db_row))
            item["count_fmt"] = _fmt_int(item.get("count"))
            item["signatures_fmt"] = _fmt_int(item.get("signatures"))
            item["grants_represented_fmt"] = _fmt_int(item.get("grants_represented"))
            item["total_amount_fmt"] = _fmt_money(item.get("total_amount"))
            item["pct_of_grants_fmt"] = _fmt_pct(item.get("pct_of_grants"))
            item["pct_of_section_fmt"] = _fmt_pct(item.get("pct_of_section"))
            rows.append(item)
    except Exception:
        error = traceback.format_exc()
    finally:
        if conn is not None:
            conn.close()

    total_filings = _row_value(rows, "filings", "total_filings")
    if total_filings:
        summary.append({"label": "Tax Filings", "value": _fmt_int(total_filings.get("count"))})
    total_grants = _row_value(rows, "raw_grants", "total_grants",
                              "canonical" if common.GRANT_REVIEW_DB_PATH is not None else "")
    if total_grants:
        label = "Grant Payments" if common.GRANT_REVIEW_DB_PATH is not None else "Grant Rows"
        summary.append({"label": label, "value": _fmt_int(total_grants.get("count"))})
    enhanced = _row_value(rows, "grant_match_summary", "enhanced_grant_outcomes", "enhanced_match")
    if enhanced:
        label = "Linked Payments" if common.GRANT_REVIEW_DB_PATH is not None else "Enhanced Matches"
        summary.append({"label": label, "value": _fmt_int(enhanced.get("count"))})

    olms_conn = None
    if OLMS_DB_PATH.exists():
        try:
            olms_conn = connect_olms_ro()
            cache_exists = olms_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='olms_stats_cache'"
            ).fetchone()
            if cache_exists:
                olms_stat_rows = olms_conn.execute(
                    "SELECT metric,bucket,value,notes,updated_at FROM olms_stats_cache ORDER BY metric,bucket"
                ).fetchall()
                for metric, bucket, value, notes, stat_updated in olms_stat_rows:
                    rows.append(
                        {
                            "section": "olms",
                            "metric": metric,
                            "bucket": bucket,
                            "count": value,
                            "signatures": None,
                            "grants_represented": None,
                            "total_amount": None,
                            "pct_of_grants": None,
                            "pct_of_section": None,
                            "notes": notes,
                            "count_fmt": _fmt_int(value),
                            "signatures_fmt": "",
                            "grants_represented_fmt": "",
                            "total_amount_fmt": "",
                            "pct_of_grants_fmt": "",
                            "pct_of_section_fmt": "",
                        }
                    )
                    if metric == "unique_labor_organizations" and not bucket:
                        summary.append({"label": "OLMS Organizations", "value": _fmt_int(value)})
                    elif metric == "total_reports" and not bucket:
                        summary.append({"label": "OLMS Reports", "value": _fmt_int(value)})
                    elif metric == "potential_missing_filings" and not bucket:
                        summary.append({"label": "Potential Missing LM Filings", "value": _fmt_int(value)})
        except Exception:
            olms_error = traceback.format_exc()
            error = (error + "\n" if error else "") + olms_error
        finally:
            if olms_conn is not None:
                olms_conn.close()

    return summary, rows, updated_at, error


def home():
    return _render_home()


def query_page(qkey):
    ensure_registry()
    if qkey not in REGISTRY:
        return redirect(url_for("home"))
    if request.method == "POST":
        form = _query_form()
        form["qkey"] = qkey
        return _submit_query(qkey, form)
    return _render_query(
        qkey,
        form=request.args.to_dict(flat=True),
        headers=None,
        rows=None,
        error=None,
    )


def query_results(qkey):
    """A GET here may repeat an explicitly approved local read only."""
    ensure_registry()
    filters = request.args.to_dict(flat=True)
    if qkey not in REGISTRY or not navigation.linkable(qkey, filters):
        abort(403)
    return _run_query(qkey, dict(filters, qkey=qkey))


def _expired(qkey):
    return _render_query(qkey, error="This result is no longer available. Please run a new search."), 410


def _saved_query(qkey, token, kind):
    ensure_registry()
    if request.args or qkey not in REGISTRY:
        abort(403)
    entry = navigation.history().read(qkey, kind, token)
    if entry:
        research_access.validate_fields(qkey, entry[0])
    return entry


def private_prefill(qkey, token):
    entry = _saved_query(qkey, token, "prefill")
    return _render_query(qkey, form=entry[0]) if entry else _expired(qkey)


def private_results(qkey, token):
    entry = _saved_query(qkey, token, "results")
    if not entry:
        return _expired(qkey)
    form, html = entry
    if html:
        return html
    if qkey == "ask_database":
        try:
            headers, rows = REGISTRY[qkey].restore(form)
        except ValueError:
            return _expired(qkey)
        return _render_query(qkey, form, headers, rows)
    if qkey not in navigation.LOCAL:
        return _expired(qkey)
    return _run_query(qkey, form)


def stats_page():
    summary, rows, updated_at, error = _read_stats_cache()
    overview = release_statistics.overview(release_statistics.configured(DB_PATH, OLMS_DB_PATH))
    for file in overview["files"]:
        if file["name"] == "Federal Audit Clearinghouse" and not file["warning"]:
            reports = sum(n for label, n in file["metrics"].items() if label.startswith("Reports "))
            summary.append({"label": "Federal Audit Reports", "value": _fmt_int(reports)})
    return render_template(
        "stats.html",
        **_template_context(
            title="IRS 990 - Database Statistics",
            overview=overview,
            qkey=None,
            summary=summary,
            rows=rows,
            updated_at=updated_at,
            error=error,
        ),
    )


def _data_import_form(values=None):
    values = values or {}
    default_work_db = Path(os.getenv("IRS_GRANT_WORK_DB_PATH", DB_PATH.parent / "grant_matching_work.db"))
    return {
        "xml_dirs": values.get("xml_dirs") or [""],
        "bmf_updated": values.get("bmf_updated") in (True, "on", "1", "true"),
        "bmf_source_dir": values.get("bmf_source_dir", ""),
        "db_path": values.get("db_path", str(DB_PATH)),
        "work_db_path": values.get("work_db_path", str(default_work_db)),
    }


def data_import_page(token=None):
    if common.GRANT_REVIEW_DB_PATH is not None:
        return render_template(
            "data_import.html",
            **_template_context(title="Read-only release", qkey=None),
        ), 403 if request.method == "POST" else 200
    error = None
    posted = request.form.to_dict(flat=True) if request.method == "POST" else None
    if posted is not None:
        posted["xml_dirs"] = request.form.getlist("xml_dir")
    form = _data_import_form(posted)
    if request.method == "POST":
        try:
            if request.form.get("confirm") != "on":
                raise ValueError("Confirm the database update before starting.")
            options = ImportOptions.from_values(
                xml_dirs=form["xml_dirs"],
                db_path=form["db_path"],
                work_db_path=form["work_db_path"],
                bmf_updated=form["bmf_updated"],
                bmf_source_dir=form["bmf_source_dir"],
                project_dir=PROJECT_ROOT,
            )
            DATA_IMPORT_MANAGER.start(options)
            return redirect(url_for("data_import_page"), code=303)
        except Exception as exc:
            saved = navigation.history().save("import", "error", [form, str(exc)])
            if not saved:
                abort(413)
            return redirect(url_for("data_import_error", token=saved), code=303)
    if token:
        entry = navigation.history().read("import", "error", token)
        if not entry:
            abort(410, "This form expired. Open Import New Data to start again.")
        form, error = entry[0]
    return render_template(
        "data_import.html",
        **_template_context(
            title="IRS 990 - Import New Data",
            qkey=None,
            form=form,
            state=DATA_IMPORT_MANAGER.snapshot(),
            error=error,
            directory_browser_start=str(_directory_browser_root()),
        ),
    )


def data_import_error(token):
    return data_import_page(token)


def _directory_browser_root():
    configured = (os.getenv("IRS_XML_ROOT") or "").strip()
    root = Path(configured).expanduser().resolve() if configured else PROJECT_ROOT
    return root if root.is_dir() else PROJECT_ROOT


def data_import_directories():
    root = _directory_browser_root()
    requested = (request.args.get("path") or "").strip()
    candidate = Path(requested).expanduser().resolve() if requested else root
    try:
        candidate.relative_to(root)
    except ValueError:
        return jsonify({"error": f"Browse selections must stay beneath {root}"}), 400
    if not candidate.is_dir():
        return jsonify({"error": f"Directory does not exist: {candidate}"}), 404

    directories = []
    try:
        for child in candidate.iterdir():
            if child.is_dir() and not child.name.startswith("."):
                directories.append({"name": child.name, "path": str(child.resolve())})
    except OSError as exc:
        return jsonify({"error": f"Could not read {candidate}: {exc}"}), 403
    directories.sort(key=lambda item: item["name"].casefold())
    parent = str(candidate.parent) if candidate != root else None
    return jsonify({"path": str(candidate), "parent": parent, "directories": directories})


def refresh():
    global REGISTRY
    REGISTRY = load_plugins()
    current_app.extensions["research_history"] = navigation.History()
    return redirect(url_for("home"), code=303)


def select():
    ensure_registry()
    qkey = request.form.get("qkey")
    if qkey not in REGISTRY:
        return redirect(url_for("home"))
    return redirect(url_for("query_page", qkey=qkey), code=303)


def _query_form():
    return {key: value for key, value in request.form.items() if key != "csrf_token"}


def run():
    if request.method == "GET":
        return redirect(url_for("home"))
    ensure_registry()
    qkey = request.form.get("qkey")
    if qkey not in REGISTRY:
        return redirect(url_for("home"))
    form = _query_form()
    return _submit_query(qkey, form)


def _submit_query(qkey, form):
    """Finish every research submission with an independently authorized GET."""
    filters = {k: v for k, v in form.items() if k != "qkey"}
    if navigation.linkable(qkey, filters):
        return redirect(url_for("query_results", qkey=qkey, **filters), code=303)

    html = ""
    if qkey not in navigation.LOCAL:
        # Run online, AI and unclassified plugins once. Ask's completed runs
        # already have an immutable result store shared with CSV and follow-ups.
        form.pop("run_id", None)
        html = _run_query(qkey, form, submitting=True)
    token = navigation.history().save(qkey, "results", form, html)
    if not token:
        abort(413, "This preview is too large. Please narrow your search.")
    return redirect(url_for("private_results", qkey=qkey, token=token), code=303)


def _run_query(qkey, form, *, submitting=False):
    error = None
    headers, rows = None, None
    try:
        if not _module_flag(qkey, "DISABLE_ROW_LIMIT"):
            form.setdefault("_limit", "500")
        headers, rows = REGISTRY[qkey].run(form)
        if submitting and qkey == "ask_database" and form.get("run_id"):
            return ""
        if not _module_flag(qkey, "DISABLE_ROW_LIMIT"):
            rows = rows[:common.preview_limit(form)]
    except Exception as exc:
        logging.getLogger(__name__).warning("Research request failed (%s)", type(exc).__name__)
        error = "The query could not be completed. Check the filters and available data."
    return _render_query(qkey, form=form, headers=headers, rows=rows, error=error)


def export():
    if request.method == "GET":
        return redirect(url_for("home"))
    ensure_registry()
    qkey = request.form.get("qkey")
    form = _query_form()
    if qkey not in REGISTRY:
        return "Unknown query key.", 400

    module = REGISTRY[qkey]
    if hasattr(module, "prepare_export"):
        try:
            module.prepare_export(form)
        except ValueError as exc:
            return Response(str(exc), status=409, mimetype="text/plain")

    @stream_with_context
    def generate():
        headers = (module.export_headers(form) if hasattr(module, "export_headers")
                   else getattr(module, "HEADERS", module.META.get("headers")))
        with io.StringIO(newline="") as buf:
            writer = csv.writer(buf, lineterminator="\r\n")
            writer.writerow(headers)
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
            rows = iter(module.export_rows(form))
            try:
                for row in rows:
                    writer.writerow(row)
                    if buf.tell() >= 65536:
                        yield buf.getvalue()
                        buf.seek(0)
                        buf.truncate()
                if buf.tell():
                    yield buf.getvalue()
            finally:
                if hasattr(rows, "close"):
                    rows.close()

    ts = datetime.now().strftime("%m-%d-%Y_%H%M")
    base = REGISTRY[qkey].META.get("key", qkey)
    filename = f"{base}_{ts}.csv"

    return Response(
        generate(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def ask_status():
    ensure_registry()
    return jsonify(REGISTRY["ask_database"].job_status(request.form))


def export_pdf():
    if request.method == "GET":
        return redirect(url_for("home"))
    ensure_registry()
    qkey = request.form.get("qkey")
    form = _query_form()
    if qkey not in REGISTRY:
        return "Unknown query key.", 400
    if not hasattr(REGISTRY[qkey], "render_pdf_export"):
        return "This module does not support PDF export.", 400

    return Response(
        REGISTRY[qkey].render_pdf_export(form),
        mimetype="text/html; charset=utf-8",
    )


def _flat_archive_name(filename, used_names):
    candidate = Path(filename).name
    stem = Path(candidate).stem
    suffix = Path(candidate).suffix
    counter = 2
    while candidate.casefold() in used_names:
        candidate = f"{stem}_{counter}{suffix}"
        counter += 1
    used_names.add(candidate.casefold())
    return candidate


def _create_filings_zip(source_paths):
    temp_dir = current_app.config.get("DOWNLOAD_TEMP_DIR")
    fd, temp_name = tempfile.mkstemp(prefix="irs990_filings_", suffix=".zip", dir=temp_dir)
    os.close(fd)
    zip_path = Path(temp_name)
    try:
        used_names = set()
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for source_path in source_paths:
                source_path = Path(source_path)
                archive.write(source_path, _flat_archive_name(source_path.name, used_names))
        return zip_path
    except Exception:
        zip_path.unlink(missing_ok=True)
        raise


def _stream_file_then_delete(path, chunk_size=1024 * 1024):
    try:
        with Path(path).open("rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                yield chunk
    finally:
        Path(path).unlink(missing_ok=True)


def download_filings():
    if request.method == "GET":
        return redirect(url_for("home"))
    ensure_registry()
    qkey = request.form.get("qkey")
    form = _query_form()
    if qkey not in REGISTRY:
        return "Unknown query key.", 400
    module = REGISTRY[qkey]
    if not getattr(module, "DOWNLOAD_FILINGS", False) or not hasattr(module, "filing_xml_paths"):
        return "This module does not support filing downloads.", 400

    try:
        source_paths = list(module.filing_xml_paths(form))
        if not source_paths:
            return "No displayed tax filings were available to download.", 404
        zip_path = _create_filings_zip(source_paths)
    except (FileNotFoundError, ValueError) as exc:
        return (str(exc) if web.is_admin() else "The requested filing is unavailable."), 404

    ein = "".join(ch for ch in (form.get("ein") or "") if ch.isdigit())
    ts = datetime.now().strftime("%m-%d-%Y")
    filename = f"nonprofit_deep_dive_{ein}_filings_{ts}.zip"
    response = Response(
        _stream_file_then_delete(zip_path),
        mimetype="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
    # Also cover revocation after the ZIP is built but before iteration starts.
    response.call_on_close(lambda: zip_path.unlink(missing_ok=True))
    response.content_length = zip_path.stat().st_size
    return response


def create_app(*, access=None):
    instance = Flask(__name__)
    instance.extensions["research_history"] = navigation.History()
    web.install(instance, access, [
        ("/", "GET", home, "User"),
        ("/stats", "GET", stats_page, "User"),
        ("/select", "POST", select, "User"),
        ("/query/<qkey>", "GET POST", query_page, "User"),
        ("/query/<qkey>/results", "GET", query_results, "User"),
        ("/query/<qkey>/results/<token>", "GET", private_results, "User"),
        ("/query/<qkey>/prefill/<token>", "GET", private_prefill, "User"),
        ("/run", "GET POST", run, "User"),
        ("/export", "GET POST", export, "User"),
        ("/export_pdf", "GET POST", export_pdf, "User"),
        ("/download_filings", "GET POST", download_filings, "User"),
        ("/ask/status", "POST", ask_status, "User"),
        ("/data-import", "GET POST", data_import_page, "Admin"),
        ("/data-import/error/<token>", "GET", data_import_error, "Admin"),
        ("/data-import/directories", "GET", data_import_directories, "Admin"),
        ("/refresh", "POST", refresh, "Admin"),
    ], research_access.validate)
    instance.after_request(_split_large_html)
    return instance


app = create_app()


if __name__ == "__main__":
    if app.config["IRS_ACCESS_MODE"] != "standalone":
        sys.exit("The desktop server requires IRS_ACCESS_MODE=standalone. "
                 "For UserMgr use the private proxy deployment in docs/accounts.md.")
    from werkzeug.serving import WSGIRequestHandler

    class PrivateRequestHandler(WSGIRequestHandler):
        def log_request(self, code="-", size="-"):
            # Never include URL parameters in the local access log.
            self.log("info", "%s %s", self.command, code)

    app.run(debug=False, use_reloader=False, request_handler=PrivateRequestHandler)
