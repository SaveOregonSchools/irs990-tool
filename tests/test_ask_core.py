"""Question-level evidence must agree with the same release's dedicated reports."""
from contextlib import closing
import sqlite3

import pytest

import common
from queries import _ask_core, ask_database
from test_grant_app_review import DONOR, OLD, RECIPIENT, staged
from test_schedule_r_history import release


def ask(topic, *eins, **params):
    answer = _ask_core.execute(dict(topic=topic, eins=list(eins), **params))
    assert answer.headers[-1] == "filing_id"
    assert len(set(answer.headers)) == len(answer.headers)
    assert all(len(row) == len(answer.headers) for row in answer.rows)
    return answer


@pytest.fixture
def filings(tmp_path, monkeypatch):
    main = tmp_path / "annual.db"
    monkeypatch.setattr(common, "DB_PATH", main)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    with closing(sqlite3.connect(main)) as db:
        db.executescript("""
            CREATE TABLE returns(filing_id PRIMARY KEY,ein,org_name,state,tax_year,return_type,
                                 return_ts,period_end,amended_return_ind);
            CREATE INDEX idx_returns_state_year ON returns(state,tax_year);
            INSERT INTO returns VALUES
                ('old','012345678','Museum','OR',2023,'990','2024','2023-12-31',NULL),
                ('new','012345678','Museum','OR',2023,'990','2025','2023-12-31','X'),
                ('zero','012345678','Museum','OR',2022,'990EZ','2023','2022-12-31',NULL),
                ('yes','021234567','School','OR',2023,'990EZ','2024','2023-12-31',NULL),
                ('blank','031234567','Choir','OR',2023,'990','2024','2023-12-31',NULL),
                ('wa','041234567','Park','WA',2023,'990','2024','2023-12-31',NULL),
                ('null','051234567','Center','OR',2023,'990','2024','2023-12-31',NULL);
            CREATE VIEW canonical_by_ein_year AS SELECT * FROM returns WHERE filing_id <> 'old';
            CREATE TABLE core_hot(filing_id PRIMARY KEY,total_revenue,government_grants,lobbying_expense,
                                  total_expenses,contributions,grants_paid,net_assets_eoy);
            INSERT INTO core_hot VALUES
                ('old',500,250,100,410,150,10,200),
                ('new',200,150,NULL,190,150,20,210),
                ('zero',0,0,0,9,0,0,0),
                ('yes',100,90,0,80,96,5,0),
                ('blank',10000,9600,95,500,20,20,30),
                ('wa',60000,48000,NULL,70000,60000,5,900),
                ('null',200,NULL,NULL,110,11,22,33);
            CREATE TABLE irs990_root(filing_id PRIMARY KEY, lobbying_activities_ind);
            INSERT INTO irs990_root VALUES
                ('new','0'),('old','X'),('blank',''),('wa','N'),('null','False');
            CREATE TABLE irs990_ez_root(filing_id PRIMARY KEY, lobbying_activities_ind);
            INSERT INTO irs990_ez_root VALUES ('yes','1'),('zero',NULL);
        """)


def test_amendment_is_not_counted_twice(filings):
    answer = ask("financials", "012345678", start=2023, end=2023)
    assert len(answer.rows) == 1
    assert answer.rows[0][3:8] == (150, 200, 75, "No", None)
    assert "$150" in answer.summary and "75%" in answer.summary
    both = ask("versions", "012345678", start=2023, end=2023)
    assert [(r[-1], r[5], r[8]) for r in both.rows] == [
        ("new", "Selected", 200), ("old", "Other filing", 500)]
    assert "$200" in both.summary and "$700" not in both.summary


def test_filing_answers_keep_missing_values_distinct_from_zero(filings):
    evidence = ask("financials", "012345678", "021234567", "031234567", "051234567")
    by_filing = {r[-1]: r for r in evidence.rows}
    assert by_filing["zero"][3:8] == (0, 0, None, None, 0)
    assert by_filing["yes"][5:8] == (90, "Yes", 0)
    assert by_filing["blank"][5:8] == (96, None, 95)
    assert by_filing["null"][3:8] == (None, 200, None, "No", None)
    assert ask("financials", "012345678", end=2022).rows == [by_filing["zero"]]
    assert not ask("financials", "000000000").rows


def test_state_ranking_and_cohort(filings):
    params = dict(start=2023, end=2023, state="OR", min_share=75, min_grants=150)
    result = ask("ranking", **params)
    assert result.cohort == ["031234567", "012345678"]
    assert [r[-1] for r in result.rows] == ["blank", "new"]
    assert ask("ranking", **params, lobbying="no").cohort == ["012345678"]
    assert ask("ranking", **params, share_strict=True).cohort == ["031234567"]
    assert ask("ranking", **params, grants_strict=True).cohort == ["031234567"]
    assert ask("ranking", "012345678", **params).cohort == ["012345678"]
    top = ask("ranking", **params, limit=1)
    assert top.truncated and top.cohort == ["031234567"]
    assert ask("ranking", state="OR", start=2023, end=2023,
               sort="share").cohort == ["031234567", "021234567", "012345678"]
    # A lobbying-only ranking must include filers with a blank funding field.
    assert ask("ranking", state="OR", start=2023, end=2023, lobbying="no",
               sort="ein").cohort == ["012345678", "051234567"]


def test_bound_inputs_and_missing_release(filings):
    with pytest.raises(ValueError, match="EIN"):
        ask("received")
    with pytest.raises(ValueError, match="EIN"):
        ask("financials", "01234")
    with pytest.raises(ValueError, match="single tax year"):
        ask("ranking", state="OR")
    with pytest.raises(ValueError, match="payment data"):
        ask("paid", "012345678")
    with pytest.raises(ValueError, match="Rank by"):
        ask("ranking", state="OR", start=2023, end=2023, sort="unknown")


def test_pending_and_unlinked_payments_do_not_become_linked_totals(staged):
    with closing(sqlite3.connect(staged[1])) as db, db:
        db.execute("UPDATE payment SET pending=1 WHERE id=4")
    answer = ask("received", RECIPIENT, start=2023, end=2023, limit=1)
    assert answer.truncated and len(answer.rows) == 1
    assert "$175" in answer.summary and "$60" in answer.summary and "$235" not in answer.summary
    assert not ask("received", OLD).rows
    assert not ask("received", RECIPIENT, end=2022).rows
    assert not ask("received", RECIPIENT, start=2024).rows
    waiting = ask("received", RECIPIENT, pending_only=True)
    assert [row[-2] for row in waiting.rows] == [4]
    assert "$60" in waiting.summary and "$175" not in waiting.summary
    assert waiting.rows[0][2:4] == ("Pending", 1)
    paid = ask("paid", DONOR)
    assert "$40" in paid.summary and "unlinked" in paid.summary
    assert "$275" in paid.summary
    by_id = {row[-2]: dict(zip(paid.headers, row)) for row in paid.rows}
    assert by_id[2]["attribution"] == "Unlinked" and not by_id[2]["recipient_ein"]
    assert by_id[1]["recipient_reported_ein"] == OLD
    assert by_id[1]["recipient_ein"] == RECIPIENT
    assert by_id[1]["match_method"] == "verified_foreign"
    assert len(paid.rows) == 4


def test_related_entities_separate_from_transactions(release):
    all_related = ask("related", "123456789")
    assert len(all_related.rows) == 7
    assert "6 entity" in all_related.summary and "1 separate transaction" in all_related.summary
    part_i = ask("related", "123456789", disregarded_only=True)
    assert len(part_i.rows) == 3
    assert all(row[2] == "Disregarded Entity" for row in part_i.rows)
    assert any(row[3] == "Second LLC" and not row[4] for row in part_i.rows)
    assert "Combined" not in part_i.summary  # Some asset fields are absent.
    assert not ask("related", "123456789", end=2023).rows


def _question(monkeypatch, question, **fields):
    # Exercise the plugin, including the parser and run-specific export path.
    monkeypatch.setattr(ask_database, "OLLAMA_MODEL", "")
    form = {"question": question, "_limit": "1", **fields}
    headers, preview = ask_database.run(form)
    assert not preview.report.error, preview.report.error
    assert headers == ask_database.export_headers(form)
    exported = list(ask_database.export_rows(form))
    assert preview == exported[:1]
    return form, [dict(zip(headers, row)) for row in exported]


def test_annual_followup_keeps_identity_and_earlier_export(filings, monkeypatch):
    first, rows = _question(monkeypatch, "What share of revenue came from government grants "
                                        "for 01-2345678 in 2022 through 2023, and did it report lobbying?")
    assert [row["filing_id"] for row in rows] == ["new", "zero"]
    _, subset = _question(monkeypatch, "What about 2022?", **{"context": first["context"], "continue": "1"})
    assert subset == rows[1:]
    assert len(list(ask_database.export_rows(first))) == 2


def test_pending_question_exports_only_payments_under_review(staged, monkeypatch):
    with closing(sqlite3.connect(staged[1])) as db, db:
        db.execute("UPDATE payment SET pending=1 WHERE id=3")
    _, rows = _question(monkeypatch, f"Which grants received by {RECIPIENT} in 2023 are pending payee review?")
    assert [(row["grant_id"], row["pending"]) for row in rows] == [(3, 1)]
