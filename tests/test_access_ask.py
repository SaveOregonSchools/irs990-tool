"""Exercise the actual inference boundary with hostile inputs and a recording transport."""
from contextlib import closing
import json
import re
import sqlite3

import pytest
from werkzeug.datastructures import MultiDict

import app
import common
from queries import _ask_model as model, _ask_runs as runs, ask_database as ask

SQL = "SELECT ein FROM returns ORDER BY ein LIMIT 1"
MANUAL = {"sql_mode": "manual", "manual_sql": SQL}
GENERATE = {"question": "Show a return", "sql_mode": "generate"}


@pytest.fixture
def users(protected):
    def login(name="alice"):
        client = protected.browser(name)
        csrf = client.csrf()
        def post(data, path="/query/ask_database"):
            response = client.post(path, data={"qkey": "ask_database", "csrf_token": csrf, **data}, buffered=True)
            if response.status_code == 303:
                assert response.location.startswith("/irs990/query/ask_database/results/")
                return client.get(response.location.removeprefix("/irs990"))
            return response
        return client, csrf, post
    return login


class Recorder:
    def __init__(self):
        self.calls = []
        self.answers = []
        self.digest = model.USER_DIGEST
        self.fault = 0

    def connection(self, host, port, **kwargs):
        self.calls.append((host, port))
        return self

    def request(self, method, path, body, headers):
        self.calls.append((method, path, json.loads(body) if body else None))

    def getresponse(self):
        self.status = self.fault or 200
        return self

    def read(self, limit):
        if self.calls[-1][0] == "GET":
            return json.dumps({"models": [{"name": model.USER_MODEL, "digest": self.digest,
                                          "details": {"format": "gguf"}}]}).encode()
        return json.dumps({"message": {"content": self.answers.pop(0)}}).encode()

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


@pytest.fixture
def wire(tmp_path, monkeypatch):
    path = tmp_path / "research.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE returns(ein TEXT, filing_id TEXT, tax_year INTEGER, org_name TEXT, private TEXT);
            INSERT INTO returns VALUES('272581852','a',2023,'A','protected'),('237315673','b',2024,'B','other');
            ALTER TABLE returns ADD COLUMN website TEXT;
            CREATE VIEW canonical_by_ein_year AS SELECT filing_id,ein,tax_year FROM returns;
            CREATE TABLE core_hot(filing_id TEXT,employees_count INTEGER,volunteers_count INTEGER,
                                  mission_desc TEXT,investment_income INTEGER,membership_dues INTEGER,
                                  program_service_revenue INTEGER);
            INSERT INTO core_hot VALUES('a',1,5,'test',0,0,0);
            CREATE TABLE irs990_root(filing_id TEXT,website_address_txt TEXT);
            CREATE TABLE irs990_ez_root(filing_id TEXT,website_address_txt TEXT);
            CREATE TABLE irs990_pf_root(filing_id TEXT,website_address_txt TEXT);
        """)
    monkeypatch.setattr(common, "DB_PATH", path)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"ask_database": ask})
    monkeypatch.setattr(ask, "OLLAMA_MODEL", "hosted:cloud")
    monkeypatch.setattr(ask, "OLLAMA_ENDPOINTS", ["https://paid.invalid/api/chat", "https://fallback.invalid"])
    monkeypatch.setenv("OLLAMA_NUM_PREDICT", "90000")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid")
    recorder = Recorder()
    monkeypatch.setattr(model.http.client, "HTTPConnection", recorder.connection)
    def forbidden(*args, **kwargs):
        recorder.calls.append("unauthorized")
        raise OSError("Unexpected operator transport")
    monkeypatch.setattr(model.urllib.request, "urlopen", forbidden)
    return recorder


def run_id(response):
    assert response.status_code == 200
    match = re.search(r'name="run_id" value="([^"]+)"', response.text)
    return match[1] if match else None


def test_forged_settings_rejected_before_even_local_lookup(users, wire):
    client, csrf, post = users()
    base = {"csrf_token": csrf, "qkey": "ask_database", **GENERATE}
    for field in ("model", "MODEL", "model[]", "llm", "api_key", "endpoint", "url", "provider", "base_url",
                  "ollama_model", "OLLAMA_ENDPOINTS", "query_complexity", "complexity", "temperature",
                  "options[num_ctx]", "num_predict", "num_ctx", "max_tokens", "timeout", "role", "is_admin",
                  "settings", "saved_form", "fallback", "api_base", "openai_model", "prompt_template"):
        assert post({**GENERATE, field: "override"}).status_code == 403
    for path in ("/query/ask_database", "/run", "/export", "/export_pdf", "/download_filings",
                 "/ask/status", "/select"):
        assert client.post(path, data={**base, "provider": "OpenAI"}).status_code == 403
        assert client.post(path, data=MultiDict([*base.items(), ("model", ""), ("model", "override")])).status_code == 400
        assert client.post(path, data=MultiDict([*base.items(), ("qkey", "different")])).status_code == 400
        assert client.post(path + "?model=override", data=base).status_code == 400
        assert client.post(path, json=base).status_code == 415
    assert client.get("/query/ask_database?model=x").status_code == 403
    assert client.get("/query/ask_database?provider=openai").status_code == 403
    assert post({**GENERATE, "qkey": "olms_import_audit"}).status_code == 403
    assert wire.calls == []


def test_dropped_context_cannot_enter_operator_transport(users, wire):
    with pytest.raises(ValueError, match="authenticated"):
        model.chat(ask.OLLAMA_ENDPOINTS, ask.OLLAMA_MODEL, model.user_options(), [])
    client, _, _ = users()
    with client.application.test_request_context("/run"):
        with pytest.raises(ValueError, match="active session"):
            runs.owner()
        with pytest.raises(ValueError, match="terminal"):
            with model.offline_benchmark():
                pytest.fail("benchmark entered during a request")
    assert wire.calls == []
    with model.offline_benchmark(), pytest.raises(ValueError, match="Ollama"):
        model.chat(["https://benchmark.invalid"], "fixture", model.user_options(), [])
    assert wire.calls == ["unauthorized"]  # only the explicit offline benchmark used the mock


def test_paid_operator_settings_cannot_cross_into_research_sql_or_repair(users, wire):
    owner, _, admin = users("owner")
    assert 'name="model"' in owner.get("/query/ask_database").text
    # Simulate selecting a cloud tag with the operator endpoint set to a recording stub.
    admin({**GENERATE, "model": "expensive:cloud"})
    assert wire.calls == ["unauthorized", "unauthorized"]
    wire.calls.clear()
    client, csrf, post = users()
    assert "hosted:cloud" not in client.get("/query/ask_database").text
    wire.answers = ['{"topic":"clarify"}', "DELETE FROM returns", SQL]
    post({"question": "Please illuminate this puzzle for 27-2581852"})
    done = post(GENERATE, "/run")
    assert run_id(done) and "revised statement" in done.text
    assert len(wire.calls) == 12 and not wire.answers
    for offset in (0, 4, 8):
        host, info, destination, sent = wire.calls[offset:offset+4]
        assert host == destination == ("127.0.0.1", 11434)
        assert info == ("GET", "/api/tags", None)
        assert sent[:2] == ("POST", "/api/chat")
        assert sent[2]["model"] == "qwen3.5:9b"
        assert sent[2]["options"] == {"temperature": 0, "num_ctx": 8192, "num_predict": 80 if not offset else 1000}
    assert "Correct this failed query" in str(wire.calls[-1][2]["messages"])


def test_local_failure_redirect_retag_and_no_fallback(users, wire):
    _, _, post = users()
    for status in (302, 503, 0):
        wire.calls.clear()
        wire.fault, wire.digest = status, "retagged"
        result = post(GENERATE)
        assert model.UNAVAILABLE in result.text and not run_id(result)
        assert wire.calls == [("127.0.0.1", 11434), ("GET", "/api/tags", None)]
        assert run_id(post(MANUAL))
        assert len(wire.calls) == 2
    wire.calls.clear()
    wire.digest, wire.answers = model.USER_DIGEST, [""]
    assert model.UNAVAILABLE in post(GENERATE).text
    assert len(wire.calls) == 4 and "unauthorized" not in wire.calls


def test_own_result_history_status_cancel_only(users, wire):
    client, csrf, post = users()
    answer = post({"question": "How many volunteers did EIN 27-2581852 report in 2023?"})
    token = run_id(answer)
    assert token and "272581852" in answer.text
    def status(browser, nonce, cancel):
        return browser.post("/ask/status", data=dict(csrf_token=nonce, job="same", cancel=cancel)).json
    actor = client.actor
    ident = ((actor.user_id, actor.session_id, actor.role), "same")
    job = runs.Job(float("inf"))
    runs._JOBS[ident] = job
    try:
        for name in ("bob", "owner", "alice"):
            stranger, nonce, other = users(name)
            assert other({"run_id": token}, "/export").status_code == 409
            assert not run_id(other({"context": token, "continue": "1", "question": "What about 2024?"}))
            assert token not in stranger.get("/query/ask_database?context=" + token).text
            assert status(stranger, nonce, "1") == {"running": False}
            assert not job.cancelled.is_set()
        assert status(client, csrf, "0")["running"]
        assert status(client, csrf, "1")["running"] and job.cancelled.is_set()
    finally:
        runs._JOBS.pop(ident, None)
    assert post({"run_id": token}, "/export").status_code == 200
    assert run_id(post({"context": token, "continue": "1", "question": "What about 2023?"}))
    client.login("alice")
    assert post({"run_id": token}, "/export").status_code == 403
    assert client.post("/export", data=dict(qkey="ask_database", csrf_token=client.csrf(),
                                            run_id=token)).status_code == 409
    assert wire.calls == []


@pytest.mark.parametrize("during", ["tags", "chat", "operator"])
def test_model_revocation_stops_prompt_or_discards_reply(users, wire, monkeypatch, during):
    client, _, post = users("owner" if during == "operator" else "alice")
    before = set(runs._RUNS)
    original = wire.read
    wire.answers = [SQL]

    def read(limit):
        result = original(limit)
        if wire.calls[-1][1] == "/api/" + during:
            client.revoke()
        return result

    def operator(*args, **kwargs):
        wire.calls.append("operator")
        client.revoke()
        raise OSError

    monkeypatch.setattr(wire, "read", read)
    monkeypatch.setattr(model.urllib.request, "urlopen", operator)
    result = post(GENERATE)
    assert result.status_code == 403 and set(runs._RUNS) == before
    if during == "operator":
        assert wire.calls == ["operator"]
    else:
        assert len(wire.calls) == (2 if during == "tags" else 4)


def test_both_roles_sql_gates_and_separate_store(users, wire):
    for name in ("owner", "alice"):
        _, _, post = users(name)
        for sql in ("SELECT ein FROM returns", "SELECT * FROM identities LIMIT 1",
                    "SELECT private FROM returns LIMIT 1", "SELECT ein FROM returns LIMIT ?",
                    "DELETE FROM returns LIMIT 1", "ATTACH DATABASE 'x' AS test",
                    "SELECT ein FROM returns; DROP TABLE returns; -- LIMIT 1"):
            assert not run_id(post({"manual_sql": sql, "sql_mode": "manual"}))
        assert run_id(post(MANUAL))
        assert run_id(post({"sql_mode": "manual", "manual_sql":
                            "WITH f AS (SELECT ein FROM returns) SELECT ein FROM f LIMIT 1"}))
    assert wire.calls == []
