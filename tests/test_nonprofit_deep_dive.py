import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from queries import _filing_sources as sources
from queries import ngo_core_data
from queries import nonprofit_deep_dive as mod


def _core_row(**overrides):
    values = {h: "" for h in ngo_core_data.HEADERS}
    values.update(
        {
            "ein": "111111111",
            "org_name": "Deep Dive Org",
            "dba_name": "",
            "tax_year": 2024,
            "return_type": "990",
            "period_end": "2024-12-31",
            "city": "Portland",
            "state": "OR",
            "tax_exempt_status": "501(c)(3)",
            "filing_id": "F1",
            "employees_count": 42,
            "volunteers_count": 17,
            "contributions_and_grants": 1000,
            "program_service_revenue": 200,
            "investment_income": 50,
            "membership_dues": 25,
            "government_grants": 300,
            "other_revenue": 10,
            "total_revenue": 1500,
            "grants_paid": 250,
            "salaries_comp_emp_benefits": 400,
            "professional_fundraising_fees": 5,
            "total_fundraising_expenses": 30,
            "other_expenses": 200,
            "total_expenses": 1000,
            "revenue_less_expenses": 500,
            "total_assets_eoy": 2000,
            "total_liabilities_eoy": 300,
            "net_assets_eoy": 1700,
            "lobbying_expense": 100,
        }
    )
    values.update(overrides)
    return tuple(values[h] for h in ngo_core_data.HEADERS)


def build_fixture_db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE canonical_by_ein_year (
          ein TEXT,
          tax_year INTEGER,
          filing_id TEXT,
          return_type TEXT
        );

        CREATE TABLE returns (
          filing_id TEXT PRIMARY KEY,
          ein TEXT,
          org_name TEXT,
          city TEXT,
          state TEXT
        );
        CREATE INDEX idx_returns_org_name_nocase ON returns(org_name COLLATE NOCASE);

        CREATE TABLE officers (
          filing_id TEXT,
          person_name TEXT,
          title_txt TEXT,
          comp_from_org NUMERIC,
          comp_from_related NUMERIC,
          other_compensation NUMERIC
        );
        """
    )
    conn.execute("INSERT INTO canonical_by_ein_year VALUES (?,?,?,?)", ("111111111", 2024, "F1", "990"))
    conn.execute("INSERT INTO canonical_by_ein_year VALUES (?,?,?,?)", ("222222222", 2023, "F2", "990PF"))
    conn.execute("INSERT INTO canonical_by_ein_year VALUES (?,?,?,?)", ("333333333", 2024, "F3", "990"))
    conn.executemany(
        "INSERT INTO returns VALUES (?,?,?,?,?)",
        [
            ("F1", "111111111", "Deep Dive Org", "Portland", "OR"),
            ("F2", "222222222", "Deep Dive Foundation", "Salem", "OR"),
            ("F3", "333333333", "Different Charity", "Eugene", "OR"),
        ],
    )
    conn.executemany(
        "INSERT INTO officers VALUES (?,?,?,?,?,?)",
        [
            ("F1", "Jane Leader", "CEO", 120000, 0, 5000),
            ("F1", "Alex Officer", "CFO", 90000, 0, 3000),
            ("F1", "Casey Director", "Director", 80000, 0, 2000),
            ("F1", "Morgan Manager", "Manager", 70000, 0, 1000),
            ("F1", "Riley Counsel", "Counsel", 60000, 0, 500),
            ("F1", "Taylor Analyst", "Analyst", 50000, 0, 250),
            ("F1", "Taylor Analyst", "Analyst", 50000, 0, 250),
        ],
    )
    conn.commit()
    return conn


class NonprofitDeepDiveTests(unittest.TestCase):
    def setUp(self):
        self.conn = build_fixture_db()
        self.orig_connect = mod.connect_ro
        self.orig_core_run = ngo_core_data.run
        self.orig_grants_run = mod.ngo_grants_in.profile_rows
        self.orig_grants_out_run = mod.ngo_grants_out.profile_rows
        mod.connect_ro = lambda: self.conn
        ngo_core_data.run = lambda form: (ngo_core_data.HEADERS, [_core_row()])
        mod.ngo_grants_in.profile_rows = lambda form: (
            ["tax_year", "grantor_ein", "grantor_org_name", "total_amount"],
            [
                (2024, "222222222", "Grantor A", 1000),
                (2024, "333333333", "Grantor B", 500),
                (2024, "222222222", "Grantor A", 250),
                (2024, "444444444", "Grantor C", 700),
                (2024, "555555555", "Grantor D", 100),
                (2024, "666666666", "Grantor E", 900),
                (2024, "777777777", "Grantor F", 50),
            ],
        )
        mod.ngo_grants_out.profile_rows = lambda form: (
            ["tax_year", "recipient_ein", "recipient_name", "total_amount"],
            [
                (2024, "888888888", "Grantee A", 400),
                (2024, "999999999", "Grantee B", 900),
                (2024, "888888888", "Grantee A", 200),
            ],
        )

    def tearDown(self):
        mod.connect_ro = self.orig_connect
        ngo_core_data.run = self.orig_core_run
        mod.ngo_grants_in.profile_rows = self.orig_grants_run
        mod.ngo_grants_out.profile_rows = self.orig_grants_out_run
        self.conn.close()

    def test_single_ein_report_rows_and_rendered_cards(self):
        headers, rows = mod.run({"ein": "11-1111111"})
        self.assertEqual(headers, mod.HEADERS)
        self.assertEqual(len(rows), 1)
        row = dict(zip(headers, rows[0]))
        self.assertEqual(row["org_name"], "Deep Dive Org")
        self.assertEqual(row["lobbying_pct_expenses"], 10.0)
        self.assertIn("Grantor A", row["top_grantors"])
        self.assertIn("Grantor E", row["top_grantors"])
        self.assertNotIn("Grantor F", row["top_grantors"])
        self.assertIn("Grantee B", row["top_grantees"])

        html = mod.render_results({"ein": "11-1111111"}, headers, rows)
        self.assertIn("Revenue vs Expenses", html)
        self.assertIn("Grants Paid vs Government Grants", html)
        self.assertIn("Lobbying Expenses", html)
        self.assertIn("Top Grantors", html)
        self.assertIn("Top Grantees", html)
        self.assertIn("# of Grants", html)
        self.assertIn("General Info", html)
        self.assertIn("Tax Exempt Status", html)
        self.assertIn("Portland, OR", html)
        self.assertIn("Employees", html)
        self.assertIn("Volunteers", html)
        self.assertIn("See full list", html)
        self.assertIn("Show fewer", html)
        self.assertIn("comp-extra", html)
        self.assertIn("left-data-table", html)
        self.assertIn("Grantor A", html)
        self.assertIn("Grantee B", html)
        self.assertIn("Jane Leader", html)
        self.assertIn("Taylor Analyst", html)
        self.assertEqual(html.count("Taylor Analyst"), 1)

        self.assertTrue(mod.HIDE_PREVIEW_LIMIT)
        self.assertTrue(mod.HIDE_CSV_EXPORT)
        self.assertTrue(mod.DISABLE_ROW_LIMIT)
        self.assertTrue(mod.PDF_EXPORT)
        self.assertTrue(mod.DOWNLOAD_FILINGS)
        self.assertTrue(mod.EXPORTS_REQUIRE_RESULTS)
        self.assertEqual(mod.RUN_BUTTON_LABEL, "Open EIN")

        fields = mod.render_fields({})
        self.assertIn("Known EIN", fields)
        self.assertIn("Find EIN by organization name", fields)
        self.assertIn("Search Name", fields)

        pdf_html = mod.render_pdf_export({"ein": "11-1111111"})
        self.assertIn("Print / Save PDF", pdf_html)
        self.assertIn("@page { size: letter portrait", pdf_html)
        self.assertIn("report-cover", pdf_html)
        self.assertIn("Revenue vs Expenses", pdf_html)

    def test_name_search_renders_selectable_org_matches(self):
        headers, rows = mod.run({"org_search": "Deep Dive"})
        self.assertEqual(headers, mod.HEADERS)
        self.assertEqual(rows, [])

        html = mod.render_results({"org_search": "Deep Dive"}, headers, rows)
        self.assertIn("Organization Matches", html)
        self.assertIn('href="/query/nonprofit_deep_dive/results?ein=111111111"', html)
        self.assertIn("Deep Dive Org", html)
        self.assertIn("111111111", html)
        self.assertIn("Portland, OR", html)
        self.assertIn("Deep Dive Foundation", html)
        self.assertIn("222222222", html)
        self.assertNotIn("Different Charity", html)
        self.assertIn('href="/query/nonprofit_deep_dive/results?ein=222222222"', html)
        self.assertIn(">Open</a>", html)
        self.assertNotIn("Enter exactly one valid 9-digit EIN", html)

    def _add_split_names(self):
        self.conn.executescript("""
            ALTER TABLE returns ADD COLUMN dba_name TEXT;
            CREATE TABLE grant_filer_name_source (
              filing_id TEXT PRIMARY KEY, ein TEXT, legal_name TEXT, dba_name TEXT
            );
            INSERT INTO returns VALUES
              ('IEL', '521198450', 'Institute for Educational', 'Washington', 'DC', 'Leadership'),
              ('OLD', '521198450', 'Institute for Educational', 'Salem', 'OR', 'Research'),
              ('ALT', '444444444', 'Institute for Educational', 'New Milford', 'NJ', 'Achievement Inc'),
              ('PV', '954706948', 'Playa Vista Job Opportunities and', 'Los Angeles', 'CA', 'Business Services');
            INSERT INTO canonical_by_ein_year VALUES
              ('521198450', 2024, 'IEL', '990'), ('521198450', 2023, 'OLD', '990'),
              ('444444444', 2024, 'ALT', '990'), ('954706948', 2024, 'PV', '990');
            INSERT INTO grant_filer_name_source VALUES
              ('IEL', '521198450', 'Institute for Educational Leadership', ''),
              ('OLD', '521198450', 'Institute for Educational Research', ''),
              ('ALT', '444444444', 'Institute for Educational Achievement Inc', ''),
              ('PV', '954706948', 'Playa Vista Job Opportunities and Business Services', 'PVJOBS');
        """)

    def test_indexed_name_search_checks_the_complete_name_before_ranking(self):
        self._add_split_names()
        queries = []
        self.conn.set_trace_callback(queries.append)
        form = {"_action": "search_org", "org_search": "institute for educational leadership"}
        with patch.object(sources, "open_inventory", side_effect=AssertionError("unexpected XML lookup")):
            headers, rows = mod.run(form)
            html = mod.render_results(form, headers, rows)
        self.conn.set_trace_callback(None)
        self.assertIn("Institute for Educational Leadership", html)
        self.assertIn('href="/query/nonprofit_deep_dive/results?ein=521198450"', html)
        self.assertNotIn("Achievement", html)
        self.assertNotIn("Research", html)
        searches = [q for q in queries if "r.org_name LIKE" in q]
        self.assertEqual(len(searches), 1)
        plan = [r[-1] for r in self.conn.execute("EXPLAIN QUERY PLAN " + searches[0])]
        self.assertTrue(any("SEARCH r USING INDEX idx_returns_org_name_nocase" in s for s in plan), plan)
        self.assertFalse(any("SCAN r" in s for s in plan), plan)

        matches = mod._search_orgs_by_name("Institute for Educational")
        self.assertEqual(len(matches), 2)
        institute = next(r for r in matches if r["ein"] == "521198450")
        self.assertEqual(institute["city"], "Washington")
        self.assertEqual(institute["org_name"], "Institute for Educational Leadership")
        self.assertEqual(mod._search_orgs_by_name("institute for educational research")[0]["tax_year"], 2024)
        self.assertEqual(mod._search_orgs_by_name("Playa Vista Job Opportunities and Business School"), [])

    def test_full_names_in_profile_both_grant_directions_and_exports(self):
        self._add_split_names()
        name = "Institute for Educational Leadership"
        first = "Institute for Educational"
        ngo_core_data.run = lambda form: (ngo_core_data.HEADERS, [
            _core_row(ein="521198450", org_name=first, filing_id="IEL"),
            _core_row(ein="521198450", org_name=first, filing_id="OLD", tax_year=2023),
        ])
        form = {"ein": "52-1198450"}
        headers, rows = mod.run(form)
        self.assertEqual([row[headers.index("org_name")] for row in rows],
                         [name, "Institute for Educational Research"])
        html = mod.render_results(form, headers, rows)
        self.assertIn(f"<h2>{name}</h2>", html)
        self.assertIn(f"<td>Org Name</td><td>{name}</td>", html)

        ngo_core_data.run = lambda form: (ngo_core_data.HEADERS, [
            _core_row(ein="954706948", org_name="Playa Vista Job Opportunities and", filing_id="PV")
        ])
        mod.ngo_grants_in.profile_rows = lambda form: (
            ["tax_year", "grantor_ein", "grantor_org_name", "total_amount"],
            [(2024, "953510055", "California Community Foundation", 700000),
             (2024, "521198450", first, 204453)],
        )
        mod.ngo_grants_out.profile_rows = lambda form: (
            ["tax_year", "recipient_ein", "recipient_name", "total_amount"],
            [(2024, "521198450", first.upper(), 100), (2024, "444444444", "Other label", 50),
             (2024, "", first, 10)],
        )
        form = {"ein": "954706948"}
        headers, rows = mod.run(form)
        self.assertEqual(headers, mod.HEADERS)
        self.assertEqual(rows, list(mod.export_rows(form)))
        row = dict(zip(headers, rows[0], strict=True))
        self.assertEqual(row["org_name"], "Playa Vista Job Opportunities and Business Services")
        self.assertEqual(row["top_grantors"], f"California Community Foundation: $700,000; {name}: $204,453")
        self.assertEqual(row["top_grantees"], f"{name}: $100; Other label: $50; {first}: $10")
        for output in (mod.render_results(form, headers, rows), mod.render_pdf_export(form)):
            self.assertIn(f"<td>{name}</td><td>521198450</td>", output)
            self.assertIn("$204,453", output)
            self.assertNotIn("PVJOBS", output)

    def test_legacy_grant_tables_use_the_same_verified_names(self):
        self._add_split_names()
        self.conn.executescript("""
            CREATE TABLE grants_compat_v1(filing_id, recipient_ein, recipient_name, cash_amount, noncash_amount);
            INSERT INTO grants_compat_v1 VALUES
              ('IEL', '111111111', 'Deep Dive Org', 123, 1),
              ('F1', '521198450', 'Institute for Educational', 90, 0);
        """)
        with patch.object(mod.ngo_grants_in, "profile_rows", side_effect=RuntimeError), \
                patch.object(mod.ngo_grants_out, "profile_rows", side_effect=RuntimeError):
            headers, rows = mod.run({"ein": "111111111"})
        row = dict(zip(headers, rows[0]))
        self.assertEqual(row["top_grantors"], "Institute for Educational Leadership: $124")
        self.assertEqual(row["top_grantees"], "Institute for Educational Leadership: $90")

    def test_legacy_header_distinguishes_continuations_from_an_explicit_dba(self):
        self.conn.executescript("""
            ALTER TABLE returns ADD COLUMN dba_name TEXT;
            UPDATE returns SET org_name='The North Inter-', dba_name='American Center'
             WHERE filing_id='F1';
            UPDATE returns SET org_name='West Center', dba_name='Alternate Name' WHERE filing_id='F2';
            UPDATE returns SET org_name='East Center', dba_name='Wrong EIN' WHERE filing_id='F3';
            INSERT INTO canonical_by_ein_year VALUES ('111111111', 2023, 'F0', '990');
            INSERT INTO returns VALUES ('F0', '111111111', 'The North Inter-', 'Salem', 'OR', 'American Center');
        """)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inventory = root / "inventory.db"
            db = sqlite3.connect(inventory)
            db.execute("""CREATE TABLE source_files(filing_id, object_id, relative_path,
                source_file, duplicate_status, keep_source_file, quarantine_status)""")
            for fid, ein, first, second, alias in [
                ("F1", "111111111", "The North Inter-", "American Center", "Other Name"),
                ("F2", "222222222", "West Center", "", "Alternate Name"),
                ("F3", "999999999", "East Center", "Wrong EIN", ""),
            ]:
                path = root / (fid + ".xml")
                path.write_text(f"""<Return><ReturnHeader><Filer><EIN>{ein}</EIN>
                    <BusinessName><BusinessNameLine1Txt>{first}</BusinessNameLine1Txt>
                    <BusinessNameLine2Txt>{second}</BusinessNameLine2Txt></BusinessName>
                    <DoingBusinessAsNm>{alias}</DoingBusinessAsNm></Filer></ReturnHeader></Return>""")
                db.execute("INSERT INTO source_files VALUES (?,?,?,?, 'unique', NULL, NULL)",
                           (fid, fid, path.name, str(path)))
            db.commit()
            db.close()
            with patch.dict(os.environ, {"IRS_XML_ROOT": str(root)}), \
                    patch.object(sources, "SOURCE_INVENTORY_DB_PATH", inventory), \
                    patch.object(mod._org_names, "_xml_org_name", wraps=mod._org_names._xml_org_name) as read:
                result = mod._search_orgs_by_name("north inter-american center")
                self.assertEqual(result[0]["org_name"], "The North Inter-American Center")
                self.assertEqual(read.call_count, 1)
                self.assertEqual(mod._search_orgs_by_name("west center")[0]["org_name"], "West Center")
                self.assertEqual(mod._search_orgs_by_name("east center")[0]["org_name"], "East Center")
                self.assertEqual(mod._search_orgs_by_name("west center alternate name"), [])
            with patch.object(sources, "SOURCE_INVENTORY_DB_PATH", root / "missing.db"):
                self.assertEqual(mod._search_orgs_by_name("west center")[0]["org_name"], "West Center")

    def test_inside_name_search_checks_fts_candidates_against_current_filings(self):
        self._add_split_names()
        if not self.conn.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
            self.skipTest("SQLite built without FTS5")
        self.conn.executescript("""
            ATTACH ':memory:' AS grant_work;
            CREATE TABLE grant_work.org_identity(identity_id INTEGER PRIMARY KEY, filing_id, ein, source);
            CREATE VIRTUAL TABLE grant_work.org_identity_fts USING fts5(display_name);
            INSERT INTO grant_work.org_identity VALUES
              (1, 'IEL', '521198450', 'returns_org_name'),
              (2, 'ALT', '444444444', 'returns_org_name'),
              (3, 'IEL', '222222222', 'returns_org_name'),
              (4, 'PV', '954706948', 'returns_org_name'),
              (5, 'PV', '954706948', 'returns_dba_name');
            INSERT INTO grant_work.org_identity_fts(rowid, display_name) VALUES
              (1, 'Institute for Educational Leadership'),
              (2, 'Old Educational Leadership Label'),
              (3, 'Stale Educational Leadership Label'),
              (4, 'Playa Vista Job Opportunities and'),
              (5, 'Business Services');
            PRAGMA query_only = ON;
        """)
        queries = []
        self.conn.set_trace_callback(queries.append)
        matches = mod._search_orgs_by_name("educational leader")
        self.assertEqual([m["ein"] for m in matches], ["521198450"])
        self.assertTrue(any("org_identity_fts MATCH" in q for q in queries))
        across_lines = mod._search_orgs_by_name("opportunities and business services")
        self.assertEqual([m["ein"] for m in across_lines], ["954706948"])
        self.assertFalse(any("LIKE '%" in q for q in queries))
        # Mid-word searches still work without a full-text hit.
        self.assertEqual(mod._search_orgs_by_name("fferent")[0]["ein"], "333333333")

    def test_requires_exactly_one_ein(self):
        headers, rows = mod.run({"ein": "111111111 222222222"})
        self.assertEqual(rows, [])
        html = mod.render_results({"ein": "111111111 222222222"}, headers, rows)
        self.assertIn("Enter exactly one valid 9-digit EIN", html)

    def test_filing_xml_paths_uses_inventory_and_prefers_kept_exact_source(self):
        original_inventory = sources.SOURCE_INVENTORY_DB_PATH
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            preferred = root / "preferred" / "F1.xml"
            duplicate = root / "duplicate" / "F1.xml"
            preferred.parent.mkdir()
            duplicate.parent.mkdir()
            preferred.write_text("<preferred/>", encoding="utf-8")
            duplicate.write_text("<duplicate/>", encoding="utf-8")
            inventory_path = root / "sources.db"
            inventory = sqlite3.connect(inventory_path)
            inventory.executescript(
                """
                CREATE TABLE source_files (
                  filing_id TEXT,
                  object_id TEXT,
                  relative_path TEXT,
                  source_file TEXT,
                  duplicate_status TEXT,
                  keep_source_file TEXT,
                  quarantine_status TEXT
                );
                CREATE INDEX idx_source_object ON source_files(object_id);
                """
            )
            inventory.executemany(
                "INSERT INTO source_files VALUES (?,?,?,?,?,?,?)",
                [
                    ("F1", "F1", "duplicate\\F1.xml", str(duplicate), "exact_duplicate", "preferred\\F1.xml", None),
                    ("F1", "F1", "preferred\\F1.xml", str(preferred), "primary_duplicate_group", "preferred\\F1.xml", None),
                ],
            )
            inventory.commit()
            inventory.close()
            sources.SOURCE_INVENTORY_DB_PATH = inventory_path
            try:
                with patch.dict(os.environ, {"IRS_XML_ROOT": str(root)}):
                    self.assertEqual(mod.filing_xml_paths({"ein": "11-1111111"}), [preferred])
            finally:
                sources.SOURCE_INVENTORY_DB_PATH = original_inventory

    def test_inventory_path_rejects_parent_traversal(self):
        with self.assertRaises(ValueError):
            sources._portable_relative_path("../outside.xml")

    def test_configured_root_does_not_fall_back_to_legacy_absolute_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allowed = root / "allowed"
            allowed.mkdir()
            outside = root / "outside.xml"
            outside.write_text("<outside/>", encoding="utf-8")
            with patch.dict(os.environ, {"IRS_XML_ROOT": str(allowed)}):
                self.assertIsNone(sources._resolved_inventory_source("../outside.xml", outside))


if __name__ == "__main__":
    unittest.main()
