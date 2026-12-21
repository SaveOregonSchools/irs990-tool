"""Revisitable local reports and bounded, login-specific navigation state."""
from collections import OrderedDict
from dataclasses import dataclass
import json
import re
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from urllib.parse import urlencode

from flask import current_app, session, url_for

from queries import _ask_runs
from research_access import RESEARCH


# A plugin must be reviewed for read-only, local operation before a GET may
# execute it. Unknown plugins, model calls and live API checks stay POST-only.
LOCAL = frozenset({
    "filings_by_eins", "investigative_discovery", "lobbying_political_activity",
    "ngo_contractors_out", "ngo_core_data_lookup", "ngo_ein_by_name", "ngo_grants_in",
    "ngo_grants_io", "ngo_grants_out", "ngo_related_orgs_sched_r", "nonprofit_deep_dive",
    "olms_counterparty_explorer", "olms_filing_compliance", "olms_grants_paid",
    "olms_import_audit", "olms_irs_match_audit", "olms_union_deep_dive", "olms_vendors_paid",
    "people_lookup_v2",
})


def linkable(key, filters):
    """Only compact public research criteria belong in a bookmark or a GET."""
    if key not in LOCAL or key == "people_lookup_v2":
        return False
    if set(filters) - set(RESEARCH[key].split()) - {"_limit"}:
        return False
    if len(urlencode(filters)) > 1800:
        return False
    for name, value in filters.items():
        if not value:
            continue
        if name in {"payee_name", "name", "purpose", "type_class", "return_all", "discovery_snapshot"}:
            return False
        if name == "_limit" and (not re.fullmatch(r"[0-9]{1,5}", value) or int(value) > 10000):
            return False
        if name in {"ein", "ein_list", "union_ein", "recipient_ein"}:
            if not re.fullmatch(r"\s*[0-9]{2}-?[0-9]{7}\s*", value):
                return False
        if len(value) > 256 or not value.isprintable():
            return False
    return True


TTL = 30 * 60
MAX_ENTRIES = 128
MAX_BYTES = 48 * 1024 * 1024


@dataclass(frozen=True)
class _Page:
    created: float
    binding: tuple
    fields: bytes
    html: bytes

    @property
    def size(self):
        return len(self.fields) + len(self.html)


def _binding(key, kind):
    # A saved page may contain POST controls. Its original CSRF token, login,
    # role and release must all still match. The URL alone confers no access.
    return key, kind, _ask_runs.owner(), session.get("csrf"), _ask_runs.release()


class History:
    """One in-memory store per application. No research data in client cookies."""

    def __init__(self):
        self._pages = OrderedDict()
        self._lock = Lock()

    def _expire(self):
        cutoff = monotonic() - TTL
        while self._pages and next(iter(self._pages.values())).created <= cutoff:
            self._pages.popitem(last=False)

    def save(self, key, kind, fields, html=""):
        token = token_urlsafe(24)
        binding = _binding(key, kind)
        values = json.dumps(fields, ensure_ascii=False).encode()
        body = html.encode()
        if len(values) + len(body) > MAX_BYTES:
            return None
        with self._lock:
            self._expire()
            self._pages[token] = _Page(monotonic(), binding, values, body)
            size = sum(p.size for p in self._pages.values())
            while len(self._pages) > MAX_ENTRIES or size > MAX_BYTES:
                size -= self._pages.popitem(last=False)[1].size
        return token

    def read(self, key, kind, token):
        with self._lock:
            self._expire()
            page = self._pages.get(token)
        if not page or page.binding != _binding(key, kind):
            return None
        return json.loads(page.fields), page.html


def history():
    return current_app.extensions["research_history"]


def private_prefill_url(key, **values):
    token = history().save(key, "prefill", values)
    return url_for("private_prefill", qkey=key, token=token) if token else url_for("query_page", qkey=key)
