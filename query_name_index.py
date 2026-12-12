"""Build and use optional, release-specific exact-name indexes for the console.

Run this module once per installed release. The source connection stays read-only.
Only candidate keys are indexed. Queries recheck names against the source views.
"""
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import common
from queries._org_names import contractor_sql
from release_bundle import stamp


CACHE = common.APP_ROOT / "cache" / "query-names"
VERSION = 2


def _identity(conn):
    files = {schema: path for _, schema, path in conn.execute("PRAGMA database_list")}
    if not files.get("main") or Path(files["main"]).resolve() != common.DB_PATH:
        return None
    review = common.GRANT_REVIEW_DB_PATH
    if review != (Path(files["grant_review"]).resolve() if files.get("grant_review") else None):
        return None
    return json.dumps([VERSION, stamp(common.DB_PATH), stamp(review) if review else None])


def _path(identity):
    return CACHE / (hashlib.sha256(identity.encode()).hexdigest() + ".sqlite")


def build():
    """Stage sorted candidate keys, check the source again and publish atomically."""
    with closing(common.connect_ro()) as source:
        identity = _identity(source)
        if not identity:
            raise ValueError("Unexpected name index source")
        destination = _path(identity)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if attach(source):
                return destination
            raise ValueError("An invalid query index already exists at " + str(destination))
        private = destination.with_suffix("." + uuid.uuid4().hex + ".building")
        try:
            with closing(sqlite3.connect(private)) as db:
                db.execute("PRAGMA temp_store=FILE")
                db.execute("PRAGMA cache_size=-131072")
                # The legacy compatibility view has no payment ID. Use its
                # indexed filing join and recheck every payment in the filing.
                sources = {
                    "contractors": f"SELECT UPPER({contractor_sql(source,'vc')}), vc.id FROM vw_contractors vc",
                    "recipients": f"SELECT UPPER(recipient_name), {recipient_key()} FROM {recipient_source()}",
                }
                for table, sql in sources.items():
                    db.execute("CREATE TEMP TABLE candidates (name TEXT, key)")
                    cursor = source.execute(sql)
                    while rows := cursor.fetchmany(20000):
                        db.executemany("INSERT INTO candidates VALUES (?,?)", rows)
                    db.execute(f"CREATE TABLE {table}(name TEXT,key,PRIMARY KEY(name,key)) WITHOUT ROWID")
                    db.execute(f"""INSERT INTO {table} SELECT DISTINCT name,key FROM candidates
                        WHERE name<>'' AND key IS NOT NULL ORDER BY name,key""")
                    db.execute("DROP TABLE candidates")
                    db.commit()
                db.execute("CREATE TABLE metadata(identity TEXT NOT NULL)")
                db.execute("INSERT INTO metadata VALUES (?)", (identity,))
                db.commit()
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or _identity(source) != identity:
                    raise ValueError("Index failed validation or its source changed")
            os.replace(private, destination)
        finally:
            private.unlink(missing_ok=True)
        return destination


def attach(conn):
    """An absent, stale or incomplete cache must leave the original search usable."""
    try:
        identity = _identity(conn)
        if not identity:
            return False
        path = _path(identity)
        files = {name: value for _, name, value in conn.execute("PRAGMA database_list")}
        if "query_names" in files:
            if Path(files["query_names"]).resolve() != path.resolve():
                return False
        elif path.is_file():
            stamp(path)
            conn.execute("ATTACH DATABASE ? AS query_names", (path.as_uri() + "?mode=ro&immutable=1",))
        else:
            return False
        versions = conn.execute("SELECT identity FROM query_names.metadata LIMIT 2").fetchall()
        if len(versions) != 1 or versions[0][0] != identity:
            return False
        for table in ("contractors", "recipients"):
            conn.execute(f"SELECT name,key FROM query_names.{table} LIMIT 0")
        return True
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return False


def recipient_source():
    return "temp.grant_search_rows" if common.GRANT_REVIEW_DB_PATH else "grants_compat_v1"


def recipient_key():
    return "grant_id" if common.GRANT_REVIEW_DB_PATH else "filing_id"


def candidate_filter(table, alias):
    """Bound the original exact-name predicate with indexed IDs. Bind the name separately."""
    if table == "vw_contractors":
        return f"{alias}.id IN (SELECT key FROM query_names.contractors WHERE name=UPPER(?))"
    if table == "grants_compat_v1":
        return f"{alias}.{recipient_key()} IN (SELECT key FROM query_names.recipients WHERE name=UPPER(?))"
    raise ValueError("Unsupported candidate source")


if __name__ == "__main__":
    print(build())
