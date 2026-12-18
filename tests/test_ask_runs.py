"""Exercise real HTTP forms, user isolation, validation and snapshot semantics."""
from collections import OrderedDict
from contextlib import closing
import csv
import io
import re
import sqlite3

import pytest

import app
import common
from queries import _ask_runs as runs, ask_database as ask

FIRST = "SELECT ein FROM returns ORDER BY ein LIMIT 1"
LAST = "SELECT ein FROM returns ORDER BY ein DESC LIMIT 1"


@pytest.fixture
def client(tmp_path, monkeypatch, signed_in_admin):
    path = tmp_path / "fixture.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE returns(ein TEXT, filing_id TEXT, org_name TEXT, tax_year INTEGER,
                                 website TEXT, extra TEXT);
            INSERT INTO returns VALUES ('012345678','f','Museum',2022,NULL,'unused'),
                                       ('912345678','x','School',2023,NULL,'unused');
            CREATE VIEW canonical_by_ein_year AS SELECT ein,filing_id,tax_year FROM returns;
            CREATE TABLE irs990_root(filing_id TEXT, website_address_txt TEXT);
            CREATE TABLE irs990_ez_root(filing_id TEXT, website_address_txt TEXT);
            CREATE TABLE irs990_pf_root(filing_id TEXT, website_address_txt TEXT);
            INSERT INTO irs990_root VALUES ('f','museum.example');
            CREATE TABLE core_hot(filing_id TEXT,employees_count INTEGER,volunteers_count INTEGER,
                                  mission_desc TEXT,investment_income INTEGER,membership_dues INTEGER,
                                  program_service_revenue INTEGER);
            INSERT INTO core_hot VALUES ('f', 0, NULL, 'A <museum>', NULL, 0, 100);
        """)
    monkeypatch.setattr(common, "DB_PATH", path)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    monkeypatch.setattr(common, "OLMS_DB_PATH", tmp_path / "no-olms")
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"ask_database": ask})
    monkeypatch.setattr(runs, "_RUNS", OrderedDict())
    monkeypatch.setattr(ask, "OLLAMA_MODEL", "fixture")
    monkeypatch.setattr(ask, "OLLAMA_ENDPOINTS", [])
    return app.app.test_client()


def post(client, **data):
    r = client.post("/query/ask_database", data=data, environ_overrides={"SCRIPT_NAME": "/lab"})
    assert r.status_code == 200
    tokens = re.findall(r'name="run_id" value="([^"]+)"', r.text)
    return r.text, tokens[0] if tokens else ""


def export(client, token):
    return client.post("/export", data={"qkey": "ask_database", "run_id": token}, buffered=True)


def test_different_tabs_and_browsers_never_regenerate(client, monkeypatch):
    answers = iter([FIRST, LAST])
    monkeypatch.setattr(ask, "_call_ollama", lambda *a: ("ok", next(answers)))
    params = dict(sql_mode="generate", question="Example")
    body, one = post(client, **params)
    _, two = post(client, **params)
    assert one and two and one != two
    assert '/lab/export' in body and '/lab/ask/status' in body
    assert export(client, two).data == b"ein\r\n912345678\r\n"
    assert export(client, one).data == b"ein\r\n012345678\r\n"
    assert export(app.app.test_client(), one).status_code == 409
    assert export(client, "").status_code == 409
    runs._RUNS.clear()
    assert export(client, two).status_code == 409


def test_empty_header_only_and_no_error_export(client):
    body, token = post(client, sql_mode="manual", manual_sql="SELECT ein, tax_year FROM returns WHERE 0 LIMIT 20")
    assert "No matching records" in body
    assert export(client, token).data == b"ein,tax_year\r\n"
    body, token = post(client, sql_mode="manual", manual_sql="SELECT ein FROM returns")
    assert not token and "LIMIT" in body and "Export CSV" not in body


def test_advanced_preview_and_complete_stable_csv(client, monkeypatch):
    body, token = post(client, sql_mode="manual", manual_sql=FIRST.replace("LIMIT 1", "LIMIT 2"), _limit="1")
    assert "1 of 2 rows" in body and "Limited results" in body
    assert export(client, token).data == b"ein\r\n012345678\r\n912345678\r\n"
    monkeypatch.setattr(runs, "release", lambda: ("different release",))
    assert export(client, token).status_code == 409


def test_draft_is_checked_never_exported(client, monkeypatch):
    monkeypatch.setattr(ask, "_call_ollama", lambda *a: ("ok", "Incomplete"))
    body, token = post(client, question="Example", generate_only="1")
    assert "validation" in body and not token
    body, token = post(client, sql_mode="manual", manual_sql=FIRST, generate_only="1")
    assert "Validated SQL draft" in body and not token
    with pytest.raises(sqlite3.DatabaseError):
        ask._run_sql_preview("SELECT extra FROM returns LIMIT 2", explain=True)


def test_repair_is_validated_and_captured_once(client, monkeypatch):
    monkeypatch.setattr(ask, "_call_ollama", lambda *a: ("ok", "Incomplete"))
    monkeypatch.setattr(ask, "_repair_sql_with_ollama", lambda *a: ("ok", FIRST))
    body, token = post(client, question="Example", sql_mode="generate")
    assert "revised statement" in body and export(client, token).data == b"ein\r\n012345678\r\n"
    monkeypatch.setattr(ask, "_repair_sql_with_ollama", lambda *a: ("ok", "SELECT ein FROM returns"))
    assert not post(client, question="Example", sql_mode="generate")[1]


def test_sql_caps_ctes_and_requested_identity(client):
    sql = ("WITH recent AS (SELECT filing_id FROM returns WHERE ein='012345678' LIMIT 1) "
           "SELECT c.ein FROM recent JOIN canonical_by_ein_year c ON c.filing_id=recent.filing_id")
    assert not ask._validate_sql(sql)[0]
    assert not ask._validate_sql(sql + " LIMIT 10001")[0]
    assert ask._run_sql_preview(sql + " LIMIT 10")[1] == [("012345678",)]
    with pytest.raises(ValueError):
        ask._check_generated("EIN 01-2345678", LAST)
    with pytest.raises(ValueError):
        ask._check_generated("volunteers", "SELECT COALESCE(h.volunteers_count,0) FROM core_hot h LIMIT 5")


def test_profile_preserves_blank_and_zero_and_handles_followup(client):
    body, token = post(client, question="How many volunteers did EIN 01-2345678 report in 2022?")
    assert token and "A &lt;museum&gt;" in body and "A <museum>" not in body
    parsed = list(csv.DictReader(io.StringIO(export(client, token).text)))
    assert parsed[0]["employees_count"] == "0" and parsed[0]["volunteers_count"] == ""
    assert parsed[0]["ein"] == "012345678"
    assert parsed[0]["website"] == "museum.example"
    assert re.findall(r'data-field="([^"]+)"', body) == list(parsed[0])
    body, second = post(client, context=token, question="What about 2023?", **{"continue": "1"})
    assert "No matching records" in body and second
    runs._RUNS.clear()
    assert not post(client, context=token, question="What about 2023?", **{"continue": "1"})[1]


def test_cancel_and_deadline_are_request_local(client, monkeypatch):
    with runs.running("a"):
        assert runs.job_status({"job": "other", "cancel": "1"}) == {"running": False}
        runs.check()
        runs.job_status({"job": "a", "cancel": "1"})
        with pytest.raises(ValueError, match="cancelled"):
            runs.check()
    with runs.running("b") as job:
        job.deadline = 0
        with pytest.raises(ValueError, match="Time limit"):
            runs.check()
    assert common.read_interrupt.get() is None
    assert post(client, sql_mode="manual", manual_sql=FIRST)[1]


def test_refusal_for_missing_source_does_not_trigger_sql(client, monkeypatch):
    monkeypatch.setattr(ask, "_call_ollama", lambda *a: pytest.fail("Unexpected SQL generation"))
    body, token = post(client, question="Which grants received by 012345678 are pending?")
    assert not token and "unavailable" in body.lower()
    body, token = post(client, question="Federal audit findings for 012345678", sql_mode="generate")
    assert not token and "specialized source" in body
