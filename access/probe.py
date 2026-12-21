"""Offline Flask clients for release checks. Never installed on the serving app."""
from contextlib import contextmanager
import secrets

from flask.testing import FlaskClient

from access.policy import Standalone


class _ResearchOnly(Standalone):
    role = "User"


class _ProbeClient(FlaskClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        with self.session_transaction() as state:
            self.csrf = state["csrf"] = secrets.token_urlsafe(32)

    def post(self, *args, **kwargs):
        kwargs["data"] = {"csrf_token": self.csrf, **kwargs.get("data", {})}
        path = args[0] if args else kwargs.get("path", "")
        if path == "/run" or path.startswith("/query/"):
            kwargs.setdefault("follow_redirects", True)
        return super().post(*args, **kwargs)


@contextmanager
def isolated_application(factory, *, admin=False):
    instance = factory(access=Standalone() if admin else _ResearchOnly())
    instance.test_client_class = _ProbeClient
    yield instance
