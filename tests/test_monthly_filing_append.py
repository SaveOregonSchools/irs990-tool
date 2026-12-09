import sqlite3
from contextlib import closing

import monthly_filings as filings
import pytest
import rebuild_irs990_slim_clean as loader
import release_bundle as bundle

XML = """<Return returnVersion="2024v5.5"><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd>
<TaxYr>2024</TaxYr><TaxPeriodEndDt>2024-12-31</TaxPeriodEndDt><ReturnTs>2025-05-14T00:00:00</ReturnTs>
<Filer><EIN>111111111</EIN><BusinessName><BusinessNameLine1Txt>Example Filer</BusinessNameLine1Txt></BusinessName>
</Filer></ReturnHeader><ReturnData><IRS990/><IRS990ScheduleI><RecipientTable><RecipientEIN>222222222</RecipientEIN>
<CashGrantAmt>250</CashGrantAmt></RecipientTable></IRS990ScheduleI></ReturnData></Return>"""


def test_retained_xml_with_a_disposed_zip_appends_once_and_preserves_prior(tmp_path):
    code = "2026_TEOS_XML_11A"
    oid = "202600000000000001"
    orig = tmp_path / "archives"
    orig.mkdir()
    local = orig / (oid + "_public.xml")
    local.write_text(XML, encoding="utf8")
    prior = tmp_path / "prior.db"
    private = tmp_path / "new.db"
    with closing(sqlite3.connect(prior)) as c:
        loader.build_schema(c)
        loader.ensure_schema_columns(c)
        loader.prepare_risk_source_identity(c, append_only=False)
        loader.build_views_indexes(c)
        c.commit()
    before = bundle.digest(prior)
    state = {"members": {oid: ("990", "111111111")}}
    record, ids = filings.recover_retained_xml(tmp_path, code, state, {oid}, [orig], 0)
    assert ids == {oid}
    sources = {"local": {"file": str(record), "originals": True, "batch": code}}
    config = {"acquisition_root": str(tmp_path), "xml_roots": [str(orig)], "workers": 1}
    reserve = type("Reserve", (), {"check": lambda self, *args: True})()
    for _ in range(2):
        report = filings.append(private, prior, sources, config, tmp_path, reserve)
        assert (report["filings"], report["grants"], report["canonical_pairs"]) == (1, 1, 1)
    with closing(bundle.ro(private)) as c:
        assert c.execute("SELECT ein,tax_year,filing_id FROM canonical_by_ein_year").fetchone() == (
            "111111111",
            2024,
            local.stem,
        )
        assert c.execute("SELECT count(*),cash_grant_amt FROM grants").fetchone()[0] == 1
    assert before == bundle.digest(prior)
    local.write_text(XML.replace("250", "251"), encoding="utf8")
    with pytest.raises(ValueError, match="source verification"):
        filings.append(private, prior, sources, config, tmp_path, reserve)


def test_append_canonical_ranking_matches_the_full_order_including_ties():
    with closing(sqlite3.connect(":memory:")) as c:
        c.execute(
            "CREATE TABLE returns(ein TEXT,tax_year INTEGER,filing_id TEXT PRIMARY KEY,return_type TEXT,return_ts TEXT,amended_return_ind TEXT,period_end TEXT)"
        )
        c.execute(
            "CREATE TABLE canonical_by_ein_year(ein TEXT,tax_year INTEGER,filing_id TEXT,return_type TEXT,return_ts TEXT,amended_return_ind TEXT,period_end TEXT,PRIMARY KEY(ein,tax_year))"
        )
        rows = [
            ("1", 2025, "a", "990", "2026-04-01", "0", "end"),
            ("1", 2025, "b", "990", None, "1", "end"),
            ("2", 2025, "u", "990PF", "2026-03-30", "0", "end"),
        ]
        c.executemany("INSERT INTO returns VALUES (?,?,?,?,?,?,?)", rows)
        loader.rebuild_canonical(c)
        c.executemany(
            "INSERT INTO returns VALUES (?,?,?,?,?,?,?)",
            [
                ("1", 2025, "z", "990", "2026-04-01", "1", "end"),
                ("1", 2025, "y", "990", "2026-04-01", "1", "end"),
                ("2", None, "n", "990", None, None, None),
                ("3", 2025, "t", "990T", None, None, None),
            ],
        )
        assert loader.refresh_appended_canonical(c, ["z", "y", "n", "t"]) == 1
        incremental = list(c.execute("SELECT * FROM canonical_by_ein_year ORDER BY ein,tax_year"))
        loader.rebuild_canonical(c)
        assert incremental == list(c.execute("SELECT * FROM canonical_by_ein_year ORDER BY ein,tax_year"))
        assert [r[2] for r in incremental] == ["z", "u"]
