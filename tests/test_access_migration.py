"""Synthetic offline stores only."""
from contextlib import closing
import json
import sqlite3
import sys
from uuid import uuid4

import pytest

from access import migration


def snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            PRAGMA user_version=1;
            CREATE TABLE identities(id INTEGER PRIMARY KEY, username TEXT, temporary INTEGER,
                                    password_hash TEXT DEFAULT 'private value');
            CREATE TABLE memberships(app TEXT, account INTEGER, role TEXT, enabled INTEGER);
            CREATE TABLE sessions(digest TEXT, app TEXT);
            CREATE TABLE sibling_workspaces(secret TEXT);
            INSERT INTO identities(id,username,temporary) VALUES
                (1,'owner',0),(2,'reader',0),(3,'disabled',0),(4,'pending',1),(5,'otherapp',0);
            INSERT INTO memberships VALUES
                ('irs990',1,'Admin',1),('irs990',2,'User',1),('irs990',3,'User',0),
                ('irs990',4,'User',1),('cfor',2,'Admin',1),('cfor',5,'Admin',1);
            INSERT INTO sessions VALUES ('private session','cfor'),('old session','irs990');
            INSERT INTO sibling_workspaces VALUES ('private key');
        """)
    return path


def decision(account=2, username="reader", **changes):
    return {**dict(store="shared", account=account, username=username, uuid=str(uuid4()),
                   verified=True, approved_role="User"), **changes}


def reviews(tmp_path, *entries):
    path = tmp_path / "reviews.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def test_inventory_and_review_ignore_credentials_and_other_apps(tmp_path, monkeypatch, capsys):
    path = snapshot(tmp_path / "snapshot")
    before = path.read_bytes()
    connect = sqlite3.connect

    def restricted(database, **kwargs):
        assert database.endswith("?mode=ro&immutable=1")
        db = connect(database, **kwargs)

        def permit(action, table, column, *args):
            if action == sqlite3.SQLITE_READ:
                if table not in ("identities", "memberships") or column == "password_hash":
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        db.set_authorizer(permit)
        return db

    monkeypatch.setattr(sqlite3, "connect", restricted)
    command = ["access.migration", "--source", "shared", str(path)]
    monkeypatch.setattr(sys, "argv", command)
    migration.main()
    inventory = json.loads(capsys.readouterr().out)
    assert not inventory["proposals"] and len(inventory["held"]) == 4
    assert "otherapp" not in json.dumps(inventory)

    admin, user = decision(1, "owner", approved_role="Admin"), decision()
    review = reviews(tmp_path, admin, user, decision(3, "disabled"), decision(4, "pending"),
                     decision(5, "otherapp", approved_role="Admin"))
    monkeypatch.setattr(sys, "argv", command + ["--reviews", str(review)])
    migration.main()
    result = json.loads(capsys.readouterr().out)
    assert result["app_id"] == "irs990"
    assert result["proposals"] == [
        dict(store="shared", account=1, username="owner", uuid=admin["uuid"], role="Admin"),
        dict(store="shared", account=2, username="reader", uuid=user["uuid"], role="User"),
    ]
    assert [r["reason"] for r in result["held"]] == ["disabled", "temporary", "no IRS990 membership"]
    assert "otherapp" not in json.dumps(result)
    assert path.read_bytes() == before
    assert set(tmp_path.iterdir()) == {path, review}


def test_cross_store_and_stale_reviews(tmp_path):
    inputs = [("shared", snapshot(tmp_path / "one")), ("secondary", snapshot(tmp_path / "two"))]
    for review in (decision(verified=False), decision(username="stale"), decision(approved_role=None),
                   decision(approved_role="Admin")):
        result = migration.reconcile(inputs, reviews(tmp_path, review))
        assert result["proposals"] == [] and len(result["held"]) == 8
    user = decision()
    result = migration.reconcile(inputs, reviews(tmp_path, user))
    assert [r["store"] for r in result["proposals"]] == ["shared"]
    with pytest.raises(ValueError, match="Ambiguous"):
        migration.reconcile(inputs, reviews(tmp_path, user, {**user, "store": "secondary"}))
    with pytest.raises(ValueError, match="Ambiguous"):
        migration.reconcile(inputs, reviews(tmp_path, user, decision()))


@pytest.mark.parametrize("override", [
    {"uuid": "wrong"}, {"uuid": "00000000-0000-0000-0000-000000000000"},
    {"verified": "true"}, {"account": True}, {"store": "unknown"}, {"approved_role": "Manager"},
    {"extra": "unexpected"},
])
def test_invalid_reviews(tmp_path, override):
    path = snapshot(tmp_path / "snapshot")
    with pytest.raises(ValueError):
        migration.reconcile([("shared", path)], reviews(tmp_path, decision(**override)))


def test_invalid_snapshot_or_review_has_no_partial_output(tmp_path, monkeypatch, capsys):
    path = snapshot(tmp_path / "snapshot")
    with pytest.raises(ValueError):
        migration.reconcile([("first", path), ("second", path)])
    review = tmp_path / "reviews.json"
    review.write_text('[{"verified":false,"verified":true}]', encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["review", "--source", "shared", str(path), "--reviews", str(review)])
    with pytest.raises(SystemExit) as exc:
        migration.main()
    error = capsys.readouterr()
    assert exc.value.code == 2 and not error.out and "Duplicate review field" in error.err
    (tmp_path / "snapshot-wal").touch()
    with pytest.raises(ValueError, match="self-contained"):
        migration.reconcile([("shared", path)])
