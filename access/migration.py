"""Offline IRS990 grant review. Never open a live store or apply a grant."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from uuid import UUID


class ReviewError(ValueError):
    """Safe feedback for private review problems."""


def _memberships(sources):
    stores, files, rows = set(), set(), {}
    for store, source in sources:
        path = Path(source).resolve(strict=True)
        stamp = path.stat()
        identity = (stamp.st_dev, stamp.st_ino)
        if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", store) or store in stores
                or identity in files):
            raise ReviewError("Use distinct store labels and snapshots.")
        stores.add(store)
        files.add(identity)
        if not path.is_file() or any(Path(str(path) + suffix).exists()
                                     for suffix in ("-wal", "-shm", "-journal")):
            raise ReviewError("Use a closed, self-contained SQLite snapshot.")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("PRAGMA user_version").fetchone() != (1,):
                raise ReviewError("Unsupported account snapshot.")
            # Do not enumerate other applications or retrieve credential columns.
            for account, username, temporary, role, enabled in db.execute("""
                SELECT m.account, i.username, i.temporary, m.role, m.enabled
                FROM memberships m LEFT JOIN identities i ON i.id=m.account
                WHERE m.app='irs990' ORDER BY m.account
            """):
                key = (store, account)
                if key in rows or type(account) is not int or account <= 0:
                    raise ReviewError("Invalid or duplicate membership.")
                if (username is not None and not isinstance(username, str)) or not isinstance(role, str):
                    raise ReviewError("Unexpected account data.")
                rows[key] = (username, temporary, role, enabled)
    return stores, rows


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ReviewError("Duplicate review field.")
    return result


def _reviews(path, stores):
    entries = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_fields)
    if not isinstance(entries, list):
        raise ReviewError("Expected a list of identity reviews.")
    reviews, targets = {}, set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
            "store", "account", "username", "uuid", "verified", "approved_role"
        }:
            raise ReviewError("Unexpected review fields.")
        account, uid = entry["account"], entry["uuid"]
        target = UUID(uid) if isinstance(uid, str) else None
        if (not isinstance(entry["store"], str) or entry["store"] not in stores
                or type(account) is not int or account <= 0
                or not isinstance(entry["username"], str) or not entry["username"]
                or type(entry["verified"]) is not bool
                or entry["approved_role"] not in ("User", "Admin", None)
                or not target or not target.int or str(target) != uid):
            raise ReviewError("Invalid identity review.")
        key = (entry["store"], account)
        if key in reviews or uid in targets:
            raise ReviewError("Ambiguous source or target identity.")
        reviews[key] = entry
        targets.add(uid)
    return reviews


def reconcile(sources, reviews_path=None):
    """Produce a private checklist for manual comparison in UserMgr."""
    stores, members = _memberships(sources)
    reviews = _reviews(reviews_path, stores) if reviews_path else {}
    proposals, held = [], []
    for key in sorted(members.keys() | reviews.keys()):
        review = reviews.get(key)
        name, temporary, role, enabled = members.get(key, (None,) * 4)
        row = dict(store=key[0], account=key[1], username=name, role=role)
        if key not in members:
            reason = "no IRS990 membership"
        elif not name or role not in ("Admin", "User"):
            reason = "invalid membership"
        elif enabled != 1:
            reason = "disabled"
        elif temporary != 0:
            reason = "temporary"
        elif not review or not review["verified"] or review["username"] != name:
            reason = "identity unconfirmed"
        elif review["approved_role"] != role:
            reason = "role unapproved or changed"
        else:
            proposals.append(dict(row, uuid=review["uuid"]))
            continue
        held.append(dict(row, reason=reason))
    return {"app_id": "irs990", "proposals": proposals, "held": held}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", nargs=2, action="append", required=True,
                        metavar=("LABEL", "SNAPSHOT"), help="Repeat for distinct offline stores.")
    parser.add_argument("--reviews", help="Private JSON review list. Omit for inventory only.")
    args = parser.parse_args()
    try:
        report = reconcile(args.source, args.reviews)
    except ReviewError as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error, ValueError):
        # Do not copy account details or filesystem paths into diagnostics.
        parser.error("Cannot read the snapshot or reviews. Check the files and UUID format.")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
