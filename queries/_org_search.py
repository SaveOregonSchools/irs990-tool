"""Indexed organization-name candidates, verified against the selected IRS release."""
import re
import sqlite3
from typing import Dict, List, Tuple

from common import attach_grant_work_ro
from queries._org_names import NameLookup, _object_exists, batches


_FTS_SOURCE = """grant_work.org_identity_fts
    JOIN grant_work.org_identity i ON i.identity_id=org_identity_fts.rowid
    JOIN returns r ON r.filing_id=i.filing_id AND r.ein=i.ein"""
_FTS_MATCH = "org_identity_fts MATCH ? AND i.source IN ('returns_org_name','returns_dba_name')"


def _name_source(conn):
    source = "returns AS r"
    if _index_exists(conn, "idx_returns_org_name_nocase"):
        source += " INDEXED BY idx_returns_org_name_nocase"
    return source


def _index_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ? AND type = 'index' LIMIT 1",
        [name],
    ).fetchone()
    return bool(row)


def _search_phrase(value: str) -> str:
    # Keep word order, repeated words and initials, including beyond word six.
    return " ".join(re.findall(r"[^\W_]+", (value or "").casefold()))


def _name_relevance(org_name: str, phrase: str) -> int:
    name = _search_phrase(org_name)
    if not name or not phrase:
        return 0
    if name == phrase:
        return 100
    if name.startswith(phrase):
        return 90
    if name.startswith("the " + phrase):
        return 85
    if phrase in name:
        return 75
    return 0


def _latest_canonical_by_ein(conn, eins: List[str]) -> Dict[str, Tuple]:
    clean = [ein for ein in dict.fromkeys(eins) if ein]
    if not clean:
        return {}
    placeholders = ",".join("?" for _ in clean)
    sql = f"""
    SELECT ein, tax_year, return_type, filing_id
    FROM (
      SELECT
        ein,
        tax_year,
        return_type,
        filing_id,
        ROW_NUMBER() OVER (
          PARTITION BY ein
          ORDER BY tax_year DESC, filing_id DESC
        ) AS rn
      FROM canonical_by_ein_year
      WHERE ein IN ({placeholders})
    )
    WHERE rn = 1
    """
    return {ein: (tax_year, return_type, filing_id)
            for ein, tax_year, return_type, filing_id in conn.execute(sql, clean)}


def _search_orgs_with_clause(conn, phrase, source, where_sql, where_params, limit, *, prefix=False):
    fetch_limit = max(limit * 20, 250)
    lookup = NameLookup(conn)
    rows = list(lookup.select(
        source, f"WHERE {where_sql} LIMIT ?", [*where_params, fetch_limit], "r.city, r.state"
    ))
    latest = _latest_canonical_by_ein(conn, [row[1] for row in rows])

    # Check one header per distinct name, preferring the latest canonical filing.
    candidates = {}
    for row in rows:
        filing_id, ein, first, second, full, *_ = row
        if ein not in latest:
            continue
        # A partial full-text hit may only contain half the search. Check the
        # stored fields before opening any XML, then verify the legal name below.
        if not prefix and phrase not in _search_phrase(full or f"{first or ''} {second or ''}"):
            continue
        key = ein, first, second, full
        if key not in candidates or filing_id == latest[ein][2]:
            candidates[key] = row

    best: Dict[str, Dict] = {}
    for identity, city, state in lookup.resolve(candidates.values()):
        filing_id, ein, org_name = identity.filing_id, identity.ein, identity.legal
        # A first-line match is only a candidate. Check the entire search
        # against the actual filed name, including any continuation.
        relevance = _name_relevance(org_name, phrase)
        if not relevance or (prefix and relevance < 85):
            continue
        tax_year, return_type, latest_id = latest[ein]
        item = {
            "ein": ein,
            "org_name": org_name,
            "city": city,
            "state": state,
            "tax_year": tax_year,
            "return_type": return_type,
            "relevance": relevance,
        }
        existing = best.get(ein)
        if (not existing or relevance > existing["relevance"]
                or (relevance == existing["relevance"] and filing_id == latest_id)):
            best[ein] = item

    return sorted(
        best.values(),
        key=lambda row: (
            -int(row.get("relevance") or 0),
            -int(row.get("tax_year") or 0),
            str(row.get("org_name") or ""),
            str(row.get("ein") or ""),
        ),
    )[:limit]


def _prefix_clause(name, phrase, variants=()):
    # Use the NOCASE index for both normal prefixes and possible line breaks.
    # An exact first line can be much shorter than the full search phrase.
    raw = " ".join(name.replace("%", " ").replace("_", " ").split()).casefold()
    prefixes = list(dict.fromkeys((raw, phrase, "the " + raw, "the " + phrase, *variants)))
    parts = {p[:match.end()].strip() for p in prefixes if "%" not in p
             for match in re.finditer(r"[ -]", p)}
    clauses = ["r.org_name LIKE ?" for _ in prefixes]
    if parts:
        clauses.append("r.org_name COLLATE NOCASE IN (" + ",".join("?" for _ in parts) + ")")
    return " OR ".join(clauses), [p + "%" for p in prefixes] + sorted(parts)


def _full_text_queries(phrase):
    yield f'display_name : "{phrase}"*'
    # Legacy indexes store each line separately. If the phrase crosses the
    # break, at least one half must still occur entirely within a single line.
    words = phrase.split()
    if len(words) > 1:
        middle = len(words) // 2
        left, right = " ".join(words[:middle]), " ".join(words[middle:])
        yield f'display_name : ("{left}" OR "{right}"*)'


def search(conn, name: str, limit: int = 25) -> List[Dict]:
    phrase = _search_phrase(name)
    if len(phrase) < 2 or len(name) > 256:
        return []

    if not (_object_exists(conn, "returns") and _object_exists(conn, "canonical_by_ein_year")):
        return []

    source = _name_source(conn)
    where, params = _prefix_clause(name, phrase)
    prefix_results = _search_orgs_with_clause(conn, phrase, source, where, params, limit, prefix=True)
    if prefix_results:
        return prefix_results

    # The optional full-text index provides leads for inside-name matches.
    # Recheck both filing and EIN against this release, and display only its names.
    try:
        if attach_grant_work_ro(conn):
            for query in _full_text_queries(phrase):
                matches = _search_orgs_with_clause(
                    conn, phrase, _FTS_SOURCE, _FTS_MATCH, [query], limit,
                )
                if matches:
                    return matches
    except sqlite3.OperationalError:
        # Older grant-work databases can omit FTS5.
        pass

    # Preserve substring matching (including mid-word) on older databases.
    return _search_orgs_with_clause(
        conn, phrase, source, "r.org_name LIKE ?", [f"%{phrase}%"], limit,
    )


class FilingSearch:
    """Indexed candidates from all filings, including older names and amendments."""

    def __init__(self, conn, state, min_year, max_year):
        self.lookup = NameLookup(conn)
        self.source = _name_source(conn)
        self.filters = ""
        self.params = []
        if state:
            self.filters += " AND r.state=?"
            self.params.append(state)
        if min_year is not None and max_year is not None:
            self.filters += " AND r.tax_year BETWEEN ? AND ?"
            self.params.extend((min_year, max_year))
        self._aliases = None
        self._has_alias_index = False
        self._prefix_rows = None

    def _select(self, source, where, params, limit):
        fields = ["r.state", "r.website", "r.tax_year", "r.in_care_of_name"]
        extra = ", ".join(f if f[2:] in self.lookup.columns else "NULL" for f in fields)
        return self.lookup.select(
            source, f"WHERE ({where}){self.filters} LIMIT ?", [*params, *self.params, limit], extra,
        )

    def _fts(self, query, limit):
        try:
            if attach_grant_work_ro(self.lookup.conn):
                yield from self._select(_FTS_SOURCE, _FTS_MATCH, [query], limit)
        except sqlite3.OperationalError:
            # An older sidecar can omit the optional FTS5 index.
            return

    def _alias_index(self):
        # Read the sparse corrections once per submitted list. Without the
        # optional sidecar, include certified unchanged DBAs from the evidence
        # table, driving the join by its filing IDs, never a scan of returns.
        queries = []
        if self.lookup.has_source:
            queries.append("SELECT filing_id,dba_name FROM grant_filer_name_source WHERE dba_name<>''")
        if self.lookup.has_facts and "dba_name" in self.lookup.columns and not self._has_alias_index:
            queries.append("""SELECT r.filing_id,r.dba_name FROM grant_filer_identity_evidence v
                CROSS JOIN returns r ON r.filing_id=v.filing_id AND r.ein=v.ein WHERE r.dba_name<>''""")
        aliases = {}
        for sql in queries:
            for fid, alias in self.lookup.conn.execute(sql):
                key = _search_phrase(alias).removeprefix("the ").split()
                if key:
                    aliases.setdefault(key[0], []).append(fid)
        return aliases

    def _alternates(self, phrase, limit):
        if self._aliases is None:
            try:
                self._has_alias_index = attach_grant_work_ro(self.lookup.conn) and bool(self.lookup.conn.execute(
                    "SELECT 1 FROM grant_work.sqlite_master WHERE name='idx_org_identity_name'"
                ).fetchone())
            except sqlite3.OperationalError:
                self._has_alias_index = False
            self._aliases = self._alias_index()
        ids = self._aliases.get(phrase.split()[0], [])
        for batch in batches(ids):
            where = "r.filing_id IN (" + ",".join("?" for _ in batch) + ")"
            yield from self._select("returns r", where, batch, limit)
        if "in_care_of_name" in self.lookup.columns:
            # GLOB on the UPPER expression can use idx_returns_in_care_upper.
            pattern = "*".join(phrase.upper().split()) + "*"
            source = "returns r"
            if _index_exists(self.lookup.conn, "idx_returns_in_care_upper"):
                source += " INDEXED BY idx_returns_in_care_upper"
            yield from self._select(
                source, "UPPER(r.in_care_of_name) GLOB ? OR UPPER(r.in_care_of_name) GLOB ?",
                [pattern, "THE " + pattern], limit,
            )
        # An alias is an equality candidate. A common word in the middle of
        # thousands of legal names is irrelevant here and costly to retrieve.
        if self._has_alias_index:
            pattern = phrase.upper() + "*"
            yield from self._select(
                """grant_work.org_identity i INDEXED BY idx_org_identity_name
                   JOIN returns r ON r.filing_id=i.filing_id AND r.ein=i.ein""",
                "(i.name_norm GLOB ? OR i.name_norm GLOB ?) AND i.source='returns_dba_name'",
                [pattern, "THE " + pattern], limit,
            )
        else:
            yield from self._fts(f'display_name : "{phrase}"', limit)

    def candidates(self, name, core, limit, *, alternates=False, fuzzy=False):
        phrase = _search_phrase(name)
        core = _search_phrase(core) or phrase
        if not phrase or len(name) > 256:
            return []
        # Keep a literal prefix so SQLite can seek, even where punctuation
        # or an ampersand separates the remaining tokens.
        tokens = core.split()
        pattern = "%".join(t for t in tokens if t != "and") or core
        variants = [core, "the " + core, pattern, "the " + pattern]
        if " and " in core:
            ampersand = core.replace(" and ", " & ")
            variants.extend((ampersand, "the " + ampersand))
        where, params = _prefix_clause(name, phrase, variants)
        # A fuzzy fallback extends the same prefix and alternate candidates.
        # Retain only the most recent set within this submitted list.
        key = (tuple(params), core, alternates, limit)
        if self._prefix_rows is not None and self._prefix_rows[0] == key:
            rows = self._prefix_rows[1]
        else:
            rows = {r[0]: r for r in self._select(self.source, where, params, limit)}
            if alternates:
                rows.update((r[0], r) for r in self._alternates(core, limit))
            self._prefix_rows = key, rows
        if fuzzy:
            rows = rows.copy()
            # A typo in a long token must not exclude the filing before scoring.
            stem = tokens[0][:max(2, len(tokens[0]) - 2)]
            for row in self._select(self.source, "r.org_name LIKE ? OR r.org_name LIKE ?",
                                    [stem + "%", "the " + stem + "%"], limit):
                rows[row[0]] = row
            if len(tokens) > 1:
                other = max(tokens[1:], key=len)
                for row in self._fts(f'display_name : "{other}"', limit):
                    rows[row[0]] = row
        result = [
            (n.ein, n.legal, state, web, year, n.filing_id, n.dba, care)
            for n, state, web, year, care in self.lookup.resolve(rows.values())
        ]
        result.sort(key=lambda r: (r[4] or 0, r[5]), reverse=True)
        return result
