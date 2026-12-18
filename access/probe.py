"""Disposable accounts for offline verification. No route or live app changes."""
from contextlib import contextmanager
import re
import secrets
from tempfile import TemporaryDirectory

from flask.testing import FlaskClient

from access.store import Store


def token(response):
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True))
    if not match:
        raise RuntimeError("Expected a sign-in or account form.")
    return match[1]


def sign_in(client, name, password, **kwargs):
    csrf = token(client.get("/login", **kwargs))
    result = client.post("/login", data={"csrf_token": csrf, "username": name, "password": password}, **kwargs)
    if result.status_code != 303:
        raise RuntimeError("Probe sign-in failed.")
    return token(client.get("/password", **kwargs))


def signed_clients(name, password):
    class SignedClient(FlaskClient):
        csrf = None

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.csrf = sign_in(self, name, password)

        def post(self, *args, **kwargs):
            if self.csrf:
                kwargs["data"] = {"csrf_token": self.csrf, **kwargs.get("data", {})}
            return super().post(*args, **kwargs)
    return SignedClient


@contextmanager
def isolated_application(factory, *, admin=False):
    with TemporaryDirectory(prefix="irs-probe-") as directory:
        accounts = Store(directory, "probe")
        name, password = "operator", secrets.token_urlsafe(32)
        accounts.initialize(name, password)
        if not admin:
            actor = accounts.resolve(accounts.login(name, password, "probe"))
            name, password = "researcher", secrets.token_urlsafe(32)
            accounts.manage(actor, "create", name, "User", secrets.token_urlsafe(32))
            accounts.recover(name, password)
            accounts.logout(actor)
        instance = factory(accounts)
        instance.test_client_class = signed_clients(name, password)
        yield instance
