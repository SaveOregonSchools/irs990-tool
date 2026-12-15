"""Cross-output evidence, provenance, scope and presentation boundaries."""

from contextlib import closing
from copy import deepcopy
import sqlite3

from queries import _risk_evidence as evidence, _risk_queue as queue, _risk_filing_rules as rules
from queries import fraud_risk_dashboard as dashboard


def filing(year, suffix, **fields):
    return {**dict(filing_id=f"{year}{suffix:014}_public", tax_year=year, ein="101010101",
                   return_type="990", available=True, period_start=f"{year}-01-01", period_end=f"{year}-12-31",
                   disregarded_entity=False, related_entity=False, controlled_entity=True, assets=1_500_000,
                   land_equipment=1_010_000, other_securities=None,
                   ownership=[dict(name="<Example> & Co", ein="328765431", assets=1_000_000, income=0)]),
            **fields}


def test_filing_versions_do_not_multiply_score_or_mix_dates_and_assets():
    prior = filing(2022, 1, disregarded_entity=True, controlled_entity=False, land_equipment=10_000)
    amended = filing(2022, 2, amended=True, prior=[prior], other_securities=0)
    current = filing(2023, 3)
    rows = [current, amended]
    sources = {r["filing_id"]: r for r in rows}
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE return_header_all(filing_id TEXT PRIMARY KEY, signature_dt, "
                     "tax_period_begin_dt, tax_period_end_dt, preparer_person_nm)")
        for r in [prior, amended, current]:
            conn.execute("INSERT INTO return_header_all VALUES (?,?,?,?,?)", (
                r["filing_id"], "2023-05-01" if r is prior else "2024-07-18", r["period_start"], r["period_end"],
                "Private preparer"))
        index = evidence.filing_index(conn, sources)
    items = []
    rules._ownership(items, rows)
    evidence.add_balance_context(items, sources)
    original = deepcopy(items)
    score, leads = queue.prepare(items, rows, index)
    assert original == items
    assert score == leads[0]["points"] == 20
    assert len(leads[0]["tables"]) == 3
    assert [r["label"] for r in leads[0]["tables"][0]["rows"]] == ["2022 original", "2022 amended", "2023 return"]
    report = dict(ein=current["ein"], org_name="Test", leads=leads, source_status=queue.coverage(sources))
    csv = dict(zip(queue.HEADERS, next(queue.export(report))))
    assert "2024-07-18" in csv["filing_context"] and "2023-05-01" not in csv["filing_context"]
    assert "2023-05-01" in csv["evidence_by_period"]
    assert "Unreported" in csv["evidence_by_period"] and "$0" in csv["evidence_by_period"]
    assert "20 base" in csv["score_explanation"] and "2022 original" in csv["evidence_by_period"]
    for printed in (False, True):
        text = queue.render(report, printed)
        assert "Private preparer" not in text and "<Example>" not in text and "&lt;Example&gt;" in text
        assert 'scope="row"' in text and "rq-mark-issue" in text and "rq-mark-check" in text
        assert "2022 original" in text and "Signed 2024-07-18" in text and "$1,010,000" in text
        assert "Related organization" in text and "Schedule R" in text
        assert "data-risk-focus" in text if not printed else "data-risk-focus" not in text
    index[current["filing_id"]]["signature"] = None
    updated = queue.prepare(items, rows, index)[1][0]
    assert not updated["context"]
    assert updated["lead_id"] == leads[0]["lead_id"]
    assert updated["evidence_version"] != leads[0]["evidence_version"]


def test_missing_wrong_period_and_invalid_dates_never_infer_signature():
    rec = filing(2021, 5, return_ts="2022-03-31")
    fid = rec["filing_id"]
    with closing(sqlite3.connect(":memory:")) as conn:
        assert evidence.filing_index(conn, {fid: rec})[fid]["signature"] is None
        conn.execute("CREATE TABLE return_header_all(filing_id PRIMARY KEY, signature_dt, "
                     "tax_period_begin_dt, tax_period_end_dt)")
        conn.execute("INSERT INTO return_header_all VALUES (?, '2022-04-01', '2020-01-01', ?)", (fid, rec["period_end"]))
        assert evidence.filing_index(conn, {fid: rec})[fid]["signature"] is None
        conn.execute("UPDATE return_header_all SET signature_dt='2022-13-03',tax_period_begin_dt=?", (rec["period_start"],))
        assert evidence.filing_index(conn, {fid: rec})[fid]["signature"] is None
        assert not evidence.filing_index(conn, {fid: dict(rec, available=False)})


def test_grouped_observations_keep_repeat_rows_protect_csv_and_explain_limits():
    rec = filing(2023, 1)
    def item(n):
        row = dict(filing_id=rec["filing_id"], cells=["<untrusted>"])
        return dict(dashboard._indicator("High", "Grants", f"Case {n}", 2023, "Example", "Why", "Check"),
                    headline="=SUM(1)", guidance=[("fake", "https://www.irs.gov.example/test")],
                    tables=[dict(title="Evidence", columns=["Party"], rows=[row, row])])
    _, leads = queue.prepare([item(1), item(2), item(3)], [rec])
    assert [lead["points"] for lead in leads] == [20, 10, 0]
    assert "category cap" in leads[1]["score_explanation"]
    assert not leads[0]["guidance"] and len(leads[0]["tables"][0]["rows"]) == 2
    report = dict(leads=leads, ein=rec["ein"], org_name="Test")
    assert next(queue.export(report))[queue.HEADERS.index("finding")].startswith("'=")
    assert "irs.gov.example" not in queue.render(report)
    assert "<untrusted>" not in queue.render(report)


def test_financial_rows_preserve_unknown_zero_and_filing_scope():
    rows = [filing(2024, 1, total_revenue=None, total_expenses=20_000, revenue_less_expenses=-20_000),
            filing(2023, 2, total_revenue=0, total_expenses=50_000, revenue_less_expenses=-50_000)]
    items = dashboard._financial_indicators(rows)
    evidence.add_financial_context(items, rows)
    _, leads = queue.prepare(items, rows)
    lead = next(x for x in leads if x["title"] == "Operating deficit")
    assert "unreported" in lead["history"][0][1]
    assert [row["cells"][0] for row in lead["tables"][0]["rows"]] == ["Unreported", "$0"]
    assert "recurrence" in lead["score_explanation"]


def test_overlapping_periods_label_the_comparisons_and_do_not_infer_balance():
    rows = [filing(y, 1, total_revenue=v) for y, v in [(2024, 40000), (2023, 20000), (2022, 10000)]]
    rows[0].update(total_assets_eoy=100, total_liabilities_eoy=20, net_assets_eoy=-15)
    items = dashboard._financial_indicators(rows)
    evidence.add_financial_context(items, rows)
    leads = queue.prepare(items, rows)[1]
    trend = next(x for x in leads if x["category"] == "Trend")
    assert len(trend["tables"]) == 2
    assert {t["title"] for t in trend["tables"]} == {
        "Change in revenue · 2022 to 2023", "Change in revenue · 2023 to 2024"}
    assert next(x for x in leads if x["category"] == "Financial")["headline"] == (
        "The return reported negative net assets")
