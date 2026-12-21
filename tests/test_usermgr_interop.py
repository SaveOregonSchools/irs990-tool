"""Optional integration test. Add UserMgr's source to PYTHONPATH, install its
server requirements alongside ours and run python -B -m pytest on this file.
Only the proxy, socket and HTTPS transport are simulated. Both Flask apps use
their own test clients and disposable databases.
"""
from contextlib import closing
from io import BytesIO
import re
import secrets
import socket
import sqlite3
from types import SimpleNamespace

import pytest

usermgr = pytest.importorskip("usermgr", reason="Requires the separate UserMgr server")
import pyotp
import usermgr_client
from usermgr import auth, recheck
from usermgr.store import Store, digest, keygen

import app
import common
from access.register import register_with_usermgr
from queries import ask_database, filings_by_ein

HOST = "manager.example.test"
ORIGIN = "https://" + HOST
QUERY = "/query/filings_by_eins"


def submit(browser, route, **data):
    raw = browser.get_cookie(usermgr.COOKIE, domain=HOST).value
    return browser.post("/usermgr/" + route, headers={"Origin": ORIGIN},
                        data={"csrf": digest("form/" + raw), **data})


def invitation(response):
    assert response.status_code == 200
    return re.search(r'<code class="secret">([^<]+)', response.text)[1]


def enroll(browser, username, code):
    assert browser.get("/usermgr/activate").status_code == 200
    assert submit(browser, "activate", username=username, code=code).status_code == 303
    setup = browser.get("/usermgr/setup?two_step=1")
    factor = pyotp.TOTP(re.search(r'id="factor">([^<]+)', setup.text)[1])
    password = secrets.token_urlsafe(24)
    assert submit(browser, "setup?two_step=1", password=password, repeat=password, otp=factor.now()).status_code == 303
    return password, factor


def check(browser, path="/"):
    return browser.get("/internal/check/irs990", headers={"X-Original-URI": "/irs990" + path})


def identity(browser, path="/"):
    result = check(browser, path)
    assert result.status_code == 204
    return {key: result.headers[key] for key in
            ("X-UserMgr-Id", "X-UserMgr-App", "X-UserMgr-Role", "X-UserMgr-Session")}


@pytest.fixture
def sites(tmp_path, monkeypatch):
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    monkeypatch.delenv("USERMGR_APP_PORTS", raising=False)
    if not hasattr(socket, "AF_UNIX"):
        monkeypatch.setattr(socket, "AF_UNIX", 1, raising=False)
    key = tmp_path / "keys" / "master"
    keygen(key)
    store = Store(tmp_path / "manager" / "users.db", key)
    _, code = store.initialize("operator")
    credential = tmp_path / "credentials" / "irs990"
    monkeypatch.setenv("USERMGR_RECHECK_HASHES", recheck.issue_key("irs990", credential))
    manager = usermgr.create_app(store, ORIGIN)
    manager.config.update(TESTING=True, SERVER_NAME=HOST, PREFERRED_URL_SCHEME="https")

    class LocalConnection:
        offline = False

        def __init__(self, host, port, *, timeout, context):
            assert (host, port) == (HOST, 443) and timeout and context.check_hostname

        def request(self, method, path, body, headers):
            if self.offline:
                raise TimeoutError
            assert method == "POST" and path in ("/usermgr/api/register", "/usermgr/api/revalidate")
            result = manager.test_client(use_cookies=False).post(path, headers=headers, data=body)
            self.response = SimpleNamespace(status=result.status_code, getheader=result.headers.get,
                                            read=BytesIO(result.data).read)

        def getresponse(self):
            return self.response

        def close(self):
            pass

    monkeypatch.setattr(usermgr_client, "HTTPSConnection", LocalConnection)
    monkeypatch.setenv("IRS_ACCESS_MODE", "usermgr")
    monkeypatch.setenv("IRS_USERMGR_ORIGIN", ORIGIN)
    monkeypatch.setenv("IRS_APP_ORIGIN", ORIGIN)
    monkeypatch.setenv("IRS_USERMGR_RECHECK_KEY_FILE", str(credential))
    (tmp_path / "xml").mkdir()
    monkeypatch.setenv("IRS_XML_ROOT", str(tmp_path / "xml"))
    monkeypatch.setattr(app, "ensure_registry", lambda: None)
    monkeypatch.setattr(app, "REGISTRY", {"filings_by_eins": filings_by_ein, "ask_database": ask_database})
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    monkeypatch.setattr(common, "DB_PATH", tmp_path / "research.db")
    with closing(sqlite3.connect(common.DB_PATH)) as db:
        db.executescript("""
            CREATE TABLE returns AS SELECT 'f' filing_id, 'Example' org_name, '012345678' ein;
            CREATE TABLE canonical_by_ein_year AS SELECT 'f' filing_id, '012345678' ein,
                2024 tax_year, '990' return_type;
        """)
    operator = manager.test_client()
    enroll(operator, "operator", code)
    return manager, operator, app.create_app().test_client(), LocalConnection


def test_registration_mfa_launch_export_and_revocation(sites, monkeypatch):
    manager, operator, irs, connection = sites
    token = invitation(submit(operator, "apps", method="token", app_id="irs990", path="/irs990/"))
    assert register_with_usermgr(ORIGIN, token) == {
        "status": "pending", "app_id": "irs990", "path": "/irs990/", "name": "IRS990",
    }
    with pytest.raises(usermgr_client.RegistrationError):
        register_with_usermgr(ORIGIN, token)
    assert check(operator).status_code == 403
    assert submit(operator, "apps/irs990", action="approve").status_code == 303
    assert check(operator).status_code == 403  # UserMgr manager without an app grant
    first, second = manager.test_client(), manager.test_client()
    assert check(first).status_code == 401
    code = invitation(submit(operator, "users/new", username="reader", grant="irs990"))
    password, factor = enroll(first, "reader", code)
    assert second.get("/usermgr/login?app=irs990").status_code == 200
    later = auth.now() + 30
    monkeypatch.setattr(auth, "now", lambda: later)
    challenge = submit(second, "login", username="reader", password=password, app="irs990")
    assert challenge.status_code == 303 and challenge.location == "/usermgr/login/code"
    assert check(second).status_code == 401
    assert second.get(challenge.location).status_code == 200
    login = submit(second, "login/code", otp=factor.at(later))
    assert login.location == "/usermgr/launch/irs990"
    assert second.get(login.location).location == "/irs990/"
    old, current = identity(first), identity(second)
    uid = current["X-UserMgr-Id"]
    assert old["X-UserMgr-Id"] == uid and old["X-UserMgr-Session"] != current["X-UserMgr-Session"]

    def request(path="/", *, data=None, stale=None, browser=second):
        # Only approved subrequest response headers reach IRS990. Inject an old
        # response explicitly to test the race between authorization and use.
        fields = stale or identity(browser, path)
        return irs.open(path, method="POST" if data else "GET", data=data,
                        base_url=ORIGIN + "/irs990/",
                        headers={**fields, "Origin": ORIGIN, "X-Forwarded-Proto": "https",
                                 "X-Forwarded-Prefix": "/irs990"},
                        environ_overrides={"gunicorn.socket": SimpleNamespace(family=socket.AF_UNIX)})

    # Reuse the app cookie across two logins of the same user.
    initial = request(QUERY, browser=first)
    nonce = re.search(r'name="csrf_token" value="([^"]+)"', initial.text)[1]
    sql = "SELECT ein FROM returns ORDER BY ein LIMIT 1"
    saved = request("/query/ask_database", browser=first, data={
        "csrf_token": nonce, "qkey": "ask_database", "sql_mode": "manual", "manual_sql": sql,
    })
    assert saved.status_code == 303
    assert re.fullmatch(r"/irs990/query/ask_database/results/[a-zA-Z0-9_-]+", saved.location)
    private = saved.location.removeprefix("/irs990")
    for _ in range(2):
        result = request(private, browser=first)
        assert result.status_code == 200 and "012345678" in result.text
        assert "no-store" in result.headers["Cache-Control"]
    cookie = irs.get_cookie("irs990_session", domain=HOST, path="/irs990/")
    assert cookie.secure and cookie.http_only and cookie.same_site == "Lax" and cookie.origin_only
    assert request("/select", data={"qkey": "filings_by_eins", "csrf_token": nonce}).status_code == 403
    denied = request(private)
    assert denied.status_code == 410 and sql not in denied.text and "012345678" not in denied.text
    assert first.get("/usermgr/signout").status_code == 200
    assert submit(first, "logout").status_code == 303
    assert check(first).status_code == 401 and request(stale=old).status_code == 403
    assert request("/data-import/directories").status_code == 403
    page = request(QUERY)
    assert page.status_code == 200 and "/usermgr/signout" in page.text and "Import data" not in page.text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
    form = dict(qkey="filings_by_eins", ein_list="012345678", csrf_token=csrf)
    search = request(QUERY, data=form)
    assert search.status_code == 303 and search.location.startswith("/irs990" + QUERY + "/results")
    assert csrf not in search.location and "csrf_token" not in search.location
    listing = search.location.removeprefix("/irs990")
    for _ in range(2):
        result = request(listing)
        assert result.status_code == 200 and "Example" in result.text
        assert "no-store" in result.headers["Cache-Control"]
    assert b"012345678,Example,2024,990,f" in request("/export", data=form).data
    edit = "users/" + uid
    with request("/export", data=form) as response:
        chunks = iter(response.response)
        assert next(chunks).startswith(b"ein,org_name")
        changed = submit(operator, edit, version=2, action="save", grant="irs990", role_irs990="Admin")
        assert changed.status_code == 303
        with pytest.raises(RuntimeError, match="Report interrupted"):
            next(chunks)  # No row after a role change, even a promotion.
    assert request("/export", data=form).status_code == 403  # Old role's CSRF token
    assert request(stale=current).status_code == 403
    assert request(listing, stale=current).status_code == 403
    assert "Import data" in request().text
    assert request("/data-import/directories").status_code == 200
    connection.offline = True
    assert request("/data-import/directories").status_code == 403
    assert request(listing).status_code == request(private).status_code == 403
    connection.offline = False
    admin = identity(second)
    assert submit(operator, edit, version=3, action="save").status_code == 303
    assert check(second).status_code == 403 and request(stale=admin).status_code == 403
    assert submit(operator, edit, version=4, action="save", grant="irs990").status_code == 303
    restored = identity(second)
    assert request(stale=current).status_code == 403 and request().status_code == 200
    assert submit(operator, edit, version=5, action="disable").status_code == 303
    assert check(second).status_code == 401 and request(stale=restored).status_code == 403
