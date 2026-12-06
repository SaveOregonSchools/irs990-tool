import csv
from io import StringIO
import sqlite3

import audit_grant_recipient_conflicts as audit


def test_different_filed_ein_keeps_originals_and_rules_separate():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            ATTACH DATABASE ':memory:' AS prior;
            CREATE TABLE grant_review_quarantined_original(signature_hash, decision_sha256);
            INSERT INTO grant_review_quarantined_original VALUES ('s', 'first'), ('s', 'second');
            CREATE TABLE prior.grant_recipient_ai_applied(grant_id, signature_hash, selected_ein, selected_name, model);
            CREATE TABLE prior.grants(id, filing_id, recipient_ein);
            CREATE TABLE grants(id, filing_id, recipient_ein);
            CREATE TABLE grant_recipient_resolved_plus_ai_v1(grant_id, total_amount, recipient_reported_name,
                final_resolved_ein, final_resolved_org_name, final_match_source, match_status, match_method);
        """)
        for gid in range(1, 8):
            model = " RULE:exact" if gid == 4 else "original-review"
            db.execute("INSERT INTO prior.grant_recipient_ai_applied VALUES (?, 's', '123456789', 'Prior', ?)", (gid, model))
            db.execute("INSERT INTO prior.grants VALUES (?, 'f', ?)", (gid, "987654321" if gid == 6 else "12-3456789"))
            db.execute("INSERT INTO grants VALUES (?, ?, ?)", (gid, "other" if gid == 5 else "f", "987654321" if gid == 7 else "123456789"))
            current = {2: "", 3: "123456789"}.get(gid, "987654321")
            db.execute("INSERT INTO grant_recipient_resolved_plus_ai_v1 VALUES (?, 10.25, 'Name', ?, 'Other', 'deterministic', 'flag', 'name')", (gid, current))
        output = StringIO()
        assert audit.collect(db, csv.writer(output)) == {
            "conflicting_grants": 1, "recipient_groups": 1, "grant_dollars": "10.25"}
        rows = list(csv.DictReader(StringIO(output.getvalue())))
        assert [(r["grant_id"], r["filed_ein"], r["staged_ein"]) for r in rows] == [
            ("1", "123456789", "987654321")]
