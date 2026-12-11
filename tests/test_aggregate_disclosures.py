"""Aggregate grant references must never become payees via the donor's address."""

from contextlib import closing
import sqlite3

import pytest

import grant_ai_assist_v1 as ai
import grant_evidence_disclosures as disclosures
import grant_nonspecific_recipients as labels
import grant_resolver_updates as updates
import resolve_grant_recipients as resolver
from test_enhanced_grant_queries import build_fixture_db, TARGET_EIN
from test_incremental_grant_matching import clone_fixture, raw_main


@pytest.mark.parametrize("text", [
    "284 nonprofit agencies that feed hungry people", "34 Individuals", "12 Organizations",
    "Under the Health Insurance Portability and Account", "HIPAA privacy rules",
    "Various Charities Approved by the Board", "VARIOUS CHARITIES C/O THE ORGANIZATION",
    "VARIOUS CHURCHES AND NEED", "Various Foodshelves", "Various Schools in Gaston County",
    "Various Schools in the Gaston County School System", "Various Volunteer Fire Departments",
])
def test_unnamed_recipient_groups(text):
    assert labels.reason(text, new_only=True) == labels.GROUP


@pytest.mark.parametrize("text", [
    "Other Distributions", "OTHER RECIPIENTS", "OTHER RECIPIENTS (UNDER 3000 PER DONATION)",
    "Other recipients (under $5,000 per donation)", "Paid by Fiscal Agent",
    "See Attached Documentation", "SEE ATTACHED FOOTNOTE", "See Grant Listing Attached",
])
def test_filed_schedule_references(text):
    assert labels.reason(text, new_only=True) == labels.ATTACHMENT


@pytest.mark.parametrize("text", [
    "Other Distributions Foundation", "OTHER RECIPIENTS INC", "Various Schools in the Valley Inc",
    "Various Charities Foundation", "Various Schools of Music", "34 Individuals Foundation",
    "See Attached Footnote for First Foundation", "HIPAA Privacy Center", "Matching Education Gifts",
    "Nationwide Foundation 2023 Grants", "2025 Scholarship Fund",
])
def test_audit_leads_do_not_suppress_named_beneficiaries(text):
    assert not labels.reason(text, "Unrelated Funder")


@pytest.mark.parametrize("text", ["40 Schools", "1000 CHURCHES", "141 Charities", "100 Schools"])
def test_numeric_legal_names_remain_eligible_even_without_an_ein(text):
    assert not labels.reason(text)
    assert not disclosures.category(text)


@pytest.mark.parametrize("heading", [
    "Nationwide Foundation 2025 Grants", "Matching Education Gifts", "Leadership and Volunteer Grants",
])
def test_only_the_verified_donor_heading_hides_prior_decisions(heading):
    with closing(build_fixture_db()) as conn:
        conn.execute("""UPDATE grant_recipient_resolved SET recipient_reported_name=?,recipient_reported_ein='',
                        grantor_name=CASE grant_id WHEN 1 THEN 'Nationwide Foundation' ELSE 'Other Donor' END""", (heading,))
        conn.execute(f"DROP VIEW {ai.FINAL_VIEW}")
        original = list(map(tuple, conn.execute(f"SELECT * FROM {ai.APPLIED_TABLE} ORDER BY grant_id")))
        ai._create_final_view(conn)
        labels.verify_catalog(conn)
        assert list(labels.reviewed_ids(conn, new_only=True)) == [1]
        rows = dict(conn.execute(f"SELECT grant_id,final_match_source FROM {ai.FINAL_VIEW}"))
        assert rows[1] == labels.ATTACHMENT and rows[2] != labels.ATTACHMENT
        assert original == list(map(tuple, conn.execute(f"SELECT * FROM {ai.APPLIED_TABLE} ORDER BY grant_id")))
        conn.execute(f"UPDATE {ai.APPLIED_TABLE} SET selected_ein=? WHERE grant_id=1", (TARGET_EIN,))
        conn.execute("UPDATE grant_recipient_resolved SET recipient_reported_ein=?,resolved_ein=? WHERE grant_id=1",
                     (TARGET_EIN, TARGET_EIN))
        assert conn.execute(f"SELECT final_resolved_ein FROM {ai.FINAL_VIEW} WHERE grant_id=1").fetchone()[0] == TARGET_EIN


@pytest.mark.parametrize("version", [labels.SOURCE_POLICY, labels.PREVIOUS_POLICY])
def test_upgrade_revisits_only_new_disclosures_and_preserves_filed_eins(tmp_path, monkeypatch, version):
    prior, stage, full = (tmp_path / n for n in ("prior.db", "stage.db", "full.db"))
    raw_main(prior)
    with closing(sqlite3.connect(prior)) as c:
        c.execute("""UPDATE returns SET ein='222338033',us_address_line1='800 Main St',city='Salem',state='OR',zip='97301'
                     WHERE filing_id='grantor'""")
        c.execute("""INSERT INTO returns(filing_id,ein,tax_year,return_type,org_name)
                     VALUES ('other','362167757',2024,'990','Verified Recipient')""")
        c.executemany("""INSERT INTO grants (id,filing_id,business_name_line1_txt,recipient_ein,
                          us_address_line1_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd,cash_grant_amt)
                          VALUES (?,'grantor',?,?,'800 Main St','Salem','OR','97301',5000)""",
                      [(10, "See Attached", None), (11, "34 Individuals", None),
                       (12, "Award Maker 2024 Grants", None), (13, "34 Individuals", "362167757"),
                       (14, "12 Organizations", "222338033"), (15, "Statement 30A", None),
                       (16, "SEE EFILE ATTACHMENT", "362167757"), (17, "Exhibit 3000", None)])
        c.commit()
    policy = updates.policy
    with monkeypatch.context() as old:
        if version == labels.SOURCE_POLICY:
            old.setattr(disclosures, "decisive_category", lambda raw, donor: "")
        old.setattr(labels, "_attachment_reference", lambda raw: False)
        old.setattr(updates, "policy", lambda args, **kw: policy(args, version=version))
        old.setattr(resolver, "now_stamp", lambda: "previous")
        labels.reason.cache_clear()
        resolver.main(["--db", str(prior), "--full-refresh", "--track-updates"])
    labels.reason.cache_clear()
    with closing(sqlite3.connect(prior)) as c:
        if version == labels.SOURCE_POLICY:
            # Recreate the certified historical v4 self-link. The current
            # resolver also filters self-links when constructing the fixture.
            c.row_factory = sqlite3.Row
            c.execute(f"UPDATE {resolver.RESOLVED_TABLE} SET resolved_ein=grantor_ein WHERE grant_id=12")
            c.execute(f"UPDATE {updates.TABLE} SET resolved=? WHERE id=1", (updates.fingerprint(c, updates.OUTPUT),))
            c.commit()
            assert c.execute(f"SELECT resolved_ein FROM {resolver.RESOLVED_TABLE} WHERE grant_id=12").fetchone()[0] == "222338033"
        assert c.execute(f"SELECT match_status FROM {resolver.RESOLVED_TABLE} WHERE grant_id=15").fetchone()[0] != labels.FIRST_PASS_STATUS
        expected = {11, 12, 13, 14, 15, 16} if version == labels.SOURCE_POLICY else {15, 16}
        assert set(labels.reviewed_ids(c, since=version)) == expected
    for db in (stage, full):
        clone_fixture(prior, db)
    monkeypatch.setattr(resolver, "now_stamp", lambda: "updated")
    resolver.main(["--db", str(stage), "--update-from", str(prior), "--min-free-gib", "0"])
    resolver.main(["--db", str(full), "--full-refresh", "--track-updates"])
    with closing(sqlite3.connect(stage)) as c, closing(sqlite3.connect(full)) as reference:
        fields = ",".join(f for f in resolver.FIELDNAMES if f != "processed_at")
        sql = f"SELECT {fields} FROM {resolver.RESOLVED_TABLE} ORDER BY grant_id"
        assert list(c.execute(sql)) == list(reference.execute(sql))
        rows = {i: (status, ein, stamp) for i, status, ein, stamp in c.execute(
            f"SELECT grant_id,match_status,resolved_ein,processed_at FROM {resolver.RESOLVED_TABLE}")}
        stamp = "updated" if version == labels.SOURCE_POLICY else "previous"
        assert rows[11] == rows[12] == (labels.FIRST_PASS_STATUS, "", stamp)
        # v4 and v5 both predate the filed-self correction on grant 14.
        assert rows[14] == (labels.FIRST_PASS_STATUS, "", "updated")
        assert rows[15] == (labels.FIRST_PASS_STATUS, "", "updated")
        assert rows[16][1:] == ("362167757", "updated")
        assert rows[17][-1] == "previous"
        assert rows[13][1] == "362167757"
        assert rows[10][-1] == rows[1][-1] == "previous"
