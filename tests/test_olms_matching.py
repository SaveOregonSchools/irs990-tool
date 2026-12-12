from contextlib import closing
import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path

import olms
from queries import olms_irs_match_audit


class OlmsMatchingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.irs_path = self.root / "irs.db"
        irs = sqlite3.connect(self.irs_path)
        irs.execute(
            "CREATE TABLE returns(ein TEXT,org_name TEXT,dba_name TEXT,city TEXT,state TEXT,zip TEXT)"
        )
        irs.executemany(
            "INSERT INTO returns VALUES (?,?,?,?,?,?)",
            [
                ("111111111", "Teachers Local 1", None, "Portland", "OR", "97201"),
                ("222222222", "Education Staff Guild", None, "Salem", "OR", "99999"),
                ("333333333", "Ambiguous Association", None, "Eugene", "OR", "97401"),
                ("444444444", "Ambiguous Association", None, "Eugene", "OR", "97401"),
                ("555555555", "Completely Different Name", None, "Bend", "OR", "97701"),
            ],
        )
        irs.commit()
        irs.close()
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            """
            CREATE TABLE organizations(
              f_num INTEGER PRIMARY KEY,display_name TEXT,union_name TEXT,unit_name TEXT,
              city TEXT,state TEXT,zip TEXT
            )
            """
        )
        self.conn.executemany(
            "INSERT INTO organizations VALUES (?,?,?,?,?,?,?)",
            [
                (1, "Teachers Local 1", "Teachers", "Local 1", "Portland", "OR", "97201"),
                (2, "Education Staff Guild", "Education Staff Guild", None, "Salem", "OR", "97301"),
                (3, "Ambiguous Association", "Ambiguous Association", None, "Eugene", "OR", "97401"),
                (4, "Fuzzy Teachers Group", "Fuzzy Teachers Group", None, "Bend", "OR", "97701"),
            ],
        )
        self.conn.execute("CREATE TABLE counterparties(counterparty_id TEXT PRIMARY KEY)")

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_exact_location_matches_ambiguity_and_fuzzy_name_only(self):
        olms.build_irs_matches(self.conn, self.irs_path, match_counterparties=False)
        accepted = dict(self.conn.execute(
            "SELECT f_num,candidate_ein FROM irs_matches WHERE match_status='MATCHED_HIGH_CONFIDENCE'"
        ))
        self.assertEqual(accepted[1], "111111111")
        self.assertEqual(accepted[2], "222222222")
        self.assertNotIn(3, accepted)
        self.assertTrue(all(
            row[0] == "CANDIDATE_REVIEW"
            for row in self.conn.execute("SELECT match_status FROM irs_matches WHERE f_num=3")
        ))
        self.assertEqual(
            self.conn.execute("SELECT match_status FROM irs_matches WHERE f_num=4").fetchone()[0],
            "UNMATCHED",
        )

    def test_multiple_filed_addresses_do_not_hide_a_strong_match(self):
        with closing(sqlite3.connect(self.irs_path)) as db, db:
            db.execute("INSERT INTO returns VALUES (?,?,?,?,?,?)",
                       ("111111111","Teachers Local 1",None,"Salem","OR","97301"))
        olms.build_irs_matches(self.conn,self.irs_path,match_counterparties=False)
        row = self.conn.execute("SELECT candidate_ein,irs_zip,match_method FROM irs_matches WHERE f_num=1").fetchone()
        self.assertEqual(tuple(row), ("111111111", "97201", "EXACT_NAME_ZIP5"))

    def test_counterparty_loses_match_when_a_second_ein_has_the_same_address(self):
        self.conn.execute("DROP TABLE counterparties")
        self.conn.execute("""CREATE TABLE counterparties(counterparty_id TEXT PRIMARY KEY,canonical_name_norm TEXT,
                          city TEXT,state TEXT,zip5 TEXT,matched_ein TEXT,match_status TEXT,match_method TEXT,
                          match_confidence REAL)""")
        self.conn.execute("INSERT INTO counterparties VALUES ('sample',?,'Portland','OR','97201',NULL,'UNMATCHED',NULL,NULL)",
                          (olms.normalize_name("Teachers Local 1"),))
        olms.build_irs_matches(self.conn,self.irs_path)
        qry = "SELECT matched_ein,match_status,match_method FROM counterparties"
        self.assertEqual(tuple(self.conn.execute(qry).fetchone()),("111111111","MATCHED_HIGH_CONFIDENCE","EXACT_NAME_ZIP5"))
        with closing(sqlite3.connect(self.irs_path)) as db, db:
            db.execute("INSERT INTO returns VALUES (?,?,?,?,?,?)",
                       ("666666666","Teachers Local 1",None,"Portland","OR","97201"))
        olms.build_irs_matches(self.conn,self.irs_path)
        self.assertEqual(tuple(self.conn.execute(qry).fetchone()),(None,"UNMATCHED",None))

    def test_verified_names_aliases_and_unresolved_fragments(self):
        with closing(sqlite3.connect(self.irs_path)) as db:
            db.executescript("""
                ALTER TABLE returns ADD COLUMN filing_id TEXT;
                CREATE TABLE grant_filer_name_source(filing_id TEXT PRIMARY KEY,ein,legal_name,dba_name);
                CREATE TABLE grant_filer_identity_evidence(filing_id TEXT PRIMARY KEY,ein);
                INSERT INTO returns VALUES
                    ('521198450','Institute for Educational','Leadership','Washington','DC','20001','a'),
                    ('954706948','Playa Vista','Job Opportunities','Los Angeles','CA','90001','b'),
                    ('777777777','First Line','Last Line','Portland','OR','97201','c'),
                    ('888888888','Filed Center','Filed Alias','Portland','OR','97201','d');
                INSERT INTO grant_filer_name_source VALUES
                    ('a','521198450','Institute for Educational Leadership',''),
                    ('b','954706948','Playa Vista Job Opportunities','PVJOBS'),
                    ('c','999999999','Wrong EIN','Last Line');
                INSERT INTO grant_filer_identity_evidence VALUES ('d','888888888');
            """)
        self.conn.executescript("""
            INSERT INTO organizations VALUES
                (5,'Institute for Educational Leadership',NULL,NULL,'Washington','DC','20001'),
                (6,'Leadership',NULL,NULL,'Washington','DC','20001'),
                (7,'Institute for Educational',NULL,NULL,'Washington','DC','20001'),
                (8,'PVJOBS',NULL,NULL,'Los Angeles','CA','90001'),
                (9,'First Line',NULL,NULL,'Portland','OR','97201'),
                (10,'Last Line',NULL,NULL,'Portland','OR','97201'),
                (11,'Filed Alias',NULL,NULL,'Portland','OR','97201');
            ALTER TABLE organizations ADD COLUMN affiliation;
            ALTER TABLE organizations ADD COLUMN education_scope;
            DROP TABLE counterparties;
            CREATE TABLE counterparties(counterparty_id TEXT PRIMARY KEY,canonical_name_norm TEXT,
                city TEXT,state TEXT,zip5 TEXT,matched_ein TEXT,match_status TEXT,match_method TEXT,
                match_confidence REAL);
            INSERT INTO counterparties VALUES
                ('stale','LEADERSHIP','Washington','DC','20001','521198450','MATCHED_HIGH_CONFIDENCE',NULL,1),
                ('manual','PVJOBS','Los Angeles','CA','90001','111111111','MATCHED_MANUAL','MANUAL',1),
                ('alias','PVJOBS','Los Angeles','CA','90001',NULL,'UNMATCHED',NULL,NULL),
                ('alias_city','PVJOBS','Los Angeles','CA','',NULL,'UNMATCHED',NULL,NULL),
                ('fragment','FIRST LINE','Portland','OR','97201',NULL,'UNMATCHED',NULL,NULL);
        """)
        olms.build_irs_matches(self.conn, self.irs_path)
        accepted = dict(self.conn.execute("SELECT f_num,candidate_ein FROM v_accepted_irs_matches"))
        self.assertEqual({k: v for k, v in accepted.items() if k >= 5},
                         {5: "521198450", 8: "954706948", 11: "888888888"})
        self.assertEqual(dict(self.conn.execute("SELECT counterparty_id,matched_ein FROM counterparties")),
                         {"stale": None, "manual": "111111111", "alias": "954706948",
                          "alias_city": None, "fragment": None})
        sql, params = olms_irs_match_audit._sql({"scope": "all"}, olms_irs_match_audit.EVIDENCE)
        audit = {r[0]: dict(zip(olms_irs_match_audit.HEADERS, r, strict=True))
                 for r in self.conn.execute(sql, params)}
        self.assertEqual(audit[5]["irs_name"], "Institute for Educational Leadership")
        self.assertEqual(audit[8]["irs_name"], "PVJOBS")
        self.assertEqual(audit[8]["irs_name_source"], "DBA_NAME")
        self.assertEqual(audit[8]["irs_filing_id"], "b")
        self.assertEqual(audit[8]["irs_legal_name"], "Playa Vista Job Opportunities")
        self.assertEqual(audit[9]["irs_name_source"], "UNVERIFIED_FIRST_LINE")
        self.assertEqual(audit[9]["status"], "CANDIDATE_REVIEW")
        self.assertIsNone(audit[9]["irs_legal_name"])
        self.assertTrue(all(audit[i]["status"] == "UNMATCHED" for i in (6, 7, 10)))

    def test_numbered_locals_employer_and_geography_require_corroboration(self):
        with closing(sqlite3.connect(self.irs_path)) as db:
            db.executescript("""
                ALTER TABLE returns ADD COLUMN filing_id TEXT;
                INSERT INTO returns VALUES
                    ('666666666','United Teachers',NULL,'Lima','OH','45801','parent'),
                    ('777777777','United Teachers Local No. 8',NULL,'Lima','OH','45801','lu'),
                    ('888888888','Ohio',NULL,'Lima','OH','45801','state'),
                    ('999999999','University of Example',NULL,'Lima','OH','45801','employer');
                CREATE TABLE irs990_root(filing_id TEXT PRIMARY KEY,organization501c3_ind TEXT);
                INSERT INTO irs990_root VALUES ('employer','X');
            """)
        self.conn.executescript("""
            ALTER TABLE organizations ADD COLUMN designation;
            ALTER TABLE organizations ADD COLUMN designation_number;
            INSERT INTO organizations VALUES
                (5,'United Teachers','United Teachers',NULL,'Lima','OH','45801','8  LU',8),
                (6,'United Teachers','United Teachers',NULL,'Lima','OH','45801','9  LU',9),
                (7,'Ohio','Other Union','Ohio','Lima','OH','45801','STCON',NULL),
                (8,'University of Example','Other Union','University of Example','Lima','OH','45801','',NULL),
                (9,'Chapter 8','United Teachers','Chapter 8','Lima','OH','45801','8 CH',8),
                (10,'United Teachers Local 8','United Teachers','United Teachers Local 8',
                    'Lima','OH','45801','9 LU',9);
        """)
        olms.build_irs_matches(self.conn, self.irs_path, match_counterparties=False)
        accepted = dict(self.conn.execute("SELECT f_num,candidate_ein FROM v_accepted_irs_matches WHERE f_num>=5"))
        self.assertEqual(accepted, {5: "777777777"})
        for f_num in (6, 7, 8, 9, 10):
            rows = self.conn.execute(
                "SELECT match_status,confidence FROM irs_matches WHERE f_num=?", (f_num,)
            ).fetchall()
            self.assertTrue(rows and all(status == "CANDIDATE_REVIEW" and score <= 0.80 for status, score in rows))
        overrides = self.root / "manual.csv"
        overrides.write_text("f_num,ein,action,note\n6,666666666,accept,checked\n", encoding="utf-8")
        olms.build_irs_matches(self.conn, self.irs_path, overrides, match_counterparties=False)
        self.assertEqual(self.conn.execute(
            "SELECT candidate_ein,match_status,reason FROM v_accepted_irs_matches WHERE f_num=6"
        ).fetchone(), ("666666666", "MATCHED_MANUAL", "checked"))

    def test_manual_accept_reject_and_unmatch_override_automation(self):
        overrides = self.root / "overrides.csv"
        with overrides.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["f_num", "ein", "action", "note"])
            writer.writerow([1, "111111111", "reject", "wrong legal entity"])
            writer.writerow([2, "", "unmatch", "known separate entity"])
            writer.writerow([4, "555555555", "accept", "manually verified"])
        olms.build_irs_matches(self.conn, self.irs_path, overrides, match_counterparties=False)
        self.assertEqual(
            self.conn.execute("SELECT match_status FROM irs_matches WHERE f_num=1 AND candidate_ein='111111111'").fetchone()[0],
            "REJECTED_MANUAL",
        )
        self.assertEqual(
            self.conn.execute("SELECT match_status FROM irs_matches WHERE f_num=2 ORDER BY match_id DESC LIMIT 1").fetchone()[0],
            "UNMATCHED",
        )
        self.assertEqual(
            self.conn.execute("SELECT match_status FROM irs_matches WHERE f_num=4 ORDER BY match_id DESC LIMIT 1").fetchone()[0],
            "MATCHED_MANUAL",
        )


if __name__ == "__main__":
    unittest.main()
