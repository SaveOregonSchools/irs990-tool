"""Ephemeral browser-scoped result snapshots and cooperative query cancellation."""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from secrets import token_urlsafe
from threading import Event, Lock
from time import monotonic
import os

from flask import has_request_context
from access.web import principal, still_active

import common
from queries._ask_types import Answer

MAX_ROWS = 10000
MAX_BYTES = 8 * 1024 * 1024
CACHE_BYTES = 48 * 1024 * 1024
TTL = 1800
_LOCK = Lock()
_RUNS = OrderedDict()
_JOBS = {}
_active = ContextVar("ask_job", default=None)


def owner():
    if not has_request_context():
        return "direct"
    user = principal()
    if not user:
        raise ValueError("An active session is required for research.")
    return user.user_id, user.session_id, user.role


def release():
    # The app activates sealed databases by path. Include file identities to
    # reject in-place replacements too, including when no review overlay exists.
    from fac_bulk import DEFAULT_FAC_DB_PATH
    from queries import _filing_sources, _risk_screening, _risk_network
    paths = [common.DB_PATH, common.GRANT_WORK_DB_PATH, common.GRANT_REVIEW_DB_PATH, common.OLMS_DB_PATH,
             Path(str(common.DB_PATH) + ".schedule-r.db"), DEFAULT_FAC_DB_PATH,
             _risk_screening.default_screening_db_path(), _filing_sources.SOURCE_INVENTORY_DB_PATH,
             _risk_network.risk_network_path(common.current_db_path()), os.getenv("IRS_BASE_GRAPH_DB_PATH")]
    stamp = []
    for value in paths:
        if value:
            try:
                stat = Path(value).stat()
                stamp.append((str(value), stat.st_ino, stat.st_size, stat.st_mtime_ns))
            except OSError:
                stamp.append((str(value), None))
    return tuple(stamp)


@dataclass
class Job:
    deadline: float
    label: str = "Identifying the organization and question"
    cancelled: Event = field(default_factory=Event)

    def interrupted(self):
        return self.cancelled.is_set() or monotonic() >= self.deadline

    def check(self):
        if self.cancelled.is_set():
            raise ValueError("Research cancelled. No partial result was saved.")
        if self.interrupted():
            raise ValueError("Time limit reached. Try one EIN or a shorter date range.")


def check(label=None):
    job = _active.get()
    if job:
        job.check()
        if label:
            job.label = label


def remaining(timeout):
    check()
    job = _active.get()
    return min(timeout, max(0.1, job.deadline - monotonic())) if job else timeout


@contextmanager
def running(key):
    job = Job(monotonic() + 90)
    ident = (owner(), key or token_urlsafe())
    with _LOCK:
        if ident in _JOBS:
            raise ValueError("This question is already running.")
        _JOBS[ident] = job
    a = _active.set(job)
    b = common.read_interrupt.set(job.interrupted)
    try:
        yield job
    finally:
        common.read_interrupt.reset(b)
        _active.reset(a)
        with _LOCK:
            _JOBS.pop(ident, None)


def job_status(form):
    with _LOCK:
        job = _JOBS.get((owner(), form.get("job")))
        if not job:
            return {"running": False}
        if form.get("cancel") == "1":
            job.cancelled.set()
        return {"running": True, "stage": "Cancelling…" if job.cancelled.is_set() else job.label}


@dataclass
class Result:
    answer: Answer
    plan: dict
    sql: str = ""
    history: tuple = ()
    token: str = ""
    error: str = ""
    draft: bool = False
    elapsed: float = 0


@dataclass(frozen=True)
class _Snapshot:
    created: float
    owner: str | tuple
    stamp: tuple
    size: int
    rows: tuple
    details: Result


def freeze(result, stamp):
    check("Preparing evidence and export")
    answer = result.answer
    rows = tuple(tuple(row) for row in answer.rows)
    if any(len(row) != len(answer.headers) for row in rows):
        raise ValueError("Record columns did not match the evidence headings.")
    # Keep one immutable row set for previews and exports. Count the entire
    # presentation (including SQL, summary, history and notes) in the same cap.
    details = deepcopy(replace(result, answer=replace(answer, rows=[])))
    size = len(repr(details).encode())
    size += sum(len(repr(row).encode()) + 64 + 24 * len(row) for row in rows)
    if size > MAX_BYTES or len(rows) > MAX_ROWS:
        raise ValueError("The result is too large. Narrow the question or reduce the SQL limit.")
    if stamp != release():
        raise ValueError("Data changed during this request. Please run it again.")
    if has_request_context() and not still_active():
        raise ValueError("Access expired. No result was saved.")
    check()
    result.token = token_urlsafe(24)
    entry = _Snapshot(monotonic(), owner(), stamp, size, rows, details)
    with _LOCK:
        _RUNS[result.token] = entry
        while (len(_RUNS) > 64 or sum(x.size for x in _RUNS.values()) > CACHE_BYTES
               or next(iter(_RUNS.values())).created < monotonic() - TTL):
            _RUNS.popitem(last=False)


def _snapshot(token):
    with _LOCK:
        snapshot = _RUNS.get(token)
    if (not snapshot or snapshot.owner != owner() or snapshot.created <= monotonic() - TTL
            or snapshot.stamp != release()):
        raise ValueError("This result expired or the data changed. Run the question again.")
    return snapshot


def lookup(token):
    snapshot = _snapshot(token)
    result = snapshot.details
    plan = {**deepcopy(result.plan), "cohort": list(result.answer.cohort)}
    return tuple(result.answer.headers), snapshot.rows, plan, result.history


def restore(token):
    """Rebuild a display result without extending its life or sharing mutable state."""
    snapshot = _snapshot(token)
    result = deepcopy(snapshot.details)
    result.token = token
    result.answer.rows = list(snapshot.rows)
    return result
