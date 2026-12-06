import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

import olms
from build_olms_db import build_parser
from olms_payer_reviews import load_reviews


COLUMNS = ("PAYER_PAYEE_ID", "PAYER_PAYEE_TYPE", "RCPT_DISB_TYPE", "NAME", "PO_BOX", "STREET", "CITY",
           "STATE", "ZIP", "TYPE_OR_CLASS", "ITEMIZED", "NON_ITEMIZED", "TOTAL", "RPT_ID")
RAW = "41|1001|1201|Community Union||8 MAIN ST ||SALEM|OR|97301|AFFILIATE|100|0|100|93"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def prepare(tmp_path, extra_cell=""):
    folder = tmp_path / "2026"
    folder.mkdir()
    meta = folder / "ar_payer_payee_meta.txt"
    meta.write_text("".join(f"{name} NULL {'INTEGER' if i in (0,1,2,10,11,12,13) else 'VARCHAR'}\n"
                            for i, name in enumerate(COLUMNS)), encoding="utf8")
    data = folder / "ar_payer_payee_data_2026.txt"
    data.write_text("|".join(COLUMNS)+"\n"+RAW+"\n", encoding="utf8")
    report = tmp_path / "report.html"
    title = "<title>123-456 (LM2) 06/30/2026</title>"
    cell = "<tr><td>Name and Address<br>(A)</td></tr><tr><td>Community Union<br><br>8 MAIN ST |<br>SALEM<br>OR<br>97301</td></tr>"
    detail = ("Type or Classification (B)", "AFFILIATE", "Total Itemized Transactions with this Payee/Payer", "$100",
              "Total Non-Itemized Transactions with this Payee/Payer", "$0",
              "Total of All Transactions with this Payee/Payer for This Schedule", "$100")
    totals = "".join(f"<tr><td>{v}</td></tr>" for v in detail)
    body = cell + totals + (extra_cell + totals if extra_cell else "")
    report.write_text(title + title + "<table><tr><td>SCHEDULE 14 - OTHER RECEIPTS</td></tr><tr><td><table>"
                      + body + "</table></td></tr></table>", encoding="utf8")
    source, = olms.discover_sources(tmp_path)
    item = dict(source_year=2026, schema_sha256=source.schema_hash, raw_sha256=digest(RAW.encode()),
                report_file=report.name, report_sha256=digest(report.read_bytes()), report_id=93,
                file_number="123-456", period_end="2026-06-30")
    manifest = tmp_path / "proof.json"
    manifest.write_text(json.dumps(dict(format="olms_filed_payer_addresses_v1", reviews=[item])), encoding="utf8")
    return source, manifest, report


def db_for_import():
    db = sqlite3.connect(":memory:")
    olms.create_audit_schema(db)
    db.execute("""INSERT INTO import_runs(started_at,input_directory,requested_years,mode,status)
                  VALUES('today','fixture','2026','REBUILD','RUNNING')""")
    db.execute("CREATE TABLE filings(rpt_id INTEGER,f_num INTEGER,pd_covered_to TEXT,form_type TEXT)")
    db.execute("INSERT INTO filings VALUES (93,123456,'2026-06-30','LM-2')")
    return db


def test_filed_address_restores_only_the_reviewed_row(tmp_path):
    source, manifest, _ = prepare(tmp_path)
    assert build_parser().parse_args(["--payer-address-reviews", str(manifest)]).payer_address_reviews == manifest
    assert not olms.parse_record(RAW, source.columns).ok
    with source.data_path.open("a", encoding="utf8") as f:
        f.write(RAW.replace("41|", "42|", 1)+"\n")
    reviews = load_reviews(manifest)
    with closing(db_for_import()) as db:
        stats = olms.import_source(db, 1, source, payer_reviews=reviews)
        assert (stats["loaded"], stats["repaired"], stats["quarantined"]) == (1, 1, 1)
        assert db.execute("SELECT name,po_box,street,city,state,zip,total,rpt_id FROM payer_payee").fetchone() == (
            "Community Union", None, "8 MAIN ST |", "SALEM", "OR", "97301", 100, 93)
        kind, why, raw = db.execute("SELECT repair_type,reason,raw_record FROM import_repairs").fetchone()
        assert kind == "FILED_PAYER_ADDRESS" and raw == RAW and "rptId=93" in why
        olms._verify_filed_payer_parents(db, 1, reviews)
        db.execute("UPDATE filings SET f_num=222222")
        with pytest.raises(ValueError, match="differs from"):
            olms._verify_filed_payer_parents(db, 1, reviews)


def test_conflicting_filed_addresses_remain_quarantined(tmp_path):
    other = "<tr><td>Name and Address<br>(A)</td></tr><tr><td>Community Union<br><br>8 MAIN ST<br>|SALEM<br>OR<br>97301</td></tr>"
    source, manifest, _ = prepare(tmp_path, other)
    with closing(db_for_import()) as db:
        stats = olms.import_source(db, 1, source, payer_reviews=load_reviews(manifest))
        assert stats["quarantined"] == 1 and stats["loaded"] == 0


def test_matching_address_with_different_filed_amount_stays_quarantined(tmp_path):
    source, manifest, report = prepare(tmp_path)
    report.write_text(report.read_text(encoding="utf8").replace("$100", "$101"), encoding="utf8")
    data = json.loads(manifest.read_bytes())
    data["reviews"][0]["report_sha256"] = digest(report.read_bytes())
    manifest.write_text(json.dumps(data), encoding="utf8")
    with closing(db_for_import()) as db:
        stats = olms.import_source(db, 1, source, payer_reviews=load_reviews(manifest))
        assert stats["quarantined"] == 1 and stats["repaired"] == 0


def test_review_checks_filing_identity_checksum_and_duplicates(tmp_path):
    _, manifest, report = prepare(tmp_path)
    good = json.loads(manifest.read_bytes())
    item = good["reviews"][0]
    manifest.write_text(json.dumps({**good, "reviews": [item, item]}), encoding="utf8")
    with pytest.raises(ValueError, match="same original"):
        load_reviews(manifest)
    manifest.write_text(json.dumps({**good, "reviews": [{**item, "file_number": "999-999"}]}), encoding="utf8")
    with pytest.raises(ValueError, match="wrong filing"):
        load_reviews(manifest)
    manifest.write_text(json.dumps(good), encoding="utf8")
    report.write_text("changed", encoding="utf8")
    with pytest.raises(ValueError, match="checksum changed"):
        load_reviews(manifest)
