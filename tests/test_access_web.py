"""Route matrix, trusted transport, CSRF, login binding and download lifetime."""
from html.parser import HTMLParser
from io import BytesIO, StringIO
import re
import secrets
import socket
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from werkzeug.datastructures import MultiDict

import app
import common
from access import register
from research_access import RESEARCH


class Forms(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.forms = []
        self.feed(page.text)

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "form":
            self.forms.append((fields["action"], set()))
        if tag in ("input", "textarea", "select", "button") and fields.get("name"):
            self.forms[-1][1].add(fields["name"])


def test_every_page_and_form(protected, monkeypatch, tmp_path):
    prefix = "/irs990"
    monkeypatch.setenv("TOOLBOX_HOME_URL", "/tools")
    monkeypatch.setattr(common, "DB_PATH", tmp_path / "missing")
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", tmp_path / "sealed")
    monkeypatch.setattr(app, "_directory_browser_root", lambda: tmp_path)
    monkeypatch.setattr(app, "_read_stats_cache", lambda: ([], [], None, ""))
    monkeypatch.setattr(app.release_statistics, "overview", lambda *_: {"files": [], "support": []})
    anon = protected.app.test_client()
    routes = list(protected.app.url_map.iter_rules())
    for route in routes:
        url = route.rule.replace("<qkey>", "ask_database").replace("<path:filename>", "console.css")
        for method in route.methods:
            assert anon.open(url, method=method).status_code == 403
    for admin, name in [(True, "owner"), (False, "alice")]:
        client = protected.browser(name)
        csrf = client.csrf()
        home = client.get("/")
        assert "no-store" in home.headers["Cache-Control"]
        assert ("Import data" in home.text) == ("All tools" in home.text) == admin
        assert protected.manager + "/usermgr/account" in home.text
        assert protected.manager + "/usermgr/signout" in home.text
        assert "Accounts" not in home.text and "Change password" not in home.text
        for removed in ("/register", "/login", "/logout", "/accounts", "/password"):
            assert client.get(removed).status_code == client.post(removed).status_code == 404
        assert client.get("/stats").status_code == 200
        assert set(RESEARCH) == set(app.REGISTRY)
        for key in RESEARCH:
            path = "/query/" + key
            assert prefix + path in home.text
            page = client.get(path)
            assert page.status_code == 200, key
            assert f'action="{prefix}{path}"' in page.text
            forms = Forms(page).forms
            assert forms and all("csrf_token" in fields for _, fields in forms)
            fields = next(fields for action, fields in forms if action == prefix + path)
            if not admin:
                assert not fields - set(RESEARCH[key].split()) - {"qkey", "_limit", "csrf_token"}, key
            if key == "ask_database":
                assert ("model" in fields) == ("query_complexity" in fields) == admin
            assert client.post("/select", data={"csrf_token": csrf, "qkey": key}).location == prefix + path
        for route in routes:
            if "POST" in route.methods:
                path = route.rule.replace("<qkey>", "ask_database")
                assert client.post(path, data={"qkey": "ask_database"}).status_code == 403
                assert client.post(path, json={"csrf_token": csrf}).status_code in (403, 415)
        for url in ("/data-import", "/data-import/directories"):
            assert client.get(url).status_code == (200 if admin else 403)
        assert client.post("/refresh", data={"csrf_token": csrf}).status_code == (303 if admin else 403)
        assert client.post("/data-import", data={"csrf_token": csrf, "confirm": "on"}).status_code == 403

        for path in ("/run", "/export", "/export_pdf", "/download_filings"):
            assert client.get(path).status_code == 302
        assert client.get("/ask/status").status_code == 405


def test_unregistered_privileges_denied(protected, monkeypatch):
    protected.app.add_url_rule("/future", "future", lambda: pytest.fail("missing grant"))
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"future": SimpleNamespace(META={"name": "Future control"})})
    client = protected.browser()
    csrf = client.csrf()
    assert "Future control" not in client.get("/").text
    assert client.get("/query/future").status_code == 403
    for url in ("/run", "/select", "/export", "/export_pdf", "/download_filings"):
        assert client.post(url, data={"qkey": "future", "csrf_token": csrf}).status_code == 403
    assert client.get("/future").status_code == 403
    client.login("owner")
    assert client.get("/future").status_code == 403


def test_user_downloads_and_filters(protected, monkeypatch, tmp_path):
    client = protected.browser()
    csrf = client.csrf()
    filing = tmp_path / "test.xml"
    filing.write_bytes(b"<return/>")
    def checked(form):
        assert form == {"qkey": "nonprofit_deep_dive", "ein": "27-2581852"}
        return [filing]
    plugin = SimpleNamespace(META={"name": "Mock"}, HEADERS=["ein"],
                             render_fields=lambda form: "", DOWNLOAD_FILINGS=True,
                             filing_xml_paths=checked, render_pdf_export=lambda f: "Print " + f["ein"],
                             run=lambda f: (["ein"], [(f["ein"],)]), export_rows=lambda f: [(f["ein"],)])
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"nonprofit_deep_dive": plugin})
    data = {"qkey": "nonprofit_deep_dive", "ein": "27-2581852", "csrf_token": csrf}
    for route in ("/run", "/query/nonprofit_deep_dive"):
        response = client.post(route, data=data)
        assert response.status_code == 303 and response.location.startswith("/irs990/query/nonprofit_deep_dive/results?")
        assert data["ein"] in client.get(response.location.removeprefix("/irs990")).text
    assert client.post("/export", data=data).data == b"ein\r\n27-2581852\r\n"
    assert client.post("/export_pdf", data=data).text == "Print 27-2581852"
    with ZipFile(BytesIO(client.post("/download_filings", data=data).data)) as archive:
        assert archive.read("test.xml") == filing.read_bytes()
    assert client.post("/run", data={**data, "_action": "refresh"}).status_code == 403
    assert client.get("/query/nonprofit_deep_dive?ein_list=%3Cscript%3E").status_code == 400


def test_wrong_method_duplicates_and_expiry(protected):
    client = protected.browser()
    csrf = client.csrf()
    assert client.post("/ask/status", data=MultiDict([("csrf_token", csrf)] * 2)).status_code == 403
    assert client.get("/query/ask_database?model=a&model=b").status_code == 400
    assert client.put("/refresh", json={}).status_code == 405
    assert client.options("/static/console.css").status_code in (403, 405)
    client.revoke()
    for url in ("/", "/query/ask_database", "/static/console.css", "/ask/status"):
        assert client.get(url).status_code == 403
    assert client.post("/ask/status", data={"csrf_token": csrf}).status_code == 403


def test_no_backend_or_header_only_access(protected):
    client = protected.browser()
    assert client.get("/", environ_overrides={}).status_code == 403
    tcp = SimpleNamespace(family=socket.AF_INET)
    assert client.get("/", environ_overrides={"gunicorn.socket": tcp}).status_code == 403
    assert client.get("/", base_url="https://other.example.test/irs990/").status_code == 403
    for field in client.headers:
        if field != "Origin":
            assert client.get("/", headers={field: ""}).status_code == 403
    for field, value in (("X-UserMgr-Role", "Admin"), ("X-UserMgr-Role", "User,Admin"),
                         ("X-UserMgr-Id", "not-a-uuid"), ("X-UserMgr-App", "other"),
                         ("X-UserMgr-Session", secrets.token_urlsafe(32)),
                         ("X-Forwarded-Proto", "https, https"), ("X-Forwarded-Prefix", "/other"),
                         ("Authorization", "unexpected")):
        assert client.get("/", headers={field: value}).status_code == 403
    for name in ("__Host-usermgr", "__Secure-usermgr", "other"):
        client.set_cookie(name, "unexpected", domain="manager.example.test")
        assert client.get("/").status_code == 403
        client.delete_cookie(name, domain="manager.example.test")


def test_csrf_bound_to_login_with_secure_cookie(protected):
    client = protected.browser()
    page = client.get("/query/ask_database")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
    cookie = client.get_cookie("irs990_session", domain="manager.example.test", path="/irs990/")
    assert cookie.secure and cookie.http_only and cookie.origin_only and cookie.same_site == "Lax"
    with client.session_transaction(base_url=protected.base) as state:
        assert set(state) == {"owner", "csrf"}
        assert state["csrf"] == csrf
        assert client.actor.user_id not in repr(state) and client.actor.session_id not in repr(state)
    data = dict(csrf_token=csrf, qkey="ask_database")
    assert client.post("/select", data=data).status_code == 303
    for origin in ("", "null", protected.manager):
        assert client.post("/select", data=data, headers={"Origin": origin}).status_code == 403
    for name in ("alice", "bob", "owner"):
        client.login(name)
        client.set_cookie("irs990_session", cookie.value, domain="manager.example.test", path="/irs990/")
        assert client.post("/select", data=data).status_code == 403
        assert client.csrf() != csrf


def test_standalone_is_explicit_local_and_has_csrf(monkeypatch):
    monkeypatch.setenv("IRS_ACCESS_MODE", "standalone")
    monkeypatch.setitem(sys.modules, "usermgr_client", None)
    client = app.create_app().test_client()
    page = client.get("/query/ask_database")
    assert page.status_code == 200 and 'name="model"' in page.text
    assert "Import data" in page.text and "/usermgr/" not in page.text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
    assert client.post("/refresh", data={"csrf_token": ""}).status_code == 403
    assert client.post("/refresh", data={"csrf_token": csrf}).status_code == 303
    for kwargs in ({"base_url": "http://attacker.example"}, {"headers": {"X-UserMgr-Role": "Admin"}},
                   {"headers": {"X-Forwarded-Proto": "https"}},
                   {"environ_overrides": {"REMOTE_ADDR": "203.0.113.1"}}):
        assert client.get("/", **kwargs).status_code == 403


@pytest.mark.parametrize("mode", ["", "user", "Standalone", None, "usermgr"])
def test_missing_configuration_never_opens_personal_console(monkeypatch, mode):
    monkeypatch.delenv("IRS_USERMGR_RECHECK_KEY_FILE", raising=False)
    monkeypatch.delenv("IRS_ACCESS_MODE", raising=False)
    if mode is not None:
        monkeypatch.setenv("IRS_ACCESS_MODE", mode)
    monkeypatch.setenv("IRS_AUTH_SECURE", "0")
    client = app.create_app().test_client()
    for path in ("/", "/static/console.css", "/query/ask_database", "/data-import"):
        assert client.get(path).status_code == 503
    assert client.post("/refresh").status_code == 503


def test_invalid_setup_or_old_client_denies_all(protected, monkeypatch):
    for name, value in (("IRS_USERMGR_RECHECK_KEY_FILE", "relative"),
                        ("IRS_USERMGR_ORIGIN", "http://manager.example.test"),
                        ("IRS_APP_ORIGIN", "https://example.test"),
                        ("IRS_APP_ORIGIN", protected.origin + "/")):
        with monkeypatch.context() as patch:
            patch.setenv(name, value)
            assert app.create_app().test_client().get("/").status_code == 503
    monkeypatch.setitem(sys.modules, "usermgr_client", SimpleNamespace(trusted_identity=lambda *_: True))
    assert app.create_app().test_client().get("/").status_code == 503


def test_registration_cli_uses_fixed_app_and_no_argument_secret(monkeypatch, capsys):
    import usermgr_client

    token = secrets.token_urlsafe(32)
    calls = []
    monkeypatch.setattr(usermgr_client, "register_app", lambda *args: calls.append(args))
    monkeypatch.setattr(sys, "argv", ["access.register", "--origin", "https://manager.example.test"])
    monkeypatch.setattr(sys, "stdin", StringIO(token + "\n"))
    register.main()
    assert calls == [("https://manager.example.test", "irs990", "IRS990", "/irs990/", token)]
    out, err = capsys.readouterr()
    assert token not in out + err and "pending" in out


@pytest.mark.parametrize("when", ["before_headers", "midstream"])
def test_zip_revocation_cleanup(protected, monkeypatch, tmp_path, when):
    client = protected.browser()
    csrf = client.csrf()
    source = tmp_path / "sample.xml"
    source.write_bytes(secrets.token_bytes(1200000))
    def files(_):
        if when == "before_headers":
            client.revoke()
        return [source]
    plugin = SimpleNamespace(DOWNLOAD_FILINGS=True, filing_xml_paths=files)
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"nonprofit_deep_dive": plugin})
    protected.app.config["DOWNLOAD_TEMP_DIR"] = tmp_path
    data = dict(qkey="nonprofit_deep_dive", csrf_token=csrf)
    with client.post("/download_filings", data=data) as response:
        if when == "before_headers":
            assert response.status_code == 403
        else:
            assert response.status_code == 200
            chunks = iter(response.response)
            assert response.content_length > 1024 * 1024
            assert next(chunks).startswith(b"PK")
            client.revoke()
            with pytest.raises(RuntimeError, match="Report interrupted"):
                next(chunks)
    assert not list(tmp_path.glob("*.zip")) and source.exists()


def test_csv_revocation_closes_source(protected, monkeypatch):
    closed = []
    client = protected.browser()
    csrf = client.csrf()
    def rows(_):
        try:
            yield ("private",)
        finally:
            closed.append(True)
    plugin = SimpleNamespace(HEADERS=["ein"], META={}, export_rows=rows)
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"ngo_core_data_lookup": plugin})
    with client.post("/export", data=dict(qkey="ngo_core_data_lookup", csrf_token=csrf)) as response:
        chunks = iter(response.response)
        assert next(chunks) == b"ein\r\n"
        client.revoke()
        with pytest.raises(RuntimeError, match="Report interrupted"):
            next(chunks)
    assert closed == [True]
