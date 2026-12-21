import csv
import os
import sqlite3
import tempfile
import unittest
import pytest
import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app as app_module
import refresh_data_stats


def test_large_html_is_delivered_in_bounded_writes_without_changing_bytes():
    data = ("<html>" + "Oregon\u2019s grants " * 140000 + "</html>").encode()
    response = app_module.Response(data, mimetype="text/html")
    before = list(response.headers)
    pieces = list(app_module._split_large_html(response).iter_encoded())
    assert len(pieces) > 1 and max(map(len, pieces)) <= 16384
    assert b"".join(pieces) == data
    assert list(response.headers) == before and response.content_length == len(data)


def test_report_delivery_preserves_small_pages_files_and_streams():
    for payload, kind in [(b"OK", "text/html"), (b"x" * 65536, "text/csv"),
                          (iter([b"x" * 65536]), "text/html")]:
        response = app_module.Response(payload, mimetype=kind)
        original = response.response
        assert app_module._split_large_html(response).response is original


def build_stats_fixture(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE returns (
          filing_id TEXT PRIMARY KEY,
          ein TEXT,
          return_type TEXT,
          tax_year INTEGER
        );

        CREATE TABLE grants (
          id INTEGER PRIMARY KEY,
          filing_id TEXT,
          recipient_ein TEXT,
          cash_grant_amt NUMERIC,
          non_cash_assistance_amt NUMERIC
        );

        CREATE TABLE grant_recipient_signature (
          signature_hash TEXT PRIMARY KEY,
          grant_count INTEGER,
          total_amount NUMERIC,
          ai_queue_status TEXT,
          candidate_count INTEGER,
          first_pass_avg_confidence NUMERIC,
          queued_reason TEXT
        );

        CREATE TABLE grant_recipient_ai_candidate (
          signature_hash TEXT,
          source TEXT,
          candidate_reason TEXT,
          candidate_score NUMERIC,
          ein TEXT
        );

        CREATE TABLE grant_recipient_ai_decision (
          signature_hash TEXT PRIMARY KEY,
          decision TEXT,
          validation_status TEXT,
          auto_accept INTEGER,
          needs_human_review INTEGER,
          confidence NUMERIC
        );

        CREATE TABLE grant_recipient_ai_applied (
          grant_id INTEGER PRIMARY KEY,
          signature_hash TEXT,
          ai_decision TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO returns VALUES (?,?,?,?)",
        [
            ("F1", "111111111", "990", 2023),
            ("F2", "222222222", "990PF", 2023),
            ("F3", "111111111", "990", 2022),
        ],
    )
    conn.executemany(
        "INSERT INTO grants VALUES (?,?,?,?,?)",
        [
            (1, "F1", "333333333", 100, 0),
            (2, "F1", "", 200, 0),
            (3, "F2", "444444444", 300, 0),
        ],
    )
    conn.executemany(
        "INSERT INTO grant_recipient_signature VALUES (?,?,?,?,?,?,?)",
        [
            ("sig-match", 1, 100, "adjudicated", 1, 0.95, "fixture"),
            ("sig-review", 1, 200, "adjudicated", 2, 0.70, "fixture"),
            ("sig-pending", 1, 300, "candidates_ready", 1, 0.50, "fixture"),
        ],
    )
    conn.executemany(
        "INSERT INTO grant_recipient_ai_candidate VALUES (?,?,?,?,?)",
        [
            ("sig-match", "fixture", "fixture", 95, "333333333"),
            ("sig-review", "fixture", "fixture", 70, "444444444"),
            ("sig-pending", "fixture", "fixture", 60, "555555555"),
        ],
    )
    conn.executemany(
        "INSERT INTO grant_recipient_ai_decision VALUES (?,?,?,?,?,?)",
        [
            ("sig-match", "SELECT_CANDIDATE", "ok", 1, 0, 0.95),
            ("sig-review", "HUMAN_REVIEW", "ok", 0, 1, 0.70),
        ],
    )
    conn.execute("INSERT INTO grant_recipient_ai_applied VALUES (?,?,?)", (1, "sig-match", "SELECT_CANDIDATE"))
    conn.commit()
    conn.close()


@pytest.mark.usefixtures("signed_in_admin")
class AppPagesAndStatsTests(unittest.TestCase):
    def setUp(self):
        # A developer's .env may select a multi-gigabyte grant workspace.
        # Never attach that file to these disposable statistics fixtures.
        env = patch.dict(os.environ, {"IRS_GRANT_WORK_DB_PATH": ""})
        env.start()
        self.addCleanup(env.stop)
        self.original_registry = app_module.REGISTRY
        self.original_plugin_fingerprint = app_module.PLUGIN_FINGERPRINT
        self.original_plugin_fingerprint_func = app_module.plugin_fingerprint
        self.original_load_plugins = app_module.load_plugins
        self.original_db_path = app_module.DB_PATH
        self.original_connect_ro = app_module.connect_ro
        fake_query = SimpleNamespace(
            META={
                "key": "fixture_query",
                "name": "Fixture Query",
                "description": "Runs a fixture query for tests.",
            },
            render_fields=lambda form: "<input name='fixture' value='ok'>",
            run=lambda form: (["col"], [("value",)]),
            export_rows=lambda form: [("value",)],
        )
        fake_ask_query = SimpleNamespace(
            META={
                "key": "ask_database",
                "name": "Ask Database - Generate/Run SQL",
                "description": "Ask a plain-English database question.",
            },
            render_fields=lambda form: "<input name='question' value=''>",
            run=lambda form: (["col"], [("ask",)]),
            export_rows=lambda form: [("ask",)],
        )
        fake_pdf_query = SimpleNamespace(
            META={
                "key": "pdf_query",
                "name": "PDF Query",
                "description": "Runs a PDF-capable query for tests.",
            },
            HIDE_PREVIEW_LIMIT=True,
            HIDE_CSV_EXPORT=True,
            DISABLE_ROW_LIMIT=True,
            PDF_EXPORT=True,
            RUN_BUTTON_LABEL="Open Fixture",
            render_fields=lambda form: "<input name='fixture' value='ok'>",
            run=lambda form: (["col"], [("one",), ("two",)]),
            export_rows=lambda form: [("one",), ("two",)],
            render_results=lambda form, headers, rows: f"<div>custom rows:{len(rows)}</div>",
            render_pdf_export=lambda form: "<!doctype html><title>PDF fixture</title>",
        )
        fake_download_query = SimpleNamespace(
            META={
                "key": "download_query",
                "name": "Download Query",
                "description": "Tests conditional report downloads.",
            },
            HIDE_PREVIEW_LIMIT=True,
            HIDE_CSV_EXPORT=True,
            DISABLE_ROW_LIMIT=True,
            PDF_EXPORT=True,
            DOWNLOAD_FILINGS=True,
            EXPORTS_REQUIRE_RESULTS=True,
            RUN_BUTTON_LABEL="Open EIN",
            render_fields=lambda form: "<input name='ein' value='{}'>".format(form.get("ein", "")),
            run=lambda form: (["ein"], [(form.get("ein"),)] if form.get("ein") else []),
            export_rows=lambda form: [],
            render_results=lambda form, headers, rows: f"<div>report rows:{len(rows)}</div>",
            render_pdf_export=lambda form: "<!doctype html><title>PDF fixture</title>",
            filing_xml_paths=lambda form: [],
        )
        app_module.REGISTRY = {
            "ask_database": fake_ask_query,
            "fixture_query": fake_query,
            "pdf_query": fake_pdf_query,
            "download_query": fake_download_query,
        }
        app_module.PLUGIN_FINGERPRINT = app_module.plugin_fingerprint()
        app_module.app.config.update(TESTING=True)

    def tearDown(self):
        app_module.REGISTRY = self.original_registry
        app_module.PLUGIN_FINGERPRINT = self.original_plugin_fingerprint
        app_module.plugin_fingerprint = self.original_plugin_fingerprint_func
        app_module.load_plugins = self.original_load_plugins
        app_module.DB_PATH = self.original_db_path
        app_module.connect_ro = self.original_connect_ro

    def test_home_lists_stats_and_query_modules_without_loading_first_query(self):
        client = app_module.app.test_client()
        response = client.get("/")
        body = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Database Statistics", body)
        self.assertIn("IRS 990 - Most Popular", body)
        self.assertIn("IRS 990 - Other Modules", body)
        self.assertIn("Ask Database", body)
        self.assertIn('class="module-columns"', body)
        self.assertIn('class="module-group module-group-irs"', body)
        self.assertIn('class="module-group module-group-maintenance"', body)
        self.assertIn("Select a module from the list below", body)
        self.assertIn("Explore filings, grants, federal audits, union records and risk indicators in plain English.", body)
        self.assertIn("Check coverage, record counts and freshness across the active databases.", body)
        self.assertIn("Fixture Query", body)
        self.assertIn("Runs a fixture query for tests.", body)
        self.assertIn("save-oregon-schools-logo.png", body)
        self.assertIn('href="https://www.saveoregonschools.com"', body)
        self.assertIn('href="https://github.com/SaveOregonSchools/irs990-tool"', body)
        self.assertIn('href="https://github.com/SaveOregonSchools/irs990-tool/blob/main/LICENSE"', body)
        self.assertIn('href="https://github.com/SaveOregonSchools/irs990-tool/blob/main/TRADEMARKS.md"', body)
        self.assertIn("Save Oregon Schools, LLC", body)
        self.assertNotIn("Select the module to open", body)
        self.assertNotIn("Choose a research module", body)
        self.assertNotIn("Preview row limit", body)

    def test_directory_links_counts_and_assets_follow_the_installed_modules_and_mount(self):
        client = app_module.app.test_client()
        body = client.get("/", environ_overrides={"SCRIPT_NAME": "/irs990"}).get_data(as_text=True)
        self.assertIn('name="viewport"', body)
        self.assertIn('href="/irs990/static/console.css"', body)
        self.assertIn('src="/irs990/static/directory.js"', body)
        self.assertIn('href="/irs990/static/icons.svg#module"', body)
        self.assertIn('aria-label="Search modules"', body)
        self.assertIn('All modules <span>6</span>', body)
        self.assertIn('IRS 990 <span>4</span>', body)
        self.assertIn('Data maintenance <span>2</span>', body)
        self.assertNotIn('data-filter="olms"', body)
        for key in app_module.REGISTRY:
            self.assertEqual(body.count(f'href="/irs990/query/{key}"'), 1)
        for filename in ("console.css", "directory.js", "icons.svg", "cascades.svg"):
            with client.get("/static/" + filename) as response:
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.data)

    def test_profile_actions_are_unique_and_previous_values_are_escaped(self):
        from queries import nonprofit_deep_dive, olms_union_deep_dive, fraud_risk_dashboard

        client = app_module.app.test_client()
        for module in (nonprofit_deep_dive, olms_union_deep_dive, fraud_risk_dashboard):
            key = module.META["key"]
            with self.subTest(key=key), patch.dict(app_module.REGISTRY, {key: module}):
                body = client.get(
                    "/query/" + key,
                    query_string={"ein": "123456789", "org_search": 'A & B"><b>test</b>'},
                ).get_data(as_text=True)
                self.assertEqual(body.count(f'>{module.RUN_BUTTON_LABEL}</button>'), 1)
                self.assertEqual(body.count('name="_action" value="search_org"'), 1)
                self.assertIn('value="123456789"', body)
                self.assertIn('A &amp; B&quot;&gt;&lt;b&gt;test&lt;/b&gt;', body)

    def test_reviewed_release_keeps_import_read_only(self):
        client = app_module.app.test_client()
        with patch.object(app_module.common, "GRANT_REVIEW_DB_PATH", Path("reviewed.db")):
            response = client.get("/data-import")
            self.assertEqual(response.status_code, 200)
            self.assertIn("Read-only release", response.get_data(as_text=True))
            self.assertNotIn("Start Data Import", response.get_data(as_text=True))
            with patch.object(app_module.DATA_IMPORT_MANAGER, "start") as start:
                self.assertEqual(client.post("/data-import", data={"confirm": "on"}).status_code, 403)
                start.assert_not_called()

    def test_home_menu_matches_requested_groups_and_order(self):
        actual = {
            title: [entry[2] for entry in entries]
            for title, _group, _column, entries in app_module.HOME_MENU
        }
        self.assertEqual(
            actual,
            {
                "IRS 990 - Most Popular": [
                    "Nonprofit Deep Dive",
                    "Find EINs by Organization Name",
                    "Grants Paid/Received",
                    "Fraud & Risk Indicators",
                    "Investigative Discovery",
                    "Contractors",
                    "Lobbying & Political Activity",
                    "Federal Lobbyist Registrations & Reports",
                    "Ask Database",
                    "Schedule R: Related Orgs",
                    "Find Filings by Person Name",
                ],
                "IRS 990 - Other Modules": [
                    "Core Data Lookup",
                    "Grants Received",
                    "Grants Paid",
                    "Filings by EINs",
                ],
                "Labor / OLMS": [
                    "Union Deep Dive",
                    "Filing Compliance / Timeliness",
                    "Grants / Contributions Paid",
                    "Vendors / Contractors / Payees",
                    "Grantee / Vendor Explorer",
                    "OLMS / IRS Match Audit",
                ],
                "Data Maintenance": [
                    "Database Statistics",
                    "Import New IRS Data",
                    "OLMS Import / Data Quality",
                ],
            },
        )
        placements = {
            title: (group, column)
            for title, group, column, _entries in app_module.HOME_MENU
        }
        self.assertEqual(placements["IRS 990 - Most Popular"], ("irs", "left"))
        self.assertEqual(placements["IRS 990 - Other Modules"], ("irs", "left"))
        self.assertEqual(placements["Labor / OLMS"], ("olms", "right"))
        self.assertEqual(placements["Data Maintenance"], ("maintenance", "right"))

    def test_toolbox_home_link_is_opt_in(self):
        client = app_module.app.test_client()

        with patch.dict(os.environ, {"TOOLBOX_HOME_URL": ""}):
            body = client.get("/").get_data(as_text=True)
        self.assertNotIn('class="toolbox-link"', body)

        with patch.dict(os.environ, {"TOOLBOX_HOME_URL": "/"}):
            body = client.get("/").get_data(as_text=True)
        self.assertIn('class="toolbox-link" href="/">All tools</a>', body)

    def test_query_page_has_home_link_and_runs_selected_module(self):
        client = app_module.app.test_client()
        response = client.get("/query/fixture_query")
        body = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('aria-label="Home"', body)
        self.assertIn("Preview row limit", body)
        self.assertIn('onchange="this.form.submit()"', body)
        self.assertIn('action="/query/fixture_query"', body)
        self.assertNotIn("loadBtn", body)
        self.assertNotIn(">Load<", body)
        self.assertNotIn("Refresh Queries", body)

        run_response = client.post(
            "/query/fixture_query",
            data={"qkey": "fixture_query", "_limit": "5"},
        )
        run_body = run_response.get_data(as_text=True)
        self.assertEqual(run_response.history[0].request.path, "/query/fixture_query")
        self.assertEqual(run_response.history[0].status_code, 303)
        self.assertEqual(run_response.request.method, "GET")
        self.assertTrue(run_response.request.path.startswith("/query/fixture_query/results/"))
        self.assertIn("value", run_body)

    def test_query_page_urls_honor_script_name_and_preserve_button_action(self):
        client = app_module.app.test_client()
        response = client.get(
            "/query/fixture_query",
            environ_overrides={"SCRIPT_NAME": "/irs990"},
        )
        body = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('action="/irs990/query/fixture_query"', body)
        self.assertIn('href="/irs990/"', body)
        self.assertIn("submittedAction.name = submitter.name", body)
        self.assertIn("submittedAction.value = submitter.value", body)

    def test_result_columns_and_wrapped_names_stay_aligned_with_or_without_sql(self):
        client = app_module.app.test_client()
        for key in ("fixture_query", "ask_database"):
            headers = ["ein", "org_name"]
            row = ["521198450", "Institute for Educational Leadership"]
            if key == "ask_database":
                headers.insert(0, "generated_sql")
                row.insert(0, "SELECT ein, org_name FROM returns LIMIT 1")
            with self.subTest(key=key), patch.object(
                app_module.REGISTRY[key], "run", return_value=(headers, [tuple(row)])
            ):
                body = client.post("/query/" + key, data={"_limit": "1"}).get_data(as_text=True)
                self.assertEqual(body.count('<th scope="col">'), 2)
                self.assertNotIn(">generated_sql</th>", body)
                self.assertEqual(body.count("SELECT ein, org_name"), int(key == "ask_database"))
                self.assertIn('class="org-name" title="Institute for Educational Leadership"', body)

    def test_pdf_query_hides_generic_preview_and_csv_controls(self):
        client = app_module.app.test_client()
        response = client.get("/query/pdf_query")
        body = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Preview row limit", body)
        self.assertNotIn("Export CSV", body)
        self.assertIn("Export PDF", body)
        self.assertIn("Open Fixture", body)
        self.assertIn('formaction="/export_pdf"', body)

        run_response = client.post("/run", data={"qkey": "pdf_query", "_limit": "1"})
        run_body = run_response.get_data(as_text=True)
        self.assertIn("custom rows:2", run_body)

        pdf_response = client.post("/export_pdf", data={"qkey": "pdf_query"})
        self.assertEqual(pdf_response.status_code, 200)
        self.assertIn("PDF fixture", pdf_response.get_data(as_text=True))

    def test_report_exports_only_appear_after_a_report_is_opened(self):
        client = app_module.app.test_client()
        initial_body = client.get("/query/download_query").get_data(as_text=True)
        self.assertNotIn("Export PDF", initial_body)
        self.assertNotIn("Download Filings", initial_body)

        report_body = client.post(
            "/run", data={"qkey": "download_query", "ein": "111111111"}
        ).get_data(as_text=True)
        self.assertIn("Export PDF", report_body)
        self.assertIn("Download Filings", report_body)
        self.assertIn('formaction="/download_filings"', report_body)
        self.assertIn("zip the XML versions of all displayed tax filings", report_body)

    def test_inline_deep_dive_keeps_report_actions_under_a_url_prefix(self):
        from queries import nonprofit_deep_dive

        client = app_module.app.test_client()
        module = app_module.REGISTRY["download_query"]
        prefix = {"SCRIPT_NAME": "/irs990"}
        with patch.object(module, "INLINE_RUN_BUTTON", nonprofit_deep_dive.INLINE_RUN_BUTTON, create=True):
            empty = client.post(
                "/query/download_query", data={}, environ_overrides=prefix
            ).get_data(as_text=True)
            report = client.post(
                "/query/download_query", data={"ein": "111111111"}, environ_overrides=prefix
            ).get_data(as_text=True)
        for action in ("download_filings", "export_pdf"):
            self.assertNotIn(f'formaction="/irs990/{action}"', empty)
            self.assertIn(f'formaction="/irs990/{action}"', report)
        self.assertNotIn("Preview row limit", report)
        self.assertNotIn("Export CSV", report)

    def test_download_filings_streams_flat_zip_and_removes_temp_file(self):
        module = app_module.REGISTRY["download_query"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first_dir = root / "first"
            second_dir = root / "second"
            first_dir.mkdir()
            second_dir.mkdir()
            first = first_dir / "filing.xml"
            second = second_dir / "filing.xml"
            first.write_text("<first/>", encoding="utf-8")
            second.write_text("<second/>", encoding="utf-8")
            module.filing_xml_paths = lambda form: [first, second]
            app_module.app.config["DOWNLOAD_TEMP_DIR"] = td

            response = app_module.app.test_client().post(
                "/download_filings",
                data={"qkey": "download_query", "ein": "11-1111111"},
                buffered=True,
            )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "application/zip")
            self.assertIn("nonprofit_deep_dive_111111111_filings_", response.headers["Content-Disposition"])
            with zipfile.ZipFile(BytesIO(response.data)) as archive:
                self.assertEqual(archive.namelist(), ["filing.xml", "filing_2.xml"])
                self.assertTrue(all("/" not in name and "\\" not in name for name in archive.namelist()))
                self.assertEqual(archive.read("filing.xml"), b"<first/>")
                self.assertEqual(archive.read("filing_2.xml"), b"<second/>")
            self.assertEqual(list(root.glob("irs990_filings_*.zip")), [])
            app_module.app.config.pop("DOWNLOAD_TEMP_DIR", None)

    def test_registry_auto_reloads_when_query_files_change(self):
        app_module.REGISTRY = {"old": object()}
        app_module.PLUGIN_FINGERPRINT = (("old.py", 1),)
        app_module.plugin_fingerprint = lambda: (("new.py", 2),)
        app_module.load_plugins = lambda: {"new": object()}

        app_module.ensure_registry()

        self.assertIn("new", app_module.REGISTRY)
        self.assertEqual(app_module.PLUGIN_FINGERPRINT, (("new.py", 2),))

    def test_stats_page_reads_cached_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fixture.db"
            build_stats_fixture(db_path)
            refresh_data_stats.refresh_stats(str(db_path), include_final_view=False)

            app_module.DB_PATH = db_path
            app_module.connect_ro = lambda: sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)

            client = app_module.app.test_client()
            response = client.get("/stats")
            body = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn("Cached statistics last refreshed", body)
            self.assertIn("2023", body)
            self.assertIn("enhanced_match", body)
            self.assertIn("human_review", body)
            self.assertIn("pending_ai_adjudication", body)

    def test_stats_refresh_reuses_one_collection_for_csv_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fixture.db"
            csv_path = Path(tmp) / "grant_match_stats.csv"
            build_stats_fixture(db_path)

            with patch.object(
                refresh_data_stats.grant_stats,
                "collect_stats",
                wraps=refresh_data_stats.grant_stats.collect_stats,
            ) as collect_stats:
                refresh_data_stats.refresh_stats(
                    str(db_path),
                    include_final_view=False,
                    grant_stats_csv_path=str(csv_path),
                )

            self.assertEqual(collect_stats.call_count, 1)
            with csv_path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertTrue(
                any(
                    row["section"] == "raw_grants"
                    and row["metric"] == "total_grants"
                    and row["count"] == "3"
                    for row in rows
                )
            )

    def test_resolver_statistics_preserve_overlaps_blanks_and_null_amounts(self):
        stats = refresh_data_stats.grant_stats
        with sqlite3.connect(":memory:") as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("ATTACH DATABASE ':memory:' AS grant_work")
            conn.executescript(f"""
                CREATE TABLE {stats.RESOLVED_TABLE}(resolved_ein,recipient_reported_ein,total_amount,confidence,
                    warning_flags,match_status,match_method);
                CREATE VIEW {stats.FINAL_VIEW} AS SELECT resolved_ein AS final_resolved_ein,
                    match_method AS final_match_source,confidence AS final_confidence FROM {stats.RESOLVED_TABLE};
            """)
            conn.executemany(f"INSERT INTO {stats.RESOLVED_TABLE} VALUES (?,?,?,?,?,?,?)", [
                ("123456789", None, 10.50, 0.92, "", "matched", "name"),
                (" ", " ", None, 0.70, "flag", "open", None),
                ("987654321", "987654321", -2, 0.85, None, "matched", "reported"),
                (None, "123456789", 7, None, "  ", "open", None),
            ])
            # This fixture only has first-pass data and its final view.
            rows = stats.collect_stats(conn)
        got = {(r["metric"],r["bucket"]):(r["count"],r["total_amount"]) for r in rows}
        self.assertEqual(got["reported_ein_vs_resolved","reported_blank_and_resolved"], (1,10.5))
        self.assertEqual(got["reported_ein_vs_resolved","reported_blank_and_unresolved"], (1,0))
        self.assertEqual(got["reported_ein_vs_resolved","reported_nonblank_and_resolved"], (1,-2))
        self.assertEqual(got["reported_ein_vs_resolved","reported_nonblank_and_unresolved"], (1,7))
        self.assertEqual(got["review_pool","confidence_lt_0_70"], (0,0))
        self.assertEqual(got["review_pool","warnings_present"], (1,0))
        self.assertEqual(got["review_pool","unresolved_or_low_confidence_or_warning"], (3,5))
        self.assertEqual(got["final_resolved_ein","blank_unresolved"], (2,None))
        self.assertEqual(got["final_match_source","(missing)"], (2,None))


    def test_final_statistics_scan_the_join_once_and_preserve_confidence_boundaries(self):
        stats = refresh_data_stats.grant_stats
        with sqlite3.connect(":memory:") as conn:
            conn.row_factory = sqlite3.Row
            conn.executescript(f"""
                CREATE TABLE payments(id INTEGER PRIMARY KEY, source TEXT, recipient TEXT, score REAL);
                CREATE TABLE overrides(id INTEGER PRIMARY KEY, recipient TEXT, score REAL);
                CREATE VIEW {stats.FINAL_VIEW} AS
                    SELECT p.source AS final_match_source, COALESCE(o.recipient,p.recipient) AS final_resolved_ein,
                           COALESCE(o.score,p.score) AS final_confidence
                    FROM payments p LEFT JOIN overrides o ON o.id=p.id;
            """)
            self.assertEqual(stats._final_match_statistics(conn), ([],[]))
            scores = [None,0,-0.01,0.49,0.50,0.69,0.70,0.84,0.85,0.89,0.90,0.919,0.92,0.949,0.95,1]
            for index, score in enumerate(scores):
                conn.execute("INSERT INTO payments VALUES (?,?,?,?)", (index,[None,"a","b"][index%3],
                             ["","  ",None,"123456789"][index%4],score))
            conn.execute("INSERT INTO overrides VALUES (16, '987654321', 0.92)")
            conn.execute("INSERT INTO payments VALUES (16,'a','',0.1)")
            captured = []
            conn.set_trace_callback(captured.append)
            sources, confidence = stats._final_match_statistics(conn)
            conn.set_trace_callback(None)
            self.assertEqual(len(captured),1)
            plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN "+captured[0])]
            self.assertEqual(sum(step == "SCAN p" for step in plan), 1, plan)
            expected_sources = list(conn.execute(f"""
                SELECT COALESCE(final_match_source,'(missing)') AS bucket, count(*) AS n,
                       count(*) FILTER (WHERE TRIM(CAST(final_resolved_ein AS TEXT))<>'') AS resolved_rows
                FROM {stats.FINAL_VIEW} GROUP BY bucket ORDER BY n DESC,bucket DESC"""))
            self.assertEqual([(r["bucket"],r["n"],r["resolved_rows"]) for r in sources],list(map(tuple,expected_sources)))
            self.assertEqual([(r["bucket"],r["n"]) for r in confidence],[
                ("missing",1),("0",1),("0.01-0.49",2),("0.50-0.69",2),("0.70-0.84",2),
                ("0.85-0.89",2),("0.90-0.919",2),("0.92-0.949",3),("0.95-1.00",2)])


if __name__ == "__main__":
    unittest.main()
