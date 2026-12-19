import secrets
import socket
from types import SimpleNamespace
from uuid import uuid4

import pytest
from flask.testing import FlaskClient


@pytest.fixture
def signed_in_admin(monkeypatch):
    """Older route tests exercise the full personal console with CSRF."""
    import app
    from access.probe import isolated_application

    with isolated_application(app.create_app, admin=True) as instance:
        monkeypatch.setattr(app, "app", instance)
        yield


@pytest.fixture
def protected(monkeypatch, tmp_path):
    """Use the actual client parser and a synthetic per-login grant registry."""
    import app
    import usermgr_client

    manager = "https://manager.example.test"
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    origin = manager + ":7443"
    base = origin + "/irs990/"
    key = tmp_path / "recheck"
    key.write_text(secrets.token_urlsafe(32), encoding="ascii")
    monkeypatch.setenv("IRS_ACCESS_MODE", "usermgr")
    monkeypatch.setenv("IRS_USERMGR_ORIGIN", manager)
    monkeypatch.setenv("IRS_APP_ORIGIN", origin)
    monkeypatch.setenv("IRS_USERMGR_RECHECK_KEY_FILE", str(key))
    monkeypatch.setattr(socket, "AF_UNIX", getattr(socket, "AF_UNIX", 1), raising=False)
    ids = {name: str(uuid4()) for name in ("owner", "alice", "bob")}
    grants = set()
    monkeypatch.setattr(usermgr_client.Revalidator, "is_active", lambda self, actor: actor in grants)
    site = app.create_app()

    class Browser(FlaskClient):
        def open(self, *args, **kwargs):
            kwargs.setdefault("base_url", base)
            kwargs.setdefault("environ_overrides", {"gunicorn.socket": SimpleNamespace(family=socket.AF_UNIX)})
            kwargs["headers"] = {**self.headers, **kwargs.get("headers", {})}
            return super().open(*args, **kwargs)

        def login(self, name):
            self.headers = {
                "Origin": origin, "X-Forwarded-Proto": "https", "X-Forwarded-Prefix": "/irs990",
                "X-UserMgr-App": "irs990", "X-UserMgr-Role": "Admin" if name == "owner" else "User",
                "X-UserMgr-Id": ids[name], "X-UserMgr-Session": secrets.token_urlsafe(32),
            }
            self.actor = usermgr_client.trusted_session(self.headers, "irs990")
            grants.add(self.actor)

        def csrf(self):
            assert self.get("/").status_code == 200
            with self.session_transaction(base_url=base) as state:
                return state["csrf"]

        def revoke(self):
            grants.remove(self.actor)

    def browser(name="alice"):
        client = Browser(site, site.response_class)
        client.login(name)
        return client

    return SimpleNamespace(app=site, browser=browser, base=base, origin=origin, manager=manager)
