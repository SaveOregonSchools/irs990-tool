"""Route matrix, session lifecycle, store recovery and shared identities."""
from html.parser import HTMLParser
from io import BytesIO
import secrets
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from werkzeug.datastructures import MultiDict

import app
import common
from access.probe import sign_in, token
from access.store import AccountError, Store
from research_access import RESEARCH


def secret():
    return secrets.token_urlsafe(24)


def provision(accounts, actor, name, role="User"):
    password = secret()
    accounts.manage(actor, "create", name, role, secret())
    accounts.recover(name, password)
    return password


@pytest.fixture(scope="module")
def setup(tmp_path_factory):
    store = Store(tmp_path_factory.mktemp("private"), "irs990")
    password = secret()
    store.initialize("Operator", password)
    actor = store.resolve(store.login("operator", password, "setup"))
    reader = provision(store, actor, "reader")
    return app.create_app(store), store, actor, password, reader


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


@pytest.mark.parametrize("prefix", ["", "/irs990"])
def test_every_page_and_form(setup, prefix, monkeypatch, tmp_path):
    application, _, _, owner, reader = setup
    monkeypatch.setenv("TOOLBOX_HOME_URL", "/tools")
    monkeypatch.setattr(common, "DB_PATH", tmp_path / "missing")
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", tmp_path / "sealed")
    monkeypatch.setattr(app, "_directory_browser_root", lambda: tmp_path)
    monkeypatch.setattr(app, "_read_stats_cache", lambda: ([], [], None, ""))
    monkeypatch.setattr(app.release_statistics, "overview", lambda *_: {"files": [], "support": []})
    opts = {"base_url": "https://research.example" + prefix}
    anon = application.test_client()
    routes = list(application.url_map.iter_rules())
    for route in routes:
        if route.endpoint in ("static", "login"):
            continue
        url = route.rule.replace("<qkey>", "ask_database")
        if "GET" in route.methods:
            for method in ("GET", "HEAD"):
                response = anon.open(url, method=method, **opts)
                assert response.status_code in (302, 401)
                if response.status_code == 302:
                    assert response.location == prefix + "/login"
        if "POST" in route.methods:
            assert anon.post(url, data={"role": "Admin"}, **opts).status_code == 401
            assert anon.post(url, json={"role": "Admin"}, **opts).status_code == 401
    assert anon.get("/register", **opts).status_code == 404
    for admin, name, password in [(True, "operator", owner), (False, "reader", reader)]:
        client = application.test_client()
        csrf = sign_in(client, name, password, **opts)
        home = client.get("/", **opts)
        assert "no-store" in home.headers["Cache-Control"]
        assert ("Import data" in home.text) == ("All tools" in home.text) == admin
        assert ("Accounts" in home.text) == admin
        assert client.get("/stats", **opts).status_code == 200
        assert set(RESEARCH) == set(app.REGISTRY)
        for key in RESEARCH:
            path = "/query/" + key
            assert prefix + path in home.text
            page = client.get(path, **opts)
            assert page.status_code == 200, key
            assert f'action="{prefix}{path}"' in page.text
            forms = Forms(page).forms
            assert forms and all("csrf_token" in fields for _, fields in forms)
            fields = next(fields for action, fields in forms if action == prefix + path)
            if not admin:
                assert not fields - set(RESEARCH[key].split()) - {"qkey", "_limit", "csrf_token"}, key
            if key == "ask_database":
                assert ("model" in fields) == ("query_complexity" in fields) == admin
            assert client.post("/select", data={"csrf_token": csrf, "qkey": key}, **opts).location == prefix + path
        for route in routes:
            if "POST" in route.methods:
                path = route.rule.replace("<qkey>", "ask_database")
                assert client.post(path, data={"qkey": "ask_database"}, **opts).status_code == 403
                assert client.post(path, json={"csrf_token": csrf}, **opts).status_code in (403, 415)
        for url in ("/accounts", "/data-import", "/data-import/directories"):
            assert client.get(url, **opts).status_code == (200 if admin else 403)
        assert client.post("/refresh", data={"csrf_token": csrf}, **opts).status_code == (302 if admin else 403)
        assert client.post("/data-import", data={"csrf_token": csrf, "confirm": "on"}, **opts).status_code == 403
        assert client.post("/accounts", data={"csrf_token": csrf, "role": "Admin"}, **opts).status_code == (400 if admin else 403)
        for path in ("/run", "/export", "/export_pdf", "/download_filings"):
            assert client.get(path, **opts).status_code == 302
        assert client.get("/ask/status", **opts).status_code == 405


def test_unregistered_privileges_denied(setup, monkeypatch):
    _, store, _, owner, password = setup
    application = app.create_app(store)
    application.add_url_rule("/future", "future", lambda: pytest.fail("missing grant"))
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"future": SimpleNamespace(META={"name": "Future control"})})
    client = application.test_client()
    csrf = sign_in(client, "reader", password)
    assert "Future control" not in client.get("/").text
    assert client.get("/query/future").status_code == 403
    for url in ("/run", "/select", "/export", "/export_pdf", "/download_filings"):
        assert client.post(url, data={"qkey": "future", "csrf_token": csrf}).status_code == 403
    assert client.get("/future").status_code == 403
    sign_in(client, "operator", owner)
    assert client.get("/future").status_code == 403


def test_user_downloads_and_filters(setup, monkeypatch, tmp_path):
    application, _, _, _, password = setup
    client = application.test_client()
    csrf = sign_in(client, "reader", password)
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
        assert data["ein"] in client.post(route, data=data).text
    assert client.post("/export", data=data).data == b"ein\r\n27-2581852\r\n"
    assert client.post("/export_pdf", data=data).text == "Print 27-2581852"
    with ZipFile(BytesIO(client.post("/download_filings", data=data).data)) as archive:
        assert archive.read("test.xml") == filing.read_bytes()
    assert client.post("/run", data={**data, "_action": "refresh"}).status_code == 403
    assert client.get("/query/nonprofit_deep_dive?ein_list=%3Cscript%3E").status_code == 400


def test_real_account_lifecycle_revocation_and_no_session_replay(setup):
    application, store, actor, owner, _ = setup
    admin, client, other = [application.test_client() for _ in range(3)]
    csrf = sign_in(admin, "operator", owner)
    def manage(action, name="newbie", role="User", password=""):
        return admin.post("/accounts", data=dict(username=name, action=action, role=role,
                          new_password=password, confirm_password=password, csrf_token=csrf))
    for action in ("disable", "role", "reset"):
        assert manage(action, "operator", password=secret()).status_code == 400
        assert admin.get("/accounts").status_code == 200
    initial, updated = secret(), secret()
    assert manage("create", password=initial).status_code == 303
    nonce = sign_in(client, "newbie", initial)
    assert client.get("/").location == "/password"
    assert client.post("/run", data=dict(csrf_token=nonce)).status_code == 403
    nonce2 = sign_in(other, "newbie", initial)
    assert nonce != nonce2
    assert client.post("/password", data=dict(csrf_token=nonce, current_password=initial,
                       new_password=updated, confirm_password=updated)).status_code == 303
    assert other.get("/password").location == "/login"
    nonce = sign_in(client, "newbie", updated)
    assert manage("role", role="Admin").status_code == 303
    assert client.get("/accounts").location == "/login"
    sign_in(client, "newbie", updated)
    assert client.get("/accounts").status_code == 200
    assert manage("role").status_code == 303
    assert client.get("/accounts").location == "/login"
    sign_in(client, "newbie", updated)
    assert manage("disable").status_code == 303
    assert client.get("/password").location == "/login"
    assert store.login("newbie", updated, "fixture") is None
    assert manage("enable").status_code == 303
    sign_in(client, "newbie", updated)
    new = secret()
    assert manage("reset", password=new).status_code == 303
    assert client.get("/password").location == "/login"
    csrf2 = sign_in(client, "newbie", new)
    key = application.config["SESSION_COOKIE_NAME"]
    old = client.get_cookie(key).value
    assert client.post("/logout", data={"csrf_token": nonce}).status_code == 403
    assert client.post("/logout", data={"csrf_token": csrf2}).status_code == 303
    client.set_cookie(key, old)
    assert client.get("/password").location == "/login"
    assert store.accounts(actor)


def test_backup_recovery_shared_memberships_and_throttle(tmp_path):
    store = Store(tmp_path / "one", "irs990")
    blank = app.create_app(store).test_client()
    assert blank.get("/").location == "/login" and not store.path.exists()
    password = secret()
    store.initialize("owner", password)
    with pytest.raises(AccountError):
        store.initialize("again", secret())
    client = app.create_app(store).test_client()
    csrf = token(client.get("/login"))
    for i in range(7):
        response = client.post("/login", data=dict(username="OWNER", password=secret(), csrf_token=csrf))
        assert response.status_code == (401 if i < 6 else 429)
    new = secret()
    store.recover("owner", new)
    first = store.login("owner", new, "here")
    assert store.resolve(first).admin
    shared = Store(store.path.parent, "other")
    assert shared.login("owner", new, "here") is None
    shared.initialize("different", password)
    shared.grant("owner", "User")
    second = shared.login("owner", new, "here")
    assert shared.resolve(second).role == "User" and not store.resolve(second)
    other_admin = shared.resolve(shared.login("different", password, "here"))
    with pytest.raises(AccountError, match="shared"):
        shared.manage(other_admin, "reset", "owner", password=secret())
    backup, restored = Store(tmp_path / "backup", "irs990"), Store(tmp_path / "restored", "irs990")
    store.snapshot(backup)
    backup.snapshot(restored)
    with pytest.raises(FileExistsError):
        backup.snapshot(restored)
    assert not restored.resolve(first)
    assert restored.resolve(restored.login("owner", new, "here")).admin
    assert not Store(restored.path.parent, "other").resolve(second)
    store.recover("owner", secret())
    assert not store.resolve(first) and not shared.resolve(second)
    assert new.encode() not in store.path.read_bytes()


def test_duplicates_wrong_method_and_expired_session(setup):
    application, store, _, _, password = setup
    client = application.test_client()
    csrf = sign_in(client, "reader", password)
    assert client.post("/ask/status", data=MultiDict([("csrf_token", csrf)] * 2)).status_code == 403
    assert client.get("/query/ask_database?model=a&model=b").status_code == 400
    assert client.put("/accounts", json={}).status_code == 405
    with client.session_transaction() as session:
        session_id = store.resolve(session["sid"]).session_id
    with store.connect(write=True) as db:
        db.execute("UPDATE sessions SET expires=0 WHERE digest=?", (session_id,))
    assert client.post("/ask/status", data={"csrf_token": csrf}).status_code == 401


def test_secure_transport_no_proxy_header_trust_and_closed_if_uninitialized(tmp_path, monkeypatch):
    monkeypatch.setenv("IRS_AUTH_SECURE", "1")
    store = Store(tmp_path / "auth", "irs990")
    site = app.create_app(store)
    client = site.test_client()
    insecure = client.get("/login", base_url="http://localhost", headers={"X-Forwarded-Proto": "https"})
    assert insecure.status_code == 403 and 'name="password"' not in insecure.text
    login = client.get("/login", base_url="https://localhost/irs990/")
    cookie = login.headers["Set-Cookie"]
    assert all(x in cookie for x in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/"))
    response = client.post("/login", data=dict(username="owner", password=secret(), csrf_token=token(login)))
    assert response.status_code == 503 and not store.path.exists()
    assert "Traceback" not in response.text and str(store.path) not in response.text
    monkeypatch.setenv("IRS_AUTH_SECURE", "0")
    desktop = app.create_app(store).test_client()
    assert desktop.get("/login", base_url="http://localhost").status_code == 200
    assert desktop.get("/login", base_url="http://localhost",
                       environ_overrides={"REMOTE_ADDR": "203.0.113.1"}).status_code == 403


def test_revocation_interrupts_active_download_and_closes_iterator(setup, monkeypatch):
    from access import web
    _, store, actor, _, _ = setup
    password = provision(store, actor, "download")
    sid = store.login("download", password, "test")
    reader = store.resolve(sid)
    closed = []

    def chunks():
        try:
            yield b"first"
            yield b"next"
        finally:
            closed.append(True)

    clock = iter((0, 0, 2))
    monkeypatch.setattr(web, "monotonic", lambda: next(clock))
    stream = web._guard_stream(chunks(), store, reader, sid)
    assert next(stream) == b"first"
    store.manage(actor, "disable", "download")
    assert list(stream) == [] and closed == [True]
