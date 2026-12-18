"""Reusable Flask login, CSRF and account management. No implicit route grants."""
from datetime import datetime
import os
import secrets
import sqlite3
from time import monotonic

from flask import (abort, current_app, g, has_request_context, redirect, render_template,
                   request, session, url_for)
from markupsafe import Markup
from werkzeug.exceptions import HTTPException

from access.store import AccountError, SESSION_SECONDS, Throttled


def store():
    return current_app.extensions["accounts"]


def principal():
    return g.get("principal") if has_request_context() else None


def is_admin():
    user = principal()
    return bool(user and user.admin)


def still_active():
    user = principal()
    return bool(user and store().resolve(session.get("sid")) == user)


def csrf_field():
    if not has_request_context() or not current_app.secret_key:
        return ""
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return Markup('<input type="hidden" name="csrf_token" value="{}">').format(session["csrf"])


def _screen(template, title, **kwargs):
    return render_template(template, title=title, year=datetime.now().year, qkey=None, **kwargs)


def login():
    error, status = "", 200
    if request.method == "POST":
        try:
            sid = store().login(request.form.get("username", ""), request.form.get("password", ""),
                                request.remote_addr or "local", session.get("sid"))
        except Throttled as exc:
            return _screen("login.html", "Sign in", error=str(exc)), 429
        if sid:
            session.clear()
            session["sid"] = sid
            session["csrf"] = secrets.token_urlsafe(32)
            return redirect(url_for("home"), 303)
        error, status = "Sign-in failed. Check your login name and password.", 401
    return _screen("login.html", "Sign in", error=error), status


def logout():
    store().logout(g.principal)
    session.clear()
    return redirect(url_for("login"), 303)


def _password():
    password = request.form.get("new_password", "")
    if password != request.form.get("confirm_password", ""):
        raise AccountError("The passwords did not match.")
    return password


def password_page():
    error = ""
    if request.method == "POST":
        try:
            store().change_password(g.principal, request.form.get("current_password", ""), _password())
        except AccountError as exc:
            error = str(exc)
        else:
            session.clear()
            return redirect(url_for("login"), 303)
    return _screen("password.html", "Change password", error=error), 400 if error else 200


def accounts_page():
    error = ""
    if request.method == "POST":
        try:
            action = request.form.get("action", "")
            store().manage(g.principal, action, request.form.get("username", ""),
                           request.form.get("role", ""), _password() if action in ("create", "reset") else "")
        except AccountError as exc:
            error = str(exc)
        else:
            if not still_active():
                session.clear()
                return redirect(url_for("login"), 303)
            return redirect(url_for("accounts_page"), 303)
    return _screen("accounts.html", "Accounts", error=error,
                   accounts=store().accounts(g.principal)), 400 if error else 200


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


def _guard_stream(chunks, accounts, actor, sid):
    """Stop delivering a slow report if access changes after headers went out."""
    check_at = monotonic() + 1
    try:
        for data in chunks:
            if monotonic() >= check_at:
                if accounts.resolve(sid) != actor:
                    return
                check_at = monotonic() + 1
            yield data
    except Exception as exc:
        # Never log database paths, credentials or streaming query parameters.
        import logging
        logging.getLogger(__name__).error("Report stream interrupted (%s)", type(exc).__name__)
        raise RuntimeError("Report interrupted. Sign in and retry.") from None
    finally:
        if hasattr(chunks, "close"):
            chunks.close()


def _headers(response):
    if request.endpoint == "static":
        return response
    if principal() and session.get("sid") and response.status_code < 400:
        try:
            if not still_active():
                response.close()
                response = current_app.response_class("Sign in again.", status=401)
                session.clear()
            elif response.is_streamed:
                response.response = _guard_stream(response.response, store(), principal(), session["sid"])
        except (AccountError, sqlite3.Error, OSError):
            response.close()
            response = current_app.response_class("Account service unavailable.", status=503)
    response.headers.update({
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'",
    })
    return response


def install(app, accounts, routes, validate):
    """Register a closed set of URL, method, view and minimum-role tuples."""
    app.extensions["accounts"] = accounts
    secure = os.getenv("IRS_AUTH_SECURE", "0" if os.name == "nt" else "1") != "0"
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32),
        SESSION_COOKIE_NAME=accounts.app + "_session",
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=secure, PREFERRED_URL_SCHEME="https" if secure else "http",
        SESSION_COOKIE_PATH="/", PERMANENT_SESSION_LIFETIME=SESSION_SECONDS,
        MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    )
    app.jinja_env.globals.update(csrf_field=csrf_field, current_user=principal, is_admin=is_admin)
    permissions = {}
    for path, methods, view, role in [
        ("/login", "GET POST", login, "public"),
        ("/logout", "POST", logout, "User"),
        ("/password", "GET POST", password_page, "User"),
        ("/accounts", "GET POST", accounts_page, "Admin"),
        *routes,
    ]:
        app.add_url_rule(path, view_func=view, methods=methods.split(), provide_automatic_options=False)
        for method in methods.split():
            permissions[view.__name__, method] = role

    @app.before_request
    def authorize():
        if request.endpoint is None or request.endpoint == "static":
            return
        if not request.is_secure and (app.config["SESSION_COOKIE_SECURE"] or
                                      request.remote_addr not in ("127.0.0.1", "::1")):
            abort(403, "Use the secure HTTPS address for this application.")
        method = "GET" if request.method == "HEAD" else request.method
        required = permissions.get((request.endpoint, method))
        if required not in ("public", "User", "Admin"):
            abort(403)
        if required != "public":
            g.principal = accounts.resolve(session.get("sid"))
            if not principal():
                session.clear()
                if method == "GET" and request.endpoint != "data_import_directories":
                    return redirect(url_for("login"))
                abort(401)
            if principal().temporary and request.endpoint not in ("password_page", "logout"):
                if method == "GET":
                    return redirect(url_for("password_page"))
                abort(403)
            if required == "Admin" and not is_admin():
                abort(403)
        if method == "POST":
            _validate_post()
        if request.args and (method == "POST" or request.endpoint in {
                "login", "accounts_page", "password_page", "logout"}):
            abort(400)
        if any(len(request.args.getlist(key)) > 1 for key in request.args):
            abort(400)
        validate()

    @app.errorhandler(Exception)
    def safe_failure(error):
        if isinstance(error, HTTPException):
            return error
        # No exception text, request targets, form data or session details in diagnostics.
        app.logger.error("Request failed (%s, %s)", request.endpoint, type(error).__name__)
        if isinstance(error, (AccountError, sqlite3.Error)):
            return "Service unavailable. Contact the administrator.", 503
        return "Request could not be completed. Contact the administrator.", 500

    app.after_request(_headers)
