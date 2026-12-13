"""Optional release-bound dictionary for substring searches across person sources.

The dictionary supplies candidate spellings only. Existing source indexes find
the rows and the original LIKE predicate still decides every match.
"""
import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing

import common
import query_name_index as exact
from release_bundle import stamp

CACHE = common.APP_ROOT / "cache" / "query-substrings"
VERSION = 1


def _identity(conn):
    from queries.people_lookup import CURATED
    source = exact._identity(conn)
    if not source:
        return None
    return json.dumps([VERSION, source, stamp(exact._path(source)), [row[:2] for row in CURATED]])


def _path(identity):
    return CACHE / (hashlib.sha256(identity.encode()).hexdigest() + ".sqlite")


def attach(conn):
    try:
        identity = _identity(conn)
        if not identity:
            return False
        path = _path(identity)
        files = {schema: file for _, schema, file in conn.execute("PRAGMA database_list")}
        if "substrings" in files:
            if not os.path.samefile(files["substrings"], path):
                return False
        elif path.is_file():
            if not exact.attach(conn):
                return False
            stamp(path)
            conn.execute("ATTACH DATABASE ? AS substrings", (common._readonly_uri(path),))
        else:
            return False
        rows = conn.execute("SELECT identity FROM substrings.metadata LIMIT 2").fetchall()
        if len(rows) != 1 or rows[0][0] != identity:
            return False
        conn.execute("SELECT name FROM substrings.names LIMIT 0")
        return True
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return False


def usable(pattern):
    # Short terms and wildcards still use the original LIKE query.
    return "\x00" not in pattern and bool(re.search(r"[^%_]{3}", pattern))


def candidates(conn, person):
    """Return a bound list of spellings or a subquery for very common terms."""
    if not usable(person) or not attach(conn):
        return None
    pattern = f"%{person}%"
    sql = "SELECT name FROM substrings.names WHERE name LIKE ?"
    try:
        # Evaluate the trigram lookup once for all sources. Large sets stay
        # inside SQLite. A missing JSON extension falls back to the subquery.
        with closing(conn.execute(sql, (pattern,))) as cur:
            names = cur.fetchmany(25001)
        if len(names) <= 25000:
            conn.execute("SELECT value FROM json_each('[]') LIMIT 0")
            return "SELECT value FROM json_each(?)", json.dumps([r[0] for r in names])
    except sqlite3.Error:
        return None
    return sql, pattern


def _terms(source):
    from queries.people_lookup import CURATED
    selects = ["SELECT DISTINCT name FROM indexed.contractors", "SELECT DISTINCT name FROM indexed.recipients"]
    for table, col in [("returns", "in_care_of_name"), *(row[:2] for row in CURATED)]:
        if table in ("vw_contractors", "grants_compat_v1"):
            continue
        if col in {row[1] for row in source.execute(f"PRAGMA main.table_info({table})")}:
            selects.append(f"SELECT DISTINCT upper({col}) AS name FROM irs.{table}")
    return " UNION ".join(selects)


def build():
    with closing(common.connect_ro()) as source:
        if not exact.attach(source):
            raise ValueError("Build the matching exact-name index first.")
        identity = _identity(source)
        destination = _path(identity)
        if destination.exists():
            if attach(source):
                return destination
            raise ValueError("Invalid substring index at " + str(destination))
        destination.parent.mkdir(parents=True, exist_ok=True)
        private = destination.with_suffix("." + uuid.uuid4().hex + ".building")
        try:
            with closing(sqlite3.connect(private.as_uri(), uri=True)) as db:
                db.execute("PRAGMA temp_store=FILE")
                db.execute("PRAGMA cache_size=-131072")
                db.execute("ATTACH DATABASE ? AS irs", (common._readonly_uri(common.DB_PATH),))
                exact_path = exact._path(exact._identity(source))
                db.execute("ATTACH DATABASE ? AS indexed", (common._readonly_uri(exact_path),))
                db.execute("""CREATE VIRTUAL TABLE names USING fts5(
                    name, tokenize='trigram', detail=none, columnsize=0)""")
                # UNION stores a spelling just once across all sources, regardless
                # of the number of times it occurred on a filing or payment.
                db.execute(f"INSERT INTO names SELECT name FROM ({_terms(source)}) WHERE length(name)>=3")
                db.execute("INSERT INTO names(names) VALUES ('integrity-check')")
                db.execute("CREATE TABLE metadata(identity TEXT NOT NULL, terms INTEGER NOT NULL)")
                db.execute("INSERT INTO metadata SELECT ?,count(*) FROM names", (identity,))
                db.commit()
                if db.execute("PRAGMA main.quick_check").fetchone()[0] != "ok" or _identity(source) != identity:
                    raise ValueError("Index failed validation or source changed during build")
            os.replace(private, destination)
        finally:
            private.unlink(missing_ok=True)
        return destination


if __name__ == "__main__":
    print(build())
