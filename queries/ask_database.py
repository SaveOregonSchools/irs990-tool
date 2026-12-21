"""Research questions, structured local evidence and advanced read-only SQL."""
from time import monotonic
import logging
from queries import _ask_model, _ask_runs as runs
from queries._ask_runs import job_status
from queries._ask_types import Answer
from queries._ask_ui import render_fields, render_results
DISABLE_ROW_LIMIT = True
HIDE_PREVIEW_LIMIT = True
HIDE_CSV_EXPORT = True
INLINE_RUN_BUTTON = True

from typing import Tuple, List
from contextlib import closing
from pathlib import Path
import os
import json
import re
import sqlite3

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

import common
from common import connect_ro

def _app_root() -> Path:
    # queries/ask_database.py -> parent is queries, parent.parent is app folder
    return Path(__file__).resolve().parent.parent


if load_dotenv:
    load_dotenv(_app_root() / ".env")


META = {
    "key": "ask_database",
    "name": "Ask Database",
    "description": "Ask about a nonprofit, compare organizations or follow a lead across local records.",
}

HEADERS = ["status"]
META["headers"] = HEADERS

def _env_list(name: str, default: str = "") -> List[str]:
    raw = os.getenv(name, default) or ""
    return [x.strip() for x in raw.split(",") if x.strip()]


OLLAMA_ENDPOINTS = _env_list(
    "OLLAMA_ENDPOINTS",
    "http://localhost:11434/api/chat",
)

OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "").strip()


APPROVED_TABLES = {
    "returns",
    "filer_names",
    "canonical_by_ein_year",
    "core_hot",
    "grants_compat_v1",
    "vw_contractors",
    "officers",
    "highest_comp_employees",
    "former_key_people",
    "return_header_all",
    "sched_r_related_orgs_expanded",
}

# Approved columns by approved table/view. Used to catch model hallucinations like
# r.revenue, r.name, c.year, g.amount, etc. The validator checks qualified
# references such as r.org_name or h.total_revenue.
APPROVED_COLUMNS = {
    "filer_names": {
        "filing_id", "ein", "first_line", "org_name", "dba_name", "return_type", "tax_year",
        "period_end", "city", "state", "zip", "website",
    },
    "returns": {
        "filing_id", "ein", "org_name", "dba_name", "return_type", "tax_year",
        "period_end", "city", "state", "zip", "website",
    },
    "canonical_by_ein_year": {
        "ein", "tax_year", "filing_id", "return_type", "return_ts",
        "amended_return_ind", "period_end",
    },
    "core_hot": {
        "filing_id", "total_revenue", "total_expenses", "net_assets_boy",
        "net_assets_eoy", "contributions", "program_service_revenue",
        "membership_dues", "investment_income", "government_grants",
        "grants_paid", "lobbying_expense", "employees_count",
        "volunteers_count", "mission_desc",
    },
    "grants_compat_v1": {
        "filing_id", "recipient_ein", "recipient_name", "city", "state",
        "country", "cash_amount", "noncash_amount", "purpose",
    },
    "vw_contractors": {
        "filing_id", "contractor_name", "business_name_line1_txt",
        "business_name_line2_txt", "person_nm", "services_desc",
        "compensation_amt", "city", "region", "country", "is_us_address",
    },
    "officers": {
        "filing_id", "person_name", "title_txt", "avg_hours_week",
        "comp_from_org", "comp_from_related", "other_compensation",
        "is_officer", "is_director", "is_key_employee", "is_former",
    },
    "highest_comp_employees": {
        "filing_id", "person_name", "title_txt", "avg_hours_week",
        "comp_from_org", "comp_from_related", "other_compensation",
    },
    "former_key_people": {
        "filing_id", "person_name", "title_txt", "comp_from_org",
        "comp_from_related", "other_compensation",
    },
    "return_header_all": {
        "filing_id", "person_nm", "preparer_person_nm", "person_title_txt",
        "signature_dt", "preparer_firm_name_business_name_line1_txt", "ptin",
        "preparation_dt", "tax_period_begin_dt", "tax_period_end_dt",
    },
    "sched_r_related_orgs_expanded": {
        "filing_id", "relationship_category", "related_ein", "related_name_line1",
        "related_name_line2", "ownership_pct", "controlled_organization_ind",
        "primary_activities_txt", "transaction_type_txt", "involved_amt",
        "exempt_code_section_txt", "public_charity_status_txt", "city_nm",
        "state_abbreviation_cd", "legal_domicile_state_cd", "country_cd",
        "address_line1_txt", "address_line2_txt", "zipcd", "province_or_state_nm",
        "foreign_postal_cd", "legal_domicile_foreign_country_cd",
        "direct_controlling_entity_name_line1_txt", "direct_controlling_entity_name_line2_txt",
        "direct_controlling_nacd", "total_income_amt", "end_of_year_assets_amt",
        "share_of_total_income_amt", "share_of_eoyassets_amt", "ubicode_vamt",
        "general_or_managing_partner_ind", "disproportionate_allocations_ind",
        "predominant_income_type_txt", "all_partners_c3s_ind", "entity_type_txt",
        "method_of_amount_determination_txt",
    },
}

FORBIDDEN_KEYWORDS = {
    "insert",
    "update",
    "delete",
    "drop",
    "alter",
    "create",
    "attach",
    "detach",
    "pragma",
    "vacuum",
    "replace",
    "truncate",
    "reindex",
    "begin",
    "commit",
    "rollback",
}


def _schema_path() -> Path:
    return _app_root() / "ai" / "irs990_ai_schema.md"


def _load_schema_guide() -> str:
    path = _schema_path()
    if not path.exists():
        raise FileNotFoundError(f"Schema guide not found: {path}")
    guide = path.read_text(encoding="utf-8")
    if common.GRANT_REVIEW_DB_PATH is not None:
        guide += ("\nIn this release, grants_compat_v1 contains canonical paid grants "
                  "after field corrections. recipient_ein includes provisional matches pending payee review. "
                  "The view has no pending column. Never describe its matches as confirmed. "
                  "An empty value means unlinked. Never infer an EIN from the recipient name.\n")
    return guide


DEFAULT_COMPLEXITY_OPTIONS = {
    "standard": {
        "label": "Standard — faster (8K context, 1000-token output)",
        "description": "Best for normal lookups, filters, rankings, and most single-step questions.",
        "num_ctx": 8192,
        "num_predict": 1000,
        "timeout": 180,
    },
}


def _resolve_app_path(path_text: str) -> Path:
    p = Path(path_text).expanduser()
    if p.is_absolute():
        return p
    return (_app_root() / p).resolve()


def _load_complexity_config() -> tuple[dict, str]:
    config_path_text = (os.getenv("OLLAMA_COMPLEXITY_CONFIG") or "").strip()

    if not config_path_text:
        return DEFAULT_COMPLEXITY_OPTIONS, "standard"

    config_path = _resolve_app_path(config_path_text)

    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        logging.getLogger(__name__).warning("Could not load complexity settings. Using defaults.")
        return DEFAULT_COMPLEXITY_OPTIONS, "standard"

    options = data.get("options")
    default_key = str(data.get("default") or "standard").strip().lower()

    if not isinstance(options, dict) or not options:
        logging.getLogger(__name__).warning("No valid complexity options. Using defaults.")
        return DEFAULT_COMPLEXITY_OPTIONS, "standard"

    cleaned = {}

    for key, cfg in options.items():
        if not isinstance(cfg, dict):
            continue

        key = str(key).strip().lower()
        if not key:
            continue

        try:
            cleaned[key] = {
                "label": str(cfg.get("label") or key.title()),
                "description": str(cfg.get("description") or ""),
                "num_ctx": int(cfg.get("num_ctx")),
                "num_predict": int(cfg.get("num_predict")),
                "timeout": int(cfg.get("timeout")),
            }
        except Exception:
            logging.getLogger(__name__).warning("Skipping an invalid complexity option.")

    if not cleaned:
        return DEFAULT_COMPLEXITY_OPTIONS, "standard"

    if default_key not in cleaned:
        default_key = next(iter(cleaned.keys()))

    return cleaned, default_key


COMPLEXITY_OPTIONS, DEFAULT_COMPLEXITY = _load_complexity_config()


def _normalize_complexity(value: str) -> str:
    value = (value or DEFAULT_COMPLEXITY).strip().lower()
    return value if value in COMPLEXITY_OPTIONS else DEFAULT_COMPLEXITY


def _ollama_options_for_complexity(complexity: str) -> dict:
    """
    Return Ollama generation settings for the selected query complexity.
    Environment variables still override the UI choice if you need to force
    a setting while testing:
      OLLAMA_NUM_CTX
      OLLAMA_NUM_PREDICT
      OLLAMA_TIMEOUT
    """
    if _ask_model.restricted():
        return _ask_model.user_options()
    c = COMPLEXITY_OPTIONS[_normalize_complexity(complexity)]
    return {
        "num_ctx": int(os.getenv("OLLAMA_NUM_CTX", str(c["num_ctx"]))),
        "num_predict": int(os.getenv("OLLAMA_NUM_PREDICT", str(c["num_predict"]))),
        "timeout": int(os.getenv("OLLAMA_TIMEOUT", str(c["timeout"]))),
    }

def _question_hints(question: str) -> str:
    """
    Add narrow, task-specific hints for common questions where small local models
    often hallucinate columns or choose the wrong SQL shape.
    """
    q = (question or "").lower()
    hints = []

    if any(w in q for w in ("growth", "grew", "increase", "decrease", "change", "between")):
        hints.append("""
For multi-year comparisons, do not invent growth columns. Build one CTE per year from canonical_by_ein_year + filer_names + core_hot, then join the CTEs on EIN. For revenue growth, use h.total_revenue. For expense growth, use h.total_expenses. For grant growth, use h.grants_paid or h.government_grants depending on the question.
""".strip())

    if any(w in q for w in ("percentage", "percent", "%", "pct")):
        hints.append("""
For percent calculations, use safe division with NULLIF(denominator,0), and usually ROUND(100.0 * numerator / NULLIF(denominator,0), 2).
""".strip())

    if any(w in q for w in ("top", "largest", "highest", "biggest")):
        hints.append("""
For top-N questions, order by the calculated measure DESC and include a numeric LIMIT matching the requested count, or LIMIT 500 if no count is specified.
""".strip())

    if not hints:
        return ""

    return "\n\nTASK-SPECIFIC HINTS:\n" + "\n".join(f"- {h}" for h in hints)


_SQL_INSTRUCTION = (
    "Output a single SQLite SELECT or WITH statement. For annual results select the EIN and tax year "
    "from canonical_by_ein_year and the requested fields. Keep missing amounts NULL. Put the numeric "
    "LIMIT inside the same statement after any WHERE or ORDER BY. Do not output semicolons. "
    "End with LIMIT and the row count only."
)
_OFFICER_FILTER = "UPPER(TRIM(CAST(o.is_officer AS TEXT))) IN ('X','1','TRUE','T','YES','Y')"


def _officer_pay(question):
    # Part VII also contains directors and employees. Avoid imposing a single
    # role on comparisons, excluded roles, and searches for a specific title.
    return (re.search(r"\bofficers?\b", question, re.I)
            and re.search(r"\b(?:paid|pay|compensat\w*|salar\w*|earn\w*)\b", question, re.I)
            and not re.search(r"\b(?:directors?|trustees?|employees?|executives?|contractors?|former|"
                              r"chief|non[- ]?officers?|except|excluding|without|not)\b", question, re.I))


def _build_prompt(schema_guide: str, question: str, repair="") -> List[dict]:
    hints = _question_hints(question)

    system_msg = f"""
You are an expert SQLite SQL generator for an IRS 990 research database.

Your job:
- Convert the user's plain-English question into one SQLite SELECT query.
- Return SQL only.
- Do not explain the SQL.
- Do not wrap the SQL in markdown.
- Do not include backticks.
- Follow the schema guide exactly.
- Always include LIMIT 500 unless the user asks for fewer rows.
- Return a complete query. Do not stop mid-query. The final query must include ORDER BY when needed and a numeric LIMIT.

SCHEMA GUIDE:
{schema_guide}
""".strip()

    instruction = _SQL_INSTRUCTION
    if _officer_pay(question):
        instruction += f" For an officer, filter on {_OFFICER_FILTER}."
        if (re.search(r"\b(?:filer[- ]only|(?:from|by) (?:the )?(?:organization|filer|nonprofit))\b", question, re.I)
                and not re.search(r"\b(?:related|combined|affiliate\w*)\b", question, re.I)):
            instruction += " Use compensation from the organization for a filer-only ranking."

    user_msg = f"""
Question:
{question}{hints}{repair}

{instruction}
""".strip()

    return [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]


def _call_ollama(question, model, complexity="standard", repair=""):
    from queries._ask_plan import _EIN
    question = _EIN.sub(r"\1\2", question)
    return "ok", _clean_sql(_ask_model.chat(
        OLLAMA_ENDPOINTS, model, _ollama_options_for_complexity(complexity),
        _build_prompt(_load_schema_guide(), question, repair)))


def _repair_sql_with_ollama(question, bad_sql, error_message, model, complexity="standard"):
    # The failed draft is context, not part of the question used to choose hints.
    repair = f"\nCorrect this failed query. Return only SQL.\n{bad_sql}\nValidation error: {error_message}"
    return _call_ollama(question, model, complexity, repair)


def _clean_sql(text: str) -> str:
    """
    Clean common model formatting mistakes.
    """
    s = (text or "").strip()

    # Remove markdown fences if the model disobeys.
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()

    # Remove a leading sql language tag if present.
    if s.lower().startswith("sql\n"):
        s = s[4:].strip()

    return s.strip()


def _strip_sql_comments(sql: str) -> str:
    # Remove -- line comments and /* block comments */
    s = re.sub(r"--.*?$", "", sql, flags=re.MULTILINE)
    s = re.sub(r"/\*.*?\*/", "", s, flags=re.DOTALL)
    return s.strip()


def _extract_cte_names(cleaned_sql: str) -> set:
    """
    Best-effort CTE extraction. This is intentionally simple but works for the
    common model output pattern: WITH cte_name AS (...), cte2 AS (...)
    """
    ctes = set()
    s = cleaned_sql.strip()
    if not s.lower().startswith("with"):
        return ctes

    # Match names followed by AS ( near the WITH list. This may over-capture in
    # unusual nested cases, but it is safe because CTEs are only used to avoid
    # falsely blocking references in FROM/JOIN.
    for m in re.finditer(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s+AS\s*\(", s, flags=re.IGNORECASE):
        name = m.group(1).lower()
        if name not in {"select", "from", "join", "where", "case"}:
            ctes.add(name)
    return ctes


def _strip_string_literals(sql: str) -> str:
    # Replace single-quoted SQL string literals so table/column regexes do not
    # accidentally inspect text inside LIKE '%SOMETHING%'. Handles doubled quotes.
    return re.sub(r"'(?:''|[^'])*'", "''", sql)


def _extract_table_refs(cleaned_sql: str) -> List[Tuple[str, str]]:
    """
    Return [(table_or_cte, alias_or_table)] for simple FROM/JOIN refs.
    Examples:
      FROM returns r              -> (returns, r)
      JOIN core_hot AS h          -> (core_hot, h)
      FROM rev_2024               -> (rev_2024, rev_2024)
    """
    refs = []
    no_strings = _strip_string_literals(cleaned_sql)
    pattern = re.compile(
        r"\b(?:FROM|JOIN)\s+([a-zA-Z_][a-zA-Z0-9_]*)"
        r"(?:\s+(?:AS\s+)?(?!join\b)([a-zA-Z_][a-zA-Z0-9_]*))?",
        flags=re.IGNORECASE,
    )
    reserved = {
        "on", "where", "join", "left", "right", "inner", "outer", "full",
        "cross", "group", "order", "limit", "union", "having",
    }
    for table, alias in pattern.findall(no_strings):
        table_l = table.lower()
        alias_l = (alias or table).lower()
        if alias_l in reserved:
            alias_l = table_l
        refs.append((table_l, alias_l))
    return refs


def _validate_known_columns(cleaned_sql: str, cte_names: set) -> Tuple[bool, str]:
    """
    Validate qualified column references for approved base tables/views.
    This intentionally does not validate columns from CTE aliases, because their
    output columns are query-defined. It catches the common dangerous errors:
    r.revenue, r.name, c.year, h.revenue, g.amount, etc.
    """
    refs = _extract_table_refs(cleaned_sql)
    alias_to_table = {}

    for table, alias in refs:
        if table in APPROVED_TABLES:
            alias_to_table[alias] = table
            alias_to_table[table] = table
        elif table in cte_names:
            # CTE aliases are allowed but column definitions are query-local.
            alias_to_table[alias] = None
            alias_to_table[table] = None

    no_strings = _strip_string_literals(cleaned_sql)
    problems = []

    for alias, col in re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\.([a-zA-Z_][a-zA-Z0-9_]*)\b", no_strings):
        alias_l = alias.lower()
        col_l = col.lower()

        if alias_l not in alias_to_table:
            # Could be a CTE/table alias from a more complex subquery. Let SQLite
            # handle it rather than over-blocking otherwise valid SQL.
            continue

        table = alias_to_table[alias_l]
        if table is None:
            continue

        if col_l not in APPROVED_COLUMNS.get(table, set()):
            problems.append(f"{alias}.{col} is not a column in {table}")

    if problems:
        return False, "Unknown or non-approved column reference(s): " + "; ".join(sorted(set(problems)))

    return True, "Column references passed validation."


def _validate_sql(sql: str) -> Tuple[bool, str]:
    """
    Conservative safety validator plus v2 column validation.
    """
    if not sql or not sql.strip():
        return False, "No SQL was generated."

    cleaned = _strip_sql_comments(sql)
    lowered = cleaned.lower().strip()

    # Allow one trailing semicolon, but block multiple statements.
    no_trailing = lowered[:-1].strip() if lowered.endswith(";") else lowered
    if ";" in no_trailing:
        return False, "Multiple SQL statements are not allowed."

    if not (lowered.startswith("select") or lowered.startswith("with")):
        return False, "Only SELECT or WITH queries are allowed."

    # Keyword block.
    tokens = set(re.findall(r"\b[a-z_]+\b", lowered))
    bad = sorted(tokens.intersection(FORBIDDEN_KEYWORDS))
    if bad:
        return False, f"Forbidden SQL keyword found: {', '.join(bad)}"

    if not re.search(r"\blimit\s+\d+\b", lowered):
        return False, "Generated SQL must include a numeric LIMIT."

    limit = _sql_limit(cleaned)
    if limit is None or limit < 1 or limit > runs.MAX_ROWS:
        return False, "End the statement with a numeric LIMIT between 1 and 10000."

    cte_names = _extract_cte_names(cleaned)
    refs = _extract_table_refs(cleaned)
    refs_lower = {table for table, alias in refs}

    unknown = sorted(t for t in refs_lower if t not in APPROVED_TABLES and t not in cte_names)
    if unknown:
        return False, "SQL references non-approved table/view(s): " + ", ".join(unknown)

    if not refs_lower:
        return False, "No approved table/view references were found."

    ok_cols, col_msg = _validate_known_columns(cleaned, cte_names)
    if not ok_cols:
        return False, col_msg

    return True, "SQL passed validation."


def _sql_limit(sql):
    cleaned = _strip_string_literals(_strip_sql_comments(sql)).rstrip(";").rstrip()
    match = re.search(r"\blimit\s+([0-9]{1,6})(?:\s+offset\s+[0-9]{1,9})?\s*$", cleaned, re.I)
    return int(match[1]) if match else None


def _authorize(db, sql):
    """Enforce direct column access inside SQLite, including unqualified names.

    Record access needed to expand each trusted view on this exact connection.
    The temp grant and name views read private backing tables internally. Those
    permissions do not apply to direct reads from user SQL.
    """
    dependencies = set()

    def observe(action, table, column, schema, source):
        if action == sqlite3.SQLITE_READ and source:
            dependencies.add((table, column, schema, source))
        return sqlite3.SQLITE_OK

    db.execute("PRAGMA query_only=ON")
    if hasattr(db, "setlimit"):
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
    db.set_authorizer(observe)
    views = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='view' UNION SELECT name FROM sqlite_temp_master WHERE type='view'")}
    for table in views & APPROVED_TABLES & {t for t, _ in _extract_table_refs(sql)}:
        db.execute(f'SELECT * FROM "{table}" LIMIT 0')

    def allow(action, table, column, schema, source):
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and (column or "").lower() not in {
                "load_extension", "readfile", "writefile", "fts3_tokenizer", "edit", "shell"}:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            cols = APPROVED_COLUMNS.get((table or "").lower())
            if cols is not None and (not column or column.lower() in cols):
                return sqlite3.SQLITE_OK
            if (table, column, schema, source) in dependencies:
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    db.set_authorizer(allow)


def _run_sql_preview(sql, limit=None, *, explain=False):
    valid, message = _validate_sql(sql)
    if not valid:
        raise ValueError(message)
    names = any(table == "filer_names" for table, _ in _extract_table_refs(sql))
    schedule = "sched_r_related_orgs_expanded" in sql.lower()
    with closing(connect_ro(with_filer_names=names, with_schedule_r=schedule, disk_temp=True)) as db:
        _authorize(db, sql)
        cur = db.execute(("EXPLAIN QUERY PLAN " if explain else "") + sql)
        headers = [d[0] for d in cur.description]
        rows, size = [], 0
        cap = runs.MAX_ROWS if limit is None else min(limit, runs.MAX_ROWS)
        while len(rows) < cap:
            batch = cur.fetchmany(min(128, cap - len(rows)))
            if not batch:
                break
            size += sum(len(repr(row).encode()) for row in batch)
            if size > runs.MAX_BYTES:
                raise ValueError("Too much result data. Reduce the LIMIT or select fewer columns.")
            rows.extend(batch)
            runs.check()
        return headers, rows


def _has_officer_filter(sql):
    # Recognize the suggested flag check and simple positive X comparisons.
    # Checking just the column name also accepts projections and inverted filters.
    affirmative = {"'X'", "'1'", "'TRUE'", "'T'", "'YES'", "'Y'"}
    clean = re.sub(r"'(?:''|[^'])*'", lambda m: m[0] if m[0] in affirmative else "''", sql)
    # An alternative branch can admit non-officers. Request a simpler
    # predicate rather than guessing which conditions an OR applies to.
    if re.search(r"\bor\b", clean, re.I):
        return False
    match = re.search(
        r"\b(?:where|on|and|having)\s+(?:\(\s*)*(?:(?:upper|trim|cast)\s*\(\s*)*"
        r"(?:\w+\.)?is_officer\b(?:\s+as\s+text)?[\s)]*(?:==?\s*('X')|in\s*\(([^()]*)\))"
        r"(?=[\s)]*(?:$|(?:and|where|join|inner|left|group|order|limit)\b))",
        clean, re.I)
    if not match:
        return False
    values = {v.strip() for v in (match[1] or match[2]).split(",")}
    return "'X'" in values and values <= affirmative


def _check_generated(question, sql):
    from queries._ask_plan import _EIN
    for a, b in _EIN.findall(question):
        if not re.search(rf"(?<!\d){a}{b}(?!\d)", sql):
            raise ValueError("The proposed SQL does not include the nine-digit EIN. Review the scope.")
    if re.search(r"\b(?:coalesce|ifnull)\s*\(\s*(?:\w+\.)?(?:employees_count|volunteers_count|"
                 r"membership_dues|investment_income|program_service_revenue|government_grants|"
                 r"lobbying_expense|total_revenue|total_expenses)\s*,\s*0\b", sql, re.I):
        raise ValueError("Preserve missing reported amounts and counts as NULL.")
    officer_pay = _officer_pay(question)
    if officer_pay:
        clean = _strip_sql_comments(sql)
        tables = {table for table, _ in _extract_table_refs(clean)}
        if "officers" not in tables or not _has_officer_filter(clean):
            raise ValueError(f"Filter the officers table by the officer flag using {_OFFICER_FILTER}. Use IN instead of OR.")
    if (re.search(r"\b(?:19|20)\d{2}\b", question) and ("core_hot" in sql.lower() or officer_pay)
            and "canonical_by_ein_year" not in _strip_string_literals(_strip_sql_comments(sql)).lower()
            and not re.search(r"\b(original|amended|versions)\b", question, re.I)):
        raise ValueError("Use one canonical filing per EIN and year.")


def _sql_result(form, model, complexity, question):
    draft = form.get("generate_only") in (True, "true", "on", "1")
    manual = form.get("sql_mode") == "manual"
    sql = form.get("manual_sql", "").strip()
    if not manual:
        from queries._ask_plan import _EIN, _PAYEE_REVIEW, _QUOTED, reject_forecast
        # Ignore names such as "Future Farmers" when checking the scope.
        text = " ".join(_QUOTED.sub(" ", _EIN.sub(" ", question)).lower().split())
        reject_forecast(text)
        if (_PAYEE_REVIEW.search(text) or
                re.search(r"\b(?:audit\w*|olms|unions?|pending|on hold|review status|lobbying activity|"
                          r"lobbying activities|risk indicators?|screening|revocation|network)\b", question, re.I)):
            raise ValueError("This question needs a specialized source. Choose Research and turn off SQL-only validation.")
        status, sql = _call_ollama(question, model, complexity)
        if status != "ok":
            raise ValueError(sql)
    for attempt in range(2):
        runs.check("Checking the SQL" if draft else "Running a read-only query")
        try:
            if not manual:
                _check_generated(question, sql)
            headers, rows = _run_sql_preview(sql, explain=draft)
            break
        except (sqlite3.Error, ValueError) as exc:
            runs.check()
            if manual or draft or attempt:
                raise ValueError(f"SQL did not pass validation or execution. {exc}") from exc
            status, sql = _repair_sql_with_ollama(question, sql, str(exc), model, complexity)
            if status != "ok":
                raise ValueError(sql)
    cap = _sql_limit(sql)
    notes = []
    if attempt:
        notes.append("The original SQL failed. The revised statement passed validation.")
    if not manual:
        notes.append("Model-generated SQL. Check the selected fields and filters before relying on these rows.")
    if "grants_compat_v1" in sql.lower():
        notes.append("Includes provisional matches. Use Grants Received or Grants Paid to separate pending payments.")
    if draft:
        answer = Answer("Validated SQL draft. No result rows requested.", [], [], "SQLite query plan", notes)
    else:
        notes.append(f"SQL row limit {cap:,}. The export contains the rows this query returned.")
        answer = Answer("Read-only SQL results." if rows else "No matching records.",
                        headers, rows, "IRS · validated SQL", notes, len(rows) == cap and cap > 0)
    return runs.Result(answer, {"topic": "sql"}, sql=sql, draft=draft)


def _infer(model, complexity):
    from queries._ask_plan import _INTENTS
    choices = list(_INTENTS)

    def infer(system, user):
        return _ask_model.chat(OLLAMA_ENDPOINTS, model, _ollama_options_for_complexity(complexity),
                               [{"role": "system", "content": system}, {"role": "user", "content": user}],
                               topics=choices)
    return infer


def _research(form, model, complexity, question):
    from queries import _ask_plan, _ask_core, _ask_sources
    previous, history = None, ()
    if form.get("context") and form.get("continue") == "1":
        _, _, previous, history = runs.lookup(form["context"])
        previous = dict(previous)
        for key in ("start", "end"):
            if key in form:
                value = form[key].strip()
                if value and not re.fullmatch(r"(?:19|20)\d\d", value):
                    raise ValueError("Use four-digit years.")
                previous[key] = int(value) if value else None
        if "subjects" in form:
            subjects = form["subjects"].strip()
            if subjects and not re.fullmatch(r"(?:\d{2}-?\d{7}[\s,]*)+", subjects):
                raise ValueError("Use one or more nine-digit EINs separated by commas.")
            key = "cohort" if previous["topic"] == "ranking" else "eins"
            previous[key] = common.normalize_eins(subjects)
        if previous.get("start") and previous.get("end") and previous["end"] < previous["start"]:
            raise ValueError("The end year must be on or after the first year.")
    plan = _ask_plan.plan_question(question, previous, _infer(model, complexity) if model else None)
    topic = plan["topic"]
    _ask_plan.require_available(topic)
    runs.check("Checking " + _ask_plan.TOPICS[topic])
    adapter = _ask_core if topic in _ask_core._ADAPTERS else _ask_sources
    answer = adapter.execute(plan)
    return runs.Result(answer, plan, history=(*history[-5:], question))


def _run(form):
    started = monotonic()
    question = form.get("question", "").strip()
    mode = form.get("sql_mode", "research")
    if _ask_model.restricted():
        model, complexity = _ask_model.USER_MODEL, "standard"
    else:
        model = (form.get("model") or OLLAMA_MODEL).strip()
        complexity = _normalize_complexity(form.get("query_complexity", DEFAULT_COMPLEXITY))
    if mode not in ("manual", "generate", "research"):
        raise ValueError("Choose Research, Generate SQL or Manual SQL.")
    if mode != "manual" and not question:
        raise ValueError("Enter a question or choose an example.")
    if len(question) > 1200 or len(form.get("manual_sql", "")) > 32000:
        raise ValueError("Please shorten your question or SQL statement.")
    stamp = runs.release()
    with runs.running(form.get("job")) as job:
        try:
            if mode == "research" and form.get("generate_only") not in (True, "true", "on", "1"):
                result = _research(form, model, complexity, question)
            else:
                result = _sql_result(form, model, complexity, question)
        except Exception:
            job.check()
            raise
        job.check()
        result.elapsed = monotonic() - started
        if not result.draft:
            runs.freeze(result, stamp)
        return result


def run(form):
    form.pop("run_id", None)
    try:
        result = _run(form)
    except ValueError as exc:
        result = runs.Result(Answer("", [], [], ""), {}, error=str(exc))
    except Exception:
        logging.getLogger(__name__).warning("Ask Database could not complete the request")
        result = runs.Result(Answer("", [], [], ""), {}, error="This lookup could not be completed. Check the local data or narrow the question.")
    return _preview(form, result)


def restore(form):
    """Only display completed evidence. Never execute a question on navigation."""
    return _preview(form, runs.restore(form.get("run_id", "")))


def _preview(form, result):
    # Only server-produced results are passed to the renderer. Keep the posted
    # context unchanged on a clarification so the researcher can retry it.
    if result.token:
        form["run_id"] = result.token
        if result.history:
            form["context"] = result.token
        else:
            form.pop("context", None)
    answer = result.answer
    preview = common.preview_limit(form) or runs.MAX_ROWS
    headers, rows = answer.headers, answer.rows[:min(preview, 500) if "_limit" in form else preview]
    if result.sql and not result.draft:
        headers = ["generated_sql", *headers]
        rows = [(result.sql, *row) for row in rows]
    return headers or HEADERS, common.ReportRows(rows, result, result.token)


def prepare_export(form):
    # Capture once before Flask starts the streaming response. An expired or
    # foreign run fails with HTTP 409, never a CSV containing diagnostics.
    token = form.get("run_id", "")
    return common.request_result(__name__, ("export", token), lambda: runs.lookup(token))


def export_headers(form):
    return list(prepare_export(form)[0])


def export_rows(form):
    return iter(prepare_export(form)[1])
