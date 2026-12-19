"""Explicit local or UserMgr request policy. No credential or session database."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import secrets
import socket
from urllib.parse import urlsplit

from flask import abort, request, session

from access import APP_ID, APP_PATH

COOKIE = "irs990_session"


@dataclass(frozen=True)
class LocalBrowser:
    session_id: str
    role: str
    user_id: str = "standalone"


class Standalone:
    mode = "standalone"
    manager = None
    role = "Admin"

    def identify(self):
        # Never expose a personal installation via the protected proxy by mistake.
        if (request.remote_addr not in ("127.0.0.1", "::1")
                or not re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?", request.host)
                or any(k.lower().startswith(("x-usermgr-", "x-forwarded-", "forwarded"))
                       for k in request.headers.keys())):
            abort(403)
        if "browser" not in session:
            session["browser"] = secrets.token_urlsafe(32)
        return LocalBrowser(session["browser"], self.role)

    def is_active(self, actor):
        return isinstance(actor, LocalBrowser) and actor.role == self.role


def _origin(name):
    value = os.environ[name]
    if (not re.fullmatch(r"https://[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?", value)
            or urlsplit(value).port in (0, 443)):
        raise ValueError("Expected a canonical HTTPS origin")
    return value


class UserMgr:
    mode = "usermgr"

    def __init__(self):
        from usermgr_client import Revalidator, trusted_session

        self.manager = _origin("IRS_USERMGR_ORIGIN")
        self.origin = _origin("IRS_APP_ORIGIN")
        if urlsplit(self.origin).hostname != urlsplit(self.manager).hostname:
            raise ValueError("UserMgr and IRS990 must use the same host")
        path = Path(os.environ["IRS_USERMGR_RECHECK_KEY_FILE"])
        if not path.is_absolute():
            raise ValueError("Use an absolute path to the private recheck key")
        key = path.read_text(encoding="ascii").strip()
        self.checker = Revalidator(self.manager, APP_ID, key)
        self.trusted_session = trusted_session

    def identify(self):
        # Gunicorn supplies the real accepted socket outside the HTTP header
        # namespace. Only the authorizing proxy may connect to its private socket.
        peer = request.environ.get("gunicorn.socket")
        if (not hasattr(socket, "AF_UNIX") or getattr(peer, "family", None) != socket.AF_UNIX
                or request.headers.get("X-Forwarded-Proto") != "https"
                or request.headers.get("X-Forwarded-Prefix") != APP_PATH[:-1]
                or request.script_root != APP_PATH[:-1] or not request.is_secure
                or request.host_url.rstrip("/") != self.origin
                or "Authorization" in request.headers
                or set(request.cookies) - {COOKIE} or len(request.cookies.getlist(COOKIE)) > 1
                or (request.method == "POST" and request.headers.get("Origin") != self.origin)):
            abort(403)
        actor = self.trusted_session(request.headers, APP_ID)
        if actor is None:
            abort(403)
        return actor

    def is_active(self, actor):
        return self.checker.is_active(actor)


def configured_access():
    mode = os.environ.get("IRS_ACCESS_MODE")
    if mode == "standalone":
        return Standalone()
    if mode == "usermgr":
        return UserMgr()
    raise ValueError("Set IRS_ACCESS_MODE to standalone or usermgr")
