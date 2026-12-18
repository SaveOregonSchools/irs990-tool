"""Local SQLite identities. Applications share credentials only by choosing the same store.
Membership, role and browser sessions are always per application.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from werkzeug.security import check_password_hash, generate_password_hash


SCHEMA = """
CREATE TABLE identities(
    id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL, temporary INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE memberships(
    app TEXT NOT NULL, account INTEGER NOT NULL REFERENCES identities(id),
    role TEXT NOT NULL CHECK(role IN ('Admin','User')), enabled INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(app,account)
);
CREATE TABLE sessions(
    digest TEXT PRIMARY KEY, app TEXT NOT NULL, account INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    FOREIGN KEY(app,account) REFERENCES memberships(app,account)
);
CREATE TABLE attempts(at INTEGER NOT NULL, subject TEXT NOT NULL, source TEXT NOT NULL);
CREATE INDEX attempts_at ON attempts(at);
PRAGMA user_version=1;
"""
SESSION_SECONDS = 12 * 3600
WINDOW = 900


class AccountError(ValueError):
    """Safe to display."""


class Throttled(AccountError):
    """Temporary login rate limit."""


def digest(value):
    return sha256(value.encode()).hexdigest()


def normalize(name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@+-]{1,79}", name.strip()):
        raise AccountError("Use 2–80 letters, numbers or . _ @ + - for the login name.")
    return name.strip().lower()


def password_hash(password):
    if not 15 <= len(password) <= 256 or not password.strip():
        raise AccountError("Use a passphrase between 15 and 256 characters.")
    return generate_password_hash(password, method="scrypt:32768:8:3")


@dataclass(frozen=True)
class Principal:
    id: int
    username: str
    role: str
    temporary: bool
    session_id: str

    @property
    def admin(self):
        return self.role == "Admin" and not self.temporary


def private_file(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix" and path.parent.stat().st_mode & 0o077:
        raise AccountError("Use a private directory with permissions 0700.")
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))


class Store:
    def __init__(self, directory, app_id):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", app_id):
            raise AccountError("Invalid application identifier.")
        self.app = app_id
        self.path = Path(directory).expanduser().resolve() / "accounts.sqlite3"

    @contextmanager
    def connect(self, *, write=False):
        if self.path.is_symlink() or not self.path.is_file():
            raise AccountError("The account directory has not been initialized.")
        if os.name == "posix" and (self.path.stat().st_mode | self.path.parent.stat().st_mode) & 0o077:
            raise AccountError("Account directory permissions must be private.")
        uri = self.path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=8)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise AccountError("Unsupported account store.")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def initialize(self, username, password):
        """Offline only. No web request creates the database or the first Admin."""
        name, hashed = normalize(username), password_hash(password)
        if not self.path.exists():
            private_file(self.path)
            with closing(sqlite3.connect(self.path)) as db:
                db.executescript(SCHEMA)
        with self.connect(write=True) as db:
            if db.execute("SELECT 1 FROM memberships WHERE app=?", (self.app,)).fetchone():
                raise AccountError("This application already has accounts.")
            self._create(db, name, hashed, "Admin", temporary=False)

    def _create(self, db, name, hashed, role, *, temporary):
        if db.execute("SELECT 1 FROM identities WHERE username=?", (name,)).fetchone():
            raise AccountError("Name unavailable. Only the host operator can link an existing account.")
        uid = db.execute("INSERT INTO identities(username,password_hash,temporary) VALUES (?,?,?)",
                         (name, hashed, temporary)).lastrowid
        db.execute("INSERT INTO memberships(app,account,role) VALUES (?,?,?)", (self.app, uid, role))

    def grant(self, username, role):
        """Offline only. A web Admin cannot enroll someone from another app."""
        with self.connect(write=True) as db:
            user = db.execute("SELECT id FROM identities WHERE username=? AND temporary=0",
                              (normalize(username),)).fetchone()
            if not user or role not in ("Admin", "User"):
                raise AccountError("Check the account, password setup and role.")
            if db.execute("SELECT 1 FROM memberships WHERE app=? AND account=?", (self.app, user[0])).fetchone():
                raise AccountError("Already enrolled.")
            if role != "Admin" and not db.execute(
                    "SELECT 1 FROM memberships WHERE app=? AND role='Admin' AND enabled", (self.app,)).fetchone():
                raise AccountError("Enroll an Admin first.")
            db.execute("INSERT INTO memberships(app,account,role) VALUES (?,?,?)", (self.app, user[0], role))

    def recover(self, username, password):
        """Offline host-owner reset. Revokes sessions in every linked application."""
        with self.connect(write=True) as db:
            row = self._member(db, normalize(username))
            self._replace_password(db, row, password, temporary=False)

    def _member(self, db, name):
        row = db.execute("""SELECT i.*,m.role,m.enabled FROM memberships m
                            JOIN identities i ON i.id=m.account WHERE m.app=? AND i.username=?""",
                         (self.app, name)).fetchone()
        if not row:
            raise AccountError("Account not found.")
        return row

    def _replace_password(self, db, row, password, *, temporary):
        if check_password_hash(row["password_hash"], password):
            raise AccountError("Choose a different password.")
        db.execute("UPDATE identities SET password_hash=?,temporary=? WHERE id=?",
                   (password_hash(password), temporary, row["id"]))
        db.execute("DELETE FROM sessions WHERE account=?", (row["id"],))
        db.execute("DELETE FROM attempts WHERE subject=?", (digest(row["username"]),))

    def _session(self, db, sid):
        row = db.execute("""SELECT i.id,i.username,m.role,i.temporary FROM sessions s
                            JOIN memberships m ON (m.app,m.account)=(s.app,s.account)
                            JOIN identities i ON i.id=s.account
                            WHERE s.app=? AND s.digest=? AND s.expires>? AND m.enabled""",
                         (self.app, sid, int(time.time()))).fetchone()
        return Principal(*row, sid) if row else None

    def resolve(self, token):
        if token:
            with self.connect() as db:
                return self._session(db, digest(token))

    def login(self, username, password, source, previous=None):
        name = username.strip().lower()[:81]
        subject, origin, now = digest(name), digest(source), int(time.time())
        # Serialize check and increment across threads and apps, including unknown names.
        with self.connect(write=True) as db:
            db.execute("DELETE FROM attempts WHERE at<=?", (now - WINDOW,))
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            names, sources = db.execute(
                "SELECT count(*) FILTER(WHERE subject=?),count(*) FILTER(WHERE source=?) FROM attempts",
                (subject, origin)).fetchone()
            if names >= 6 or sources >= 40:
                raise Throttled("Too many attempts. Wait 15 minutes before trying again.")
            try:
                row = self._member(db, normalize(name))
            except AccountError:
                row = None
            # Do comparable work for unknown logins.
            hashed = row["password_hash"] if row else "scrypt:32768:8:3$unused$0"
            valid = check_password_hash(hashed, password[:256])
            if not valid or not row or not row["enabled"] or len(password) > 256:
                db.execute("INSERT INTO attempts VALUES(?,?,?)", (now, subject, origin))
                return None
            token = secrets.token_urlsafe(32)
            db.execute("DELETE FROM attempts WHERE subject=?", (subject,))
            if previous:
                db.execute("DELETE FROM sessions WHERE digest=? AND app=?", (digest(previous), self.app))
            db.execute("INSERT INTO sessions VALUES(?,?,?,?)",
                       (digest(token), self.app, row["id"], now + SESSION_SECONDS))
            return token

    def logout(self, actor):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM sessions WHERE digest=? AND app=?", (actor.session_id, self.app))

    def change_password(self, actor, current, password):
        with self.connect(write=True) as db:
            row = self._member(db, actor.username)
            if self._session(db, actor.session_id) != actor or not check_password_hash(row["password_hash"], current):
                raise AccountError("Check your current password.")
            self._replace_password(db, row, password, temporary=False)

    def accounts(self, actor):
        with self.connect() as db:
            self._admin(db, actor)
            return db.execute("""SELECT i.username,m.role,m.enabled,i.temporary,
                                (SELECT count(*) FROM memberships WHERE account=i.id)>1 AS shared
                                FROM identities i JOIN memberships m ON m.account=i.id
                                WHERE m.app=? ORDER BY i.username""", (self.app,)).fetchall()

    def _admin(self, db, actor):
        if not actor.admin or self._session(db, actor.session_id) != actor:
            raise AccountError("Administrator access required.")

    def manage(self, actor, action, username, role="", password=""):
        name = normalize(username)
        with self.connect(write=True) as db:
            self._admin(db, actor)
            if action in ("create", "role") and role not in ("Admin", "User"):
                raise AccountError("Select Admin or User.")
            if action == "create":
                self._create(db, name, password_hash(password), role, temporary=True)
                return
            row = self._member(db, name)
            uid = row["id"]
            if action == "reset":
                if db.execute("SELECT 1 FROM memberships WHERE account=? AND app<>?", (uid, self.app)).fetchone():
                    raise AccountError("Only the host operator can reset a shared account.")
                self._replace_password(db, row, password, temporary=True)
            elif action == "role":
                db.execute("UPDATE memberships SET role=? WHERE app=? AND account=?", (role, self.app, uid))
            elif action in ("enable", "disable"):
                db.execute("UPDATE memberships SET enabled=? WHERE app=? AND account=?",
                           (action == "enable", self.app, uid))
            else:
                raise AccountError("Choose an account action.")
            if not db.execute("""SELECT 1 FROM memberships JOIN identities ON account=id
                                 WHERE app=? AND role='Admin' AND enabled AND NOT temporary""",
                              (self.app,)).fetchone():
                raise AccountError("Keep at least one active Admin with a permanent password.")
            db.execute("DELETE FROM sessions WHERE app=? AND account=?", (self.app, uid))

    def snapshot(self, destination):
        """Online backup or offline restore into a new private directory only."""
        with self.connect() as db:
            private_file(destination.path)
            with closing(sqlite3.connect(destination.path)) as copy, copy:
                db.backup(copy)
                copy.execute("DELETE FROM sessions")
                copy.execute("DELETE FROM attempts")
                if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or copy.execute(
                        "PRAGMA foreign_key_check").fetchone():
                    raise AccountError("Snapshot failed integrity checks.")
