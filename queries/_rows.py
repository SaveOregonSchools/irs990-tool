"""Bound ordered previews and project names in small batches on full exports."""

import marshal
import sqlite3
from contextlib import closing, nullcontext

import common
from queries import _org_names


def open_report():
    """Allow large ORDER BY operations to spill and close the source on cancellation."""
    return closing(common.connect_ro(disk_temp=True))


def subsets(return_all, eins):
    if return_all:
        yield []
    else:
        for i in range(0, len(eins), 300):
            yield eins[i:i + 300]


BATCH_SIZE = 512


def _dedup_key(row):
    # Local SQLite scalars only, never deserialized. Format 2 encodes by value
    # without tracking object references. Preserve 1 == 1.0 and NULL == NULL.
    values = tuple(int(v) if isinstance(v, float) and v.is_integer() else v for v in row)
    return marshal.dumps(values, 2)


def stream(conn, statements, headers, *, prefix="filer_", recipients=False,
           project=True, limit=None, max_rows=None, dedupe=False, stats=None):
    """Consume a shared raw row budget before deduplication and name projection.

    Only callers explicitly requesting exact statistics exhaust the raw cap.
    An unnamed temporary database keeps exact deduplication off the source
    connection and bounds Python memory even for a million-row CSV.
    """
    remaining = max_rows if max_rows is not None else limit
    if limit is not None and not dedupe and stats is None:
        remaining = min(limit, remaining)
    raw = unique = 0
    lookup = _org_names.NameLookup(conn) if project else None
    temporary = closing(sqlite3.connect("")) if dedupe else nullcontext()
    with temporary as seen:
        if seen is not None:
            # Keep the temporary B-tree hot for typical exports. Larger sets
            # spill to the private temporary file without changing the source DB.
            seen.execute("PRAGMA cache_size=-16384")
            seen.execute("CREATE TABLE seen (value BLOB PRIMARY KEY) WITHOUT ROWID")
        for sql, params in statements:
            if remaining is not None:
                if remaining <= 0:
                    break
                sql += "\nLIMIT ?"
                params = [*params, remaining]
            with closing(conn.execute(sql, params)) as cursor:
                while True:
                    size = BATCH_SIZE
                    if limit is not None and stats is None:
                        size = min(size, limit - unique)
                    batch = cursor.fetchmany(size)
                    if not batch:
                        break
                    raw += len(batch)
                    if remaining is not None:
                        remaining -= len(batch)
                    if seen is not None:
                        batch = [r for r in batch if seen.execute(
                            "INSERT OR IGNORE INTO seen VALUES (?)", (_dedup_key(r),)
                        ).rowcount]
                    count = len(batch)
                    if limit is not None:
                        batch = batch[:max(0, limit - unique)]
                    unique += count
                    if project and batch:
                        _org_names.project_rows(conn, headers, batch, prefix=prefix,
                                                recipients=recipients, lookup=lookup)
                    yield from batch
                    if limit is not None and unique >= limit and stats is None:
                        return
    if stats is not None:
        stats.update(last_rowcount=unique, capped=max_rows is not None and raw >= max_rows,
                     deduped=raw != unique)
