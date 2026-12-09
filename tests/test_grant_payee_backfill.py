import hashlib
import sqlite3
from contextlib import closing

import pytest

import backfill_grant_payees as backfill
import grant_filed_payees as payees
import grant_review_evidence as evidence
import rebuild_irs990_slim_clean as loader
import stage_grant_update as stage


def filing_fixture(tmp_path, extra=""):
    xml = tmp_path / "xml"
    xml.mkdir()
    db = tmp_path / "staging.db"
    prior = tmp_path / "published.db"
    prior.touch()
    manifest = tmp_path / "evidence.db"
    with closing(sqlite3.connect(db)) as c, closing(sqlite3.connect(manifest)) as m:
        cols = ",".join(evidence.RAW_FIELDS)
        c.execute("CREATE TABLE grants(id INTEGER PRIMARY KEY," + cols + ")")
        c.execute("CREATE INDEX grant_file ON grants(filing_id)")
        c.execute("CREATE TABLE returns(filing_id TEXT PRIMARY KEY,source_file TEXT)")
        m.execute("CREATE TABLE files(filing_id TEXT PRIMARY KEY,xml_relative TEXT,sha256 TEXT)")
        m.execute("""CREATE TABLE evidence(grant_id INTEGER PRIMARY KEY,filing_id TEXT,xml_ordinal INTEGER,
                   raw_sha256 TEXT,source_field TEXT,filed_label TEXT,group_name TEXT,assessment TEXT,other_fields TEXT)""")
        for i, fid in enumerate(("old-a", "old-b")):
            groups = []
            for tag in ("<RecipientPersonNm>Example One</RecipientPersonNm>", "<RecipientPersonNm>Example Two</RecipientPersonNm>", ""):
                other = extra if i == 1 and not tag else ""
                groups.append("<RecipientTable>" + tag + other + "<CashGrantAmt>25</CashGrantAmt></RecipientTable>")
            path = xml / (fid + ".xml")
            path.write_text("<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>2020</TaxYr>"
                            "<Filer><EIN>111111111</EIN></Filer></ReturnHeader><ReturnData><IRS990/><IRS990ScheduleI>"
                            "<RecipientTable><CashGrantAmt>0</CashGrantAmt></RecipientTable>" + "".join(groups) +
                            "</IRS990ScheduleI></ReturnData></Return>", encoding="utf8")
            rows = loader.extract_file(str(path))["grants"]
            c.execute("INSERT INTO returns VALUES(?,?)", (fid, str(path)))
            m.execute("INSERT INTO files VALUES(?,?,?)", (fid, path.name, hashlib.sha256(path.read_bytes()).hexdigest()))
            for n, row in enumerate(rows, 1):
                gid = i * 10 + n
                values = [row.get(k) for k in evidence.RAW_FIELDS]
                c.execute(f"INSERT INTO grants(id,{cols}) VALUES(" + ",".join("?" for _ in range(1 + len(values))) + ")", [gid, *values])
                field = row["filed_payee_source"]
                m.execute("INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?,NULL)",
                          (gid, fid, row["filed_payee_ordinal"], evidence.raw_digest(row), field, row.get("recipient_person_nm"),
                           row["filed_payee_group"], "no_filed_identity_field" if field == payees.NO_NAME else "filed_person_field_only"))
        c.commit()
        m.commit()
    return db, prior, manifest, xml


def test_historical_backfill_is_read_only_by_default_and_retriable(tmp_path):
    args = filing_fixture(tmp_path)
    db, prior, _, _ = args
    original = stage.sqlite_stamp(db)
    preview = backfill.run(*args)
    assert preview["verified_grants"] == preview["new_evidence_rows"] == 6
    assert stage.sqlite_stamp(db) == original
    assert backfill.run(*args, execute=True, min_free_gib=0) == preview
    with closing(sqlite3.connect(db)) as c:
        held, digest = payees.snapshot(c)
        assert len(held) == 6 and held[1] == "filed_person_name_only" and held[3] == "filed_payee_unidentified"
        assert digest and c.execute("SELECT count(*) FROM grant_filed_payee_source").fetchone()[0] == 2
        assert c.execute("SELECT recipient_person_nm,filed_payee_ordinal FROM grants WHERE id=2").fetchone() == ("Example Two", 3)
    completed = stage.sqlite_stamp(db)
    replay = backfill.run(*args, execute=True, min_free_gib=0)
    assert replay["already_present"] == 6 and replay["new_evidence_rows"] == 0
    assert stage.sqlite_stamp(db) == completed
    assert prior.stat().st_size == 0


@pytest.mark.parametrize("change,message", [
    ("UPDATE files SET sha256='incorrect' WHERE filing_id='old-b'", "digest differs"),
    ("UPDATE evidence SET xml_ordinal=2 WHERE grant_id=12", "ordinal differs"),
    ("UPDATE evidence SET filed_label='wrong' WHERE grant_id=12", "payee fields differ"),
    ("UPDATE evidence SET xml_ordinal=3 WHERE grant_id=11", "Ambiguous original"),
    ("UPDATE evidence SET raw_sha256='incorrect' WHERE grant_id=11", "attributes differ"),
    ("UPDATE files SET xml_relative='../outside.xml' WHERE filing_id='old-b'", "relative path"),
])
def test_second_filing_failure_rolls_back_entire_backfill(tmp_path, change, message):
    args = filing_fixture(tmp_path)
    with closing(sqlite3.connect(args[2])) as c:
        c.execute(change)
        c.commit()
    with pytest.raises(ValueError, match=message):
        backfill.run(*args, execute=True, min_free_gib=0)
    with closing(sqlite3.connect(args[0])) as c:
        assert not payees.available(c)
        assert c.execute("SELECT 1 FROM sqlite_schema WHERE name='grant_filed_payee_source'").fetchone() is None


def test_unrecognized_identity_and_existing_conflict_are_held(tmp_path):
    args = filing_fixture(tmp_path, "<OtherRecipientBusinessName>Filed Organization</OtherRecipientBusinessName>")
    with pytest.raises(ValueError, match="Unclassified"):
        backfill.run(*args, execute=True, min_free_gib=0)
    with closing(sqlite3.connect(args[2])) as m:
        m.execute("UPDATE evidence SET assessment='possible_organization' WHERE grant_id=13")
        m.commit()
    result = backfill.run(*args, execute=True, min_free_gib=0)
    assert result["outside_approved_assessments"] == 1 and result["verified_grants"] == 5
    with closing(sqlite3.connect(args[0])) as c:
        assert c.execute("SELECT filed_payee_source FROM grants WHERE id=13").fetchone()[0] is None
        c.execute("UPDATE grants SET recipient_person_nm='Existing conflicting evidence' WHERE id=11")
        c.commit()
    with pytest.raises(ValueError, match="conflicts"):
        backfill.run(*args, execute=True, min_free_gib=0)


def test_only_staging_writable_and_plan_replays_evidence_before_matching(tmp_path):
    db, prior, ledger, root = filing_fixture(tmp_path)
    with pytest.raises(RuntimeError, match="Refusing"):
        backfill.run(db, db, ledger, root, execute=True, min_free_gib=0)
    flags = ["--db", str(db), "--prior-db", str(prior), "--work-db", str(tmp_path/"work.db"),
             "--prior-work-db", str(tmp_path/"old-work.db"), "--run-dir", str(tmp_path/"run")]
    original = stage.arguments(flags)
    assert not hasattr(original, "payee_evidence") and next(stage.commands(original))[0] == "resolve"
    configured = stage.arguments(flags + ["--payee-evidence", str(ledger), "--payee-xml-root", str(root)])
    steps = list(stage.commands(configured))
    assert [name for name, _ in steps[:3]] == ["filer_identities", "filed_payees", "resolve"]
    assert str(root) in steps[0][1] and str(ledger) in steps[1][1] and "--execute" in steps[1][1]
