"""Exercise the offline builder, request queries and CSV with miniature real databases."""

from contextlib import closing
import sqlite3

import pytest

import build_discovery_index as builder
import common
import fac_bulk
from queries import _discovery as data
from queries import investigative_discovery as ui
import risk_filing_evidence as evidence


def _main(path):
    db = sqlite3.connect(path)
    db.executescript(evidence.DDL + """
        CREATE TABLE returns (filing_id TEXT PRIMARY KEY, ein, tax_year, return_type, period_end,
                              return_ts, amended_return_ind, state, org_name);
        CREATE TABLE canonical_by_ein_year (filing_id TEXT UNIQUE, ein, tax_year, return_type,
                                          PRIMARY KEY (ein, tax_year));
        CREATE TABLE irs990_root (filing_id TEXT PRIMARY KEY, cytotal_prof_fndrsng_expns_amt,
                                  cytotal_fundraising_expense_amt, political_campaign_acty_ind);
        CREATE TABLE grant_filer_identity_evidence (filing_id TEXT PRIMARY KEY, xml_sha256);
        CREATE TABLE grant_filer_name_source (filing_id TEXT PRIMARY KEY, ein, legal_name);
    """)
    return db


def _add(db, year, ein="000000001", *, state="OR", form="990", selected=True, order=1,
         root=(None, None, None), **values):
    fid = f"{year}{int(ein):09d}{order:05d}_public"
    row = dict(ein=ein, filing_id=fid, tax_year=year, return_type=form,
               period_start=f"{year}-01-01", period_end=f"{year}-12-31",
               return_ts=f"{year+1}-03-{order:02d}", xml_sha256="test")
    row.update(values)
    db.execute("INSERT INTO returns VALUES (?,?,?,?,?,?,?,?,?)",
               (fid, ein, year, form, row["period_end"], row["return_ts"], str(int(order > 1)), state, "=Test"))
    if selected:
        db.execute("INSERT INTO canonical_by_ein_year VALUES (?,?,?,?)", (fid, ein, year, form))
    db.execute("INSERT INTO risk_filing_evidence VALUES (?,?,?)", (fid, evidence.VERSION, evidence.encode(row)))
    db.execute("INSERT INTO irs990_root VALUES (?,?,?,?)", (fid, *root))
    return fid


def _fac(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE fac_metadata (key, value);
            CREATE TABLE fac_source_files (source_era, logical_table, row_count);
            INSERT INTO fac_source_files VALUES ('current','general',6), ('current','findings',4);
            INSERT INTO fac_metadata VALUES ('source_as_of_date','2025-12-20'), ('build_status','complete');
            CREATE TABLE fac_reports (report_id, auditee_ein, fy_start_date, fy_end_date,
                 source_era, resubmission_status, is_internal_control_material_weakness_disclosed);
            CREATE TABLE fac_findings (report_id, reference_number, is_material_weakness,
                                       is_questioned_costs, is_repeat_finding);
            INSERT INTO fac_reports VALUES
              ('A','000000001','2023-01-01','2023-12-31','current','most_recent',0),
              ('B','000000001','2024-01-01','2024-12-31','current','most_recent',1),
              ('C','000000002','2024-01-02','2024-12-31','current','most_recent',1),
              ('D','000000002','2024-01-01','2024-12-31','current','superseded',1),
              ('E','000000003','2024-01-01','2024-12-31','current','most_recent',1),
              ('F','000000003','2024-01-01','2024-12-31','current','most_recent',0),
              ('G','000000002','2024-01-01','2024-12-31','historic',NULL,1);
            INSERT INTO fac_findings VALUES
              ('A','2023-01',0,1,0), ('A','2023-02',1,0,1), ('B','2024-01',0,1,0), ('B','2024-02',0,0,1);
        """)
        db.execute("INSERT INTO fac_metadata VALUES ('schema_version',?)", (fac_bulk.SCHEMA_VERSION,))
        db.commit()


@pytest.fixture
def files(tmp_path, monkeypatch):
    db, fac, out = (tmp_path / name for name in ("main.db", "fac.db", "index.db"))
    monkeypatch.setattr(common, "DB_PATH", db)
    monkeypatch.setenv("IRS_DISCOVERY_DB_PATH", str(out))
    monkeypatch.setenv("FAC_DB_PATH", str(fac))
    return db, fac, out


@pytest.fixture
def indexed(files):
    path, fac, out = files
    _fac(fac)
    with closing(_main(path)) as db:
        first = _add(db, 2023, governance=dict(material_diversion=True))
        db.execute("INSERT INTO grant_filer_name_source VALUES (?,?,?)", (first, "000000001", "Corrected name"))
        _add(db, 2024, excess_current=True, governance=dict(material_diversion=True))
        _add(db, 2024, "000000002", state="WA", form="990EZ", excess_current=True,
             governance=dict(material_diversion=True))
        _add(db, 2024, "000000003", form="990", governance=dict(material_diversion=True))
        bad = _add(db, 2024, "000000004", excess_current=True)
        db.execute("INSERT INTO grant_filer_identity_evidence VALUES (?,?)", (bad, "other-digest"))
        stale = _add(db, 2024, "000000005", excess_current=True)
        db.execute("UPDATE risk_filing_evidence SET version=0 WHERE filing_id=?", (stale,))
        missing = _add(db, 2024, "000000006", excess_current=True)
        db.execute("DELETE FROM risk_filing_evidence WHERE filing_id=?", (missing,))
        _add(db, 2024, "000000007", form="990PF", excess_current=True)
        db.commit()
    before = [builder.stamp(p) for p in (path, fac)]
    info = builder.build(path, fac, out)
    assert info["sources"] == before == [builder.stamp(p) for p in (path, fac)]
    assert info["filings"] == 4 and info["skipped"] == 3
    return files


def test_filters_order_count_export_and_sources(indexed):
    info = data.availability()
    assert not info["error"] and info["years"] == [2024, 2023] and info["fac_as_of"] == "2025-12-20"
    form = dict(rule_diversion="1", rule_excess="1", _limit="1")
    headers, shown = ui.run(form)
    assert headers == data.HEADERS and len(shown) == 1 and shown.report["total"] == 4
    assert shown[0][1] == "=Test" and shown[0][5] == 2
    assert shown[0][9].endswith("/000000001/202400000000100001/full")
    ui.prepare_export(form)
    rows = list(ui.export_rows(form))
    assert all(len(r) == len(headers) for r in rows)
    assert [r[0] for r in rows] == ["000000001", "000000002", "000000003", "000000001"]
    assert rows[0][1] == "'=Test" and rows[-1][1] == "Corrected name"
    assert rows[1][4:7] == ("990EZ", 1, data.RULES["excess"][1])
    assert data.search(dict(form, match="all"))[1] == 1
    assert data.search(dict(form, state="or", min_year="2023", max_year="2024"))[1] == 3
    assert data.search(dict(form, state="WA", match="all"))[1] == 0
    assert data.search(dict(form, max_year="2024"))[1] == 3
    assert data.search(dict(form, min_year="2023"))[1] == 1
    assert data.search(dict(rule_diversion="1", state="WA"))[1] == 0
    with closing(data.read_only(indexed[2])) as db:
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM leads")
        for state in ("", "OR"):
            scope, args, _ = data._selection(dict(form, state=state), info)
            plan = db.execute("EXPLAIN QUERY PLAN SELECT count(*) FROM " + scope, args).fetchall()
            assert any("SEARCH leads USING COVERING INDEX" in row[3] for row in plan)


def test_audit_matches_one_period_and_combined_requires_one_finding(indexed):
    assert data.search(dict(rule_fac_weakness="1"))[1] == 2
    assert data.search(dict(rule_fac_repeat="1", rule_fac_questioned="1", match="all"))[1] == 2
    rows, count, _ = data.search(dict(rule_fac_combined="1"))
    assert count == 1 and rows[0][3] == 2023 and "FAC A, finding 2023-02" in rows[0][7]
    assert "2023-01" not in rows[0][7]
    assert data.search(dict(rule_fac_combined="1", rule_excess="1", match="all"))[1] == 0


def test_no_silent_broadening_on_bad_inputs(indexed):
    for args in (dict(state="XX"), dict(min_year="202"), dict(max_year="2022"), dict(match="both"),
                 dict(min_year="2024", max_year="2023"), dict(rule_unknown="1"), dict(rule_diversion="0")):
        form = dict(rule_excess="1", **args)
        with pytest.raises(ValueError):
            data.search(form)
        with pytest.raises(ValueError):
            data.prepare_export(form)
    with pytest.raises(ValueError, match="at least one"):
        list(data.export_rows({}))


def test_source_changes_and_replacement(indexed):
    db, fac, out = indexed
    with pytest.raises(FileExistsError):
        builder.build(db, fac, out)
    with pytest.raises(ValueError, match="overwrite"):
        builder.build(db, fac, db, replace=True)
    with closing(sqlite3.connect(fac)) as conn:
        conn.execute("DELETE FROM fac_findings")
        conn.commit()
    assert data.availability()["error"] and str(fac) not in data.availability()["error"]
    with pytest.raises(ValueError):
        data.prepare_export(dict(rule_excess="1"))
    builder.build(db, None, out, replace=True)
    assert data.availability()["fac_as_of"] == ""
    with pytest.raises(ValueError, match="Federal audit"):
        data.search(dict(rule_fac_repeat="1", rule_diversion="1"))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DELETE FROM returns")
        conn.commit()
    assert data.availability()["error"]
    with pytest.raises(ValueError, match="No usable"):
        builder.build(db, None, out, replace=True)
    with closing(data.read_only(out)) as prior:
        assert prior.execute("SELECT count(*) FROM leads").fetchone()[0] == 4


def test_partial_audit_snapshot_and_placeholder_references(files):
    _, fac, _ = files
    _fac(fac)
    with closing(sqlite3.connect(fac)) as db:
        db.execute("UPDATE fac_findings SET reference_number='GSA_MIGRATION'")
        db.commit()
        matches, _ = builder._audit_records(fac)
        assert "reference unavailable" in matches[("000000001", "2023-01-01", "2023-12-31")]["fac_combined"]
        db.execute("DELETE FROM fac_source_files WHERE logical_table='findings'")
        db.commit()
        with pytest.raises(ValueError, match="findings files"):
            builder._audit_records(fac)


def test_exact_amended_disclosure_not_a_short_period_or_later_answer(files):
    path, _, out = files
    with closing(_main(path)) as db:
        yes, no = dict(material_diversion=True), dict(material_diversion=False)
        original = _add(db, 2021, selected=False, governance=yes)
        _add(db, 2021, order=2, amended=True, governance=no)
        _add(db, 2022, selected=False, period_start="2022-02-01", governance=yes)
        _add(db, 2022, order=2, amended=True, governance=no)
        _add(db, 2023, selected=False, governance={})
        _add(db, 2023, order=2, amended=True, governance=no)
        _add(db, 2024, amended=True, governance=no)
        _add(db, 2024, order=2, selected=False, governance=yes)
        db.commit()
    builder.build(path, None, out)
    rows, n, _ = data.search(dict(rule_diversion_change="1"))
    assert n == 1 and rows[0][3] == 2021 and original in rows[0][7]
    assert data.search(dict(rule_diversion="1"))[1] == 0


def test_program_share_rolling_weighted_complete_and_adjacent(files):
    path, _, out = files
    with closing(_main(path)) as db:
        for n in range(1, 7):
            for year in range(2021, 2025):
                # The first two filers qualify in 2023 but the later year does not.
                program, total = (100, 100) if year != 2023 else (0, 500)
                if n == 3:
                    program, total = 30, 100
                amounts = dict(program_expenses=program, expenses=total, management_expenses=total-program,
                               fundraising_expenses=0, is_501c3=True, excess_prior=n == 2)
                if year == 2022:
                    if n == 4:
                        amounts["management_expenses"] = None
                    elif n == 5:
                        amounts["period_start"] = "2022-01-02"
                    elif n == 6:
                        amounts["is_501c3"] = None
                if year == 2024:
                    amounts.update(program_expenses=500, expenses=500, management_expenses=0)
                _add(db, year, str(n).zfill(9), **amounts)
        db.commit()
    builder.build(path, None, out)
    rows, count, _ = data.search(dict(rule_program_share="1"))
    assert count == 2 and all(r[3] == 2023 and "$200 of I 18 $700" in r[7] for r in rows)
    assert data.search(dict(rule_excess="1", rule_program_share="1", match="all"))[1] == 1


def test_filing_rules_missing_not_zero_and_placeholder_not_party():
    row = dict(return_type="990", tax_year=2023, filing_id="A", is_501c3=True,
               governance=dict(voting_members=5, federal_grant_audit_required=True),
               loans=[dict(approved=False), dict(business="X", placeholder=True, written=False)],
               lobbying_fees=333, grants_paid=1000, government_grants=999999, revenue=1200000)
    assert builder._filing_flags(row, 50, 0, None) == ({}, None)
    row.update(fundraising_expenses=0, lobbying=False, grant_records=False, government_grants=1000000,
               revenue=2000000, loans=[dict(person="A", approved=False, written=False, default=True)])
    row["governance"].update(independent_members=0, federal_grant_audit_performed=False)
    flags, _ = builder._filing_flags(row, 50, 0, "X")
    assert set(flags) == {"political", "fees", "grant_records", "no_independent", "audit_incomplete",
                          "public_funding", "lobbying_fees", "loan_approval", "loan_written", "loan_default"}
    flags, _ = builder._filing_flags(row, 50, 1, None)
    assert "fundraising_total" in flags and "fees" not in flags
    flags, _ = builder._filing_flags(dict(row, is_501c3=False), 50, 1, "1")
    assert not set(flags) & {"political", "fees", "fundraising_total", "lobbying_fees"}
    flags, _ = builder._filing_flags(dict(row, return_type="990EZ", excess_prior=True), 50, 1, "X")
    assert set(flags) == {"loan_approval", "loan_written", "loan_default"}


def test_setup_and_window_boundaries(files):
    path, _, out = files
    assert "build_discovery_index.py" in data.availability()["error"] and not out.exists()
    with closing(_main(path)) as db:
        for n in range(501):
            _add(db, 2023, str(n+1).zfill(9), excess_current=True)
        db.commit()
        assert len(list(builder._chunks(db, path, size=100))) == 6
    builder.build(path, None, out)
    preview, count, snapshot = data.search(dict(rule_excess="1", _limit="10000"))
    assert count == 501 and len(preview) == 500
    assert len(list(data.export_rows(dict(rule_excess="1", _limit="1")))) == 501
    builder.build(path, None, out, replace=True)
    with pytest.raises(ValueError, match="index changed"):
        data.prepare_export(dict(rule_excess="1", discovery_snapshot=snapshot))
    with pytest.raises(ValueError, match="index changed"):
        list(data.export_rows(dict(rule_excess="1", discovery_snapshot=snapshot)))
    with closing(sqlite3.connect(out)) as db:
        db.execute("UPDATE metadata SET value='[]' WHERE key='rules'")
        db.commit()
    assert data.availability()["error"]
