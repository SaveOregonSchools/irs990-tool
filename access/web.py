"""Closed route and method grants, login-bound form state and live authorization."""
import hashlib
import logging
import secrets
import sqlite3
from time import monotonic

from flask import abort, current_app, g, has_request_context, request, session
from markupsafe import Markup
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from access import APP_ID, APP_PATH
from access.policy import COOKIE, configured_access


def principal():
    return g.get("principal") if has_request_context() else None


def is_admin():
    user = principal()
    return bool(user and user.role == "Admin")


def still_active():
    """A failed check ends this operation, even if the provider recovers."""
    actor = principal()
    if not actor or g.get("denied"):
        return False
    if not current_app.extensions["access"].is_active(actor):
        g.denied = True
        return False
    return True


def csrf_field():
    if not has_request_context() or not current_app.secret_key:
        return ""
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return Markup('<input type="hidden" name="csrf_token" value="{}">').format(session["csrf"])


def _bind_session(actor):
    # No credentials, role, raw UUID or UserMgr session reference in the app cookie.
    binding = "|".join((APP_ID, actor.user_id, actor.session_id, actor.role))
    owner = hashlib.sha256(binding.encode()).hexdigest()
    if session.get("owner") != owner:
        session.clear()
        if request.method == "POST":
            abort(403)
        session.update(owner=owner, csrf=secrets.token_urlsafe(32))


def _validate_post():
    if request.mimetype not in ("application/x-www-form-urlencoded", "multipart/form-data"):
        abort(415)
    if request.files:
        abort(400)
    tokens = request.form.getlist("csrf_token")
    expected = session.get("csrf")
    if len(tokens) != 1 or not expected or not secrets.compare_digest(tokens[0].encode(), expected.encode()):
        abort(403, "Form expired. Reload the page and try again.")
    for key in request.form:
        if key == "xml_dir" and request.endpoint == "data_import_page":
            continue
        if len(request.form.getlist(key)) != 1 or key in request.args:
            abort(400)


def _guard_stream(chunks, access, actor, *, download):
    """Retain the verified identity after Flask unwinds, including for ZIPs."""
    check_at = monotonic() + 1
    try:
        for data in chunks:
            if download or monotonic() >= check_at:
                if not access.is_active(actor):
                    # A normal EOF would mark a truncated CSV as successful.
                    raise PermissionError
                check_at = monotonic() + 1
            yield data
    except Exception as exc:
        logging.getLogger(__name__).error("Report stream interrupted (%s)", type(exc).__name__)
        raise RuntimeError("Report interrupted. Sign in and retry.") from None
    finally:
        if hasattr(chunks, "close"):
            chunks.close()


def _headers(response):
    if principal() and response.status_code < 400:
        if not still_active():
            response.close()
            response = current_app.response_class("Access could not be confirmed.", status=403)
            session.clear()
        elif response.is_streamed and request.endpoint != "static":
            response.response = _guard_stream(
                response.response, current_app.extensions["access"], principal(),
                download=request.endpoint in ("export", "download_filings"),
            )
    response.headers.update({
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'",
    })
    return response


def install(app, access, routes, validate):
    """An unconfigured module can be imported for offline work, never served."""
    if access is None:
        try:
            access = configured_access()
        except (ImportError, KeyError, ValueError, OSError) as exc:
            app.logger.error("Access configuration unavailable (%s). See docs/accounts.md.", type(exc).__name__)
    app.extensions["access"] = access
    mode = access.mode if access else None
    if mode == "usermgr":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_prefix=1)
    app.config.update(
        IRS_ACCESS_MODE=mode,
        SECRET_KEY=secrets.token_bytes(32),
        SESSION_COOKIE_NAME=COOKIE,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=mode != "standalone",
        PREFERRED_URL_SCHEME="http" if mode == "standalone" else "https",
        SESSION_COOKIE_PATH="/" if mode == "standalone" else APP_PATH,
        PERMANENT_SESSION_LIFETIME=12 * 3600,
        MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    )
    app.jinja_env.globals.update(csrf_field=csrf_field, current_user=principal, is_admin=is_admin,
                                 usermgr_origin=access.manager if access else None)
    permissions = {("static", "GET"): "User"}
    for path, methods, view, role in routes:
        app.add_url_rule(path, view_func=view, methods=methods.split(), provide_automatic_options=False)
        for method in methods.split():
            permissions[view.__name__, method] = role

    @app.before_request
    def authorize():
        if mode not in ("standalone", "usermgr"):
            abort(503)
        actor = access.identify()
        if actor.role not in ("User", "Admin") or not access.is_active(actor):
            abort(403)
        g.principal = actor
        if request.endpoint is None:
            return  # Flask's 404 or 405, after the access check.
        method = "GET" if request.method == "HEAD" else request.method
        required = permissions.get((request.endpoint, method))
        if required not in ("User", "Admin") or (required == "Admin" and not is_admin()):
            abort(403)
        if request.endpoint == "static":
            return
        if mode == "usermgr":
            _bind_session(actor)
        if method == "POST":
            _validate_post()
            if request.args:
                abort(400)
        if any(len(request.args.getlist(key)) > 1 for key in request.args):
            abort(400)
        validate()

    @app.errorhandler(Exception)
    def safe_failure(error):
        if isinstance(error, HTTPException):
            return error
        app.logger.error("Request failed (%s, %s)", request.endpoint, type(error).__name__)
        if isinstance(error, sqlite3.Error):
            return "Service unavailable. Contact the administrator.", 503
        return "Request could not be completed. Contact the administrator.", 500

    app.after_request(_headers)
