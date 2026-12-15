"""Deterministic regression checks for the opt-in local model benchmark."""
from contextlib import closing
import json
import sqlite3

import pytest

import ask_benchmark as bench
import ask_sql_benchmark as answers
from queries import ask_database as ask
from queries._ask_plan import infer_topic


def test_classifier_uses_role_examples_and_still_rejects_extra_model_fields():
    def infer(system, question):
        assert 'to ORGANIZATION awaiting confirmation?\' -> {"topic":"received"}' in system
        assert 'from ORGANIZATION awaiting confirmation?\' -> {"topic":"paid"}' in system
        assert "projecting future results" in system
        return json.dumps({"topic": "received", "eins": ["123456789"]})

    with pytest.raises(ValueError, match="unsupported plan"):
        infer_topic("Who funded this organization?", infer)


def test_benchmark_exercises_approved_sql_on_disposable_rows(monkeypatch):
    with closing(answers.fixture()) as db:
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM returns")

    original = ask.connect_ro
    sql = """SELECT c.tax_year, h.membership_dues FROM canonical_by_ein_year c
             JOIN core_hot h ON h.filing_id=c.filing_id
             WHERE c.ein='012345678' AND c.tax_year IN (2023,2024)
             ORDER BY c.tax_year DESC LIMIT 2"""
    monkeypatch.setattr(ask, "_call_ollama", lambda *args: ("ok", sql))
    case = answers.SQL_CASES[6]
    assert answers.benchmark_sql("fixture", [case])
    assert ask.connect_ro is original
    # Valid statements can still select the wrong period or confuse zero and missing.
    good = sql
    sql = sql.split(" ORDER BY")[0] + f" LIMIT {case.limit}"
    assert not answers.benchmark_sql("fixture", [case])
    sql = good.replace("DESC", "ASC")
    assert not answers.benchmark_sql("fixture", [case])
    sql = sql.replace("ASC", "DESC").replace("h.membership_dues", "0 AS membership_dues")
    assert not answers.benchmark_sql("fixture", [case])


@pytest.mark.parametrize("case,sql", [
    (answers.SQL_CASES[9], """SELECT c.ein,h.total_revenue FROM canonical_by_ein_year c JOIN
        filer_names r ON c.filing_id=r.filing_id JOIN core_hot h ON h.filing_id=c.filing_id
        WHERE r.state='OR' AND c.tax_year=2024 ORDER BY h.total_revenue DESC LIMIT 2"""),
    (answers.SQL_CASES[10], f"""SELECT o.person_name, o.comp_from_org FROM canonical_by_ein_year c
        JOIN officers o ON c.filing_id=o.filing_id WHERE c.ein='123456789' AND c.tax_year=2024
        AND {ask._OFFICER_FILTER} ORDER BY o.comp_from_org DESC LIMIT 1"""),
    (answers.SQL_CASES[11], """SELECT v.contractor_name,v.compensation_amt FROM canonical_by_ein_year c
        JOIN vw_contractors v ON c.filing_id=v.filing_id WHERE c.ein='123456789' AND c.tax_year=2024
        ORDER BY v.compensation_amt DESC LIMIT 2"""),
])
def test_ranking_answers_exclude_superseded_filings(monkeypatch, case, sql):
    monkeypatch.setattr(ask, "_call_ollama", lambda *args: ("ok", sql))
    assert answers.benchmark_sql("fixture", [case])
    good = sql
    sql = sql.split(" ORDER BY")[0] + f" LIMIT {case.limit}"
    assert not answers.benchmark_sql("fixture", [case])
    sql = good.replace("DESC", "ASC")
    assert not answers.benchmark_sql("fixture", [case])


ENDPOINT = "http://localhost:11434/api/chat"
MODEL = {"name": "example:1b", "digest": "fixture"}


def test_unload_and_verify_even_on_failure(monkeypatch):
    calls = []
    residents = iter([[], [MODEL], [MODEL], []])

    def api(base, method, payload=None):
        calls.append(method)
        if method == "generate":
            assert payload == {"model": MODEL["name"], "stream": False, "keep_alive": 0}
            return {"done": True}
        return {"models": [MODEL] if method == "tags" else next(residents)}

    monkeypatch.setattr(bench, "_api", api)
    monkeypatch.setattr(bench.time, "sleep", lambda x: None)
    with pytest.raises(ValueError, match="simulated"):
        with bench.model_session(ENDPOINT, MODEL["name"]):
            raise ValueError("simulated failure")
    assert calls == ["tags", "ps", "ps", "generate", "ps", "ps"]


def test_benchmark_will_not_start_or_evict_a_busy_server(monkeypatch):
    def api(base, method, payload=None):
        assert method in ("tags", "ps")
        return {"models": [MODEL]}

    monkeypatch.setattr(bench, "_api", api)
    with pytest.raises(RuntimeError, match="in use"):
        with bench.model_session(ENDPOINT, MODEL["name"]):
            pytest.fail("Busy server")
    with pytest.raises(ValueError, match="installed"):
        with bench.model_session(ENDPOINT, "missing:2b"):
            pytest.fail("Missing model")
