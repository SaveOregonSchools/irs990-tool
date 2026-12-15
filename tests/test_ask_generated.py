"""Generated SQL must answer the requested question with the approved read-only path."""
from collections import OrderedDict
from contextlib import closing
import sqlite3

import pytest

import common
from queries import _ask_runs as runs, ask_database as ask


OFFICER = "List the highest paid officer for 01-2345678 in 2024 by compensation from the organization."
DUES = "Show the membership dues for EIN 01-2345678 in 2023 and 2024."
BASE = """SELECT o.person_name, o.comp_from_org FROM canonical_by_ein_year c
          JOIN officers o ON o.filing_id = c.filing_id
          WHERE c.ein = '012345678' AND c.tax_year = 2024"""
ORDER = " ORDER BY o.comp_from_org DESC LIMIT 1"
DUES_SQL = """SELECT c.tax_year, h.membership_dues FROM canonical_by_ein_year c
              LEFT JOIN core_hot h ON h.filing_id = c.filing_id
              WHERE c.ein = '012345678' AND c.tax_year IN (2023, 2024)
              ORDER BY c.tax_year DESC LIMIT 2"""


@pytest.fixture
def generate(monkeypatch, tmp_path):
    path = tmp_path / "generated.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE canonical_by_ein_year(ein TEXT, filing_id TEXT, tax_year INTEGER);
            INSERT INTO canonical_by_ein_year VALUES ('012345678','a',2024), ('012345678','b',2023);
            CREATE TABLE core_hot(filing_id TEXT, membership_dues NUMERIC);
            INSERT INTO core_hot VALUES ('a',NULL),('b',0);
            CREATE TABLE officers(filing_id TEXT, person_name TEXT, comp_from_org NUMERIC, is_officer TEXT);
            INSERT INTO officers VALUES ('a','Director',112000,NULL), ('a','Officer',98712,' x '),
                                        ('a','Other Officer',64000,'1'), ('b','Past Officer',137000,'X');
        """)
    monkeypatch.setattr(common, "DB_PATH", path)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    monkeypatch.setattr(runs, "_RUNS", OrderedDict())

    def request(question, *responses, **form):
        calls = []
        replies = iter(responses)

        def chat(endpoints, model, options, messages):
            calls.append(messages[-1]["content"])
            return next(replies)

        monkeypatch.setattr(ask._ask_model, "chat", chat)
        result = ask._run(dict(sql_mode="generate", model="fixture", question=question, **form))
        assert len(calls) == len(responses)
        cached = {"run_id": result.token}
        assert ask.export_headers(cached) == result.answer.headers
        assert list(ask.export_rows(cached)) == result.answer.rows
        return result, calls

    return request


def test_repair_keeps_numeric_limit_in_statement_and_preserves_missing_dues(generate):
    invalid = DUES_SQL.replace("LIMIT", ";\nLIMIT")
    assert not ask._validate_sql(invalid)[0]
    result, calls = generate(DUES, invalid, DUES_SQL)
    for prompt in calls:
        assert "012345678" in prompt and "01-2345678" not in prompt
        assert "Keep missing amounts NULL" in prompt
        assert "Do not output semicolons" in prompt
        assert prompt.endswith("End with LIMIT and the row count only.")
    assert "Multiple SQL statements" in calls[1]
    assert result.answer.rows == [(2024, None), (2023, 0)]
    assert result.sql == DUES_SQL


@pytest.mark.parametrize("bad", [
    DUES_SQL.replace("LIMIT", "; LIMIT"),
    DUES_SQL + "; SELECT ein FROM returns LIMIT 1",
    DUES_SQL.replace("h.membership_dues", "COALESCE(h.membership_dues, 0)"),
])
def test_bad_repair_does_not_create_results(generate, bad):
    with pytest.raises(ValueError, match="SQL did not pass"):
        generate(DUES, bad, bad)
    assert not runs._RUNS


def test_officer_only_ranking_repaired_before_export(generate):
    wrong = BASE + ORDER
    fixed = BASE + " AND " + ask._OFFICER_FILTER + ORDER
    assert ask._run_sql_preview(wrong)[1] == [("Director", 112000)]
    result, calls = generate(OFFICER, wrong, fixed)
    assert all(ask._OFFICER_FILTER in prompt and "filer-only ranking" in prompt for prompt in calls)
    assert "Filter the officers table" in calls[1]
    assert result.answer.rows == [("Officer", 98712)]
    assert result.answer.headers == ["person_name", "comp_from_org"]


@pytest.mark.parametrize("wrong", [
    BASE.replace("officers o", "highest_comp_employees o") + ORDER,
    BASE + ORDER,
    BASE + " AND (o.is_officer = 'X' OR o.is_director = 'X')" + ORDER,
    BASE + " AND (o.is_director = 'X' OR o.is_officer = 'X')" + ORDER,
    BASE + " AND (o.is_officer = 'X' OR o.is_officer IS NULL)" + ORDER,
    BASE + " AND (o.is_officer = 'X' OR o.comp_from_org > 0)" + ORDER,
    BASE + " AND (o.is_officer = 'X') IS NOT TRUE" + ORDER,
    BASE + " AND o.is_officer IS NULL" + ORDER,
    BASE + " AND o.is_officer = 0" + ORDER,
    BASE + " AND o.is_officer = 1" + ORDER,
    BASE + " AND o.is_officer <> 'X'" + ORDER,
    BASE + " AND NOT o.is_officer = 'X'" + ORDER,
    BASE + " AND o.is_officer IN ('X','0')" + ORDER,
    BASE + " AND o.title_txt LIKE '%Officer%'" + ORDER,
    BASE.replace("SELECT", "SELECT o.is_officer,") + ORDER,
    BASE + " /* is_officer */" + ORDER,
    BASE + " AND 'is_officer' <> ''" + ORDER,
    BASE + " ORDER BY o.is_officer, o.comp_from_org LIMIT 1",
])
def test_missing_officer_predicate_is_rejected(generate, wrong):
    with pytest.raises(ValueError, match="officer flag"):
        generate(OFFICER, wrong, wrong)
    assert not runs._RUNS


def test_role_hint_respects_related_compensation_and_other_roles():
    for subject in ("directors", "officers and directors", "former officers", "chief executive officer"):
        assert ask._OFFICER_FILTER not in ask._build_prompt("", f"Highest paid {subject}")[-1]["content"]
    prompt = ask._build_prompt("", "List officers paid by the filer and its related organizations")[-1]["content"]
    assert ask._OFFICER_FILTER in prompt and "filer-only ranking" not in prompt


def test_officer_role_and_annual_scope_are_distinct():
    role = " AND o.is_officer = 'X'"
    ask._check_generated(OFFICER, BASE + role + ORDER)
    ask._check_generated(OFFICER, BASE + role + " AND o.person_name <> 'OR'" + ORDER)
    with pytest.raises(ValueError, match="canonical filing"):
        ask._check_generated(OFFICER, BASE.replace("canonical_by_ein_year", "returns") + role + ORDER)
    ask._check_generated("Compare original and amended officer pay for 2024",
                         BASE.replace("canonical_by_ein_year", "returns") + role + ORDER)


@pytest.mark.parametrize("question,reason", [
    ("What will revenue be next year?", "Forecasts"),
    ("Estimate projected revenue for 01-2345678 in 2030.", "Forecasts"),
    ("Which payments to 12-3456789 still await payee review?", "Research"),
    ("Which grants from 12-3456789 need recipient review?", "Research"),
])
def test_generated_sql_cannot_bypass_research_scope(generate, question, reason):
    # Passing no mock replies also verifies the rejection happens before inference.
    with pytest.raises(ValueError, match=reason):
        generate(question)
    assert not runs._RUNS
