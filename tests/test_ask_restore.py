"""Ask history displays the original run without asking the model or executing SQL."""
from collections import OrderedDict
import re

import pytest

import app
from access.policy import Standalone
from queries import _ask_runs as runs, _ask_ui, ask_database as ask, people_lookup
from queries._ask_types import Answer


@pytest.fixture(autouse=True)
def snapshots(monkeypatch):
    monkeypatch.setattr(runs, "_RUNS", OrderedDict())
    monkeypatch.setattr(runs, "release", lambda: ("fixture",))


def test_restore_preserves_original_sql_preview_and_full_export(monkeypatch):
    sql = "SELECT ein FROM returns LIMIT 2"
    evidence = [("000000001",), ("000000002",)]
    monkeypatch.setattr(ask, "_call_ollama", lambda *args: ("ok", sql))
    monkeypatch.setattr(ask, "_run_sql_preview", lambda *args, **kw: (["ein"], evidence))
    form = dict(question="Show returns", sql_mode="generate", _limit="1")
    headers, rows = ask.run(form)
    assert rows == [(sql, "000000001")]
    token = form["run_id"]
    monkeypatch.setattr(ask, "_run", lambda *args: pytest.fail("Reran the original question"))
    for _ in range(2):
        restored_headers, restored = ask.restore(form)
        assert headers == restored_headers and rows == restored
        assert restored.report == rows.report
        assert "Model-generated SQL" in ask.render_results(form, restored_headers, restored)
        assert list(ask.export_rows(form)) == evidence
        assert list(runs._RUNS) == [token]


def test_restore_preserves_follow_up_and_isolates_mutations():
    answer = Answer("Summary", ["ein"], [("000000001",)], "Source", ["Note"], True,
                    "ngo_core_data_lookup", ["000000001"])
    result = runs.Result(answer, {"topic": "ranking", "eins": []},
                         history=("First", "Second"), elapsed=1.5)
    runs.freeze(result, runs.release())
    form = {"run_id": result.token}
    headers, rows = ask.restore(form)
    assert form["context"] == result.token
    assert rows.report == result
    rendered = ask.render_results(form, headers, rows)
    for text in ("First", "Second", "Summary", "Note", "Source", "1.50 s", "Limited results",
                 "Open Core Data", "Audit findings"):
        assert text in rendered
    rows.report.answer.rows.clear()
    rows.report.answer.notes.clear()
    rows.report.plan["eins"].append("000000002")
    assert ask.restore(form)[1].report == result
    assert runs.lookup(result.token)[2]["cohort"] == ["000000001"]


def test_restore_checks_owner_age_release_and_size(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(runs, "monotonic", lambda: clock[0])
    owner = ("alice", "first", "User")
    monkeypatch.setattr(runs, "owner", lambda: owner)
    result = runs.Result(Answer("Summary", ["ein"], [], "Source"), {})
    runs.freeze(result, runs.release())
    form = {"run_id": result.token}
    for other in (("bob", "first", "User"), ("alice", "second", "User"), ("alice", "first", "Admin")):
        monkeypatch.setattr(runs, "owner", lambda: other)
        with pytest.raises(ValueError, match="expired"):
            ask.restore(form)
    monkeypatch.setattr(runs, "owner", lambda: owner)
    with monkeypatch.context() as m:
        m.setattr(runs, "release", lambda: ("different",))
        with pytest.raises(ValueError, match="expired"):
            ask.restore(form)
    clock[0] += runs.TTL - 1
    assert ask.restore(form)[1].report == result
    clock[0] += 1
    with pytest.raises(ValueError, match="expired"):
        ask.restore(form)
    monkeypatch.setattr(runs, "MAX_BYTES", 1024)
    result.answer.notes = ["x" * 2048]
    with pytest.raises(ValueError, match="too large"):
        runs.freeze(result, runs.release())


@pytest.mark.parametrize("module", ["people_lookup_v2", "ngo_core_data_lookup"])
def test_direct_render_omits_private_prefill(module):
    answer = Answer("Summary", ["person"], [("Example",)], "Source", module=module)
    result = runs.Result(answer, {"topic": "people", "person": "Example"}, token="test")
    headers, rows = ask._preview({}, result)
    link = re.search(r'<a href="([^"]+)">Open ', ask.render_results({}, headers, rows))[1]
    assert "person_name" not in link and "Example" not in link


@pytest.mark.parametrize("login", ["standalone", "alice", "owner"])
def test_people_links_keep_names_out_of_urls(protected, monkeypatch, login):
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"ask_database": ask, "people_lookup_v2": people_lookup})
    monkeypatch.setattr(_ask_ui, "capability_status", lambda: {})
    if login == "standalone":
        site = app.create_app(access=Standalone())
        browser, stranger = site.test_client(), site.test_client()
        mount = ""
        assert browser.get("/query/ask_database").status_code == 200
        with browser.session_transaction() as state:
            csrf = state["csrf"]
    else:
        browser, stranger = protected.browser(login), protected.browser(login)
        mount, csrf = "/irs990", browser.csrf()
    name = "Example Investigator"
    plan = dict(person=name, topic="people", state="OR", start=2020, end=2022)
    result = runs.Result(Answer("Summary", ["person"], [(name,)], "Source", module="people_lookup_v2"),
                         plan, history=(name,))
    monkeypatch.setattr(ask, "_research", lambda *args: result)
    posted = browser.post("/query/ask_database", data={"question": name, "csrf_token": csrf},
                          follow_redirects=False)
    assert posted.status_code == 303 and posted.location.startswith(mount + "/query/ask_database/results/")
    assert "?" not in posted.location and result.token not in posted.location
    path = posted.location.removeprefix(mount)
    monkeypatch.setattr(ask, "_run", lambda *args: pytest.fail("Replayed the model request"))
    for _ in range(2):
        response = browser.get(path)
        assert response.status_code == 200 and name in response.text
        link = re.search(r'<a href="([^"]+)">Open People Lookup', response.text)[1]
        assert link.startswith(mount + "/query/people_lookup_v2/prefill/")
        assert "?" not in link and "Example" not in link and "Investigator" not in link
        prefill = link.removeprefix(mount)
        fields = browser.get(prefill)
        assert fields.status_code == 200 and f'name="person_name" value="{name}"' in fields.text
        assert 'name="min_year" value="2020"' in fields.text
        for private in (path, prefill):
            denied = stranger.get(private)
            assert denied.status_code == 410 and name not in denied.text
    runs._RUNS.clear()
    assert browser.get(path).status_code == 410
