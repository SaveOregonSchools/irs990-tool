"""Form history must never re-submit a command or disclose another login's work."""
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

import app
import common
import navigation
from access.policy import Standalone
from queries import _ask_runs, nonprofit_deep_dive
from research_access import RESEARCH


@pytest.fixture(params=("standalone", "alice", "owner"))
def browser(request, protected, monkeypatch):
    monkeypatch.setattr(_ask_runs, "release", lambda: ("version",))
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    if request.param == "standalone":
        site = app.create_app(access=Standalone())
        client = site.test_client()
        prefix = ""
        client.get("/")
        with client.session_transaction() as state:
            state["csrf"] = csrf = "fixture"
        other = site.test_client
    else:
        client = protected.browser(request.param)
        prefix, csrf = "/irs990", client.csrf()
        other = lambda: protected.browser(request.param)

    def submit(key, route=None, **fields):
        path = "/query/" + key
        r = client.post(route or path, data=dict(fields, qkey=key, csrf_token=csrf))
        assert r.status_code == 303 and r.location.startswith(prefix + path + "/results")
        assert "csrf_token" not in r.location and csrf not in r.location
        assert "no-store" in r.headers["Cache-Control"]
        return r.location.removeprefix(prefix)

    return SimpleNamespace(client=client, submit=submit, prefix=prefix, other=other, csrf=csrf)


def mock_modules(monkeypatch):
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    calls = []

    def run(form):
        calls.append(form.copy())
        return ["name"], [("Rendered evidence",)]

    plugin = SimpleNamespace(META={"name": "Fixture"}, run=run, render_fields=lambda form: "")
    monkeypatch.setattr(app, "REGISTRY", {key: plugin for key in RESEARCH})
    return calls


def test_deep_dive_history_and_bookmark(browser, monkeypatch):
    key = "nonprofit_deep_dive"
    monkeypatch.setattr(app, "REGISTRY", {key: nonprofit_deep_dive})
    calls = []

    def search(name):
        calls.append(name)
        return [{"ein": "272581852", "org_name": "AYCO"}]

    monkeypatch.setattr(nonprofit_deep_dive, "_search_orgs_by_name", search)
    c = browser.client
    # Prefill links from other modules still wait for explicit submission.
    assert c.get("/query/" + key + "?org_search=ayco").status_code == 200
    path = browser.submit(key, org_search="ayco", _action="search_org", ein="000000000")
    assert not calls and parse_qs(urlsplit(path).query)["org_search"] == ["ayco"]
    for client in (c, c, browser.other()):
        page = client.get(path)
        assert page.status_code == 200 and 'value="ayco"' in page.text
        assert f'href="{browser.prefix}/query/{key}/results?ein=272581852"' in page.text
        assert "no-store" in page.headers["Cache-Control"]
    assert calls == ["ayco"] * 3


def test_research_module_policy(browser, monkeypatch):
    calls = mock_modules(monkeypatch)
    assert set(RESEARCH) - navigation.LOCAL == {"ask_database", "federal_lobbying", "fraud_risk_dashboard"}
    for key in RESEARCH:
        calls.clear()
        path = browser.submit(key, route="/run", _limit="23")
        local = key in navigation.LOCAL
        assert len(calls) == (0 if local else 1)
        for _ in range(2):
            page = browser.client.get(path)
            assert page.status_code == 200 and "Rendered evidence" in page.text
            assert "no-store" in page.headers["Cache-Control"]
        assert calls == [{"qkey": key, "_limit": "23"}] * (2 if local else 1)


@pytest.mark.parametrize("key,fields", [
    ("people_lookup_v2", {"person_name": "Private Person"}),
    ("olms_vendors_paid", {"payee_name": "Private Vendor"}),
    ("ngo_grants_out", {"ein_list": "123456789\n987654321"}),
    ("ngo_ein_by_name", {"names": "Long " * 600}),
    ("fraud_risk_dashboard", {"ein": "930395590", "external_mode": "live"}),
    ("federal_lobbying", {"action": "load_filings", "selected_name": "Private Organization"}),
    ("ask_database", {"manual_sql": "SELECT ein FROM returns LIMIT 5", "sql_mode": "manual"}),
])
def test_private_results_and_live_checks(browser, monkeypatch, key, fields):
    calls = mock_modules(monkeypatch)
    path = browser.submit(key, **fields)
    assert "?" not in path and "/results/" in path
    assert browser.other().get(path).status_code == 410
    assert browser.client.get(path + "?_limit=100").status_code == 403
    assert browser.client.get(path.replace(key, "filings_by_eins")).status_code == 410
    for _ in range(2):
        r = browser.client.get(path)
        assert "Rendered evidence" in r.text
        assert ("if (event.persisted) location.reload()" in r.text) == bool(browser.prefix)
    assert len(calls) == (2 if key in navigation.LOCAL else 1)
    assert all(calls[0][k] == v for k, v in fields.items())
    monkeypatch.setattr(_ask_runs, "release", lambda: ("new release",))
    expired = browser.client.get(path)
    assert expired.status_code == 410 and "Rendered evidence" not in expired.text


def test_no_get_escape_or_unapproved_fields(browser, monkeypatch):
    calls = mock_modules(monkeypatch)
    client = browser.client
    for key, args in [
        ("ask_database", "question=hello"), ("people_lookup_v2", "person_name=X"),
        ("fraud_risk_dashboard", "external_mode=live"), ("federal_lobbying", "action=load_filings"),
        ("filings_by_eins", "model=untrusted"), ("filings_by_eins", "csrf_token=abcd"),
        ("filings_by_eins", "_limit=1&_limit=2"), ("filings_by_eins", "_limit=999999"),
        ("ngo_grants_in", "qkey=ask_database"), ("ngo_grants_in", "ein_list=%3Cscript%3E"),
    ]:
        assert client.get("/query/" + key + "/results?" + args).status_code in (400, 403)
    path = "/query/filings_by_eins"
    assert client.post(path, data={"ein_list": "123456789"}).status_code == 403
    assert client.post(path + "/results", data={"csrf_token": browser.csrf}).status_code == 405
    assert not calls


def test_bounded_history_and_revocation(protected, monkeypatch):
    calls = mock_modules(monkeypatch)
    clock = [0]
    monkeypatch.setattr(navigation, "monotonic", lambda: clock[0])
    monkeypatch.setattr(navigation, "MAX_ENTRIES", 2)
    c = protected.browser()
    data = {"csrf_token": c.csrf(), "external_mode": "live"}
    path = "/query/fraud_risk_dashboard"
    results = [c.post(path, data=data).location.removeprefix("/irs990") for _ in range(3)]
    assert c.get(results[0]).status_code == 410
    clock[0] = navigation.TTL - 1
    assert c.get(results[1]).status_code == 200
    clock[0] += 1
    assert c.get(results[1]).status_code == 410
    saved = c.post(path, data=data).location.removeprefix("/irs990")
    monkeypatch.setattr(navigation, "MAX_BYTES", 10)
    assert c.post(path, data=data).status_code == 413
    c.revoke()
    assert c.get(saved).status_code == 403 and len(calls) == 5


def test_import_error_and_success_never_replay(browser, monkeypatch):
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    starts = []
    monkeypatch.setattr(app.ImportOptions, "from_values", lambda **kw: kw)
    monkeypatch.setattr(app.DATA_IMPORT_MANAGER, "start", starts.append)
    c = browser.client
    data = dict(csrf_token=browser.csrf, xml_dir="private-directory")
    bad = c.post("/data-import", data=data)
    if browser.prefix and c.actor.role == "User":
        assert bad.status_code == c.get("/data-import/error/token").status_code == 403
        return
    assert bad.status_code == 303 and "private-directory" not in bad.location
    path = bad.location.removeprefix(browser.prefix)
    assert "private-directory" in c.get(path).text and not starts
    assert browser.other().get(path).status_code == 410
    result = c.post("/data-import", data=dict(data, confirm="on"))
    assert result.status_code == 303 and result.location == browser.prefix + "/data-import"
    for _ in range(2):
        assert c.get("/data-import").status_code == 200
    assert len(starts) == 1
