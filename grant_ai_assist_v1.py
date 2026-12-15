#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
grant_ai_assist_v1_26_batch_adjudication.py

Fast AI-assisted and rule-assisted second-pass grant recipient matching for the
IRS 990 SQLite database.

Version history / notable changes
---------------------------------
Base pipeline:
- Builds an organization identity layer from returns + IRS EO BMF CSV files.
- Builds unique grant-recipient signatures from deterministic resolver output.
- Generates candidate EINs from the identity layer.
- Uses deterministic rules, reported-EIN triage, optional external decisions,
  and optional local Ollama adjudication to resolve signatures.

Performance and candidate-generation improvements:
- v1.5 deferred secondary indexes during full-refresh bulk loads, used exclusive
  SQLite locking for bulk-write stages, raised safe batch defaults for a 32 GB
  workstation, and avoided row-by-row candidate-status updates.
- v1.2/v1.4 introduced fast/balanced/broad candidate modes and staged candidate
  counts so fast exact/name/address candidate generation is practical at scale.

Ollama / AI adjudication improvements:
- v1.5 added test-ollama diagnostics, raw-response logging, retry/fail-fast
  controls, and schema/json/none format modes.
- v1.6 tuned the prompt so blank reported EINs and legal suffix differences do
  not make otherwise strong matches ambiguous.
- v1.7 disables model thinking by default, preventing Gemma-style responses from
  spending the whole output budget in hidden reasoning.
- v1.8 normalizes percent-style confidence values and safely recovers omitted
  candidate_id values only when unambiguous.

Reported-EIN and placeholder safeguards:
- v1.9 added reported-EIN shortcut/backfill logic.
- v1.10 expanded shortcut dry-run audit fields.
- v1.12 added reported-EIN triage so non-conflicting filing-supplied recipient
  EINs are kept/parked before Ollama/export.
- v1.13 tightened reported EIN validation and routes non-specific recipients
  such as "see attachment" or "various recipients" away from AI.
- v1.19 made placeholder detection more precise so real charities containing
  words such as "Multiple" are not incorrectly flagged.
- v1.22 treats soft warnings such as reported_ein_name_disagrees as soft rather
  than automatically forcing AI when the filing supplied a valid EIN.

Deterministic candidate-rule passes:
- v1.14 added candidate-rule-diagnostics and candidate-rule-decisions.
- v1.15/v1.16 added exact_name_state_only and its validator support.
- v1.17/v1.18 added nonadjudicable-recipient triage and fixed its dry-run
  skipped-reason reporting.
- v1.20 added same-EIN rules for cases where multiple candidate rows all point
  to the same EIN.
- v1.23 added the large_safe_remaining alias for higher-impact exact/high-name
  and clear-top candidate buckets.
- v1.24 added address_name_remaining rules for the remaining one-candidate /
  same-EIN bucket using strong address/geography evidence and moderate name
  similarity.
- v1.25 adds distinctive_exact_name_no_geo, a cautious exact-name/no-geography
  rule for cases where there is exactly one candidate EIN, the normalized name
  matches exactly, there is no ZIP/city/state/address evidence, and the recipient
  name is sufficiently distinctive. It intentionally excludes short acronyms,
  generic recipient labels, non-U.S./blank-state rows, reported-EIN cases,
  contradictions, and placeholders by default.
- v1.26 adds a file-based batch adjudication workflow for running local Ollama
  adjudication on a separate Linux AI server without copying the main SQLite
  database. Windows exports adjudication packet JSONL batches; Linux processes
  packets into decision JSONL files; Windows imports and validates the returned
  decisions before applying them. The workflow supports batch-size controls,
  manifests, resumable per-file worker output, and directory-level decision
  import.
- v1.28 changes import/apply behavior so every structurally valid AI
  SELECT_CANDIDATE decision is automatically marked auto_accept=1. This keeps
  core safety validation (valid signature, valid candidate_id, candidate from
  the supplied list, confidence parsable, placeholder/grantor guardrails) but
  no longer requires extra deterministic evidence before applying an AI-selected
  candidate. apply-decisions now defaults to no additional minimum-confidence
  filter. Use query-module audit fields to identify and spot-check AI-adjudicated
  matches later.
- The current importer supersedes the v1.28 policy for new AI selections.
  Require an explicit candidate, confidence and identity corroboration, and
  honor review flags and filing evidence. Preserve legacy decisions when
  their original evidence and acceptance state still pass migration checks.


This script is intended to run AFTER resolve_grant_recipients_v2_1_fast.py has
created or refreshed grant_recipient_resolved. The final view produced by this
script is grant_recipient_resolved_plus_ai_v1.

Design principle
----------------
Both AI providers adjudicate supplied evidence. Database/Python logic
creates candidates first. The model may choose only among candidates it was
given, or return NO_MATCH / AMBIGUOUS / HUMAN_REVIEW. Most high-confidence work
should be handled by deterministic rules before either provider runs.

Expected project layout
-----------------------
  <repository-root>/
    grant_ai_assist_v1.py
    resolve_grant_recipients.py
    db/irs990.db
    eo-bmf/eo1.csv
    eo-bmf/eo2.csv
    eo-bmf/eo3.csv
    eo-bmf/eo4.csv

Common current commands
-----------------------
Dry-run v1.25 distinctive exact-name/no-geography rule:
  python grant_ai_assist_v1.py candidate-rule-decisions ^
    --dry-run ^
    --rules distinctive_exact_name_no_geo ^
    --csv-out exports\candidate_rule_distinctive_exact_name_no_geo_dryrun.csv

Apply the v1.25 distinctive rule after review:
  python grant_ai_assist_v1.py candidate-rule-decisions --rules distinctive_exact_name_no_geo
  python grant_ai_assist_v1.py apply-decisions --full-refresh

Apply v1.24 address/name remaining at a lower 0.70 name-score threshold:
  python grant_ai_assist_v1.py candidate-rule-decisions ^
    --rules address_name_remaining ^
    --addr-name-min-name-score 0.70 ^
    --high-address-geo-min-name-score 0.70

Check remaining AI queue:
  sqlite3 db/irs990.db "SELECT COUNT(*) AS signatures_left_for_ai_review, COALESCE(SUM(s.grant_count),0) AS grants_represented, ROUND(COALESCE(SUM(s.total_amount),0),2) AS total_amount FROM grant_recipient_signature s WHERE EXISTS (SELECT 1 FROM grant_recipient_ai_candidate c WHERE c.signature_hash = s.signature_hash) AND NOT EXISTS (SELECT 1 FROM grant_recipient_ai_decision d WHERE d.signature_hash = s.signature_hash);

Export adjudication packets in 10,000-signature JSONL batches for Linux AI worker:
  python grant_ai_assist_v1.py export-adjudication-batches ^
    --min-total-amount 100000 ^
    --batch-size 10000 ^
    --out-dir exports\ai_packets_100k_plus ^
    --summary-csv exports\ai_packets_100k_plus_summary.csv

On the Linux AI server, process packets with the standalone worker:
  python3 grant_ai_ollama_batch_worker.py \
    --input-dir ai_packets_100k_plus \
    --output-dir ai_decisions_100k_plus \
    --model gemma4:12b \
    --ollama-url http://127.0.0.1:11434/api/chat \
    --parallel-workers 2

Back on Windows, import a directory of returned decision JSONL files:
  python grant_ai_assist_v1.py import-adjudication-decision-dir ^
    --in-dir imports\ai_decisions_100k_plus ^
    --dry-run ^
    --audit-dir imports\ai_decisions_100k_plus_audit
"
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
from contextlib import closing
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from decimal import Decimal
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import islice, zip_longest
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from grant_ai_batch_worker import packet_input_sha256
import grant_review_evidence as review_evidence
import grant_recipient_source_reviews as filed_reviews
import grant_filed_payees
from grant_reported_ein import PLACEHOLDER_EINS, reported_ein_validity_reason, valid_ein as usable_reported_ein
import grant_identity_conflicts as filed_identity
import grant_nonspecific_recipients as nonspecific
from grant_filer_names import org_input_sql
from risk_source_identity import rotate_risk_source_revision

DEFAULT_PROJECT_DIR = os.getenv("IRS_PROJECT_DIR", str(Path(__file__).resolve().parent))
DEFAULT_DB = os.getenv("IRS_DB_PATH", str(Path(DEFAULT_PROJECT_DIR) / "db" / "irs990.db"))
DEFAULT_MODEL = os.getenv("OLLAMA_MODEL", "gemma4:12b")
DEFAULT_OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/api/chat")

BMF_FILES = {
    "eo1.csv": "Region 1: Northeast",
    "eo2.csv": "Region 2: Mid-Atlantic and Great Lakes",
    "eo3.csv": "Region 3: Gulf Coast and Pacific Coast",
    "eo4.csv": "Region 4: International and all others",
}

BMF_COLUMNS = [
    "EIN", "NAME", "ICO", "STREET", "CITY", "STATE", "ZIP", "GROUP",
    "SUBSECTION", "AFFILIATION", "CLASSIFICATION", "RULING", "DEDUCTIBILITY",
    "FOUNDATION", "ACTIVITY", "ORGANIZATION", "STATUS", "TAX_PERIOD",
    "ASSET_CD", "INCOME_CD", "FILING_REQ_CD", "PF_FILING_REQ_CD", "ACCT_PD",
    "ASSET_AMT", "INCOME_AMT", "REVENUE_AMT", "NTEE_CD", "SORT_NAME",
]

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
}

ORG_IDENTITY_BASE = "org_identity"
ORG_TOKEN_BASE = "org_identity_token"
ORG_IDENTITY_FTS_BASE = "org_identity_fts"
SIG_BASE = "grant_recipient_signature"
SIG_GRANT_BASE = "grant_recipient_signature_grant"
CAND_BASE = "grant_recipient_ai_candidate"
CAND_RUN_BASE = "grant_recipient_candidate_generation_run"

ORG_IDENTITY_TABLE = ORG_IDENTITY_BASE
ORG_TOKEN_TABLE = ORG_TOKEN_BASE
ORG_IDENTITY_FTS_TABLE = ORG_IDENTITY_FTS_BASE
SIG_TABLE = SIG_BASE
SIG_GRANT_TABLE = SIG_GRANT_BASE
CAND_TABLE = CAND_BASE
CAND_RUN_TABLE = CAND_RUN_BASE
DECISION_TABLE = "grant_recipient_ai_decision"
APPLIED_TABLE = "grant_recipient_ai_applied"
FINAL_VIEW = "grant_recipient_resolved_plus_ai_v1"
RESOLVED_TABLE = "grant_recipient_resolved"

GRANT_WORK_SCHEMA = "grant_work"
DEFAULT_GRANT_WORK_DB_NAME = "grant_matching_work.db"
GRANT_WORK_DB_PATH: Optional[str] = None
GRANT_WORK_SIDECAR_ENABLED = False
CANDIDATE_GENERATION_VERSION = "candidate_generation_v1"

SELECTION_DECISIONS = {"SELECT_CANDIDATE", "KEEP_REPORTED_EIN"}
NONSELECTION_DECISIONS = {"NO_MATCH", "AMBIGUOUS", "HUMAN_REVIEW"}


class OllamaCallError(RuntimeError):
    """Raised when the Ollama endpoint returns an unusable response."""


def _snippet(text: str, limit: int = 1000) -> str:
    text = text or ""
    text = text.replace("\r", "\\r").replace("\n", "\\n")
    return text[:limit] + ("..." if len(text) > limit else "")

LEGAL_SUFFIXES = {
    "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY",
    "LTD", "LIMITED", "LLC", "L.L.C", "PLC", "PLLC", "PC", "P.C",
}
LEADING_NOISE = {"THE"}
NAME_STOPWORDS = {
    "THE", "A", "AN", "OF", "AND", "FOR", "TO", "IN", "AT", "ON", "BY",
    "WITH", "FROM", "FOUNDATION", "FUND", "INC", "CORP", "LLC", "CO", "LTD",
}
USPS_STREET = {
    "STREET": "ST", "ST.": "ST", "AVENUE": "AVE", "AVE.": "AVE",
    "ROAD": "RD", "RD.": "RD", "BOULEVARD": "BLVD", "BLVD.": "BLVD",
    "DRIVE": "DR", "DR.": "DR", "LANE": "LN", "LN.": "LN",
    "COURT": "CT", "CT.": "CT", "PLACE": "PL", "PL.": "PL",
    "PARKWAY": "PKWY", "PKWY.": "PKWY", "HIGHWAY": "HWY", "HWY.": "HWY",
    "SUITE": "STE", "STE.": "STE", "FLOOR": "FL", "FL.": "FL",
    "APARTMENT": "APT", "APT.": "APT", "BUILDING": "BLDG", "BLDG.": "BLDG",
    "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W",
    "NORTHEAST": "NE", "NORTHWEST": "NW", "SOUTHEAST": "SE", "SOUTHWEST": "SW",
}
ABBREVIATIONS = {
    "UNIV": "UNIVERSITY", "UNIVERS": "UNIVERSITY", "SCH": "SCHOOL", "SCHL": "SCHOOL",
    "CTR": "CENTER", "CNTR": "CENTER", "ASSN": "ASSOCIATION", "ASSOC": "ASSOCIATION",
    "FDN": "FOUNDATION", "FDTN": "FOUNDATION", "FDNTN": "FOUNDATION",
    "ORG": "ORGANIZATION", "INST": "INSTITUTE", "DEPT": "DEPARTMENT",
    "ST": "SAINT", "MT": "MOUNT", "INTL": "INTERNATIONAL", "NATL": "NATIONAL",
}


def now_stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _require_existing_database_file(path_value: str, label: str) -> Path:
    """Resolve an existing regular database file without creating it."""
    candidate = Path(path_value).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"{label} database file does not exist: {candidate}") from exc
    if not resolved.is_file():
        raise RuntimeError(f"{label} database path is not a regular file: {resolved}")
    return resolved


def connect(
    db_path: str,
    readonly: bool = False,
    exclusive: bool = False,
    *,
    require_existing_db: bool = False,
    require_existing_work_db: bool = False,
) -> sqlite3.Connection:
    if readonly:
        uri = Path(db_path).expanduser().resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
    elif require_existing_db:
        existing_db = _require_existing_database_file(db_path, "Main")
        conn = sqlite3.connect(existing_db.as_uri() + "?mode=rw", uri=True)
    else:
        conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-300000;")
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA mmap_size=2147483648;")
        if not readonly:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            if exclusive:
                conn.execute("PRAGMA locking_mode=EXCLUSIVE;")
    except Exception:
        pass
    if GRANT_WORK_SIDECAR_ENABLED:
        attach_grant_work_db(
            conn,
            db_path=db_path,
            readonly=readonly,
            require_existing=require_existing_work_db,
        )
    return conn


def _qualified(schema: str, name: str) -> str:
    return f"{schema}.{name}"


def _split_qualified_name(name: str) -> Tuple[Optional[str], str]:
    parts = str(name).split(".", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return None, parts[0]


def _base_name(name: str) -> str:
    return _split_qualified_name(name)[1]


def _sqlite_master_name(schema: Optional[str]) -> str:
    return f"{schema}.sqlite_master" if schema else "sqlite_master"


def _index_sql(index_name: str, table_name: str, columns_sql: str) -> str:
    schema, table = _split_qualified_name(table_name)
    if schema:
        return f"CREATE INDEX IF NOT EXISTS {schema}.{index_name} ON {table}({columns_sql});"
    return f"CREATE INDEX IF NOT EXISTS {index_name} ON {table}({columns_sql});"


def default_grant_work_db_path(db_path: str) -> str:
    env_path = os.getenv("IRS_GRANT_WORK_DB_PATH")
    if env_path:
        return env_path
    return str(Path(db_path).resolve().parent / DEFAULT_GRANT_WORK_DB_NAME)


def configure_grant_work_sidecar(db_path: str, work_db_path: Optional[str] = None) -> None:
    """Route enhanced matching working tables through the sidecar database."""
    global GRANT_WORK_DB_PATH, GRANT_WORK_SIDECAR_ENABLED
    global ORG_IDENTITY_TABLE, ORG_TOKEN_TABLE, ORG_IDENTITY_FTS_TABLE
    global SIG_TABLE, SIG_GRANT_TABLE, CAND_TABLE, CAND_RUN_TABLE

    GRANT_WORK_DB_PATH = work_db_path or default_grant_work_db_path(db_path)
    GRANT_WORK_SIDECAR_ENABLED = True
    ORG_IDENTITY_TABLE = _qualified(GRANT_WORK_SCHEMA, ORG_IDENTITY_BASE)
    ORG_TOKEN_TABLE = _qualified(GRANT_WORK_SCHEMA, ORG_TOKEN_BASE)
    ORG_IDENTITY_FTS_TABLE = _qualified(GRANT_WORK_SCHEMA, ORG_IDENTITY_FTS_BASE)
    SIG_TABLE = _qualified(GRANT_WORK_SCHEMA, SIG_BASE)
    SIG_GRANT_TABLE = _qualified(GRANT_WORK_SCHEMA, SIG_GRANT_BASE)
    CAND_TABLE = _qualified(GRANT_WORK_SCHEMA, CAND_BASE)
    CAND_RUN_TABLE = _qualified(GRANT_WORK_SCHEMA, CAND_RUN_BASE)


def attach_grant_work_db(
    conn: sqlite3.Connection,
    db_path: str,
    readonly: bool = False,
    *,
    require_existing: bool = False,
) -> None:
    work_db_path = GRANT_WORK_DB_PATH or default_grant_work_db_path(db_path)
    if readonly and not Path(work_db_path).exists():
        conn.execute(f"ATTACH DATABASE ':memory:' AS {GRANT_WORK_SCHEMA}")
        return
    if readonly:
        work_uri = Path(work_db_path).expanduser().resolve().as_uri() + "?mode=ro"
        conn.execute(f"ATTACH DATABASE ? AS {GRANT_WORK_SCHEMA}", (work_uri,))
        return
    if require_existing:
        existing_work_db = _require_existing_database_file(work_db_path, "Grant work")
        conn.execute(
            f"ATTACH DATABASE ? AS {GRANT_WORK_SCHEMA}",
            (existing_work_db.as_uri() + "?mode=rw",),
        )
        return
    if not readonly:
        Path(work_db_path).parent.mkdir(parents=True, exist_ok=True)
    conn.execute(f"ATTACH DATABASE ? AS {GRANT_WORK_SCHEMA}", (work_db_path,))


def run_index_statements(conn: sqlite3.Connection, statements: Sequence[str], label: str) -> None:
    total = len(statements)
    for i, stmt in enumerate(statements, 1):
        print(f"Creating {label} index {i}/{total}...", flush=True)
        conn.execute(stmt)
        conn.commit()


def analyze_tables(conn: sqlite3.Connection, tables: Sequence[str]) -> None:
    for table in tables:
        try:
            print(f"Analyzing {table}...", flush=True)
            conn.execute(f"ANALYZE {table}")
        except sqlite3.Error as e:
            print(f"ANALYZE skipped for {table}: {e}", flush=True)
    conn.commit()


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    schema, table = _split_qualified_name(name)
    row = conn.execute(
        f"SELECT 1 FROM {_sqlite_master_name(schema)} WHERE type IN ('table','view') AND name=? LIMIT 1",
        (table,),
    ).fetchone()
    return row is not None


def raw_digits(value: Optional[str]) -> str:
    """Return all digits from a string without making any length/validity claim."""
    return re.sub(r"\D", "", value or "")


def digits9(value: Optional[str]) -> str:
    """Return a 9-digit string if the input contains exactly 9 digits.

    This is a structural normalizer used throughout the script. It intentionally
    does not decide whether the EIN is usable; use reported_ein_validity_reason()
    when deciding whether a filing-supplied recipient EIN should be trusted.
    """
    d = raw_digits(value)
    return d if len(d) == 9 else ""





def zip5(value: Optional[str]) -> str:
    d = re.sub(r"\D", "", value or "")
    return d[:5] if len(d) >= 5 else ""


def clean_text(value: Optional[Any]) -> str:
    return " ".join(str(value or "").split())


# Recipient labels that usually do not identify one organization.  These rows
# may be interesting someday by reading attachments, but they are poor targets
# for automated EIN adjudication because the correct recipients are not present
# in the row itself.
#
# IMPORTANT: do not flag broad words like VARIOUS/MULTIPLE/NUMEROUS by
# themselves when they occur inside a specific legal name.  Examples that should
# stay adjudicable: NATIONAL MULTIPLE SCLEROSIS SOCIETY, MULTIPLE MYELOMA
# RESEARCH FOUNDATION, VARIOUS SMALL FIRES FOUNDATION.  We only flag these
# words when they clearly describe a bucket/list of recipients.
_NON_SPECIFIC_RECIPIENT_NOUNS = (
    r"ORGANIZATIONS|ORGS|CHARITIES|RECIPIENTS|GRANTEES|BENEFICIARIES|"
    r"DONEES|NONPROFITS|NON\s+PROFITS|FOUNDATIONS|SCHOOLS|CHURCHES|"
    r"FOOD\s+BANKS|AGENCIES|ENTITIES|DISTRIBUTIONS|GRANTS|"
    r"INDIVIDUALS|PERSONS|PATIENTS|STUDENTS"
)

NONADJUDICABLE_RECIPIENT_PATTERNS: List[Tuple[str, str]] = [
    (r"^\s*$", "blank_recipient_name"),
    (r"\bSEE\s+(SCHEDULE|STATEMENT|ATTACHMENT|ATTACHED|LIST|DETAIL|DETAILS)\b", "see_schedule_or_attachment"),
    (r"\bSEE\s+ATTACHED\b", "see_attached"),
    (r"\bATTACHED\s+(SCHEDULE|STATEMENT|LIST|DETAIL|DETAILS)\b", "attached_schedule_or_list"),
    (r"\bDETAIL(?:ED)?\s+(SCHEDULE|STATEMENT|LIST|ATTACHMENT)\b", "detailed_schedule_or_list"),
    (r"\bAS\s+PER\s+(SCHEDULE|STATEMENT|ATTACHMENT|LIST)\b", "as_per_schedule_or_list"),
    (r"\bPER\s+(ATTACHED|SCHEDULE|STATEMENT|LIST)\b", "per_attached_or_schedule"),
    (r"\bLIST\s+OF\s+(DISTRIBUTIONS?|GRANTS?|RECIPIENTS?|ORGANIZATIONS?)\b", "list_of_recipients"),
    (r"\bDISTRIBUTIONS?\s+(LIST|SCHEDULE|STATEMENT)\b", "distribution_list_or_schedule"),
    (r"\bAVAILABLE\s+UPON\s+REQUEST\b", "available_upon_request_placeholder"),
    (r"\bNETWORK\s+OF\s+(?:OVER\s+)?\d+\s+(AGENCIES|ORGANIZATIONS|RECIPIENTS|ENTITIES)\b", "network_of_recipients_placeholder"),
    (r"\b\d+\s+(?:TO\s+)?\d+\s+DIFFERENT\s+(ORGANIZATIONS|AGENCIES|RECIPIENTS|ENTITIES)\b", "different_recipients_placeholder"),
    (r"\bDIFFERENT\s+(ORGANIZATIONS|AGENCIES|RECIPIENTS|ENTITIES)\b", "different_recipients_placeholder"),
    (r"\bGRANTS?\s+MADE\s+TO\s+VARIOUS\b.*\b(ENTITIES|ORGANIZATIONS|CHARITIES|RECIPIENTS|FOUNDATIONS|NONPROFITS|NON\s+PROFITS)\b", "various_recipients_placeholder"),
    (r"\bDESIGNATIONS?\s+TO\s+OTHER\b.*\b(AGENCIES|UNITED\s+WAYS|UWS|ORGANIZATIONS|CHARITIES|ENTITIES)\b", "designations_to_other_recipients_placeholder"),
    (r"\b(?:\d+\s+)?PARTNER\s+CHARITY\s+ORGANIZATIONS\b", "partner_charity_organizations_placeholder"),
    (r"\bELIGIBLE\s+PATIENTS?\b", "eligible_patients_placeholder"),
    (r"^VARIOUS$", "various_recipients_placeholder"),
    (rf"\bVARIOUS\s+(?:[A-Z0-9]+\s+){{0,3}}({_NON_SPECIFIC_RECIPIENT_NOUNS})\b", "various_recipients_placeholder"),
    (r"^MULTIPLE$", "multiple_recipients_placeholder"),
    (rf"\bMULTIPLE\s+(?:[A-Z0-9]+\s+){{0,3}}({_NON_SPECIFIC_RECIPIENT_NOUNS})\b", "multiple_recipients_placeholder"),
    (r"^NUMEROUS$", "numerous_recipients_placeholder"),
    (rf"\bNUMEROUS\s+(?:[A-Z0-9]+\s+){{0,3}}({_NON_SPECIFIC_RECIPIENT_NOUNS})\b", "numerous_recipients_placeholder"),
    (r"\bMANY\s+(?:[A-Z0-9]+\s+){0,3}(ORGANIZATIONS|RECIPIENTS|INDIVIDUALS|CHARITIES|GRANTEES|BENEFICIARIES|PATIENTS|STUDENTS)\b", "many_recipients_placeholder"),
    (r"\bSCHOLARSHIP\s+(RECIPIENTS?|STUDENTS?)\b", "scholarship_recipient_placeholder"),
    (r"^INDIVIDUALS?$", "individuals_placeholder"),
    (r"^PATIENTS?$", "patients_placeholder"),
    (r"^STUDENTS?$", "students_placeholder"),
    (r"^N\s*A$", "na_placeholder"),
    (r"^NONE$", "none_placeholder"),
    (r"^UNKNOWN$", "unknown_placeholder"),
    (r"^ANNUAL\s+CAMPAIGN$", "campaign_not_recipient"),
    (r"^CAMPAIGN$", "campaign_not_recipient"),
]


def recipient_name_nonadjudicable_reason(name: Any) -> str:
    """Return reason when recipient name is not a specific organization identity."""
    s = normalize_name(str(name or ""))
    for pattern, reason in NONADJUDICABLE_RECIPIENT_PATTERNS:
        if re.search(pattern, s):
            return reason
    return ""


def recipient_name_looks_placeholder(name: Any) -> bool:
    """True when the grant recipient name is likely not one organization."""
    return bool(recipient_name_nonadjudicable_reason(name))


def norm_upper(value: Optional[str]) -> str:
    return clean_text(value).upper()


def normalize_name(value: Optional[str]) -> str:
    s = (value or "").upper()
    s = s.replace("&", " AND ")
    s = re.sub(r"[^A-Z0-9]+", " ", s)
    tokens: List[str] = []
    for token in s.split():
        token = ABBREVIATIONS.get(token, token)
        if token:
            tokens.append(token)
    while tokens and tokens[0] in LEADING_NOISE:
        tokens = tokens[1:]
    while tokens and tokens[-1] in LEGAL_SUFFIXES:
        tokens = tokens[:-1]
    return " ".join(tokens)


def normalize_address(value: Optional[str]) -> str:
    s = (value or "").upper()
    s = re.sub(r"[^A-Z0-9]+", " ", s)
    tokens = [USPS_STREET.get(t, t) for t in s.split() if t]
    return " ".join(tokens)


def name_tokens(name_norm: str) -> List[str]:
    out = []
    seen = set()
    for t in (name_norm or "").split():
        if len(t) < 3 or t in NAME_STOPWORDS:
            continue
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


EXACT_NAME_NO_GEO_GENERIC_NAMES = {
    "CASH", "DONATION", "DONATIONS", "GRANT", "GRANTS", "SCHOLARSHIP",
    "SCHOLARSHIPS", "TUITION", "GENERAL", "MEDICAL", "MISSION", "MINISTRY",
    "OTHER", "MISC", "MISCELLANEOUS", "VARIOUS", "UNKNOWN", "NONE", "N A",
    "MIT", "MSI", "FARE",
}


def is_distinctive_exact_name_no_geo(
    recipient_name: Any,
    state: Any = "",
    min_tokens: int = 3,
    min_length: int = 18,
    require_us_state: bool = True,
) -> bool:
    """Return True when exact-name/no-geo evidence is distinctive enough.

    This supports v1.25's distinctive_exact_name_no_geo rule. Exact name alone
    can be risky for acronyms, generic words, foreign organizations, or rows
    where the EIN-bearing U.S. organization may not be the actual grantee. The
    default rule therefore requires a U.S. state on the grant-recipient row and
    a reasonably distinctive normalized name.
    """
    raw = clean_text(recipient_name)
    norm = normalize_name(raw)
    if not norm:
        return False
    if require_us_state:
        st = clean_text(state).upper()
        if st not in US_STATES:
            return False
    if norm in EXACT_NAME_NO_GEO_GENERIC_NAMES:
        return False
    toks = name_tokens(norm)
    if len(norm) <= 5 and len(toks) <= 1:
        return False
    if len(toks) < int(min_tokens):
        return False
    if len(norm) < int(min_length):
        return False
    # Avoid very common bare institution labels where exact name without
    # geography can still refer to many real-world branches or contexts.
    if len(toks) <= 2 and any(t in {"CHURCH", "SCHOOL", "COLLEGE", "HOSPITAL"} for t in norm.split()):
        return False
    return True


@lru_cache(maxsize=16384)
def ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return round(SequenceMatcher(None, a, b).ratio(), 4)


def stable_hash(parts: Sequence[Any], prefix: str = "") -> str:
    raw = "\u241f".join(clean_text(p) for p in parts)
    h = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()
    return f"{prefix}{h}" if prefix else h


def to_number(value: Optional[Any]) -> Optional[float]:
    s = clean_text(value).replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except Exception:
        return None


def project_bmf_dir(project_dir: Optional[str], bmf_dir: Optional[str]) -> Path:
    if bmf_dir:
        return Path(bmf_dir)
    if project_dir:
        return Path(project_dir) / "eo-bmf"
    # Default: eo-bmf directory next to this script, or current working directory.
    script_dir = Path(__file__).resolve().parent
    p = script_dir / "eo-bmf"
    return p if p.exists() else Path.cwd() / "eo-bmf"


# ---------------------------------------------------------------------------
# BMF verification / import
# ---------------------------------------------------------------------------


def verify_bmf_files(bmf_dir: Path, require: bool = True) -> List[Path]:
    paths: List[Path] = []
    missing: List[str] = []
    print(f"Checking EO BMF directory: {bmf_dir}", flush=True)
    for fname, desc in BMF_FILES.items():
        path = bmf_dir / fname
        if path.exists() and path.is_file():
            size_mb = path.stat().st_size / (1024 * 1024)
            print(f"  OK  {fname:7s} {size_mb:10.1f} MB  {desc}", flush=True)
            paths.append(path)
        else:
            print(f"  MISSING {fname:7s}          {desc}", flush=True)
            missing.append(fname)
    if missing and require:
        raise FileNotFoundError(
            f"Missing EO BMF CSV file(s) in {bmf_dir}: {', '.join(missing)}"
        )
    return paths


def canonical_bmf_key(key: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", (key or "").strip().upper()).strip("_")


def iter_bmf_dicts(path: Path) -> Iterator[Dict[str, str]]:
    """Yield EO BMF rows as dicts, supporting both headered and headerless CSV."""
    with path.open("r", newline="", encoding="utf-8-sig", errors="replace") as fh:
        sample = fh.read(8192)
        fh.seek(0)
        reader = csv.reader(fh)
        try:
            first = next(reader)
        except StopIteration:
            return
        first_clean = [canonical_bmf_key(x) for x in first]
        has_header = "EIN" in first_clean and ("NAME" in first_clean or "STREET" in first_clean)
        if has_header:
            header = first_clean
        else:
            header = BMF_COLUMNS[:len(first)]
            # Emit the first row as data.
            yield {header[i]: first[i] if i < len(first) else "" for i in range(len(header))}
        for row in reader:
            if not row:
                continue
            # Pad short rows so missing trailing fields become blanks.
            if len(row) < len(header):
                row = row + [""] * (len(header) - len(row))
            yield {header[i]: row[i] if i < len(row) else "" for i in range(len(header))}


def identity_key(ein: str, source: str, name_norm: str, street_norm: str, city: str, state: str, z5: str, filing_id: str = "", tax_year: Optional[int] = None) -> str:
    return stable_hash([ein, source, name_norm, street_norm, city, state, z5, filing_id, tax_year or ""], "ID_")


def create_identity_schema(conn: sqlite3.Connection, full_refresh: bool = False, create_fts: bool = True) -> None:
    if full_refresh:
        conn.executescript(f"""
        DROP TABLE IF EXISTS {ORG_IDENTITY_FTS_TABLE};
        DROP TABLE IF EXISTS {ORG_TOKEN_TABLE};
        DROP TABLE IF EXISTS {ORG_IDENTITY_TABLE};
        """)
        conn.commit()

    conn.executescript(f"""
    CREATE TABLE IF NOT EXISTS {ORG_IDENTITY_TABLE} (
      identity_id INTEGER PRIMARY KEY AUTOINCREMENT,
      identity_key TEXT NOT NULL UNIQUE,
      ein TEXT NOT NULL,
      source TEXT NOT NULL,
      source_detail TEXT,
      source_rank INTEGER NOT NULL,
      legal_name TEXT,
      alias_name TEXT,
      display_name TEXT,
      name_norm TEXT NOT NULL,
      street TEXT,
      street_norm TEXT,
      city TEXT,
      state TEXT,
      zip5 TEXT,
      filing_id TEXT,
      tax_year INTEGER,
      bmf_region INTEGER,
      subsection TEXT,
      foundation TEXT,
      deductibility TEXT,
      ntee_cd TEXT,
      status TEXT,
      tax_period TEXT,
      asset_amt NUMERIC,
      income_amt NUMERIC,
      revenue_amt NUMERIC,
      extra_json TEXT,
      created_at TEXT
    );

    CREATE TABLE IF NOT EXISTS {ORG_TOKEN_TABLE} (
      identity_id INTEGER NOT NULL,
      token TEXT NOT NULL,
      state TEXT,
      zip5 TEXT,
      PRIMARY KEY(identity_id, token)
    );
    """)
    conn.commit()

    if create_fts:
        try:
            conn.execute(f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS {ORG_IDENTITY_FTS_TABLE} USING fts5(
              display_name,
              name_norm,
              content='{_base_name(ORG_IDENTITY_TABLE)}',
              content_rowid='identity_id'
            );
            """)
            conn.commit()
        except sqlite3.Error as e:
            print(f"FTS5 not available or failed to create: {e}. Continuing without FTS.", flush=True)


def create_identity_indexes(conn: sqlite3.Connection, include_fts_rebuild: bool = True) -> None:
    statements = [
        _index_sql("idx_org_identity_ein", ORG_IDENTITY_TABLE, "ein"),
        _index_sql("idx_org_identity_name", ORG_IDENTITY_TABLE, "name_norm"),
        _index_sql("idx_org_identity_name_zip", ORG_IDENTITY_TABLE, "name_norm, zip5"),
        _index_sql("idx_org_identity_name_state", ORG_IDENTITY_TABLE, "name_norm, state"),
        _index_sql("idx_org_identity_name_city_state", ORG_IDENTITY_TABLE, "name_norm, city, state"),
        _index_sql("idx_org_identity_addr_zip", ORG_IDENTITY_TABLE, "street_norm, zip5"),
        _index_sql("idx_org_identity_addr_city_state", ORG_IDENTITY_TABLE, "street_norm, city, state"),
        _index_sql("idx_org_identity_state_zip", ORG_IDENTITY_TABLE, "state, zip5"),
        _index_sql("idx_org_identity_source", ORG_IDENTITY_TABLE, "source"),
        _index_sql("idx_org_token_token", ORG_TOKEN_TABLE, "token"),
        _index_sql("idx_org_token_token_state", ORG_TOKEN_TABLE, "token, state"),
        _index_sql("idx_org_token_token_zip", ORG_TOKEN_TABLE, "token, zip5"),
    ]
    run_index_statements(conn, statements, "org_identity")
    analyze_tables(conn, [ORG_IDENTITY_TABLE, ORG_TOKEN_TABLE])
    if include_fts_rebuild and table_exists(conn, ORG_IDENTITY_FTS_TABLE):
        try:
            conn.execute(f"INSERT INTO {ORG_IDENTITY_FTS_TABLE}({_base_name(ORG_IDENTITY_FTS_TABLE)}) VALUES('rebuild')")
            conn.commit()
        except sqlite3.Error as e:
            print(f"FTS rebuild skipped: {e}", flush=True)


def insert_identity_batch(conn: sqlite3.Connection, rows: Sequence[Dict[str, Any]], build_tokens: bool = True) -> Tuple[int, int]:
    if not rows:
        return 0, 0
    cols = [
        "identity_key", "ein", "source", "source_detail", "source_rank",
        "legal_name", "alias_name", "display_name", "name_norm",
        "street", "street_norm", "city", "state", "zip5", "filing_id", "tax_year",
        "bmf_region", "subsection", "foundation", "deductibility", "ntee_cd", "status", "tax_period",
        "asset_amt", "income_amt", "revenue_amt", "extra_json", "created_at",
    ]
    before = conn.total_changes
    placeholders = ",".join("?" for _ in cols)
    conn.executemany(
        f"INSERT OR IGNORE INTO {ORG_IDENTITY_TABLE} ({','.join(cols)}) VALUES ({placeholders})",
        [tuple(r.get(c) for c in cols) for r in rows],
    )
    conn.commit()
    inserted = conn.total_changes - before

    token_rows: List[Tuple[int, str, str, str]] = []
    if build_tokens and inserted:
        # Fetch identity IDs for this batch by identity_key. This remains cheap because identity_key is UNIQUE.
        keys = [r["identity_key"] for r in rows]
        for i in range(0, len(keys), 500):
            chunk = keys[i:i+500]
            ph = ",".join("?" for _ in chunk)
            id_rows = conn.execute(
                f"SELECT identity_id, identity_key, name_norm, state, zip5 FROM {ORG_IDENTITY_TABLE} WHERE identity_key IN ({ph})",
                chunk,
            ).fetchall()
            for ir in id_rows:
                for tok in name_tokens(ir["name_norm"]):
                    token_rows.append((int(ir["identity_id"]), tok, clean_text(ir["state"]), clean_text(ir["zip5"])))
        if token_rows:
            conn.executemany(
                f"INSERT OR IGNORE INTO {ORG_TOKEN_TABLE} (identity_id, token, state, zip5) VALUES (?,?,?,?)",
                token_rows,
            )
            conn.commit()
    return inserted, len(token_rows)


def make_identity_row(
    *,
    ein: str,
    source: str,
    source_detail: str,
    source_rank: int,
    legal_name: str,
    alias_name: str = "",
    street: str = "",
    city: str = "",
    state: str = "",
    zip_value: str = "",
    filing_id: str = "",
    tax_year: Optional[int] = None,
    bmf_region: Optional[int] = None,
    subsection: str = "",
    foundation: str = "",
    deductibility: str = "",
    ntee_cd: str = "",
    status: str = "",
    tax_period: str = "",
    asset_amt: Optional[float] = None,
    income_amt: Optional[float] = None,
    revenue_amt: Optional[float] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    ein = digits9(ein)
    legal_name = clean_text(legal_name)
    alias_name = clean_text(alias_name)
    display_name = alias_name or legal_name
    name_norm = normalize_name(display_name)
    street = clean_text(street)
    street_norm = normalize_address(street)
    city = norm_upper(city)
    state = norm_upper(state)
    z5 = zip5(zip_value)
    if not ein or not display_name or not name_norm or (alias_name and nonspecific.reason(alias_name, legal_name)):
        return None
    ikey = identity_key(ein, source, name_norm, street_norm, city, state, z5, filing_id, tax_year)
    return {
        "identity_key": ikey,
        "ein": ein,
        "source": source,
        "source_detail": source_detail,
        "source_rank": source_rank,
        "legal_name": legal_name,
        "alias_name": alias_name,
        "display_name": display_name,
        "name_norm": name_norm,
        "street": street,
        "street_norm": street_norm,
        "city": city,
        "state": state,
        "zip5": z5,
        "filing_id": clean_text(filing_id),
        "tax_year": tax_year,
        "bmf_region": bmf_region,
        "subsection": clean_text(subsection),
        "foundation": clean_text(foundation),
        "deductibility": clean_text(deductibility),
        "ntee_cd": clean_text(ntee_cd),
        "status": clean_text(status),
        "tax_period": clean_text(tax_period),
        "asset_amt": asset_amt,
        "income_amt": income_amt,
        "revenue_amt": revenue_amt,
        "extra_json": json.dumps(extra or {}, ensure_ascii=False, sort_keys=True),
        "created_at": now_stamp(),
    }


def import_returns_identity(conn: sqlite3.Connection, batch_size: int, build_tokens: bool) -> Counter:
    if not table_exists(conn, "returns"):
        raise RuntimeError("Database is missing returns table")
    sql = org_input_sql(conn, include_provenance=True)
    counts: Counter = Counter()
    batch: List[Dict[str, Any]] = []
    started = time.time()
    for r in conn.execute(sql):
        ein = digits9(r["ein"])
        if not ein:
            continue
        legal = clean_text(r["org_name"])
        base = make_identity_row(
            ein=ein,
            source="returns_org_name",
            source_detail="ReturnHeader/Filer legal name" if r["filed_names"] else "returns.org_name",
            source_rank=10,
            legal_name=legal,
            street=clean_text(r["us_address_line1"]),
            city=clean_text(r["city"]),
            state=clean_text(r["state"]),
            zip_value=clean_text(r["zip"]),
            filing_id=clean_text(r["filing_id"]),
            tax_year=r["tax_year"],
        )
        if base:
            batch.append(base)
        dba = clean_text(r["dba_name"])
        if dba and normalize_name(dba) != normalize_name(legal):
            drow = make_identity_row(
                ein=ein,
                source="returns_dba_name",
                source_detail="ReturnHeader/Filer explicit DBA" if r["filed_names"] else "returns.dba_name",
                source_rank=12,
                legal_name=legal,
                alias_name=dba,
                street=clean_text(r["us_address_line1"]),
                city=clean_text(r["city"]),
                state=clean_text(r["state"]),
                zip_value=clean_text(r["zip"]),
                filing_id=clean_text(r["filing_id"]),
                tax_year=r["tax_year"],
            )
            if drow:
                batch.append(drow)
        if len(batch) >= batch_size:
            inserted, tokens = insert_identity_batch(conn, batch, build_tokens)
            counts["inserted"] += inserted
            counts["tokens"] += tokens
            counts["seen"] += len(batch)
            batch.clear()
            if counts["seen"] % 250_000 < batch_size:
                elapsed = max(1.0, time.time() - started)
                print(f"returns identities seen {counts['seen']:,}; inserted {counts['inserted']:,}; {counts['seen']/elapsed:,.0f}/sec", flush=True)
    if batch:
        inserted, tokens = insert_identity_batch(conn, batch, build_tokens)
        counts["inserted"] += inserted
        counts["tokens"] += tokens
        counts["seen"] += len(batch)
    print(f"returns identity import complete: seen {counts['seen']:,}, inserted {counts['inserted']:,}", flush=True)
    return counts


def import_bmf_identity(conn: sqlite3.Connection, bmf_dir: Path, batch_size: int, build_tokens: bool, include_ico: bool = False) -> Counter:
    paths = verify_bmf_files(bmf_dir, require=True)
    counts: Counter = Counter()
    batch: List[Dict[str, Any]] = []
    started = time.time()
    for path in paths:
        region_match = re.search(r"eo([1-4])\.csv$", path.name, flags=re.I)
        region = int(region_match.group(1)) if region_match else None
        print(f"Importing {path.name}...", flush=True)
        for row in iter_bmf_dicts(path):
            counts["bmf_rows_seen"] += 1
            ein = digits9(row.get("EIN"))
            name = clean_text(row.get("NAME"))
            if not ein or not name:
                counts["bmf_rows_skipped"] += 1
                continue
            common = dict(
                ein=ein,
                legal_name=name,
                street=clean_text(row.get("STREET")),
                city=clean_text(row.get("CITY")),
                state=clean_text(row.get("STATE")),
                zip_value=clean_text(row.get("ZIP")),
                bmf_region=region,
                subsection=clean_text(row.get("SUBSECTION")),
                foundation=clean_text(row.get("FOUNDATION")),
                deductibility=clean_text(row.get("DEDUCTIBILITY")),
                ntee_cd=clean_text(row.get("NTEE_CD")),
                status=clean_text(row.get("STATUS")),
                tax_period=clean_text(row.get("TAX_PERIOD")),
                asset_amt=to_number(row.get("ASSET_AMT")),
                income_amt=to_number(row.get("INCOME_AMT")),
                revenue_amt=to_number(row.get("REVENUE_AMT")),
                extra={
                    "group": clean_text(row.get("GROUP")),
                    "affiliation": clean_text(row.get("AFFILIATION")),
                    "classification": clean_text(row.get("CLASSIFICATION")),
                    "ruling": clean_text(row.get("RULING")),
                    "activity": clean_text(row.get("ACTIVITY")),
                    "organization": clean_text(row.get("ORGANIZATION")),
                    "filing_req_cd": clean_text(row.get("FILING_REQ_CD")),
                    "pf_filing_req_cd": clean_text(row.get("PF_FILING_REQ_CD")),
                    "acct_pd": clean_text(row.get("ACCT_PD")),
                    "source_file": path.name,
                },
            )
            base = make_identity_row(
                source="bmf_name",
                source_detail=path.name,
                source_rank=20,
                **common,
            )
            if base:
                batch.append(base)
            sort_name = clean_text(row.get("SORT_NAME"))
            if sort_name and normalize_name(sort_name) != normalize_name(name):
                srow = make_identity_row(
                    source="bmf_sort_name",
                    source_detail=path.name,
                    source_rank=22,
                    alias_name=sort_name,
                    **common,
                )
                if srow:
                    batch.append(srow)
            ico = clean_text(row.get("ICO"))
            if include_ico and ico and normalize_name(ico) != normalize_name(name):
                # ICO can be a person or unrelated mailing contact, so keep it lower priority and optional.
                irow = make_identity_row(
                    source="bmf_ico",
                    source_detail=path.name,
                    source_rank=35,
                    alias_name=ico,
                    **common,
                )
                if irow:
                    batch.append(irow)
            if len(batch) >= batch_size:
                inserted, tokens = insert_identity_batch(conn, batch, build_tokens)
                counts["inserted"] += inserted
                counts["tokens"] += tokens
                counts["identity_rows_seen"] += len(batch)
                batch.clear()
                if counts["bmf_rows_seen"] % 250_000 < batch_size:
                    elapsed = max(1.0, time.time() - started)
                    print(f"BMF rows {counts['bmf_rows_seen']:,}; identities inserted {counts['inserted']:,}; {counts['bmf_rows_seen']/elapsed:,.0f} rows/sec", flush=True)
    if batch:
        inserted, tokens = insert_identity_batch(conn, batch, build_tokens)
        counts["inserted"] += inserted
        counts["tokens"] += tokens
        counts["identity_rows_seen"] += len(batch)
    print(f"BMF identity import complete: BMF rows {counts['bmf_rows_seen']:,}, identities inserted {counts['inserted']:,}", flush=True)
    return counts


def cmd_verify_bmf(args: argparse.Namespace) -> None:
    bmf_dir = project_bmf_dir(args.project_dir, args.bmf_dir)
    verify_bmf_files(bmf_dir, require=True)


def cmd_build_identity(args: argparse.Namespace) -> None:
    bmf_dir = project_bmf_dir(args.project_dir, args.bmf_dir)
    verify_bmf_files(bmf_dir, require=not args.skip_bmf)
    conn = connect(args.db, readonly=False, exclusive=True)
    create_identity_schema(conn, full_refresh=args.full_refresh, create_fts=not args.no_fts)
    if args.full_refresh:
        # Index creation after bulk loading is faster, but the UNIQUE index exists from the table definition.
        pass
    total = Counter()
    if not args.skip_returns:
        total.update({f"returns_{k}": v for k, v in import_returns_identity(conn, args.batch_size, not args.no_tokens).items()})
    if not args.skip_bmf:
        total.update({f"bmf_{k}": v for k, v in import_bmf_identity(conn, bmf_dir, args.batch_size, not args.no_tokens, args.include_bmf_ico).items()})
    print("Creating identity indexes / rebuilding FTS...", flush=True)
    create_identity_indexes(conn, include_fts_rebuild=not args.no_fts)
    distinct_eins = conn.execute(f"SELECT COUNT(DISTINCT ein) FROM {ORG_IDENTITY_TABLE}").fetchone()[0]
    rows = conn.execute(f"SELECT COUNT(*) FROM {ORG_IDENTITY_TABLE}").fetchone()[0]
    print(f"org_identity ready: {rows:,} identity rows, {distinct_eins:,} distinct EINs", flush=True)


# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------


def create_signature_indexes(conn: sqlite3.Connection) -> None:
    statements = [
        _index_sql("idx_sig_state_zip", SIG_TABLE, "state, zip5"),
        _index_sql("idx_sig_name", SIG_TABLE, "recipient_name_norm"),
        _index_sql("idx_sig_amount", SIG_TABLE, "total_amount DESC"),
        _index_sql("idx_sig_queue", SIG_TABLE, "ai_queue_status, total_amount DESC"),
        _index_sql("idx_sig_grant_grant", SIG_GRANT_TABLE, "grant_id"),
    ]
    run_index_statements(conn, statements, "signature")
    analyze_tables(conn, [SIG_TABLE, SIG_GRANT_TABLE])


def create_signature_schema(conn: sqlite3.Connection, full_refresh: bool = False, create_indexes: bool = True) -> None:
    if full_refresh:
        conn.executescript(f"""
        DROP TABLE IF EXISTS {SIG_GRANT_TABLE};
        DROP TABLE IF EXISTS {SIG_TABLE};
        """)
        conn.commit()
    conn.executescript(f"""
    CREATE TABLE IF NOT EXISTS {SIG_TABLE} (
      signature_hash TEXT PRIMARY KEY,
      reported_ein TEXT,
      recipient_name TEXT,
      recipient_name_norm TEXT,
      street TEXT,
      street_norm TEXT,
      city TEXT,
      state TEXT,
      zip5 TEXT,
      country TEXT,
      grant_count INTEGER NOT NULL DEFAULT 0,
      total_amount NUMERIC NOT NULL DEFAULT 0,
      first_grant_id INTEGER,
      last_grant_id INTEGER,
      sample_purpose TEXT,
      sample_grantor_ein TEXT,
      sample_grantor_name TEXT,
      first_pass_statuses_json TEXT,
      first_pass_methods_json TEXT,
      first_pass_warning_flags TEXT,
      first_pass_min_confidence NUMERIC,
      first_pass_max_confidence NUMERIC,
      first_pass_avg_confidence NUMERIC,
      queued_reason TEXT,
      candidate_count INTEGER DEFAULT 0,
      ai_queue_status TEXT DEFAULT 'new',
      candidate_generation_phase TEXT DEFAULT 'pending',
      candidate_generation_run_id TEXT,
      candidate_generation_version TEXT,
      created_at TEXT,
      updated_at TEXT
    );

    CREATE TABLE IF NOT EXISTS {SIG_GRANT_TABLE} (
      signature_hash TEXT NOT NULL,
      grant_id INTEGER NOT NULL,
      PRIMARY KEY(signature_hash, grant_id)
    );
    """)
    conn.commit()
    if create_indexes:
        create_signature_indexes(conn)


@dataclass
class SigAgg:
    signature_hash: str
    reported_ein: str
    recipient_name: str
    recipient_name_norm: str
    street: str
    street_norm: str
    city: str
    state: str
    zip5: str
    country: str
    grant_count: int = 0
    total_amount: float = 0.0
    first_grant_id: int = 0
    last_grant_id: int = 0
    sample_purpose: str = ""
    sample_grantor_ein: str = ""
    sample_grantor_name: str = ""
    statuses: Counter = None  # type: ignore
    methods: Counter = None  # type: ignore
    warnings: Counter = None  # type: ignore
    min_confidence: float = 999.0
    max_confidence: float = 0.0
    sum_confidence: float = 0.0
    queued_reason: str = ""

    def __post_init__(self) -> None:
        if self.statuses is None:
            self.statuses = Counter()
        if self.methods is None:
            self.methods = Counter()
        if self.warnings is None:
            self.warnings = Counter()


def signature_from_parts(reported_ein: str, name_norm: str, street_norm: str, city: str, state: str, z5: str, country: str) -> str:
    return stable_hash([reported_ein, name_norm, street_norm, city, state, z5, country], "SIG_")


def target_where_for_signatures(args: argparse.Namespace) -> Tuple[str, List[Any]]:
    clauses: List[str] = [f"rr.match_status IS NOT '{grant_filed_payees.STATUS}' AND rr.match_status IS NOT '{nonspecific.FIRST_PASS_STATUS}'"]
    clauses.append(f"rr.match_status IS NOT '{nonspecific.NATIONAL_HOLD}'")
    params: List[Any] = []
    low = args.low_confidence_threshold
    statuses = [s.strip() for s in (args.statuses or "unresolved,conflicting_ein_match,reported_ein_not_found_name_matched,address_unique,address_narrowed_name_match,fuzzy_probable").split(",") if s.strip()]
    status_clause = ""
    if statuses:
        ph = ",".join("?" for _ in statuses)
        status_clause = f"rr.match_status IN ({ph})"
        params.extend(statuses)
    conf_clause = "rr.confidence <= ?"
    params.append(low)
    warn_clause = "(rr.warning_flags IS NOT NULL AND TRIM(rr.warning_flags) <> '')"
    clauses.append(f"(({status_clause}) OR ({conf_clause}) OR ({warn_clause}))" if status_clause else f"(({conf_clause}) OR ({warn_clause}))")
    if args.min_total_amount is not None:
        clauses.append("COALESCE(rr.total_amount,0) >= ?")
        params.append(args.min_total_amount)
    if args.state:
        clauses.append("UPPER(COALESCE(rr.recipient_state,'')) = ?")
        params.append(args.state.upper())
    if args.min_grant_id is not None:
        clauses.append("rr.grant_id >= ?")
        params.append(args.min_grant_id)
    if args.max_grant_id is not None:
        clauses.append("rr.grant_id <= ?")
        params.append(args.max_grant_id)
    return "WHERE " + " AND ".join(clauses), params


def iter_signature_source_rows(conn: sqlite3.Connection, args: argparse.Namespace, *, skip_existing=False,
                               pending=None, repair=False) -> Iterator[sqlite3.Row]:
    if not table_exists(conn, RESOLVED_TABLE):
        raise RuntimeError(f"Missing {RESOLVED_TABLE}. Run resolve_grant_recipients_v2.py first.")
    where, params = target_where_for_signatures(args)
    where += " AND rr.match_status IS NOT 'monthly_field_review'"
    if "recipient_person_nm" in _table_columns(conn, "main.grants"):
        # A person-name entry with a reported EIN may have bypassed the first-pass
        # held status. Never attach that payment to a blank-name AI group.
        where += " AND NOT " + grant_filed_payees.person_only_sql("g")
    source = f"{RESOLVED_TABLE} rr"
    if pending and repair:
        source = f"{pending} p CROSS JOIN {source} ON rr.grant_id=p.grant_id"
    elif pending:
        where += f" AND NOT EXISTS (SELECT 1 FROM {pending} p WHERE p.grant_id=rr.grant_id)"
    if skip_existing:
        where += f" AND NOT EXISTS (SELECT 1 FROM {SIG_GRANT_TABLE} m WHERE m.grant_id=rr.grant_id)"
    limit = ""
    if args.limit:
        limit = f"LIMIT {int(args.limit)}"
    sql = f"""
    SELECT
      rr.grant_id, rr.filing_id, rr.grantor_ein, rr.grantor_name, rr.tax_year,
      rr.recipient_reported_ein, rr.recipient_reported_name, rr.recipient_city,
      rr.recipient_state, rr.recipient_zip, rr.total_amount, rr.purpose,
      rr.match_status, rr.match_method, rr.confidence, rr.warning_flags,
      COALESCE(g.us_address_line1_txt, g.foreign_address_line1_txt) AS recipient_street,
      CASE WHEN g.us_state_abbreviation_cd IS NOT NULL AND TRIM(g.us_state_abbreviation_cd) <> '' THEN 'US'
           ELSE COALESCE(g.foreign_country_cd, '') END AS recipient_country
    FROM {source}
    LEFT JOIN grants g ON g.id = rr.grant_id
    {where}
    ORDER BY rr.grant_id
    {limit}
    """
    yield from conn.execute(sql, params)


def signature_to_row(sig: SigAgg) -> Tuple[Any, ...]:
    avg = sig.sum_confidence / sig.grant_count if sig.grant_count else 0.0
    warn_flags = ";".join(k for k, _ in sig.warnings.most_common(20))
    return (
        sig.signature_hash, sig.reported_ein, sig.recipient_name, sig.recipient_name_norm,
        sig.street, sig.street_norm, sig.city, sig.state, sig.zip5, sig.country,
        sig.grant_count, round(sig.total_amount, 2), sig.first_grant_id, sig.last_grant_id,
        sig.sample_purpose, sig.sample_grantor_ein, sig.sample_grantor_name,
        json.dumps(dict(sig.statuses), sort_keys=True), json.dumps(dict(sig.methods), sort_keys=True),
        warn_flags, None if sig.min_confidence == 999.0 else round(sig.min_confidence, 4),
        round(sig.max_confidence, 4), round(avg, 4), sig.queued_reason,
        0, "new", "pending", None, None, now_stamp(), now_stamp(),
    )


def _merge_existing_signature(conn: sqlite3.Connection, sigs: Sequence[SigAgg]) -> List[SigAgg]:
    """Merge current in-memory signature aggregates with rows already flushed.

    The source grant rows are ordered by grant_id, not by signature. The same
    recipient signature can therefore appear in more than one flush batch. This
    helper preserves cumulative counts/totals instead of letting later batches
    overwrite earlier aggregates.
    """
    if not sigs:
        return []
    by_hash = {s.signature_hash: s for s in sigs}
    hashes = list(by_hash)
    for i in range(0, len(hashes), 500):
        chunk = hashes[i:i+500]
        ph = ",".join("?" for _ in chunk)
        for row in conn.execute(f"SELECT * FROM {SIG_TABLE} WHERE signature_hash IN ({ph})", chunk):
            sig = by_hash[row["signature_hash"]]
            old_count = int(row["grant_count"] or 0)
            old_total = float(row["total_amount"] or 0)
            old_avg = float(row["first_pass_avg_confidence"] or 0)
            sig.sum_confidence += old_avg * old_count
            sig.grant_count += old_count
            sig.total_amount += old_total
            if row["first_grant_id"] is not None:
                sig.first_grant_id = min(sig.first_grant_id or int(row["first_grant_id"]), int(row["first_grant_id"]))
            if row["last_grant_id"] is not None:
                sig.last_grant_id = max(sig.last_grant_id or int(row["last_grant_id"]), int(row["last_grant_id"]))
            if row["first_pass_min_confidence"] is not None:
                sig.min_confidence = min(sig.min_confidence, float(row["first_pass_min_confidence"]))
            if row["first_pass_max_confidence"] is not None:
                sig.max_confidence = max(sig.max_confidence, float(row["first_pass_max_confidence"]))
            try:
                sig.statuses.update(json.loads(row["first_pass_statuses_json"] or "{}"))
            except Exception:
                pass
            try:
                sig.methods.update(json.loads(row["first_pass_methods_json"] or "{}"))
            except Exception:
                pass
            for w in clean_text(row["first_pass_warning_flags"]).split(";"):
                if w:
                    sig.warnings[w] += 1
    return list(by_hash.values())


def insert_signature_batch(conn: sqlite3.Connection, sigs: Sequence[SigAgg], mappings: Sequence[Tuple[str, int]]) -> None:
    sig_cols = [
        "signature_hash", "reported_ein", "recipient_name", "recipient_name_norm", "street", "street_norm",
        "city", "state", "zip5", "country", "grant_count", "total_amount", "first_grant_id", "last_grant_id",
        "sample_purpose", "sample_grantor_ein", "sample_grantor_name", "first_pass_statuses_json",
        "first_pass_methods_json", "first_pass_warning_flags", "first_pass_min_confidence", "first_pass_max_confidence",
        "first_pass_avg_confidence", "queued_reason", "candidate_count", "ai_queue_status",
        "candidate_generation_phase", "candidate_generation_run_id", "candidate_generation_version",
        "created_at", "updated_at",
    ]
    merged = _merge_existing_signature(conn, sigs)
    ph = ",".join("?" for _ in sig_cols)
    conn.executemany(
        f"INSERT OR REPLACE INTO {SIG_TABLE} ({','.join(sig_cols)}) VALUES ({ph})",
        [signature_to_row(s) for s in merged],
    )
    if mappings:
        conn.executemany(
            f"INSERT OR IGNORE INTO {SIG_GRANT_TABLE} (signature_hash, grant_id) VALUES (?,?)",
            mappings,
        )
    conn.commit()


def cmd_build_signatures(args: argparse.Namespace) -> None:
    with closing(connect(args.db, readonly=False, exclusive=True)) as conn:
        _build_signatures(conn, args)


def _build_signatures(conn, args):
    from itertools import chain
    from grant_person_groups import rebuild
    pending = rebuild(conn, _split_qualified_name(SIG_TABLE)[0] or "main")
    has_repair = conn.execute(f"SELECT 1 FROM {pending} LIMIT 1").fetchone()
    create_signature_schema(conn, full_refresh=args.full_refresh, create_indexes=not args.full_refresh)
    sigs: Dict[str, SigAgg] = {}
    mappings: List[Tuple[str, int]] = []
    processed = 0
    started = time.time()
    streams = [iter_signature_source_rows(conn, args, skip_existing=not args.full_refresh,
                                          pending=pending if has_repair else None)]
    if has_repair:
        # Changed legacy groups can have older members outside this run's ID or dollar scope.
        repair_args = argparse.Namespace(**vars(args))
        for option in ("min_grant_id", "max_grant_id", "min_total_amount", "state", "limit"):
            setattr(repair_args, option, None)
        streams.append(iter_signature_source_rows(conn, repair_args, pending=pending, repair=True,
                                                 skip_existing=not args.full_refresh))
    for r in chain.from_iterable(streams):
        reported_ein = usable_reported_ein(r["recipient_reported_ein"])
        recipient_name = clean_text(r["recipient_reported_name"])
        name_norm = normalize_name(recipient_name)
        street = clean_text(r["recipient_street"])
        street_norm = normalize_address(street)
        city = norm_upper(r["recipient_city"])
        state = norm_upper(r["recipient_state"])
        z5 = zip5(r["recipient_zip"])
        country = norm_upper(r["recipient_country"])
        sig_hash = signature_from_parts(reported_ein, name_norm, street_norm, city, state, z5, country)
        sig = sigs.get(sig_hash)
        if sig is None:
            sig = SigAgg(
                signature_hash=sig_hash,
                reported_ein=reported_ein,
                recipient_name=recipient_name,
                recipient_name_norm=name_norm,
                street=street,
                street_norm=street_norm,
                city=city,
                state=state,
                zip5=z5,
                country=country,
                first_grant_id=int(r["grant_id"]),
                last_grant_id=int(r["grant_id"]),
                sample_purpose=clean_text(r["purpose"]),
                sample_grantor_ein=digits9(r["grantor_ein"]),
                sample_grantor_name=clean_text(r["grantor_name"]),
                queued_reason="ai_second_pass_target",
            )
            sigs[sig_hash] = sig
        sig.grant_count += 1
        sig.total_amount += float(r["total_amount"] or 0)
        sig.last_grant_id = max(sig.last_grant_id, int(r["grant_id"]))
        status = clean_text(r["match_status"])
        method = clean_text(r["match_method"])
        if status:
            sig.statuses[status] += 1
        if method:
            sig.methods[method] += 1
        conf = float(r["confidence"] or 0)
        sig.min_confidence = min(sig.min_confidence, conf)
        sig.max_confidence = max(sig.max_confidence, conf)
        sig.sum_confidence += conf
        for w in clean_text(r["warning_flags"]).split(";"):
            if w:
                sig.warnings[w] += 1
        mappings.append((sig_hash, int(r["grant_id"])))
        processed += 1
        if processed % args.flush_every == 0:
            insert_signature_batch(conn, list(sigs.values()), mappings)
            print(f"Processed {processed:,} grant rows into {len(sigs):,} signatures...", flush=True)
            sigs.clear()
            mappings.clear()
    if sigs or mappings:
        insert_signature_batch(conn, list(sigs.values()), mappings)
    if args.full_refresh:
        print("Bulk signature build complete; creating signature indexes after load...", flush=True)
        create_signature_indexes(conn)
    if has_repair:
        conn.execute(f"DELETE FROM {pending}")
        conn.commit()
    elapsed = max(1.0, time.time() - started)
    sig_count = conn.execute(f"SELECT COUNT(*) FROM {SIG_TABLE}").fetchone()[0]
    map_count = conn.execute(f"SELECT COUNT(*) FROM {SIG_GRANT_TABLE}").fetchone()[0]
    print(f"Signatures ready: {sig_count:,} signatures, {map_count:,} grant mappings; processed {processed:,} rows at {processed/elapsed:,.0f}/sec", flush=True)


# ---------------------------------------------------------------------------
# Candidate generation
# ---------------------------------------------------------------------------


CANDIDATE_SIGNATURE_FINGERPRINT_COLUMNS = (
    "signature_hash",
    "reported_ein",
    "recipient_name_norm",
    "street_norm",
    "city",
    "state",
    "zip5",
    "country",
)
CANDIDATE_PROVENANCE_COLUMNS = (
    "candidate_generation_phase",
    "candidate_generation_run_id",
    "candidate_generation_version",
)


def _ensure_candidate_generation_provenance_schema(conn: sqlite3.Connection) -> None:
    """Add durable candidate-run provenance to old and newly rebuilt sidecars."""
    columns = _table_columns(conn, SIG_TABLE)
    additions = (
        ("candidate_generation_phase", "TEXT DEFAULT 'pending'"),
        ("candidate_generation_run_id", "TEXT"),
        ("candidate_generation_version", "TEXT"),
    )
    for column, declaration in additions:
        if column not in columns:
            conn.execute(f"ALTER TABLE {SIG_TABLE} ADD COLUMN {column} {declaration}")
    conn.executescript(f"""
    CREATE TABLE IF NOT EXISTS {CAND_RUN_TABLE} (
      run_seq INTEGER PRIMARY KEY AUTOINCREMENT,
      run_id TEXT NOT NULL UNIQUE,
      generator_version TEXT NOT NULL,
      workflow_phase TEXT NOT NULL,
      candidate_mode TEXT NOT NULL,
      run_status TEXT NOT NULL,
      full_refresh INTEGER NOT NULL,
      regenerate INTEGER NOT NULL,
      scope_json TEXT NOT NULL,
      config_json TEXT NOT NULL,
      config_fingerprint TEXT NOT NULL,
      signature_count INTEGER NOT NULL,
      signature_fingerprint TEXT NOT NULL,
      selected_count INTEGER NOT NULL DEFAULT 0,
      processed_count INTEGER NOT NULL DEFAULT 0,
      with_candidates_count INTEGER NOT NULL DEFAULT 0,
      base_fast_run_id TEXT,
      started_at TEXT NOT NULL,
      completed_at TEXT,
      error_message TEXT
    );
    {_index_sql('idx_candidate_run_status_seq', CAND_RUN_TABLE, 'run_status, run_seq')}
    """)
    conn.commit()


def _update_signature_population_digest(digest: Any, row: Any) -> None:
    values = [row[column] for column in CANDIDATE_SIGNATURE_FINGERPRINT_COLUMNS]
    payload = json.dumps(
        values,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8", errors="surrogatepass")
    digest.update(len(payload).to_bytes(8, "big"))
    digest.update(payload)


def candidate_signature_population_fingerprint(conn: sqlite3.Connection) -> Tuple[int, str]:
    """Return an exact, deterministic fingerprint of candidate-relevant signatures."""
    digest = hashlib.sha256()
    count = 0
    columns = ", ".join(CANDIDATE_SIGNATURE_FINGERPRINT_COLUMNS)
    cursor = conn.execute(f"SELECT {columns} FROM {SIG_TABLE} ORDER BY signature_hash")
    try:
        for row in cursor:
            signature_hash = row["signature_hash"]
            signature_text = "" if signature_hash is None else str(signature_hash)
            if (
                signature_hash is None
                or not signature_text.strip()
                or signature_text != clean_text(signature_text)
            ):
                raise RuntimeError(
                    "Candidate generation cannot certify a NULL/blank/malformed signature_hash."
                )
            _update_signature_population_digest(digest, row)
            count += 1
    finally:
        cursor.close()
    return count, "SIGPOP_" + digest.hexdigest()


def _candidate_scope_where(
    args: argparse.Namespace,
    *,
    full_refresh: bool,
) -> Tuple[str, List[Any]]:
    where: List[str] = []
    params: List[Any] = []
    if not bool(getattr(args, "regenerate", False)) and not full_refresh:
        where.append(
            f"NOT EXISTS (SELECT 1 FROM {CAND_TABLE} c "
            "WHERE c.signature_hash = s.signature_hash)"
        )
    state = clean_text(getattr(args, "state", ""))
    if state:
        where.append("s.state=?")
        params.append(state.upper())
    min_total_amount = getattr(args, "min_total_amount", None)
    if min_total_amount is not None:
        where.append("s.total_amount >= ?")
        params.append(min_total_amount)
    queue_status = clean_text(getattr(args, "queue_status", ""))
    if queue_status:
        where.append("s.ai_queue_status=?")
        params.append(queue_status)
    return ("WHERE " + " AND ".join(where)) if where else "", params


def _candidate_scope_limit(args: argparse.Namespace) -> str:
    limit = getattr(args, "limit", None)
    return f"LIMIT {int(limit)}" if limit else ""


def _candidate_scope_update_statement(
    args: argparse.Namespace,
    run_id: str,
) -> Tuple[str, List[Any]]:
    full_refresh = bool(getattr(args, "full_refresh", False))
    where, scope_params = _candidate_scope_where(args, full_refresh=full_refresh)
    params: List[Any] = [run_id, CANDIDATE_GENERATION_VERSION, *scope_params]
    limit = _candidate_scope_limit(args)
    assignment = (
        "candidate_generation_phase='pending', "
        "candidate_generation_run_id=?, candidate_generation_version=?"
    )
    if not limit:
        # Standard full-fast and balanced phases must not materialize a list or
        # sort millions of signatures merely to mark an unbounded scope.
        return f"UPDATE {SIG_TABLE} AS s SET {assignment} {where}", params
    return (
        f"""
        UPDATE {SIG_TABLE}
        SET {assignment}
        WHERE signature_hash IN (
          SELECT s.signature_hash
          FROM {SIG_TABLE} s
          {where}
          ORDER BY s.total_amount DESC, s.grant_count DESC
          {limit}
        )
        """,
        params,
    )


def _candidate_run_workflow_phase(args: argparse.Namespace) -> str:
    mode = clean_text(getattr(args, "candidate_mode", "fast")).lower()
    no_filters = (
        not clean_text(getattr(args, "state", ""))
        and getattr(args, "min_total_amount", None) is None
        and not getattr(args, "limit", None)
    )
    if (
        mode == "fast"
        and bool(getattr(args, "full_refresh", False))
        and not bool(getattr(args, "regenerate", False))
        and no_filters
        and not clean_text(getattr(args, "queue_status", ""))
    ):
        return "fast_full"
    if (
        mode == "balanced"
        and not bool(getattr(args, "full_refresh", False))
        and not bool(getattr(args, "regenerate", False))
        and no_filters
        and clean_text(getattr(args, "queue_status", "")) == "no_candidates"
    ):
        return "balanced_no_candidates"
    return "custom"


def _candidate_run_config(args: argparse.Namespace) -> Tuple[str, str, str]:
    scope = {
        "full_refresh": bool(getattr(args, "full_refresh", False)),
        "regenerate": bool(getattr(args, "regenerate", False)),
        "state": clean_text(getattr(args, "state", "")),
        "min_total_amount": getattr(args, "min_total_amount", None),
        "queue_status": clean_text(getattr(args, "queue_status", "")),
        "limit": getattr(args, "limit", None),
    }
    config = {
        "generator_version": CANDIDATE_GENERATION_VERSION,
        "candidate_mode": clean_text(getattr(args, "candidate_mode", "fast")).lower(),
        "max_candidates": int(getattr(args, "max_candidates", 20)),
        "min_candidate_score": float(getattr(args, "min_candidate_score", 45.0)),
        "enough_candidates": int(getattr(args, "enough_candidates", 8)),
        "token_limit": int(getattr(args, "token_limit", 50)),
        "no_fts": bool(getattr(args, "no_fts", False)),
    }
    if getattr(args, "stable_order", False):
        config.update(stable_order=True, identity_sha256=args.identity_sha256)
    scope_json = json.dumps(scope, sort_keys=True, separators=(",", ":"))
    config_json = json.dumps(config, sort_keys=True, separators=(",", ":"))
    fingerprint = "CANDCFG_" + hashlib.sha256(config_json.encode("utf-8")).hexdigest()
    return scope_json, config_json, fingerprint


def _new_candidate_run_id() -> str:
    seed = f"{time.time_ns()}|{os.getpid()}|{time.perf_counter_ns()}"
    return "CGR_" + hashlib.sha256(seed.encode("ascii")).hexdigest()[:24]


def _latest_candidate_run(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    return conn.execute(
        f"SELECT * FROM {CAND_RUN_TABLE} ORDER BY run_seq DESC LIMIT 1"
    ).fetchone()


def _start_candidate_generation_run(
    conn: sqlite3.Connection,
    args: argparse.Namespace,
) -> Tuple[str, int, str, int, str]:
    """Persist one exact run scope before candidate rows can be mutated."""
    _ensure_candidate_generation_provenance_schema(conn)
    if not _has_leading_index(conn, SIG_TABLE, "signature_hash"):
        raise RuntimeError(
            f"{SIG_TABLE} needs a BINARY index beginning with signature_hash "
            "for bounded-memory candidate certification."
        )
    signature_count, signature_fingerprint = candidate_signature_population_fingerprint(conn)
    workflow_phase = _candidate_run_workflow_phase(args)
    mode = clean_text(getattr(args, "candidate_mode", "fast")).lower()
    scope_json, config_json, config_fingerprint = _candidate_run_config(args)
    base_fast_run_id = ""
    latest = _latest_candidate_run(conn)
    if workflow_phase == "balanced_no_candidates":
        if (
            latest is None
            or clean_text(latest["run_status"]) != "completed"
            or clean_text(latest["workflow_phase"]) != "fast_full"
            or clean_text(latest["generator_version"]) != CANDIDATE_GENERATION_VERSION
            or latest["signature_count"] != signature_count
            or clean_text(latest["signature_fingerprint"]) != signature_fingerprint
        ):
            raise RuntimeError(
                "Balanced candidate generation requires the immediately preceding "
                "completed current-version unfiltered fast --full-refresh run. "
                "Rerun fast with --full-refresh before balanced mode."
            )
        fast_config = json.loads(latest["config_json"])
        config = json.loads(config_json)
        for field in ("stable_order", "identity_sha256", "max_candidates", "min_candidate_score"):
            if fast_config.get(field) != config.get(field):
                raise RuntimeError(f"Fast and balanced candidate runs disagree on {field}.")
        base_fast_run_id = clean_text(latest["run_id"])

    run_id = _new_candidate_run_id()
    conn.execute(
        f"""
        INSERT INTO {CAND_RUN_TABLE} (
          run_id, generator_version, workflow_phase, candidate_mode, run_status,
          full_refresh, regenerate, scope_json, config_json, config_fingerprint,
          signature_count, signature_fingerprint, selected_count,
          processed_count, with_candidates_count, base_fast_run_id, started_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,0,0,?,?)
        """,
        (
            run_id,
            CANDIDATE_GENERATION_VERSION,
            workflow_phase,
            mode,
            "running",
            1 if bool(getattr(args, "full_refresh", False)) else 0,
            1 if bool(getattr(args, "regenerate", False)) else 0,
            scope_json,
            config_json,
            config_fingerprint,
            signature_count,
            signature_fingerprint,
            base_fast_run_id or None,
            now_stamp(),
        ),
    )

    full_refresh = bool(getattr(args, "full_refresh", False))
    scope_sql, scope_params = _candidate_scope_update_statement(args, run_id)
    conn.execute(scope_sql, scope_params)
    selected_count = int(
        conn.execute(
            f"SELECT COUNT(*) FROM {SIG_TABLE} "
            "WHERE candidate_generation_run_id=? "
            "AND candidate_generation_phase='pending'",
            (run_id,),
        ).fetchone()[0]
    )

    if full_refresh:
        # Dropping the candidate table invalidates every old certification,
        # including signatures excluded by an unsafe filtered full refresh.
        conn.execute(
            f"""
            UPDATE {SIG_TABLE}
            SET candidate_count=0,
                ai_queue_status='new',
                candidate_generation_phase='pending',
                candidate_generation_run_id=CASE
                  WHEN candidate_generation_run_id=? THEN ? ELSE NULL END,
                candidate_generation_version=CASE
                  WHEN candidate_generation_run_id=? THEN ? ELSE NULL END
            """,
            (run_id, run_id, run_id, CANDIDATE_GENERATION_VERSION),
        )

    conn.execute(
        f"UPDATE {CAND_RUN_TABLE} SET selected_count=? WHERE run_id=?",
        (selected_count, run_id),
    )
    conn.commit()
    return run_id, selected_count, signature_fingerprint, signature_count, workflow_phase


def _fail_candidate_generation_run(
    conn: sqlite3.Connection,
    run_id: str,
    processed_count: int,
    with_candidates_count: int,
    error: BaseException,
) -> None:
    """Best-effort failure marker; a hard kill safely leaves ``running``."""
    try:
        conn.rollback()
        conn.execute(
            f"""
            UPDATE {CAND_RUN_TABLE}
            SET run_status='failed', processed_count=?, with_candidates_count=?,
                completed_at=?, error_message=?
            WHERE run_id=? AND run_status='running'
            """,
            (
                processed_count,
                with_candidates_count,
                now_stamp(),
                _snippet(f"{type(error).__name__}: {error}", 1000),
                run_id,
            ),
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def create_candidate_indexes(conn: sqlite3.Connection, *, analyze: bool = True) -> None:
    statements = [
        _index_sql("idx_ai_cand_sig_rank", CAND_TABLE, "signature_hash, candidate_rank"),
        _index_sql("idx_ai_cand_ein", CAND_TABLE, "ein"),
    ]
    run_index_statements(conn, statements, "candidate")
    if analyze:
        analyze_tables(conn, [CAND_TABLE])


def create_candidate_schema(conn: sqlite3.Connection, full_refresh: bool = False, create_indexes: bool = True) -> None:
    if full_refresh:
        conn.executescript(f"DROP TABLE IF EXISTS {CAND_TABLE};")
        conn.commit()
    conn.executescript(f"""
    CREATE TABLE IF NOT EXISTS {CAND_TABLE} (
      signature_hash TEXT NOT NULL,
      candidate_id TEXT NOT NULL,
      candidate_rank INTEGER NOT NULL,
      identity_id INTEGER,
      ein TEXT NOT NULL,
      candidate_name TEXT,
      source TEXT,
      source_rank INTEGER,
      street TEXT,
      city TEXT,
      state TEXT,
      zip5 TEXT,
      name_score NUMERIC,
      address_score NUMERIC,
      zip_match INTEGER,
      city_state_match INTEGER,
      state_match INTEGER,
      exact_name INTEGER,
      exact_address INTEGER,
      reported_ein_match INTEGER,
      candidate_score NUMERIC,
      candidate_reason TEXT,
      created_at TEXT,
      PRIMARY KEY(signature_hash, candidate_id)
    );
    """)
    conn.commit()
    if create_indexes:
        # Non-full-refresh passes normally run immediately after a full fast
        # pass. Ensure interrupted/migrated databases have the indexes, but do
        # not rescan the entire candidate table with ANALYZE before appending.
        create_candidate_indexes(conn, analyze=False)


def identity_rows_by_sql(conn: sqlite3.Connection, sql: str, params: Sequence[Any]) -> List[sqlite3.Row]:
    return list(conn.execute(sql, params))


# Additional very-common nonprofit/name words that make token fallback expensive
# and usually add little identifying power unless paired with a distinctive token.
TOKEN_FALLBACK_STOPWORDS = NAME_STOPWORDS | {
    "SCHOOL", "SCHOOLS", "CENTER", "CENTRE", "UNIVERSITY", "COLLEGE", "ACADEMY",
    "ASSOCIATION", "SOCIETY", "CHURCH", "MINISTRY", "MINISTRIES", "HEALTH", "MEDICAL",
    "HOSPITAL", "CLINIC", "COMMUNITY", "SERVICE", "SERVICES", "PROGRAM", "PROGRAMS",
    "PUBLIC", "AMERICAN", "NATIONAL", "INTERNATIONAL", "LOCAL", "COUNTY", "CITY",
    "FRIENDS", "FAMILY", "FAMILIES", "YOUTH", "CHILD", "CHILDREN", "EDUCATION",
    "EDUCATIONAL", "ART", "ARTS", "MUSEUM", "CLUB", "TRUST", "CHARITABLE",
    "NONPROFIT", "NON", "PROFIT", "RELIEF", "SUPPORT", "DEVELOPMENT", "COUNCIL",
}


def distinctive_name_tokens(name_norm: str, max_tokens: int = 5) -> List[str]:
    """Return tokens useful for candidate fallback lookups.

    The old candidate generator queried org_identity_token for up to eight name
    tokens, including very common words. On a large EO BMF + returns identity
    table, tokens such as CENTER, SCHOOL, COMMUNITY, HEALTH, SERVICES, etc. can
    touch enormous row sets. This helper keeps only more distinctive tokens for
    the expensive fallback stage. If no distinctive token is available, we skip
    token fallback rather than scanning millions of generic token hits.
    """
    out: List[str] = []
    for t in name_tokens(name_norm):
        if t in TOKEN_FALLBACK_STOPWORDS:
            continue
        if len(t) < 4:
            continue
        out.append(t)
        if len(out) >= max_tokens:
            break
    return out


def _add_rows(rows: Dict[int, sqlite3.Row], found: Iterable[sqlite3.Row]) -> None:
    for r in found:
        rows[int(r["identity_id"])] = r


def _unique_ein_count(rows: Dict[int, sqlite3.Row]) -> int:
    return len({digits9(r["ein"]) for r in rows.values() if digits9(r["ein"])})


def get_candidate_identity_rows(
    conn: sqlite3.Connection,
    sig: sqlite3.Row,
    *,
    candidate_mode: str = "fast",
    use_fts: bool = False,
    token_limit: int = 50,
    enough_candidates: int = 8,
    stable_order: bool = False,
) -> List[sqlite3.Row]:
    """Return org_identity rows that might match one recipient signature.

    v1.2 behavior:
      - Always run cheap/high-signal lookups first: reported EIN, exact name +
        address/location, address/location, and exact normalized name.
      - In default `fast` mode, stop there. This is dramatically faster and is
        the right first candidate-generation pass for millions of signatures.
      - `balanced` and `broad` modes add token fallback only if the cheap stage
        did not already find enough distinct EINs. The token fallback is now
        constrained through org_identity_token.state/zip5, so SQLite can use the
        token+geo indexes instead of joining a huge token set to org_identity.
      - `broad` mode can also use FTS, but only as a later fallback.
    """
    rows: Dict[int, sqlite3.Row] = {}
    reported_ein = usable_reported_ein(sig["reported_ein"])
    name_norm = clean_text(sig["recipient_name_norm"])
    street_norm = clean_text(sig["street_norm"])
    city = clean_text(sig["city"])
    state = clean_text(sig["state"])
    z5 = clean_text(sig["zip5"])
    mode = (candidate_mode or "fast").lower()
    if mode not in {"fast", "balanced", "broad"}:
        mode = "fast"

    base_cols = f"SELECT * FROM {ORG_IDENTITY_TABLE} WHERE "

    def lookup(predicate, values, limit):
        tie_break = ", identity_key" if stable_order else ""
        sql = base_cols + predicate + " ORDER BY source_rank, tax_year DESC" + tie_break + " LIMIT ?"
        return identity_rows_by_sql(conn, sql, [*values, limit])

    # A complete national pool can answer every narrower name query in the
    # same total order. Legacy ordering guarantees that only for singletons.
    name_rows = lookup("name_norm=?", [name_norm], 75) if name_norm else []
    complete_name_pool = len(name_rows) <= 1 or (stable_order and len(name_rows) < 75)

    def add_name_subset(columns, values, limit):
        if complete_name_pool:
            # Preserve each predicate's own cutoff (50 or 75).
            subset = [row for row in name_rows if all(row[col] == val for col, val in zip(columns, values))]
            _add_rows(rows, subset[:limit])
        else:
            predicate = "name_norm=? AND " + " AND ".join(col + "=?" for col in columns)
            _add_rows(rows, lookup(predicate, [name_norm, *values], limit))

    # Cheap, high-signal lookups. These are backed by org_identity indexes and
    # are normally safe to run for every signature.
    if reported_ein:
        _add_rows(rows, lookup("ein=?", [reported_ein], 75))
    if name_norm and street_norm and z5:
        add_name_subset(("street_norm", "zip5"), (street_norm, z5), 50)
    if name_norm and street_norm and city and state:
        add_name_subset(("street_norm", "city", "state"), (street_norm, city, state), 50)
    if name_norm and z5:
        add_name_subset(("zip5",), (z5,), 50)
    if name_norm and city and state:
        add_name_subset(("city", "state"), (city, state), 50)
    if street_norm and z5:
        _add_rows(rows, lookup("street_norm=? AND zip5=?", [street_norm, z5], 100))
    if street_norm and city and state:
        _add_rows(rows, lookup("street_norm=? AND city=? AND state=?", [street_norm, city, state], 100))
    if name_norm and state:
        add_name_subset(("state",), (state,), 75)
    _add_rows(rows, name_rows)

    if mode == "fast":
        return list(rows.values())

    # Skip expensive fallback if cheap lookups already found a useful candidate
    # set. This prevents common names/addresses from triggering unnecessary
    # token/FTS searches.
    if _unique_ein_count(rows) >= int(enough_candidates):
        return list(rows.values())

    # Token overlap fallback: useful for abbreviations/partial names, but only
    # with distinctive tokens and only with geography when possible.
    toks = distinctive_name_tokens(name_norm, max_tokens=4 if mode == "balanced" else 6)
    if toks and (z5 or state):
        ph = ",".join("?" for _ in toks)
        params: List[Any] = list(toks)
        if z5:
            geo_clause = " AND tok.zip5=?"
            params.append(z5)
        else:
            geo_clause = " AND tok.state=?"
            params.append(state)
        sql = f"""
        SELECT oi.*, COUNT(*) AS token_hits
        FROM {ORG_TOKEN_TABLE} tok
        JOIN {ORG_IDENTITY_TABLE} oi ON oi.identity_id = tok.identity_id
        WHERE tok.token IN ({ph}) {geo_clause}
        GROUP BY oi.identity_id
        ORDER BY token_hits DESC, oi.source_rank ASC, oi.tax_year DESC{", oi.identity_key" if stable_order else ""}
        LIMIT {int(token_limit)}
        """
        try:
            _add_rows(rows, conn.execute(sql, params))
        except sqlite3.Error:
            if stable_order:
                raise

    if mode != "broad" or not use_fts:
        return list(rows.values())

    if _unique_ein_count(rows) >= int(enough_candidates):
        return list(rows.values())

    # FTS fallback, intentionally last. It can be useful, but it is much more
    # expensive than exact/name/address lookup on very large identity tables.
    if name_norm and table_exists(conn, ORG_IDENTITY_FTS_TABLE):
        toks = distinctive_name_tokens(name_norm, max_tokens=5)
        if toks:
            match = " ".join('"' + t.replace('"', '') + '"' for t in toks)
            params: List[Any] = [match]
            geo_clause = ""
            if z5:
                geo_clause = "AND oi.zip5=?"
                params.append(z5)
            elif state:
                geo_clause = "AND oi.state=?"
                params.append(state)
            try:
                sql = f"""
                SELECT oi.*
                FROM {ORG_IDENTITY_FTS_TABLE} f
                JOIN {ORG_IDENTITY_TABLE} oi ON oi.identity_id = f.rowid
                WHERE {_base_name(ORG_IDENTITY_FTS_TABLE)} MATCH ? {geo_clause}
                ORDER BY rank
                LIMIT 75
                """
                _add_rows(rows, conn.execute(sql, params))
            except sqlite3.Error:
                pass

    return list(rows.values())


@dataclass
class CandidateChoice:
    identity_id: int
    ein: str
    candidate_name: str
    source: str
    source_rank: int
    street: str
    city: str
    state: str
    zip5: str
    name_score: float
    address_score: float
    zip_match: int
    city_state_match: int
    state_match: int
    exact_name: int
    exact_address: int
    reported_ein_match: int
    candidate_score: float
    reasons: List[str]


def score_identity(sig: sqlite3.Row, row: sqlite3.Row) -> CandidateChoice:
    reported_ein = usable_reported_ein(sig["reported_ein"])
    name_norm = clean_text(sig["recipient_name_norm"])
    street_norm = clean_text(sig["street_norm"])
    city = clean_text(sig["city"])
    state = clean_text(sig["state"])
    z5 = clean_text(sig["zip5"])

    cand_name_norm = clean_text(row["name_norm"])
    cand_street_norm = clean_text(row["street_norm"])
    cand_state = clean_text(row["state"])
    cand_city = clean_text(row["city"])
    cand_zip = clean_text(row["zip5"])
    ein = digits9(row["ein"])
    nscore = ratio(name_norm, cand_name_norm)
    ascore = ratio(street_norm, cand_street_norm) if street_norm and cand_street_norm else 0.0
    exact_name = 1 if name_norm and name_norm == cand_name_norm else 0
    exact_address = 1 if street_norm and street_norm == cand_street_norm else 0
    zip_match = 1 if z5 and z5 == cand_zip else 0
    city_state_match = 1 if city and state and city == cand_city and state == cand_state else 0
    state_match = 1 if state and state == cand_state else 0
    reported_ein_match = 1 if reported_ein and reported_ein == ein else 0
    reasons: List[str] = []
    score = 0.0
    if reported_ein_match:
        score += 65
        reasons.append("reported_ein_candidate")
    if exact_name:
        score += 45
        reasons.append("exact_normalized_name")
    else:
        score += 35 * nscore
        if nscore >= 0.90:
            reasons.append("very_high_name_similarity")
        elif nscore >= 0.80:
            reasons.append("high_name_similarity")
        elif nscore >= 0.70:
            reasons.append("moderate_name_similarity")
    if exact_address:
        score += 30
        reasons.append("exact_street_address")
    else:
        score += 18 * ascore
        if ascore >= 0.90:
            reasons.append("high_address_similarity")
    if zip_match:
        score += 16
        reasons.append("zip_match")
    if city_state_match:
        score += 12
        reasons.append("city_state_match")
    elif state_match:
        score += 6
        reasons.append("state_match")
    # Prefer returns slightly over BMF, but not enough to swamp evidence.
    source_rank = int(row["source_rank"] or 99)
    source = clean_text(row["source"])
    score += max(0, 12 - source_rank / 4)
    if source.startswith("returns"):
        reasons.append("seen_in_990_returns")
    elif source.startswith("bmf"):
        reasons.append("seen_in_irs_eo_bmf")
    return CandidateChoice(
        identity_id=int(row["identity_id"]),
        ein=ein,
        candidate_name=clean_text(row["display_name"] or row["legal_name"]),
        source=source,
        source_rank=source_rank,
        street=clean_text(row["street"]),
        city=cand_city,
        state=cand_state,
        zip5=cand_zip,
        name_score=round(nscore, 4),
        address_score=round(ascore, 4),
        zip_match=zip_match,
        city_state_match=city_state_match,
        state_match=state_match,
        exact_name=exact_name,
        exact_address=exact_address,
        reported_ein_match=reported_ein_match,
        candidate_score=round(score, 4),
        reasons=reasons,
    )


def best_candidates_by_ein(sig: sqlite3.Row, identity_rows: Sequence[sqlite3.Row], max_candidates: int, min_score: float) -> List[CandidateChoice]:
    if max_candidates < 1:
        raise ValueError("Candidate limit must be positive.")
    best: Dict[str, CandidateChoice] = {}
    for row in identity_rows:
        c = score_identity(sig, row)
        if not c.ein:
            continue
        # Do not keep very weak candidates unless they are the reported EIN.
        if c.candidate_score < min_score and not c.reported_ein_match:
            continue
        old = best.get(c.ein)
        if old is None or (c.candidate_score, -c.source_rank) > (old.candidate_score, -old.source_rank):
            best[c.ein] = c
    ranked = sorted(best.values(), key=lambda c: (c.candidate_score, c.name_score, c.address_score), reverse=True)
    kept = ranked[:max_candidates]
    # Reserve the last slot only when needed. Never inflate scores, re-rank
    # an existing ballot, or invent an org_identity row for an unknown EIN.
    if kept and len(kept) < len(ranked):
        filed = best.get(usable_reported_ein(sig["reported_ein"]))
        if filed and filed not in kept:
            kept[-1] = filed
    return kept


def insert_candidate_rows(
    conn: sqlite3.Connection,
    signature_hash: str,
    candidates: Sequence[CandidateChoice],
    delete_existing: bool = True,
    update_signature: bool = False,
) -> None:
    """Insert candidate rows for one signature.

    v1.4 change: by default this no longer updates grant_recipient_signature.
    Updating that table once per signature became a bottleneck at millions of
    signatures. cmd_generate_candidates stages counts and bulk-updates signature
    status periodically / at the end instead.
    """
    if delete_existing:
        conn.execute(f"DELETE FROM {CAND_TABLE} WHERE signature_hash=?", (signature_hash,))
    rows = []
    ts = now_stamp()
    for i, c in enumerate(candidates, 1):
        rows.append((
            signature_hash, f"C{i}", i, c.identity_id, c.ein, c.candidate_name, c.source, c.source_rank,
            c.street, c.city, c.state, c.zip5, c.name_score, c.address_score, c.zip_match,
            c.city_state_match, c.state_match, c.exact_name, c.exact_address, c.reported_ein_match,
            c.candidate_score, ";".join(c.reasons), ts,
        ))
    if rows:
        conn.executemany(f"""
            INSERT INTO {CAND_TABLE} (
              signature_hash, candidate_id, candidate_rank, identity_id, ein, candidate_name, source, source_rank,
              street, city, state, zip5, name_score, address_score, zip_match, city_state_match, state_match,
              exact_name, exact_address, reported_ein_match, candidate_score, candidate_reason, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, rows)
    if update_signature:
        conn.execute(f"UPDATE {SIG_TABLE} SET candidate_count=?, ai_queue_status=CASE WHEN ? > 0 THEN 'candidates_ready' ELSE 'no_candidates' END, updated_at=? WHERE signature_hash=?",
                     (len(candidates), len(candidates), ts, signature_hash))


def create_candidate_count_stage(conn: sqlite3.Connection) -> None:
    """Create temp staging table used to bulk-update signature candidate status.

    This table lives only for the current SQLite connection. It lets candidate
    generation process millions of signatures without issuing millions of
    UPDATE statements against grant_recipient_signature.
    """
    conn.executescript("""
    DROP TABLE IF EXISTS temp.tmp_ai_candidate_counts;
    CREATE TEMP TABLE tmp_ai_candidate_counts (
      signature_hash TEXT PRIMARY KEY,
      candidate_count INTEGER NOT NULL
    );
    """)


def stage_candidate_counts(conn: sqlite3.Connection, rows: Sequence[Tuple[str, int]]) -> None:
    if not rows:
        return
    conn.executemany(
        "INSERT OR REPLACE INTO temp.tmp_ai_candidate_counts(signature_hash, candidate_count) VALUES (?,?)",
        rows,
    )


def bulk_update_signature_candidate_status(
    conn: sqlite3.Connection,
    run_id: str,
    candidate_phase: str,
    label: str = "candidate status",
) -> int:
    """Bulk-update candidate_count / ai_queue_status for staged signatures.

    Returns the number of staged signatures updated. The temp rows are deleted
    after the update so this can be called periodically without letting the temp
    table grow without bound.
    """
    row = conn.execute("SELECT COUNT(*) AS n FROM temp.tmp_ai_candidate_counts").fetchone()
    n = int(row["n"] if row is not None else 0)
    if n <= 0:
        return 0
    ts = now_stamp()
    print(f"Bulk-updating {label} for {n:,} signatures...", flush=True)
    conn.execute(f"""
        UPDATE {SIG_TABLE}
        SET candidate_count = COALESCE((
              SELECT t.candidate_count
              FROM temp.tmp_ai_candidate_counts t
              WHERE t.signature_hash = {_base_name(SIG_TABLE)}.signature_hash
            ), 0),
            ai_queue_status = CASE
              WHEN COALESCE((
                SELECT t.candidate_count
                FROM temp.tmp_ai_candidate_counts t
                WHERE t.signature_hash = {_base_name(SIG_TABLE)}.signature_hash
              ), 0) > 0 THEN 'candidates_ready'
              ELSE 'no_candidates'
            END,
            candidate_generation_phase = ?,
            candidate_generation_run_id = ?,
            candidate_generation_version = ?,
            updated_at = ?
        WHERE signature_hash IN (SELECT signature_hash FROM temp.tmp_ai_candidate_counts)
          AND candidate_generation_run_id = ?
          AND candidate_generation_phase = 'pending'
    """, (
        candidate_phase,
        run_id,
        CANDIDATE_GENERATION_VERSION,
        ts,
        run_id,
    ))
    conn.execute("DELETE FROM temp.tmp_ai_candidate_counts")
    return n

def iter_signatures_for_candidates(conn: sqlite3.Connection, args: argparse.Namespace) -> Iterator[sqlite3.Row]:
    sql_where, params = _candidate_scope_where(
        args,
        full_refresh=bool(getattr(args, "full_refresh", False)),
    )
    limit = _candidate_scope_limit(args)
    sql = f"""
    SELECT * FROM {SIG_TABLE} s
    {sql_where}
    ORDER BY s.total_amount DESC, s.grant_count DESC
    {limit}
    """
    yield from conn.execute(sql, params)


def _candidate_run_batch_statement(
    run_id: str,
    last_signature_hash: Optional[str],
    batch_size: int,
) -> Tuple[str, List[Any]]:
    after_clause = "" if last_signature_hash is None else "AND s.signature_hash>?"
    params: List[Any] = [run_id]
    if last_signature_hash is not None:
        params.append(last_signature_hash)
    params.append(batch_size)
    return (
        f"""
        SELECT *
        FROM {SIG_TABLE} s
        WHERE s.candidate_generation_run_id=?
          AND s.candidate_generation_phase='pending'
          {after_clause}
        ORDER BY s.signature_hash
        LIMIT ?
        """,
        params,
    )


def iter_signatures_for_candidate_run(
    conn: sqlite3.Connection,
    run_id: str,
    batch_size: int = 5000,
) -> Iterator[sqlite3.Row]:
    """Iterate a durable run scope in bounded, index-ordered keyset batches."""
    if batch_size < 1:
        raise ValueError("candidate run batch_size must be at least 1")
    last_signature_hash: Optional[str] = None
    while True:
        sql, params = _candidate_run_batch_statement(
            run_id,
            last_signature_hash,
            batch_size,
        )
        rows = list(conn.execute(sql, params))
        if not rows:
            return
        for row in rows:
            yield row
        last_signature_hash = str(rows[-1]["signature_hash"])


def cmd_generate_candidates(args: argparse.Namespace) -> None:
    prior_path = getattr(args, "reuse_work_db", None)
    stable = bool(prior_path or getattr(args, "stable_order", False))
    conn = previous = None
    run_id = ""
    processed = 0
    reused = 0
    with_candidates = 0
    started = time.time()
    try:
        if stable:
            import grant_candidate_reuse as reuse

            if not GRANT_WORK_SIDECAR_ENABLED or _candidate_run_workflow_phase(args) == "custom":
                raise ValueError("Candidate reuse requires a separate work database and the standard full fast or balanced no_candidates phase.")
            main = _require_existing_database_file(args.db, "Target main")
            work = _require_existing_database_file(GRANT_WORK_DB_PATH, "Target work")
            if main.samefile(work):
                raise ValueError("Target main and work databases must be distinct.")
            if prior_path:
                previous = reuse.open_baseline(prior_path, (main, work))
        conn = connect(args.db, readonly=False, exclusive=True, require_existing_db=stable, require_existing_work_db=stable)
        if stable:
            conn.execute("PRAGMA temp_store=FILE")
        if not table_exists(conn, ORG_IDENTITY_TABLE):
            raise RuntimeError(f"Missing {ORG_IDENTITY_TABLE}. Run build-identity first.")
        if not table_exists(conn, SIG_TABLE):
            raise RuntimeError(f"Missing {SIG_TABLE}. Run build-signatures first.")
        if int(getattr(args, "commit_every", 0) or 0) < 1:
            raise ValueError("--commit-every must be at least 1.")
        if int(getattr(args, "status_update_every", 0) or 0) < 0:
            raise ValueError("--status-update-every cannot be negative.")
        if stable:
            # Keep the staged inputs fixed across the generator's batch commits.
            conn.execute(f"PRAGMA {GRANT_WORK_SCHEMA}.locking_mode=EXCLUSIVE")
            conn.execute("BEGIN IMMEDIATE")
            args.stable_order = True
            args.identity_sha256, old_hash, changes = reuse.compare_identities(conn, previous)
            if previous is not None:
                fast, balanced = _require_candidate_generation_run_chain(previous)
                _require_candidate_generation_consistency(previous, fast, balanced)
                config = json.loads(_candidate_run_config(args)[1])
                if old_hash != reuse.verify_baseline(previous, fast, balanced, config):
                    raise ValueError("Prior identity or token rows have changed since certification.")

        # A non-full pass needs the candidate table for its exact NOT EXISTS
        # scope. A full pass must first invalidate provenance, then drop it.
        if not args.full_refresh:
            create_candidate_schema(conn, full_refresh=False, create_indexes=True)
        (
            run_id,
            selected_count,
            starting_signature_fingerprint,
            starting_signature_count,
            workflow_phase,
        ) = _start_candidate_generation_run(conn, args)
        if args.full_refresh:
            create_candidate_schema(conn, full_refresh=True, create_indexes=False)

        create_candidate_count_stage(conn)
        delete_existing = not args.full_refresh
        staged_count_rows: List[Tuple[str, int]] = []
        mode = clean_text(getattr(args, "candidate_mode", "fast")).lower()
        use_fts = bool(mode == "broad" and not args.no_fts)
        print(
            f"Candidate generation run {run_id}: mode={mode}, "
            f"workflow={workflow_phase}, selected={selected_count:,} "
            f"(token fallback {'on' if mode in ('balanced','broad') else 'off'}, "
            f"FTS {'on' if use_fts else 'off'})",
            flush=True,
        )
        print(
            "Candidate counts and durable phase provenance are staged and "
            "bulk-updated in the same commits.",
            flush=True,
        )
        if args.full_refresh and (
            args.limit
            or args.state
            or args.min_total_amount is not None
            or args.queue_status
        ):
            print(
                "Warning: filtered --full-refresh invalidates every signature, "
                "so unselected signatures remain pending and migration readiness "
                "will fail until a clean unfiltered fast + balanced sequence runs.",
                flush=True,
            )

        configured_status_update_every = max(
            int(getattr(args, "status_update_every", 0) or 0),
            0,
        )
        # temp_store=MEMORY makes an end-only staging table unsafe at millions
        # of signatures. Zero therefore selects a bounded automatic batch,
        # while an explicit positive value remains available for tuning.
        status_update_every = configured_status_update_every or max(
            int(args.commit_every),
            100000,
        )
        staged_since_status_update = 0
        signatures = iter_signatures_for_candidate_run(conn, run_id, batch_size=int(args.commit_every))
        if previous is None:
            jobs = ((sig, None) for sig in signatures)
        else:
            jobs = reuse.reuse_candidates(conn, previous, changes, signatures, mode, limit=args.max_candidates)
        for sig, cand_count in jobs:
            if cand_count is None:
                identity_rows = get_candidate_identity_rows(
                    conn, sig, candidate_mode=mode, use_fts=use_fts, token_limit=args.token_limit,
                    enough_candidates=args.enough_candidates, stable_order=stable,
                )
                candidates = best_candidates_by_ein(sig, identity_rows, args.max_candidates, args.min_candidate_score)
                insert_candidate_rows(conn, sig["signature_hash"], candidates,
                                      delete_existing=delete_existing, update_signature=False)
                cand_count = len(candidates)
            else:
                reused += 1
            processed += 1
            staged_count_rows.append((sig["signature_hash"], cand_count))
            if cand_count:
                with_candidates += 1
            if processed % args.commit_every == 0:
                staged_since_status_update += len(staged_count_rows)
                stage_candidate_counts(conn, staged_count_rows)
                staged_count_rows.clear()
                if staged_since_status_update >= status_update_every:
                    bulk_update_signature_candidate_status(
                        conn,
                        run_id,
                        mode,
                        "candidate status progress",
                    )
                    staged_since_status_update = 0
                conn.commit()
                elapsed = max(1.0, time.time() - started)
                print(
                    f"Generated candidates for {processed:,}/{selected_count:,} "
                    f"signatures; {with_candidates:,} have candidates; "
                    f"{processed/elapsed:,.0f}/sec",
                    flush=True,
                )
        if staged_count_rows:
            stage_candidate_counts(conn, staged_count_rows)
            staged_count_rows.clear()
        conn.commit()

        bulk_update_signature_candidate_status(
            conn,
            run_id,
            mode,
            "final candidate status",
        )
        conn.commit()

        if args.full_refresh:
            print(
                "Candidate generation complete; creating candidate indexes after load...",
                flush=True,
            )
            create_candidate_indexes(conn)

        ending_signature_count, ending_signature_fingerprint = (
            candidate_signature_population_fingerprint(conn)
        )
        covered_count = int(
            conn.execute(
                f"""
                SELECT COUNT(*)
                FROM {SIG_TABLE}
                WHERE candidate_generation_run_id=?
                  AND candidate_generation_phase=?
                  AND candidate_generation_version=?
                """,
                (run_id, mode, CANDIDATE_GENERATION_VERSION),
            ).fetchone()[0]
        )
        if (
            processed != selected_count
            or covered_count != selected_count
            or ending_signature_count != starting_signature_count
            or ending_signature_fingerprint != starting_signature_fingerprint
        ):
            raise RuntimeError(
                "Candidate run completion invariant failed: "
                f"selected={selected_count:,}, processed={processed:,}, "
                f"durably_covered={covered_count:,}, "
                f"signature_count={starting_signature_count:,}->{ending_signature_count:,}, "
                "or the signature fingerprint changed."
            )
        conn.execute(
            f"""
            UPDATE {CAND_RUN_TABLE}
            SET run_status='completed', processed_count=?,
                with_candidates_count=?, completed_at=?, error_message=NULL
            WHERE run_id=? AND run_status='running'
            """,
            (processed, with_candidates, now_stamp(), run_id),
        )
        if int(conn.execute("SELECT changes()").fetchone()[0]) != 1:
            raise RuntimeError(
                f"Candidate run {run_id} could not be marked completed exactly once."
            )
        if stable and workflow_phase == "balanced_no_candidates":
            fast, balanced = _require_candidate_generation_run_chain(conn)
            _require_candidate_generation_consistency(conn, fast, balanced)
            reuse.record_receipt(conn, run_id, args.identity_sha256)
        conn.commit()
        elapsed = max(1.0, time.time() - started)
        print(
            f"Candidate generation complete: run={run_id}, "
            f"{processed:,} signatures, {with_candidates:,} with candidates "
            f"at {processed/elapsed:,.0f}/sec; reused={reused:,}, scored={processed-reused:,}",
            flush=True,
        )
    except BaseException as exc:
        if run_id:
            _fail_candidate_generation_run(
                conn,
                run_id,
                processed,
                with_candidates,
                exc,
            )
        raise
    finally:
        if conn is not None:
            conn.close()
        if previous is not None:
            previous.close()



# ---------------------------------------------------------------------------
# Ollama adjudication
# ---------------------------------------------------------------------------


def create_decision_schema(conn: sqlite3.Connection, full_refresh: bool = False) -> None:
    if full_refresh:
        conn.executescript(f"DROP TABLE IF EXISTS {DECISION_TABLE};")
        conn.commit()
    conn.executescript(f"""
    CREATE TABLE IF NOT EXISTS {DECISION_TABLE} (
      signature_hash TEXT PRIMARY KEY,
      decision TEXT,
      selected_candidate_id TEXT,
      selected_ein TEXT,
      selected_name TEXT,
      confidence NUMERIC,
      confidence_label TEXT,
      reason_codes_json TEXT,
      explanation TEXT,
      needs_human_review INTEGER,
      auto_accept INTEGER,
      validation_status TEXT,
      validation_error TEXT,
      model TEXT,
      model_options_json TEXT,
      prompt_hash TEXT,
      candidate_set_hash TEXT,
      input_json TEXT,
      output_json TEXT,
      created_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_ai_decision_auto ON {DECISION_TABLE}(auto_accept, confidence);
    CREATE INDEX IF NOT EXISTS idx_ai_decision_selected_ein ON {DECISION_TABLE}(selected_ein);
    """)
    conn.commit()


AI_DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["SELECT_CANDIDATE", "KEEP_REPORTED_EIN", "NO_MATCH", "AMBIGUOUS", "HUMAN_REVIEW"]},
        "candidate_id": {"type": "string", "description": "Required when decision is SELECT_CANDIDATE. Must match one of the provided candidate_id values exactly."},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1, "description": "Decimal confidence between 0 and 1, not a percent. Use 0.95, not 95 or 100."},
        "confidence_label": {"type": "string", "enum": ["high", "medium", "low", "none"]},
        "reason_codes": {"type": "array", "items": {"type": "string"}},
        "explanation": {
            "type": "string",
            "description": "Brief audit note: one concise sentence, usually under 35 words.",
            "maxLength": 280,
        },
        "needs_human_review": {"type": "boolean"},
    },
    "required": ["decision", "confidence", "confidence_label", "reason_codes", "explanation", "needs_human_review"],
    "additionalProperties": False,
}


def attach_adjudication_parent(conn, paths):
    for schema, path in zip(("review_parent_main", "review_parent_work"), paths):
        source = _require_existing_database_file(path, "Prior adjudication")
        conn.execute(f"ATTACH DATABASE ? AS {schema}", (source.as_uri() + "?mode=ro",))
    # Compile the complete comparison before replacing packet files. LIMIT 0
    # validates both schemas without scanning any grants or candidates.
    conn.execute(f"SELECT 1 FROM {SIG_TABLE} s WHERE {changed_adjudication_evidence_sql()} LIMIT 0")


def changed_adjudication_evidence_sql():
    """Compare the packet evidence and its contributing grants with the preceding release."""
    parent_sigs = f"review_parent_work.{SIG_BASE}"
    parent_grants = f"review_parent_work.{SIG_GRANT_BASE}"
    parent_candidates = f"review_parent_work.{CAND_BASE}"
    # These are the stored inputs to build_ai_input. Row IDs, timestamps and
    # candidate generator run metadata can all change on an equivalent rebuild.
    signature_fields = (
        "reported_ein recipient_name recipient_name_norm street street_norm city state zip5 country "
        "grant_count total_amount sample_purpose sample_grantor_ein sample_grantor_name "
        "first_pass_statuses_json first_pass_methods_json first_pass_warning_flags "
        "first_pass_min_confidence first_pass_max_confidence first_pass_avg_confidence"
    ).split()
    candidate_fields = (
        "candidate_rank ein candidate_name source street city state zip5 name_score address_score "
        "zip_match city_state_match state_match exact_name exact_address reported_ein_match "
        "candidate_score candidate_reason"
    ).split()
    same_signature = " AND ".join(f"p.{field} IS s.{field}" for field in signature_fields)
    same_candidate = " AND ".join(f"p.{field} IS c.{field}" for field in candidate_fields)

    def missing_member(rows, other, key, evidence=""):
        return f"""EXISTS (SELECT 1 FROM {rows} c WHERE c.signature_hash=s.signature_hash
                   AND NOT EXISTS (SELECT 1 FROM {other} p WHERE p.signature_hash=c.signature_hash
                                   AND p.{key}=c.{key} {evidence}))"""

    return "(" + " OR ".join((
        f"NOT EXISTS (SELECT 1 FROM {parent_sigs} p WHERE p.signature_hash=s.signature_hash AND {same_signature})",
        # A formerly reviewed case can reopen even when the displayed fields still agree.
        f"(EXISTS (SELECT 1 FROM review_parent_main.{DECISION_TABLE} d WHERE d.signature_hash=s.signature_hash) "
        f"AND NOT EXISTS (SELECT 1 FROM main.{DECISION_TABLE} d WHERE d.signature_hash=s.signature_hash))",
        missing_member(SIG_GRANT_TABLE, parent_grants, "grant_id"),
        missing_member(parent_grants, SIG_GRANT_TABLE, "grant_id"),
        missing_member(CAND_TABLE, parent_candidates, "candidate_id", "AND " + same_candidate),
        missing_member(parent_candidates, CAND_TABLE, "candidate_id"),
    )) + ")"


def iter_signatures_for_adjudication(conn: sqlite3.Connection, args: argparse.Namespace, *, prioritize: bool = True) -> Iterator[sqlite3.Row]:
    clauses = [f"EXISTS (SELECT 1 FROM {CAND_TABLE} c WHERE c.signature_hash = s.signature_hash)"]
    params: List[Any] = []
    if "recipient_person_nm" in _table_columns(conn, "main.grants"):
        clauses.append(f"""NOT EXISTS (SELECT 1 FROM {SIG_GRANT_TABLE} m
            CROSS JOIN main.grants person_payee ON person_payee.id=m.grant_id
            WHERE m.signature_hash=s.signature_hash AND {grant_filed_payees.person_only_sql('person_payee')})""")
    if not args.regenerate:
        clauses.append(f"NOT EXISTS (SELECT 1 FROM {DECISION_TABLE} d WHERE d.signature_hash = s.signature_hash)")
    if filed_reviews.exists(conn):
        current = filed_reviews.current_sql("r", "a", "f")
        clauses.append(f"""s.signature_hash NOT IN (
            SELECT DISTINCT f0.signature_hash FROM main.{filed_reviews.TABLE} f0
            WHERE f0.disposition='confirmed' AND f0.state='current'
            AND NOT EXISTS (SELECT 1 FROM {SIG_GRANT_TABLE} sg
                LEFT JOIN main.{RESOLVED_TABLE} r ON r.grant_id=sg.grant_id
                LEFT JOIN main.{APPLIED_TABLE} a ON a.grant_id=sg.grant_id
                LEFT JOIN main.{filed_reviews.TABLE} f ON f.grant_id=sg.grant_id AND f.filing_id=r.filing_id AND f.signature_hash=sg.signature_hash
                WHERE sg.signature_hash=f0.signature_hash AND
                (f.grant_id IS NULL OR r.grant_id IS NULL OR f.disposition<>'confirmed' OR NOT {current})))""")
    if getattr(args, "review_holds_csv", None):
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS archive_review_hold (signature_hash TEXT PRIMARY KEY) WITHOUT ROWID")
        conn.execute("DELETE FROM temp.archive_review_hold")
        with open(args.review_holds_csv, newline="", encoding="utf-8-sig") as report:
            reader = csv.DictReader(report)
            if not {"signature_hash", "hold_for_archive_review"}.issubset(reader.fieldnames or ()):
                raise ValueError("Archive review report is missing its signature or hold column.")
            conn.executemany("INSERT INTO temp.archive_review_hold VALUES (?)", (
                (row["signature_hash"],) for row in reader if row["hold_for_archive_review"] == "1"
            ))
        clauses.append("NOT EXISTS (SELECT 1 FROM temp.archive_review_hold h WHERE h.signature_hash=s.signature_hash)")
    if args.state:
        clauses.append("s.state=?")
        params.append(args.state.upper())
    if args.min_total_amount is not None:
        clauses.append("s.total_amount >= ?")
        params.append(args.min_total_amount)
    if getattr(args, "changed_since", None):
        clauses.append(changed_adjudication_evidence_sql())
    where = "WHERE " + " AND ".join(clauses)
    limit = f"LIMIT {int(args.limit)}" if args.limit else ""
    order = "ORDER BY s.total_amount DESC, s.grant_count DESC" if prioritize or limit else ""
    sql = f"""
    SELECT s.*
    FROM {SIG_TABLE} s
    {where}
    {order}
    {limit}
    """
    yield from conn.execute(sql, params)


def candidates_for_signature(conn: sqlite3.Connection, signature_hash: str, max_candidates: int) -> List[sqlite3.Row]:
    if max_candidates < 1:
        raise ValueError("Candidate limit must be positive.")
    rows = list(conn.execute(
        f"SELECT * FROM {CAND_TABLE} WHERE signature_hash=? ORDER BY candidate_rank LIMIT ?",
        (signature_hash, max_candidates),
    ))
    # An export may have a smaller limit than the generator. Keep the recorded
    # candidate ID even when it is outside the first N rows.
    if (rows and len(rows) == max_candidates and "reported_ein_match" in rows[0].keys()
            and not any(r["reported_ein_match"] for r in rows)):
        filed = conn.execute(
            f"SELECT * FROM {CAND_TABLE} WHERE signature_hash=? AND reported_ein_match=1 "
            "ORDER BY candidate_rank LIMIT 1", (signature_hash,),
        ).fetchone()
        if filed and usable_reported_ein(filed["ein"]):
            rows[-1] = filed
    return rows


def build_ai_input(sig: sqlite3.Row, candidates: Sequence[sqlite3.Row]) -> Dict[str, Any]:
    cand_list = []
    for c in candidates:
        cand_list.append({
            "candidate_id": c["candidate_id"],
            "ein": c["ein"],
            "name": c["candidate_name"],
            "source": c["source"],
            "street": c["street"],
            "city": c["city"],
            "state": c["state"],
            "zip5": c["zip5"],
            "name_score": c["name_score"],
            "address_score": c["address_score"],
            "zip_match": bool(c["zip_match"]),
            "city_state_match": bool(c["city_state_match"]),
            "state_match": bool(c["state_match"]),
            "exact_name": bool(c["exact_name"]),
            "exact_address": bool(c["exact_address"]),
            "reported_ein_match": bool(c["reported_ein_match"] and usable_reported_ein(sig["reported_ein"]) == c["ein"]),
            "candidate_score": c["candidate_score"],
            "candidate_reason": clean_text(c["candidate_reason"]),
        })
    return {
        "task": "Choose the correct nonprofit EIN for the grant recipient, or return NO_MATCH, AMBIGUOUS, or HUMAN_REVIEW.",
        "rules": [
            "Choose only from the provided candidates.",
            "If decision is SELECT_CANDIDATE, candidate_id is REQUIRED and must exactly equal one of the provided candidate_id values such as C1, C2, etc.",
            "Confidence must be a decimal between 0 and 1, for example 0.95. Never return 95 or 100.",
            "Do not invent EINs or candidate IDs.",
            "A blank or missing reported EIN is normal in grant schedules, especially 990-PF filings. Do not mark a case ambiguous merely because reported_ein is blank.",
            "A known reported EIN should be kept unless name/address evidence strongly contradicts it.",
            "Treat legal/entity words and punctuation as weak evidence: THE, INC, INCORPORATED, CORP, LLC, FOUNDATION, FUND, COMPANY, CO, LTD, ASSOCIATION. Their presence/absence should not block a match when the core name and location agree.",
            "If one candidate has exact_name=true, exact_address=true, zip_match=true, and candidate_score >= 95, choose SELECT_CANDIDATE with high confidence unless another candidate has similarly strong evidence or a reported EIN conflict exists.",
            "If one candidate has exact_name=true and either zip_match=true or city_state_match=true, it is usually enough to choose that candidate when alternatives are clearly weaker.",
            "Prefer exact address plus ZIP and strong name evidence over broad name-only similarity.",
            "Return AMBIGUOUS or HUMAN_REVIEW only when multiple candidates are genuinely plausible, evidence conflicts, or the best candidate is weak.",
            "If no candidate appears to be the grant recipient, return NO_MATCH.",
        ],
        "grant_recipient_signature": {
            "signature_hash": sig["signature_hash"],
            "reported_ein": usable_reported_ein(sig["reported_ein"]),
            "name": clean_text(sig["recipient_name"]),
            "name_norm": clean_text(sig["recipient_name_norm"]),
            "street": clean_text(sig["street"]),
            "street_norm": clean_text(sig["street_norm"]),
            "city": clean_text(sig["city"]),
            "state": clean_text(sig["state"]),
            "zip5": clean_text(sig["zip5"]),
            "country": clean_text(sig["country"]),
            "grant_count": int(sig["grant_count"] or 0),
            "total_amount": float(sig["total_amount"] or 0),
            "sample_purpose": clean_text(sig["sample_purpose"]),
            "sample_grantor_ein": clean_text(sig["sample_grantor_ein"]),
            "sample_grantor_name": clean_text(sig["sample_grantor_name"]),
        },
        "first_pass": {
            "statuses": json.loads(sig["first_pass_statuses_json"] or "{}"),
            "methods": json.loads(sig["first_pass_methods_json"] or "{}"),
            "warning_flags": clean_text(sig["first_pass_warning_flags"]),
            "min_confidence": sig["first_pass_min_confidence"],
            "max_confidence": sig["first_pass_max_confidence"],
            "avg_confidence": sig["first_pass_avg_confidence"],
        },
        "candidates": cand_list,
    }


def call_ollama(
    input_obj: Dict[str, Any],
    model: str,
    url: str,
    timeout: int,
    num_ctx: int,
    num_predict: int,
    format_mode: str = "schema",
    debug_raw_path: Optional[str] = None,
    think: bool = False,
) -> Dict[str, Any]:
    system_msg = """
You are a careful nonprofit identity matching adjudicator.
You receive one grant-recipient record and a candidate list generated by a database.
Your job is to choose the correct candidate when the evidence is strong, not to require absolute certainty.
Return only JSON that follows the provided schema.
If decision is SELECT_CANDIDATE, candidate_id is REQUIRED and must exactly equal one of the provided candidate_id values such as C1, C2, etc.
Confidence must be a decimal between 0 and 1, for example 0.95. Never return 95 or 100.
Never invent an EIN or candidate ID.
A blank reported EIN is common in grant schedules and is not by itself a reason for ambiguity.
Legal suffix/noise differences such as INC, FOUNDATION, FUND, THE, LLC, CORP, CO, LTD, ASSOCIATION, punctuation, and spacing are weak evidence and should not block a match when core name plus address/location agree.
If one candidate has exact name/address/ZIP evidence and no similarly strong alternative, return SELECT_CANDIDATE with high confidence and needs_human_review=false.
Return AMBIGUOUS or HUMAN_REVIEW only when evidence is genuinely conflicting, weak, or there are multiple similarly plausible candidates.
The fields sample_grantor_name and sample_grantor_ein identify the funder/filer/grantor, NOT the recipient. Do not use a match to sample_grantor_name as evidence that a candidate is the recipient.
If the recipient name is a placeholder or non-organization label such as Eligible Patients, Various Recipients, Individuals, Scholarship Recipients, or See Schedule/Statement, do not resolve it to the grantor; return NO_MATCH or HUMAN_REVIEW unless there is separate recipient evidence.
Precision is more important than recall: a wrong EIN is worse than no match, but do not overuse HUMAN_REVIEW for obvious exact matches.
""".strip()
    user_msg = json.dumps(input_obj, ensure_ascii=False, sort_keys=True)
    payload: Dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ],
        "stream": False,
        "keep_alive": "30m",
        # Disable thinking by default. With thinking-capable Ollama models,
        # otherwise the model may spend the entire num_predict budget in
        # message.thinking and return an empty message.content.
        "think": bool(think),
        "options": {
            "temperature": 0,
            "top_p": 0.9,
            "num_ctx": num_ctx,
            "num_predict": num_predict,
        },
    }
    fmt = (format_mode or "schema").lower().strip()
    if fmt == "schema":
        payload["format"] = AI_DECISION_SCHEMA
    elif fmt == "json":
        payload["format"] = "json"
    elif fmt == "none":
        # Keep the prompt instruction but do not use Ollama's format parameter.
        pass
    else:
        raise ValueError(f"Unknown Ollama format mode: {format_mode!r}")

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raw_err = ""
        try:
            raw_err = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise OllamaCallError(f"HTTP {e.code} from Ollama endpoint; response={_snippet(raw_err)}") from e

    if debug_raw_path:
        try:
            with open(debug_raw_path, "a", encoding="utf-8") as fh:
                fh.write("\n\n--- OLLAMA RAW RESPONSE ---\n")
                fh.write(f"timestamp={now_stamp()} status={status} url={url} model={model} format_mode={fmt} think={bool(think)}\n")
                fh.write(raw)
                fh.write("\n--- END RAW RESPONSE ---\n")
        except Exception:
            pass

    if not raw or not raw.strip():
        raise OllamaCallError("Empty response body from Ollama endpoint")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise OllamaCallError(f"Non-JSON response from Ollama endpoint; first chars={_snippet(raw)}") from e

    if isinstance(data, dict) and data.get("error"):
        raise OllamaCallError(f"Ollama error: {data.get('error')}; response={_snippet(raw)}")

    content = ""
    if isinstance(data.get("message"), dict):
        content = data["message"].get("content") or ""
    if not content:
        content = data.get("response") or data.get("content") or ""
    content = clean_text(content)
    if not content:
        keys = sorted(data.keys()) if isinstance(data, dict) else []
        raise OllamaCallError(f"Ollama JSON response had no assistant content; keys={keys}; response={_snippet(raw)}")

    try:
        return json.loads(content)
    except json.JSONDecodeError as first_error:
        # tolerate accidental fenced JSON or extra text around JSON
        m = re.search(r"\{.*\}", content, flags=re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
        raise OllamaCallError(f"Assistant content was not valid JSON; first chars={_snippet(content)}") from first_error



# ---------------------------------------------------------------------------
# Reported-EIN shortcut / identity-name backfill helpers
# ---------------------------------------------------------------------------

# v1.22: distinguish hard reported-EIN conflicts from soft warnings.
#
# Earlier versions treated reported_ein_name_disagrees and reported_ein_points_to
# as hard contradictions. In practice those are often legal-name / campus / DBA /
# parent-entity differences where the filing-supplied EIN should still win.
# Keep truly stronger evidence as hard conflict:
#   * first pass matched the recipient name/address to a different known EIN
#   * first pass explicitly produced possible_bad_ein_corrected/conflicting_ein_match
#
# Soft warning examples that should NOT automatically force Ollama:
#   * reported_ein_name_disagrees
#   * reported_ein_points_to=<legal name>
#   * multiple_eins_at_address
#   * address_unique_low_name_similarity
REPORTED_EIN_HARD_CONTRADICTION_WARNING_PATTERNS = (
    "reported_ein_and_name_match_different_known_eins",
)
REPORTED_EIN_SOFT_WARNING_PATTERNS = (
    "reported_ein_name_disagrees",
    "reported_ein_points_to=",
    "multiple_eins_at_address",
    "address_unique_low_name_similarity",
)
# Backward-compatible name; use the hard-only list by default from v1.22 onward.
REPORTED_EIN_CONTRADICTION_WARNING_PATTERNS = REPORTED_EIN_HARD_CONTRADICTION_WARNING_PATTERNS
REPORTED_EIN_CONTRADICTION_STATUSES = {"possible_bad_ein_corrected", "conflicting_ein_match"}
REPORTED_EIN_ADDRESS_LOCATION_MIN_ADDRESS_SCORE = 0.85


def _json_counter_has_any(text: Any, keys: Sequence[str]) -> bool:
    try:
        data = json.loads(text or "{}")
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    for k in keys:
        try:
            if int(data.get(k) or 0) > 0:
                return True
        except Exception:
            if data.get(k):
                return True
    return False


def signature_has_reported_ein_contradiction(sig: sqlite3.Row) -> bool:
    """True when first-pass evidence gives a HARD reason to distrust the reported EIN.

    v1.22 intentionally treats plain reported_ein_name_disagrees and
    reported_ein_points_to=<name> as soft warnings, not hard contradictions.
    Those warnings often reflect legal-name, DBA, parent/campus, or address
    variation. A filing-supplied valid EIN should generally win unless a
    separate name/address match points to a different known EIN or the first
    pass explicitly classified the row as possible_bad_ein/conflicting_ein.

    This intentionally does NOT treat reported_ein_not_found_in_returns as a
    contradiction. That is exactly the case EO BMF/org_identity can repair.
    """
    flags = clean_text(sig["first_pass_warning_flags"] if "first_pass_warning_flags" in sig.keys() else "").lower()
    if any(pat in flags for pat in REPORTED_EIN_HARD_CONTRADICTION_WARNING_PATTERNS):
        return True
    statuses_json = sig["first_pass_statuses_json"] if "first_pass_statuses_json" in sig.keys() else "{}"
    return _json_counter_has_any(statuses_json, sorted(REPORTED_EIN_CONTRADICTION_STATUSES))


def signature_has_reported_ein_soft_warning(sig: sqlite3.Row) -> bool:
    flags = clean_text(sig["first_pass_warning_flags"] if "first_pass_warning_flags" in sig.keys() else "").lower()
    return any(pat in flags for pat in REPORTED_EIN_SOFT_WARNING_PATTERNS)


def best_identity_for_ein(conn: sqlite3.Connection, ein: str) -> Optional[sqlite3.Row]:
    ein = digits9(ein)
    if not ein or not table_exists(conn, ORG_IDENTITY_TABLE):
        return None
    return conn.execute(
        f"""
        SELECT *
        FROM {ORG_IDENTITY_TABLE}
        WHERE ein=?
          AND display_name IS NOT NULL AND TRIM(display_name) <> ''
        ORDER BY
          CASE
            WHEN source='returns_org_name' THEN 0
            WHEN source='bmf_name' THEN 1
            WHEN source='returns_dba_name' THEN 2
            WHEN source='bmf_sort_name' THEN 3
            WHEN source='bmf_ico' THEN 9
            ELSE 5
          END,
          source_rank ASC,
          COALESCE(tax_year, 0) DESC,
          identity_id ASC
        LIMIT 1
        """,
        (ein,),
    ).fetchone()


def matching_candidate_for_ein(candidates: Sequence[sqlite3.Row], ein: str) -> Optional[sqlite3.Row]:
    ein = digits9(ein)
    if not ein:
        return None
    for c in candidates:
        if digits9(c["ein"]) == ein:
            return c
    return None


def reported_ein_candidate_has_address_location_support(
    candidate: Optional[sqlite3.Row],
    *,
    min_address_score: float = REPORTED_EIN_ADDRESS_LOCATION_MIN_ADDRESS_SCORE,
) -> bool:
    """True when a reported-EIN candidate also matches address/location evidence."""
    if candidate is None:
        return False
    try:
        reported_match = int(candidate["reported_ein_match"] or 0) == 1
        exact_address = int(candidate["exact_address"] or 0) == 1
        zip_match = int(candidate["zip_match"] or 0) == 1
        city_state_match = int(candidate["city_state_match"] or 0) == 1
        address_score = float(candidate["address_score"] or 0)
    except Exception:
        return False
    return reported_match and (exact_address or address_score >= min_address_score) and (zip_match or city_state_match)


def needs_filed_identity_evidence(row):
    flags = row["first_pass_warning_flags"] if "first_pass_warning_flags" in row.keys() else ""
    return "filed_identity_conflict" in clean_text(flags).lower().split(";")


def filed_site_rivals(conn, table, reported, name, street, city, state, zipcode):
    """Look up distinct legal or trade names at the full payment street and locality."""
    if not (conn is not None and name and street and (zipcode or (city and state))):
        return []
    if table not in (ORG_IDENTITY_TABLE, "org_identity"):
        raise ValueError("Unexpected identity table")
    where, values = ("zip5=?", (zipcode,)) if zipcode else ("city=? AND state=?", (city, state))
    site = f"""name_norm=? AND street_norm=? AND {where}
        AND source IN ('bmf_name','bmf_sort_name','returns_org_name','returns_dba_name')"""
    args = (name, street, *values)
    if conn.execute(f"SELECT 1 FROM {table} WHERE {site} AND ein=? LIMIT 1", (*args, reported)).fetchone():
        return []
    # A shared national office can have hundreds of branch EINs. Preserve a
    # bounded list of review leads. The presence of any lead triggers review.
    leads = []
    for row in conn.execute(f"SELECT DISTINCT ein FROM {table} WHERE {site} ORDER BY ein", args):
        if usable_reported_ein(row[0]):
            leads.append(row[0])
            if len(leads) == 12:
                break
    return leads


def _as_filed_signature(sig):
    statuses = sig["first_pass_statuses_json"] if "first_pass_statuses_json" in sig.keys() else "{}"
    return _json_counter_has_any(statuses, ["as_filed"])


def _as_filed_rivals(conn, sig, reported):
    if conn is None or not _as_filed_signature(sig) or not table_exists(conn, ORG_IDENTITY_TABLE):
        return []
    return filed_site_rivals(conn, ORG_IDENTITY_TABLE, reported, sig["recipient_name_norm"],
                            sig["street_norm"], sig["city"], sig["state"], sig["zip5"])


def reported_ein_shortcut_decision_row(
    conn: sqlite3.Connection,
    sig: sqlite3.Row,
    candidates: Sequence[sqlite3.Row],
    *,
    min_name_score: float = 0.35,
    allow_contradictions: bool = False,
    model_label: str = "rule:reported_ein_identity_lookup",
    registry_checked: bool = False,
) -> Tuple[Optional[Tuple[Any, ...]], str]:
    """Return a DECISION_TABLE row when reported EIN can be resolved without Ollama.

    This is intentionally conservative. It accepts a known reported EIN from
    org_identity when first-pass evidence did not flag it as contradictory and
    either the recipient name is blank/placeholder or has at least weak agreement
    with the identity name. The threshold is configurable for future tuning.
    """
    if needs_filed_identity_evidence(sig):
        return None, "needs_filed_identity_evidence"
    reported_ein_raw = clean_text(sig["reported_ein"] if "reported_ein" in sig.keys() else "")
    validity = reported_ein_validity_reason(reported_ein_raw)
    reported_ein = usable_reported_ein(reported_ein_raw)
    if not reported_ein:
        return None, validity
    if not registry_checked and _as_filed_rivals(conn, sig, reported_ein):
        return None, "reported_ein_conflict_review"
    identity = best_identity_for_ein(conn, reported_ein)
    if identity is None:
        return None, "reported_ein_not_in_org_identity"
    if (not allow_contradictions) and signature_has_reported_ein_contradiction(sig):
        return None, "reported_ein_contradiction_flagged"

    recip_name = clean_text(sig["recipient_name"] if "recipient_name" in sig.keys() else "")
    recip_norm = normalize_name(recip_name)
    identity_norm = clean_text(identity["name_norm"])
    name_score = ratio(recip_norm, identity_norm) if recip_norm and identity_norm else 0.0
    nonadj_reason = recipient_name_nonadjudicable_reason(recip_name)
    placeholder = bool(nonadj_reason)
    candidate_match = matching_candidate_for_ein(candidates, reported_ein)

    # v1.13: do not shortcut rows that say things like "See attachment" or
    # "Various organizations".  Even a known EIN on those rows is not a clean
    # single-recipient identity; reported-ein-triage handles them in a no-AI
    # placeholder/list bucket.
    if nonadj_reason:
        return None, "recipient_name_nonadjudicable_" + nonadj_reason

    # A provided, known EIN is strong evidence. Still avoid auto-resolving when
    # the recipient name is a real organization name that strongly disagrees.
    if recip_norm and name_score < min_name_score:
        return None, "recipient_name_disagrees_with_reported_ein_identity"

    candidate_id = clean_text(candidate_match["candidate_id"]) if candidate_match is not None else "REPORTED_EIN"
    selected_name = clean_text(identity["display_name"])
    source = clean_text(identity["source"])
    confidence = 0.985 if name_score >= 0.72 else (0.965 if placeholder or not recip_norm else 0.94)
    reason_codes = ["reported_ein_present", "reported_ein_found_in_org_identity", source]
    if signature_has_reported_ein_soft_warning(sig):
        reason_codes.append("reported_ein_soft_warning_not_treated_as_hard_conflict")
    if placeholder:
        reason_codes.append("recipient_name_blank_or_placeholder")
    elif recip_norm:
        reason_codes.append("recipient_name_weakly_agrees" if name_score < 0.72 else "recipient_name_agrees")
    if candidate_match is not None:
        reason_codes.append("reported_ein_candidate_present")

    explanation = (
        f"Reported recipient EIN {reported_ein} was found in org_identity as '{selected_name}' "
        f"from {source}. No first-pass reported-EIN contradiction was flagged. "
        f"Recipient name score versus identity name is {name_score:.3f}. Ollama was skipped."
    )
    output = {
        "decision": "KEEP_REPORTED_EIN",
        "candidate_id": candidate_id,
        "confidence": round(confidence, 4),
        "confidence_label": "high",
        "reason_codes": reason_codes,
        "explanation": explanation,
        "needs_human_review": False,
    }
    input_obj = {
        "task": "reported_ein_identity_shortcut",
        "rules": [
            "Reported recipient EIN was provided by the filing source.",
            "org_identity has a usable name for the EIN.",
            "No first-pass contradiction flag was present.",
            "Ollama adjudication was skipped to avoid unnecessary model calls.",
        ],
        "grant_recipient_signature": {
            "signature_hash": sig["signature_hash"],
            "reported_ein": reported_ein,
            "recipient_name": recip_name,
            "street": clean_text(sig["street"] if "street" in sig.keys() else ""),
            "city": clean_text(sig["city"] if "city" in sig.keys() else ""),
            "state": clean_text(sig["state"] if "state" in sig.keys() else ""),
            "zip5": clean_text(sig["zip5"] if "zip5" in sig.keys() else ""),
            "grant_count": int(sig["grant_count"] or 0),
            "total_amount": float(sig["total_amount"] or 0),
            "first_pass_statuses_json": clean_text(sig["first_pass_statuses_json"] if "first_pass_statuses_json" in sig.keys() else ""),
            "first_pass_warning_flags": clean_text(sig["first_pass_warning_flags"] if "first_pass_warning_flags" in sig.keys() else ""),
        },
        "selected_identity": {
            "ein": reported_ein,
            "display_name": selected_name,
            "source": source,
            "source_detail": clean_text(identity["source_detail"] if "source_detail" in identity.keys() else ""),
            "identity_id": int(identity["identity_id"]),
            "name_score": round(name_score, 4),
            "street": clean_text(identity["street"] if "street" in identity.keys() else ""),
            "city": clean_text(identity["city"] if "city" in identity.keys() else ""),
            "state": clean_text(identity["state"] if "state" in identity.keys() else ""),
            "zip5": clean_text(identity["zip5"] if "zip5" in identity.keys() else ""),
        },
    }
    input_json = json.dumps(input_obj, ensure_ascii=False, sort_keys=True)
    output_json = json.dumps(output, ensure_ascii=False, sort_keys=True)
    candidate_set_json = json.dumps(
        [{"id": c["candidate_id"], "ein": c["ein"], "score": c["candidate_score"]} for c in candidates],
        sort_keys=True,
    )
    row = (
        sig["signature_hash"],
        "KEEP_REPORTED_EIN",
        candidate_id,
        reported_ein,
        selected_name,
        round(confidence, 4),
        "high",
        json.dumps(reason_codes, ensure_ascii=False, sort_keys=True),
        explanation,
        0,
        1,
        "ok",
        "",
        model_label,
        json.dumps({"rule": "reported_ein_identity_lookup", "min_name_score": min_name_score}, sort_keys=True),
        stable_hash([input_json], "PROMPT_"),
        stable_hash([candidate_set_json], "CANDS_"),
        input_json,
        output_json,
        now_stamp(),
    )
    return row, "shortcut_created"


def reported_ein_rule_decision_row(
    sig: sqlite3.Row,
    candidates: Sequence[sqlite3.Row],
    *,
    decision: str,
    selected_ein: str,
    selected_name: str,
    confidence: float,
    confidence_label: str,
    reason_codes: Sequence[str],
    explanation: str,
    needs_human_review: bool,
    auto_accept: bool,
    validation_status: str = "ok",
    validation_error: str = "",
    model_label: str = "rule:reported_ein_triage",
    extra_input: Optional[Dict[str, Any]] = None,
) -> Tuple[Any, ...]:
    """Build a DECISION_TABLE tuple for reported-EIN triage without calling Ollama."""
    decision = clean_text(decision)
    selected_ein = digits9(selected_ein)
    selected_name = clean_text(selected_name)
    reported_ein = digits9(sig["reported_ein"] if "reported_ein" in sig.keys() else "")
    selected_cand = matching_candidate_for_ein(candidates, selected_ein) if selected_ein else None
    candidate_id = clean_text(selected_cand["candidate_id"]) if selected_cand is not None else ("REPORTED_EIN" if selected_ein else "")
    selects_identity = decision in SELECTION_DECISIONS
    triage_input = dict(extra_input or {})
    if not selects_identity and (candidate_id or selected_ein or selected_name):
        # A HUMAN_REVIEW/NO_MATCH/AMBIGUOUS row must not look resolved in the
        # decision columns.  Retain the identity that prompted review as input
        # evidence instead; it is context, not a selected output.
        triage_input["review_identity_evidence"] = {
            "candidate_id": candidate_id,
            "ein": selected_ein,
            "display_name": selected_name,
        }
    stored_candidate_id = candidate_id if selects_identity else ""
    stored_selected_ein = selected_ein if selects_identity else ""
    stored_selected_name = selected_name if selects_identity else ""
    stored_auto_accept = bool(auto_accept) if selects_identity else False
    output = {
        "decision": decision,
        "candidate_id": stored_candidate_id,
        "confidence": round(float(confidence or 0), 4),
        "confidence_label": confidence_label,
        "reason_codes": list(reason_codes),
        "explanation": explanation,
        "needs_human_review": bool(needs_human_review),
    }
    input_obj = {
        "task": "reported_ein_triage_no_ollama",
        "rules": [
            "The filing supplied a recipient EIN.",
            "Non-conflicting reported EINs should not be sent to Ollama for second-guessing.",
            "Only reported-EIN cases with strong contradiction signals should proceed to AI adjudication.",
        ],
        "grant_recipient_signature": {
            "signature_hash": sig["signature_hash"],
            "reported_ein": reported_ein,
            "recipient_name": clean_text(sig["recipient_name"] if "recipient_name" in sig.keys() else ""),
            "street": clean_text(sig["street"] if "street" in sig.keys() else ""),
            "city": clean_text(sig["city"] if "city" in sig.keys() else ""),
            "state": clean_text(sig["state"] if "state" in sig.keys() else ""),
            "zip5": clean_text(sig["zip5"] if "zip5" in sig.keys() else ""),
            "grant_count": int(sig["grant_count"] or 0),
            "total_amount": float(sig["total_amount"] or 0),
            "first_pass_statuses_json": clean_text(sig["first_pass_statuses_json"] if "first_pass_statuses_json" in sig.keys() else ""),
            "first_pass_warning_flags": clean_text(sig["first_pass_warning_flags"] if "first_pass_warning_flags" in sig.keys() else ""),
        },
        "reported_ein_triage": triage_input,
    }
    if isinstance(extra_input, dict):
        selected_identity = extra_input.get("selected_identity")
        if isinstance(selected_identity, dict):
            input_obj["selected_identity"] = selected_identity
    input_json = json.dumps(input_obj, ensure_ascii=False, sort_keys=True)
    output_json = json.dumps(output, ensure_ascii=False, sort_keys=True)
    candidate_set_json = json.dumps(
        [{"id": c["candidate_id"], "ein": c["ein"], "score": c["candidate_score"]} for c in candidates],
        sort_keys=True,
    )
    return (
        sig["signature_hash"],
        decision,
        stored_candidate_id,
        stored_selected_ein,
        stored_selected_name,
        round(float(confidence or 0), 4),
        confidence_label,
        json.dumps(list(reason_codes), ensure_ascii=False, sort_keys=True),
        clean_text(explanation),
        1 if needs_human_review else 0,
        1 if stored_auto_accept else 0,
        validation_status,
        validation_error,
        model_label,
        json.dumps({"rule": "reported_ein_triage"}, sort_keys=True),
        stable_hash([input_json], "PROMPT_"),
        stable_hash([candidate_set_json], "CANDS_"),
        input_json,
        output_json,
        now_stamp(),
    )




def nonadjudicable_recipient_decision_row(
    sig: sqlite3.Row,
    candidates: Sequence[sqlite3.Row],
    *,
    reason: str,
    action: str = "no_match",
    model_label: str = "rule:nonadjudicable_recipient_no_ai",
) -> Tuple[Optional[Tuple[Any, ...]], str]:
    """Create a no-AI decision for attachment/list/placeholder recipient rows."""
    recip_name = clean_text(sig["recipient_name"] if "recipient_name" in sig.keys() else "")
    if needs_filed_identity_evidence(sig):
        return None, "needs_filed_identity_evidence"
    reported_raw = clean_text(sig["reported_ein"] if "reported_ein" in sig.keys() else "")
    reported_validity = reported_ein_validity_reason(reported_raw)
    shortcut_reason = f"nonadjudicable_recipient_{reason}"

    if action == "ollama":
        return None, f"{shortcut_reason}_allowed_to_ollama"
    if action == "skip":
        return None, f"{shortcut_reason}_skipped_no_ai"

    if action == "human_review":
        decision = "HUMAN_REVIEW"
        confidence = 0.0
        confidence_label = "none"
        needs_human_review = True
        validation_status = "ok"
        validation_error = ""
    else:
        # Default: mark as a high-confidence no-match for automated EIN purposes.
        # This does not prove no underlying recipients exist; it means the row
        # itself lacks a single recipient identity to adjudicate.
        decision = "NO_MATCH"
        confidence = 1.0
        confidence_label = "high"
        needs_human_review = False
        validation_status = "ok"
        validation_error = ""

    reason_codes = [
        "recipient_name_nonadjudicable",
        reason,
        "attachment_or_bulk_list_not_resolved",
        "ollama_skipped",
    ]
    if reported_raw:
        reason_codes.append("reported_ein_present")
        reason_codes.append(reported_validity)

    explanation = (
        f"Recipient name '{recip_name}' appears to reference an attachment/list, multiple recipients, "
        f"individuals, or another non-specific recipient category ({reason}). The row does not identify "
        "one organization for EIN adjudication, so Ollama was skipped. This can be revisited later by "
        "reviewing attachments or source filings."
    )
    return reported_ein_rule_decision_row(
        sig,
        candidates,
        decision=decision,
        selected_ein="",
        selected_name="",
        confidence=confidence,
        confidence_label=confidence_label,
        reason_codes=reason_codes,
        explanation=explanation,
        needs_human_review=needs_human_review,
        auto_accept=False,
        validation_status=validation_status,
        validation_error=validation_error,
        model_label=model_label,
        extra_input={
            "shortcut_reason": shortcut_reason,
            "nonadjudicable_reason": reason,
            "reported_ein_raw": reported_raw,
            "reported_ein_validity": reported_validity,
        },
    ), shortcut_reason

def reported_ein_triage_decision_row(
    conn: sqlite3.Connection,
    sig: sqlite3.Row,
    candidates: Sequence[sqlite3.Row],
    *,
    min_name_score: float = 0.35,
    allow_contradictions: bool = False,
    unverified_action: str = "keep",
    unsafe_action: str = "human_review",
    unverified_confidence: float = 0.935,
    invalid_ein_action: str = "ollama",
    placeholder_action: str = "no_match",
) -> Tuple[Optional[Tuple[Any, ...]], str]:
    """Triage reported-EIN signatures before Ollama.

    v1.13 changes:
      * A reported EIN must pass structural validation; values like 0,
        000000000, 999999999, repeated digits, or short/long digit strings are
        not kept as filing-supplied EINs.
      * Attachment/list/multi-recipient placeholders are handled in a no-AI
        bucket by default, because there is no single organization to adjudicate.
    """
    reported_raw = clean_text(sig["reported_ein"] if "reported_ein" in sig.keys() else "")
    reported_validity = reported_ein_validity_reason(reported_raw)
    reported_ein = usable_reported_ein(reported_raw)

    recip_name = clean_text(sig["recipient_name"] if "recipient_name" in sig.keys() else "")
    recip_norm = normalize_name(recip_name)
    nonadj_reason = recipient_name_nonadjudicable_reason(recip_name)

    # Do this before any reported-EIN handling.  Rows such as "See attachment",
    # "Detailed schedule", or "Various organizations" should not be sent to the
    # model or auto-kept merely because the filing also contains 0/999999999/etc.
    if nonadj_reason:
        return nonadjudicable_recipient_decision_row(
            sig,
            candidates,
            reason=nonadj_reason,
            action=placeholder_action,
        )

    if not reported_raw:
        return None, "no_reported_ein"

    if reported_validity != "ok":
        if invalid_ein_action == "ollama":
            return None, reported_validity + "_allowed_to_ollama"
        if invalid_ein_action == "skip":
            return None, reported_validity + "_skipped_no_ai"
        decision = "NO_MATCH" if invalid_ein_action == "no_match" else "HUMAN_REVIEW"
        explanation = (
            f"The filing-supplied recipient EIN value '{reported_raw}' is not a usable EIN "
            f"({reported_validity}). It was not kept as a recipient EIN, and Ollama was skipped by policy."
        )
        return reported_ein_rule_decision_row(
            sig,
            candidates,
            decision=decision,
            selected_ein="",
            selected_name=recip_name,
            confidence=1.0 if decision == "NO_MATCH" else 0.0,
            confidence_label="high" if decision == "NO_MATCH" else "none",
            reason_codes=["reported_ein_invalid", reported_validity, "ollama_skipped"],
            explanation=explanation,
            needs_human_review=(decision == "HUMAN_REVIEW"),
            auto_accept=False,
            model_label="rule:invalid_reported_ein_no_ai",
            extra_input={"shortcut_reason": reported_validity, "reported_ein_raw": reported_raw},
        ), reported_validity + ("_no_match_no_ai" if decision == "NO_MATCH" else "_human_review_no_ai")

    has_contradiction = signature_has_reported_ein_contradiction(sig) or needs_filed_identity_evidence(sig)
    if has_contradiction and not allow_contradictions:
        # A source-only identifier cannot be a selectable org_identity row.
        # Keep both sides of the conflict in local review, even with no hits.
        if matching_candidate_for_ein(candidates, reported_ein) is None:
            return reported_ein_rule_decision_row(
                sig, candidates, decision="HUMAN_REVIEW", selected_ein=reported_ein,
                selected_name=recip_name, confidence=0, confidence_label="none",
                reason_codes=["reported_ein_conflict", "missing_filed_candidate"],
                explanation="The filed EIN is missing from the ranked identities. Review the original and alternatives together.",
                needs_human_review=True, auto_accept=False, model_label="rule:reported_ein_no_ai_review",
                extra_input={"review_candidates": [
                    {"ein": reported_ein, "source": "as_filed"},
                    *({"ein": c["ein"], "source": c["source"]} for c in candidates),
                ]},
            ), "reported_ein_conflict_review"
        return None, "reported_ein_contradiction_flagged"

    rivals = _as_filed_rivals(conn, sig, reported_ein)
    if rivals:
        return reported_ein_rule_decision_row(
            sig, candidates, decision="HUMAN_REVIEW", selected_ein="", selected_name="", confidence=0,
            confidence_label="none", reason_codes=["reported_ein_conflict", "competing_name_and_site"],
            explanation="A different EIN has the filed recipient name and full payment site in the identity index.",
            needs_human_review=True, auto_accept=False, model_label="rule:reported_ein_no_ai_review",
            extra_input={"review_candidates": [{"ein": reported_ein, "source": "as_filed"},
                *({"ein": e, "source": "name_and_site"} for e in rivals)]},
        ), "reported_ein_conflict_review"

    # First use the already-tested org_identity shortcut when possible.
    shortcut_row, shortcut_reason = reported_ein_shortcut_decision_row(
        conn,
        sig,
        candidates,
        min_name_score=min_name_score,
        allow_contradictions=allow_contradictions,
        registry_checked=True,
    )
    if shortcut_row is not None:
        return shortcut_row, shortcut_reason

    if _as_filed_signature(sig) and not has_contradiction and unverified_action == "keep" and unsafe_action == "human_review":
        return reported_ein_rule_decision_row(
            sig, candidates, decision="KEEP_REPORTED_EIN", selected_ein=reported_ein,
            selected_name=recip_name, confidence=unverified_confidence,
            confidence_label="high" if unverified_confidence >= 0.92 else "medium",
            reason_codes=["reported_ein_valid", "as_filed", "reported_ein_from_filing_unverified"],
            explanation="The grantmaker reported this EIN and no specific competing identity was found.",
            needs_human_review=False, auto_accept=True, model_label="rule:reported_ein_from_filing_unverified",
            extra_input={"shortcut_reason": shortcut_reason},
        ), "reported_ein_kept_as_filed"
    identity = best_identity_for_ein(conn, reported_ein)

    # If org_identity knows the EIN but the filing recipient name strongly disagrees,
    # trust it when the generated reported-EIN candidate also matches the reported
    # address/location. Otherwise, do not let AI casually override or discard it.
    if identity is not None and shortcut_reason == "recipient_name_disagrees_with_reported_ein_identity":
        candidate_match = matching_candidate_for_ein(candidates, reported_ein)
        if reported_ein_candidate_has_address_location_support(candidate_match):
            selected_name = clean_text(candidate_match["candidate_name"]) if candidate_match is not None else clean_text(identity["display_name"])
            confidence = 0.975 if int(candidate_match["exact_address"] or 0) == 1 else 0.965
            reason_codes = [
                "reported_ein_present",
                "reported_ein_known_but_name_disagrees",
                "reported_ein_candidate_present",
                "reported_ein_address_location_match",
                "recipient_name_may_be_alias_or_former_name",
                "ollama_skipped_nonconflicting_reported_ein",
            ]
            explanation = (
                f"Reported recipient EIN {reported_ein} is known in org_identity as '{clean_text(identity['display_name'])}'. "
                f"The recipient name '{recip_name}' has weak agreement with that identity, but the reported-EIN candidate "
                "matches the reported address/location, so the filing-supplied EIN was kept and Ollama was skipped."
            )
            return reported_ein_rule_decision_row(
                sig,
                candidates,
                decision="KEEP_REPORTED_EIN",
                selected_ein=reported_ein,
                selected_name=selected_name,
                confidence=confidence,
                confidence_label="high",
                reason_codes=reason_codes,
                explanation=explanation,
                needs_human_review=False,
                auto_accept=True,
                model_label="rule:reported_ein_address_location",
                extra_input={
                    "shortcut_reason": shortcut_reason,
                    "identity_source": clean_text(identity["source"]),
                    "min_address_score": REPORTED_EIN_ADDRESS_LOCATION_MIN_ADDRESS_SCORE,
                    "selected_identity": {
                        "ein": reported_ein,
                        "display_name": clean_text(identity["display_name"]),
                        "source": clean_text(identity["source"]),
                        "source_detail": clean_text(identity["source_detail"] if "source_detail" in identity.keys() else ""),
                        "identity_id": int(identity["identity_id"]),
                        "name_score": round(ratio(recip_norm, clean_text(identity["name_norm"])), 4),
                        "street": clean_text(identity["street"] if "street" in identity.keys() else ""),
                        "city": clean_text(identity["city"] if "city" in identity.keys() else ""),
                        "state": clean_text(identity["state"] if "state" in identity.keys() else ""),
                        "zip5": clean_text(identity["zip5"] if "zip5" in identity.keys() else ""),
                    },
                },
            ), "reported_ein_known_name_disagrees_address_location_kept_no_ai"
        if unsafe_action == "ollama":
            return None, shortcut_reason
        if unsafe_action == "skip":
            return None, "reported_ein_name_disagrees_skipped_no_ai"
        selected_name = clean_text(identity["display_name"])
        explanation = (
            f"Reported recipient EIN {reported_ein} is known in org_identity as '{selected_name}', "
            "but the recipient name has weak agreement with that identity. Ollama was skipped because "
            "there was no strong first-pass contradiction flag; this should be reviewed manually."
        )
        return reported_ein_rule_decision_row(
            sig,
            candidates,
            decision="HUMAN_REVIEW",
            selected_ein=reported_ein,
            selected_name=selected_name,
            confidence=0.0,
            confidence_label="none",
            reason_codes=["reported_ein_present", "reported_ein_known_but_name_disagrees", "ollama_skipped_nonconflicting_reported_ein"],
            explanation=explanation,
            needs_human_review=True,
            auto_accept=False,
            model_label="rule:reported_ein_no_ai_review",
            extra_input={"shortcut_reason": shortcut_reason, "identity_source": clean_text(identity["source"])},
        ), "reported_ein_known_name_disagrees_human_review_no_ai"

    # Unknown in org_identity. If the filing supplied a usable EIN and a real
    # recipient name, keep the reported EIN without asking AI to choose a
    # same-address or fuzzy candidate. This follows the source-filing priority rule.
    if identity is None:
        if not recip_norm:
            if unsafe_action == "ollama":
                return None, "reported_ein_unknown_blank_name_allowed_to_ollama"
            if unsafe_action == "skip":
                return None, "reported_ein_unknown_blank_name_skipped_no_ai"
            explanation = (
                f"The filing supplied recipient EIN {reported_ein}, but org_identity has no name for it and "
                "the recipient name is blank. Ollama was skipped to avoid selecting unrelated same-address candidates; "
                "this should be reviewed manually."
            )
            return reported_ein_rule_decision_row(
                sig,
                candidates,
                decision="HUMAN_REVIEW",
                selected_ein=reported_ein,
                selected_name=recip_name,
                confidence=0.0,
                confidence_label="none",
                reason_codes=["reported_ein_present", "reported_ein_not_in_org_identity", "recipient_name_blank", "ollama_skipped"],
                explanation=explanation,
                needs_human_review=True,
                auto_accept=False,
                model_label="rule:reported_ein_no_ai_review",
                extra_input={"shortcut_reason": shortcut_reason},
            ), "reported_ein_unknown_blank_name_human_review_no_ai"

        if unverified_action == "ollama":
            return None, "reported_ein_unknown_allowed_to_ollama"
        if unverified_action == "skip":
            return None, "reported_ein_unknown_skipped_no_ai"
        if unverified_action == "human_review":
            explanation = (
                f"The filing supplied recipient EIN {reported_ein}, but org_identity has no name for it. "
                "Ollama was skipped because there was no strong reported-EIN contradiction; this should be reviewed manually."
            )
            return reported_ein_rule_decision_row(
                sig,
                candidates,
                decision="HUMAN_REVIEW",
                selected_ein=reported_ein,
                selected_name=recip_name,
                confidence=0.0,
                confidence_label="none",
                reason_codes=["reported_ein_present", "reported_ein_not_in_org_identity", "recipient_name_present", "ollama_skipped"],
                explanation=explanation,
                needs_human_review=True,
                auto_accept=False,
                model_label="rule:reported_ein_no_ai_review",
                extra_input={"shortcut_reason": shortcut_reason},
            ), "reported_ein_unknown_human_review_no_ai"

        # Default: keep unverified filing EIN if it has a real recipient name and no contradiction.
        explanation = (
            f"The filing supplied recipient EIN {reported_ein} for '{recip_name}'. org_identity has no name for this EIN, "
            "but no first-pass reported-EIN contradiction was flagged. The reported EIN is kept as an unverified filing-supplied EIN, "
            "and Ollama was skipped."
        )
        return reported_ein_rule_decision_row(
            sig,
            candidates,
            decision="KEEP_REPORTED_EIN",
            selected_ein=reported_ein,
            selected_name=recip_name,
            confidence=unverified_confidence,
            confidence_label="high" if unverified_confidence >= 0.92 else "medium",
            reason_codes=["reported_ein_present", "reported_ein_valid", "reported_ein_not_in_org_identity", "recipient_name_present", "reported_ein_from_filing_unverified", "ollama_skipped"],
            explanation=explanation,
            needs_human_review=False,
            auto_accept=True,
            model_label="rule:reported_ein_from_filing_unverified",
            extra_input={"shortcut_reason": shortcut_reason},
        ), "reported_ein_unknown_kept_unverified"

    # Fall back: a reported EIN was present but neither shortcut nor a specific
    # triage branch handled it. Avoid AI by default unless explicitly requested.
    if unsafe_action == "ollama":
        return None, shortcut_reason or "reported_ein_unhandled_allowed_to_ollama"
    if unsafe_action == "skip":
        return None, shortcut_reason or "reported_ein_unhandled_skipped_no_ai"
    explanation = (
        f"The filing supplied recipient EIN {reported_ein}, but the reported-EIN triage did not find a safe auto-accept path. "
        "Ollama was skipped because there was no strong first-pass contradiction; this should be reviewed manually."
    )
    return reported_ein_rule_decision_row(
        sig,
        candidates,
        decision="HUMAN_REVIEW",
        selected_ein=reported_ein,
        selected_name=recip_name,
        confidence=0.0,
        confidence_label="none",
        reason_codes=["reported_ein_present", "reported_ein_unhandled", "ollama_skipped"],
        explanation=explanation,
        needs_human_review=True,
        auto_accept=False,
        model_label="rule:reported_ein_no_ai_review",
        extra_input={"shortcut_reason": shortcut_reason},
    ), "reported_ein_unhandled_human_review_no_ai"


def create_best_identity_name_temp(conn: sqlite3.Connection) -> int:
    """Build temp table tmp_best_identity_name(ein, display_name, source)."""
    if not table_exists(conn, ORG_IDENTITY_TABLE):
        raise RuntimeError(f"Missing {ORG_IDENTITY_TABLE}. Run build-identity first.")
    conn.execute("DROP TABLE IF EXISTS temp.tmp_best_identity_name")
    conn.execute(
        f"""
        CREATE TEMP TABLE tmp_best_identity_name AS
        SELECT ein, display_name, source, identity_id
        FROM (
          SELECT
            ein, display_name, source, identity_id,
            ROW_NUMBER() OVER (
              PARTITION BY ein
              ORDER BY
                CASE
                  WHEN source='returns_org_name' THEN 0
                  WHEN source='bmf_name' THEN 1
                  WHEN source='returns_dba_name' THEN 2
                  WHEN source='bmf_sort_name' THEN 3
                  WHEN source='bmf_ico' THEN 9
                  ELSE 5
                END,
                source_rank ASC,
                COALESCE(tax_year,0) DESC,
                identity_id ASC
            ) AS rn
          FROM {ORG_IDENTITY_TABLE}
          WHERE ein IS NOT NULL AND TRIM(ein) <> ''
            AND display_name IS NOT NULL AND TRIM(display_name) <> ''
        ) t
        WHERE rn=1
        """
    )
    conn.execute("CREATE INDEX idx_tmp_best_identity_name_ein ON tmp_best_identity_name(ein)")
    row = conn.execute("SELECT COUNT(*) AS n FROM tmp_best_identity_name").fetchone()
    return int(row["n"] if row else 0)

def new_selection_hold(output, selected, candidates, sig, confidence, threshold):
    """Gate fresh AI selections only. The independent evidence and history paths stay intact."""
    # For a shared signature, apply the guard per payment below. A single
    # grant has no other legitimate member that could use the same decision.
    if (_record_value(sig, "grant_count") == 1
            and digits9(_record_value(sig, "sample_grantor_ein")) == selected["ein"]):
        return "self_link"
    if output.get("needs_human_review") is not False:
        return "review_requested"
    if not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError("Auto-accept threshold must be between 0 and 1")
    if confidence < max(0.90, threshold) or output.get("confidence_label") in ("low", "none"):
        return "low_confidence"
    # A chapter or affiliate may use the parent institution's name and address.
    # A BMF sort name by itself does not establish the legal payee.
    if _record_value(selected, "source") == "bmf_sort_name":
        return "bmf_sort_name_requires_review"
    reported = usable_reported_ein(_record_value(sig, "reported_ein"))
    flags = clean_text(_record_value(sig, "first_pass_warning_flags"))
    if (reported and (reported != selected["ein"] or signature_has_reported_ein_contradiction(sig))) or any(
        flag in flags for flag in ("filed_identity_conflict", "filed_recipient_ein_hold", "reported_ein_name_disagrees",
                                   "reported_ein_and_name_match_different_known_eins")
    ):
        return "conflicting_filing_evidence"

    def corroborated(row):
        name = float(_record_value(row, "name_score") or 0)
        return (name >= 0.90 and bool(_record_value(row, "zip_match"))
                and (bool(_record_value(row, "exact_address")) or (reported and reported == row["ein"])))

    if not corroborated(selected):
        return "insufficient_independent_evidence"
    if any(c["ein"] != selected["ein"] and corroborated(c) for c in candidates):
        return "competing_supported_eins"
    return ""


def validate_ai_output(output: Dict[str, Any], candidates: Sequence[sqlite3.Row], sig: sqlite3.Row,
                       auto_accept_threshold: float, *, historical=False, deterministic=False) -> Dict[str, Any]:
    candidate_by_id = {clean_text(c["candidate_id"]): c for c in candidates}
    decision = clean_text(output.get("decision"))
    candidate_id = clean_text(output.get("candidate_id"))
    confidence = output.get("confidence")
    errors: List[str] = []
    selected: Optional[sqlite3.Row] = None

    try:
        confidence_f = float(confidence)
    except Exception:
        confidence_f = 0.0
        errors.append("invalid_confidence")

    # Some local models ignore the schema and return percent-style confidence
    # (95 or 100) even when asked for 0-1. Normalize rather than reject an
    # otherwise usable decision, while preserving the original output_json.
    if 1 < confidence_f <= 100:
        confidence_f = confidence_f / 100.0

    if not math.isfinite(confidence_f) or isinstance(confidence, bool) or confidence_f < 0 or confidence_f > 1:
        errors.append("confidence_out_of_range")
        confidence_f = 0.0

    if decision not in {"SELECT_CANDIDATE", "KEEP_REPORTED_EIN", "NO_MATCH", "AMBIGUOUS", "HUMAN_REVIEW"}:
        errors.append("invalid_decision")

    if decision == "SELECT_CANDIDATE":
        # Reproduce the legacy parse only when verifying an already recorded review.
        if historical and candidate_id not in candidate_by_id:
            haystack = " ".join([
                clean_text(output.get("candidate_id")),
                clean_text(output.get("explanation")),
                " ".join(clean_text(x) for x in (output.get("reason_codes") or [])),
                json.dumps(output, ensure_ascii=False),
            ])
            mentioned = []
            for cid in candidate_by_id:
                if re.search(r"(?<![A-Z0-9])" + re.escape(cid) + r"(?![A-Z0-9])", haystack, flags=re.I):
                    mentioned.append(cid)
            mentioned = list(dict.fromkeys(mentioned))
            if len(mentioned) == 1:
                candidate_id = mentioned[0]
            elif len(candidate_by_id) == 1 and not candidate_id:
                candidate_id = next(iter(candidate_by_id))

        if not candidate_id or candidate_id not in candidate_by_id:
            errors.append("candidate_id_not_in_candidate_list")
        else:
            selected = candidate_by_id[candidate_id]
    elif decision == "KEEP_REPORTED_EIN":
        reported_raw = sig["reported_ein"]
        reported_ein = usable_reported_ein(reported_raw)
        # If reported EIN appears in candidate list, treat that candidate as selected.
        for c in candidates:
            if digits9(c["ein"]) == reported_ein:
                selected = c
                candidate_id = clean_text(c["candidate_id"])
                break
        if not reported_ein:
            errors.append("keep_reported_ein_but_invalid_reported_ein:" + reported_ein_validity_reason(reported_raw))
        elif selected is None and not (historical or deterministic):
            errors.append("reported_ein_not_in_candidate_list")
    else:
        candidate_id = ""

    # Guardrail: do not let the model resolve placeholder/non-org recipient rows
    # to the grantor itself merely because the grantor name/address appears in the
    # candidate set. This is common for PF rows like "Eligible Patients".
    if selected is not None:
        grantor_ein = clean_text(sig["sample_grantor_ein"]) if "sample_grantor_ein" in sig.keys() else ""
        selected_ein = clean_text(selected["ein"])
        recip_name = clean_text(sig["recipient_name"]) if "recipient_name" in sig.keys() else ""
        reported_ein = clean_text(sig["reported_ein"]) if "reported_ein" in sig.keys() else ""
        if grantor_ein and selected_ein == grantor_ein and not reported_ein and recipient_name_looks_placeholder(recip_name):
            errors.append("selected_grantor_for_placeholder_recipient")

    validation_status = "ok" if not errors else "invalid"
    hold = ""
    auto_accept = 0
    if validation_status == "ok" and selected is not None and decision in {"SELECT_CANDIDATE", "KEEP_REPORTED_EIN"}:
        if not historical and not deterministic:
            hold = new_selection_hold(output, selected, candidates, sig, confidence_f, auto_accept_threshold)
        auto_accept = int(not hold)
    return {
        "review_hold": hold,
        "validation_status": validation_status,
        "validation_error": ";".join(errors),
        "selected_candidate_id": candidate_id,
        "selected_ein": clean_text(selected["ein"]) if selected is not None else "",
        "selected_name": clean_text(selected["candidate_name"]) if selected is not None else "",
        "confidence": round(confidence_f, 4),
        "auto_accept": auto_accept,
    }


def decision_row_tuple(sig_hash: str, input_obj: Dict[str, Any], candidates: Sequence[sqlite3.Row], output: Dict[str, Any], validation: Dict[str, Any], args: argparse.Namespace) -> Tuple[Any, ...]:
    input_json = json.dumps(input_obj, ensure_ascii=False, sort_keys=True)
    output_json = json.dumps(output, ensure_ascii=False, sort_keys=True)
    candidate_set_json = json.dumps([{"id": c["candidate_id"], "ein": c["ein"], "score": c["candidate_score"]} for c in candidates], sort_keys=True)
    model_options = {
        "num_ctx": getattr(args, "num_ctx", 0),
        "num_predict": getattr(args, "num_predict", 0),
        "temperature": getattr(args, "temperature", 0),
        "think": bool(getattr(args, "think", False)),
    }
    format_mode = clean_text(getattr(args, "format_mode", ""))
    if format_mode:
        model_options["format_mode"] = format_mode
    top_p = getattr(args, "top_p", None)
    if top_p is not None:
        model_options["top_p"] = top_p
    if getattr(args, "provider", None):
        model_options["provider"] = args.provider
        model_options.update(getattr(args, "provider_options", {}))
    if validation.get("review_hold"):
        model_options["review_hold"] = validation["review_hold"]
    return (
        sig_hash,
        clean_text(output.get("decision")),
        validation["selected_candidate_id"],
        validation["selected_ein"],
        validation["selected_name"],
        validation["confidence"],
        clean_text(output.get("confidence_label")),
        json.dumps(output.get("reason_codes") or [], ensure_ascii=False, sort_keys=True),
        clean_text(output.get("explanation")),
        1 if output.get("needs_human_review", True) or validation.get("review_hold") else 0,
        validation["auto_accept"],
        validation["validation_status"],
        validation["validation_error"],
        args.model,
        json.dumps(model_options, sort_keys=True),
        stable_hash([input_json], "PROMPT_"),
        stable_hash([candidate_set_json], "CANDS_"),
        input_json,
        output_json,
        now_stamp(),
    )


def insert_decision(conn: sqlite3.Connection, row: Tuple[Any, ...]) -> None:
    decision = clean_text(row[1])
    if decision not in SELECTION_DECISIONS:
        selected_identity = tuple(clean_text(row[index]) for index in (2, 3, 4))
        if any(selected_identity):
            raise RuntimeError(
                f"Refusing to store non-selection decision {decision or '<blank>'!r} for "
                f"{clean_text(row[0]) or '<blank signature>'}: selected identity fields must be blank."
            )
        if bool(row[10]):
            raise RuntimeError(
                f"Refusing to store non-selection decision {decision or '<blank>'!r} for "
                f"{clean_text(row[0]) or '<blank signature>'}: auto_accept must be false."
            )
    cols = [
        "signature_hash", "decision", "selected_candidate_id", "selected_ein", "selected_name", "confidence",
        "confidence_label", "reason_codes_json", "explanation", "needs_human_review", "auto_accept",
        "validation_status", "validation_error", "model", "model_options_json", "prompt_hash", "candidate_set_hash",
        "input_json", "output_json", "created_at",
    ]
    ph = ",".join("?" for _ in cols)
    updates = ",".join(f"{c}=excluded.{c}" for c in cols if c not in {"signature_hash"})
    conn.execute(
        f"INSERT INTO {DECISION_TABLE} ({','.join(cols)}) VALUES ({ph}) ON CONFLICT(signature_hash) DO UPDATE SET {updates}",
        row,
    )
    conn.execute(f"UPDATE {SIG_TABLE} SET ai_queue_status='adjudicated', updated_at=? WHERE signature_hash=?", (now_stamp(), row[0]))


def cmd_adjudicate(args: argparse.Namespace) -> None:
    conn = connect(args.db, readonly=False)
    if not table_exists(conn, CAND_TABLE):
        raise RuntimeError(f"Missing {CAND_TABLE}. Run generate-candidates first.")
    create_decision_schema(conn, full_refresh=args.full_refresh)
    filed_holds = selection_conflicts(conn)
    out_fh = None
    writer = None
    if args.dry_run:
        out_path = Path(args.csv_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_fh = out_path.open("w", newline="", encoding="utf-8-sig")
        writer = csv.writer(out_fh)
        writer.writerow([
            "signature_hash", "decision", "selected_candidate_id", "selected_ein", "selected_name", "confidence",
            "auto_accept", "validation_status", "validation_error", "explanation", "output_json",
        ])
        print(f"Dry run enabled; writing AI decisions CSV to {out_path}", flush=True)
    processed = 0
    call_failures = 0
    consecutive_call_failures = 0
    started = time.time()
    try:
        for sig in iter_signatures_for_adjudication(conn, args):
            cands = candidates_for_signature(conn, sig["signature_hash"], args.max_candidates)
            if not cands:
                continue

            # v1.13: skip attachment/list/placeholder recipient rows before any
            # Ollama call. These rows do not identify one organization to adjudicate.
            if not getattr(args, "no_nonadjudicable_recipient_triage", False):
                nonadj_reason = recipient_name_nonadjudicable_reason(sig["recipient_name"] if "recipient_name" in sig.keys() else "")
                if nonadj_reason:
                    triage_row, triage_reason = nonadjudicable_recipient_decision_row(
                        sig,
                        cands,
                        reason=nonadj_reason,
                        action=getattr(args, "nonadjudicable_action", "no_match"),
                    )
                    if triage_row is not None:
                        if writer is not None:
                            writer.writerow([
                                triage_row[0], triage_row[1], triage_row[2], triage_row[3], triage_row[4],
                                triage_row[5], triage_row[10], triage_row[11], triage_row[12], triage_row[8], triage_row[18]
                            ])
                            if processed and processed % args.flush_every == 0:
                                out_fh.flush()
                        else:
                            insert_decision(conn, triage_row)
                            if processed and processed % args.commit_every == 0:
                                conn.commit()
                        processed += 1
                        if processed % args.progress_every == 0:
                            elapsed = max(1.0, time.time() - started)
                            print(f"Adjudicated {processed:,} signatures at {processed/elapsed:,.2f}/sec; call_failures={call_failures:,}", flush=True)
                        continue

            # v1.12/v1.13: triage reported-EIN signatures before Ollama.
            # Non-conflicting reported EINs are either kept automatically or parked
            # for human review/no-match, so the model is reserved for blank/malformed
            # EINs and strong reported-EIN contradiction cases.
            if not (getattr(args, "no_reported_ein_shortcut", False) or getattr(args, "no_reported_ein_triage", False)):
                triage_row, triage_reason = reported_ein_triage_decision_row(
                    conn,
                    sig,
                    cands,
                    min_name_score=getattr(args, "reported_ein_shortcut_min_name_score", 0.35),
                    allow_contradictions=getattr(args, "reported_ein_shortcut_allow_contradictions", False),
                    unverified_action=getattr(args, "reported_ein_unverified_action", "keep"),
                    unsafe_action=getattr(args, "reported_ein_unsafe_action", "human_review"),
                    unverified_confidence=getattr(args, "reported_ein_unverified_confidence", 0.935),
                    invalid_ein_action=getattr(args, "invalid_reported_ein_action", "ollama"),
                    placeholder_action=getattr(args, "nonadjudicable_action", "no_match"),
                )
                if triage_row is not None:
                    if writer is not None:
                        writer.writerow([
                            triage_row[0], triage_row[1], triage_row[2], triage_row[3], triage_row[4],
                            triage_row[5], triage_row[10], triage_row[11], triage_row[12], triage_row[8], triage_row[18]
                        ])
                        if processed and processed % args.flush_every == 0:
                            out_fh.flush()
                    else:
                        insert_decision(conn, triage_row)
                        if processed and processed % args.commit_every == 0:
                            conn.commit()
                    processed += 1
                    if processed % args.progress_every == 0:
                        elapsed = max(1.0, time.time() - started)
                        print(f"Adjudicated {processed:,} signatures at {processed/elapsed:,.2f}/sec; call_failures={call_failures:,}", flush=True)
                    continue

            input_obj = build_ai_input(sig, cands)
            last_error: Optional[BaseException] = None
            output: Dict[str, Any] = {}
            for attempt in range(max(0, args.ollama_retries) + 1):
                try:
                    output = call_ollama(
                        input_obj,
                        model=args.model,
                        url=args.ollama_url,
                        timeout=args.timeout,
                        num_ctx=args.num_ctx,
                        num_predict=args.num_predict,
                        format_mode=args.format_mode,
                        debug_raw_path=args.debug_raw_out,
                        think=args.think,
                    )
                    last_error = None
                    break
                except (urllib.error.URLError, TimeoutError, OllamaCallError, Exception) as e:
                    last_error = e
                    if attempt < max(0, args.ollama_retries):
                        time.sleep(max(0.0, args.retry_sleep))
            had_call_error = last_error is not None
            if had_call_error:
                call_failures += 1
                consecutive_call_failures += 1
                output = {
                    "decision": "HUMAN_REVIEW",
                    "candidate_id": "",
                    "confidence": 0,
                    "confidence_label": "none",
                    "reason_codes": ["ollama_call_failed"],
                    "explanation": f"Ollama call failed: {type(last_error).__name__}: {last_error}",
                    "needs_human_review": True,
                }
            else:
                consecutive_call_failures = 0
            validation = validate_ai_output(output, cands, sig, args.auto_accept_threshold)
            hold_filed_conflict(validation, sig["signature_hash"], filed_holds)
            if had_call_error:
                validation["validation_status"] = "ollama_error"
                validation["validation_error"] = clean_text(output.get("explanation"))[:1000]
                validation["auto_accept"] = 0
            row = decision_row_tuple(sig["signature_hash"], input_obj, cands, output, validation, args)
            if writer is not None:
                writer.writerow([
                    row[0], row[1], row[2], row[3], row[4], row[5], row[10], row[11], row[12], row[8], row[18]
                ])
                if processed and processed % args.flush_every == 0:
                    out_fh.flush()
            else:
                insert_decision(conn, row)
                if processed and processed % args.commit_every == 0:
                    conn.commit()
            processed += 1
            if had_call_error:
                print(f"Ollama call failure {call_failures:,} total / {consecutive_call_failures:,} consecutive: {validation['validation_error']}", flush=True)
                if args.fail_fast or (args.max_call_failures and call_failures >= args.max_call_failures) or (args.max_consecutive_call_failures and consecutive_call_failures >= args.max_consecutive_call_failures):
                    if writer is None:
                        conn.commit()
                    raise RuntimeError(
                        f"Stopping adjudication after Ollama failures: total={call_failures}, consecutive={consecutive_call_failures}. "
                        "Fix --ollama-url/model/format-mode or use --max-call-failures 0 to disable this stop."
                    )
            if processed % args.progress_every == 0:
                elapsed = max(1.0, time.time() - started)
                print(f"Adjudicated {processed:,} signatures at {processed/elapsed:,.2f}/sec; call_failures={call_failures:,}", flush=True)
        if writer is None:
            conn.commit()
    finally:
        if out_fh is not None:
            out_fh.flush()
            out_fh.close()
        conn.close()
    print(f"AI adjudication complete: {processed:,} signatures", flush=True)



# ---------------------------------------------------------------------------
# Offline / external adjudication export-import
# ---------------------------------------------------------------------------

EXTERNAL_DECISION_FIELDS = [
    "signature_hash",
    "decision",
    "candidate_id",
    "confidence",
    "confidence_label",
    "reason_codes",
    "explanation",
    "needs_human_review",
]


def _bool_from_any(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in {"1", "true", "t", "yes", "y", "on"}:
        return True
    if s in {"0", "false", "f", "no", "n", "off", ""}:
        return False
    return default


def _reason_codes_from_any(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [clean_text(x) for x in value if clean_text(x)]
    s = clean_text(value)
    if not s:
        return []
    try:
        parsed = json.loads(s)
        if isinstance(parsed, list):
            return [clean_text(x) for x in parsed if clean_text(x)]
    except Exception:
        pass
    # CSV-friendly fallback: semicolon/pipe/comma separated reason codes.
    parts = re.split(r"[;|,]+", s)
    return [clean_text(x) for x in parts if clean_text(x)]


def external_output_from_record(record: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """Normalize a JSON/CSV external decision record to (signature_hash, model_output)."""
    # Accept either a wrapper like {"signature_hash": "...", "output": {...}}
    # or a flat row with decision/candidate_id/confidence columns.
    sig_hash = clean_text(record.get("signature_hash") or record.get("id") or record.get("signature"))
    output_obj = record.get("output") or record.get("decision_json") or record.get("model_output")
    if isinstance(output_obj, str) and clean_text(output_obj):
        try:
            output_obj = json.loads(output_obj)
        except Exception:
            output_obj = None
    if isinstance(output_obj, dict):
        if not sig_hash:
            sig_hash = clean_text(output_obj.get("signature_hash"))
        output = dict(output_obj)
    else:
        output = {
            "decision": clean_text(record.get("decision")),
            "candidate_id": clean_text(record.get("candidate_id") or record.get("selected_candidate_id")),
            "confidence": record.get("confidence"),
            "confidence_label": clean_text(record.get("confidence_label")),
            "reason_codes": _reason_codes_from_any(record.get("reason_codes") or record.get("reason_codes_json")),
            "explanation": clean_text(record.get("explanation")),
            "needs_human_review": record.get("needs_human_review"),
        }
    # Normalize reason_codes/needs_human_review even for dict output.
    output["reason_codes"] = _reason_codes_from_any(output.get("reason_codes"))
    review = output.get("needs_human_review")
    output["needs_human_review"] = not (review is False or clean_text(review).lower() in {"false", "0", "no"})
    if "candidate_id" not in output and "selected_candidate_id" in output:
        output["candidate_id"] = clean_text(output.get("selected_candidate_id"))
    return sig_hash, output


def iter_external_decision_records(path: Path) -> Iterator[Dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix in {".jsonl", ".ndjson"}:
        with path.open("r", encoding="utf-8-sig") as fh:
            for line_no, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as e:
                    raise RuntimeError(f"Invalid JSONL at {path}:{line_no}: {e}") from e
                if not isinstance(obj, dict):
                    raise RuntimeError(f"JSONL record at {path}:{line_no} is not an object")
                yield obj
    elif suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            data = data["records"]
        if not isinstance(data, list):
            raise RuntimeError("JSON decision import must be a list or {'records': [...]} object")
        for obj in data:
            if not isinstance(obj, dict):
                raise RuntimeError("JSON decision import contains a non-object item")
            yield obj
    else:
        with path.open("r", newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                yield dict(row)


EXTERNAL_DECISION_MANIFEST_NAMES = ("worker_run_manifest.json", "decision_run_manifest.json")
DEFAULT_EXTERNAL_SOURCE_MODELS = {"", "external:chatgpt", "external:linux-ollama"}


def load_external_decision_manifest(path: Path) -> Dict[str, Any]:
    """Load run-level worker settings beside an external decision file, if present."""
    base_dir = path if path.is_dir() else path.parent
    for name in EXTERNAL_DECISION_MANIFEST_NAMES:
        manifest_path = base_dir / name
        if not manifest_path.exists():
            continue
        data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise RuntimeError(f"Decision manifest is not a JSON object: {manifest_path}")
        data["_manifest_path"] = str(manifest_path)
        return data
    return {}


def external_import_row_args(args: argparse.Namespace, manifest: Dict[str, Any]) -> argparse.Namespace:
    settings = manifest.get("settings") if isinstance(manifest.get("settings"), dict) else {}
    source_model = clean_text(getattr(args, "source_model", ""))
    manifest_model = clean_text(settings.get("model"))
    if source_model in DEFAULT_EXTERNAL_SOURCE_MODELS and manifest_model:
        source_model = manifest_model
    elif not source_model:
        source_model = "external"
    return argparse.Namespace(
        model=source_model,
        provider=settings.get("provider") or ("ollama" if manifest.get("worker") == "grant_ai_batch_worker.py" else ""),
        provider_options={k: settings[k] for k in ("system_sha256", "schema_sha256", "speed",
                          "reasoning_effort", "groups_per_request") if k in settings},
        num_ctx=int(settings.get("num_ctx") or 0),
        num_predict=int(settings.get("num_predict") or 0),
        temperature=float(settings.get("temperature") or 0),
        top_p=settings.get("top_p"),
        think=_bool_from_any(settings.get("think"), default=False),
        format_mode=clean_text(settings.get("format_mode")),
    )


def decision_provenance(row_args, record):
    """Keep the CLI request ID with each audit and link it back to the usage ledger."""
    worker = record.get("worker")
    worker = worker if isinstance(worker, dict) else {}
    if row_args.provider != "codex" and worker.get("provider") != "codex":
        return row_args
    import grant_codex
    request_id = worker.get("request_id")
    if (row_args.provider != "codex" or worker.get("provider") != "codex"
            or row_args.model != grant_codex.MODEL or not isinstance(request_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", request_id)):
        raise ValueError("Codex decisions require their original model, request ID and worker manifest")
    options = dict(row_args.provider_options, request_id=request_id)
    return argparse.Namespace(**{**vars(row_args), "provider_options": options})


def export_packet_for_signature(sig: sqlite3.Row, candidates: Sequence[sqlite3.Row], include_schema: bool = False) -> Dict[str, Any]:
    input_obj = build_ai_input(sig, candidates)
    packet = {
        "export_format": "grant_ai_adjudication_packet_v1",
        "signature_hash": sig["signature_hash"],
        "instructions": {
            "decision_values": ["SELECT_CANDIDATE", "KEEP_REPORTED_EIN", "NO_MATCH", "AMBIGUOUS", "HUMAN_REVIEW"],
            "candidate_id_required_for_select": True,
            "candidate_id_for_non_select": "",
            "confidence_format": "decimal 0..1, e.g. 0.95",
            "do_not_invent_candidates_or_eins": True,
        },
        "input": input_obj,
        "response_template": {
            "signature_hash": sig["signature_hash"],
            "decision": "SELECT_CANDIDATE | KEEP_REPORTED_EIN | NO_MATCH | AMBIGUOUS | HUMAN_REVIEW",
            "candidate_id": "C1 or blank",
            "confidence": 0.0,
            "confidence_label": "high | medium | low | none",
            "reason_codes": [],
            "explanation": "",
            "needs_human_review": True,
        },
    }
    if include_schema:
        packet["decision_schema"] = AI_DECISION_SCHEMA
    return packet


def adjudication_export_shortcut(conn, sig, candidates, args) -> bool:
    placeholder = recipient_name_nonadjudicable_reason(sig["recipient_name"] if "recipient_name" in sig.keys() else "")
    if placeholder and not getattr(args, "include_nonadjudicable_placeholders", False):
        return True
    if args.include_reported_ein_shortcut_eligible or getattr(args, "include_reported_ein_nonconflicts", False):
        return False
    reported = clean_text(sig["reported_ein"] if "reported_ein" in sig.keys() else "")
    if not reported and not placeholder:
        return False
    if candidates is None:
        candidates = candidates_for_signature(conn, sig["signature_hash"], args.max_candidates)
    triage, _ = reported_ein_triage_decision_row(
        conn, sig, candidates,
        min_name_score=args.reported_ein_shortcut_min_name_score,
        allow_contradictions=args.reported_ein_shortcut_allow_contradictions,
        unverified_action=getattr(args, "reported_ein_unverified_action", "keep"),
        unsafe_action=getattr(args, "reported_ein_unsafe_action", "human_review"),
        unverified_confidence=getattr(args, "reported_ein_unverified_confidence", 0.935),
        invalid_ein_action=getattr(args, "invalid_reported_ein_action", "ollama"),
        placeholder_action=getattr(args, "nonadjudicable_action", "no_match"),
    )
    return triage is not None


def estimate_adjudication_workload(conn, args):
    """Count the actual batch-export queue at each inclusive recipient-group dollar threshold."""
    cutoffs = sorted(set(args.estimate_thresholds))
    if not cutoffs or any(not math.isfinite(value) or value < 0 for value in cutoffs):
        raise ValueError("Supply finite, nonnegative adjudication thresholds.")
    settings = argparse.Namespace(**vars(args))
    settings.min_total_amount = max(cutoffs[0], args.min_total_amount) if args.min_total_amount is not None else cutoffs[0]
    totals = {minimum: [0, 0, Decimal(0)] for minimum in cutoffs}
    # Queue membership already requires a candidate. Most rows have no reported
    # EIN, so counting them needs no detailed candidate query or packet construction.
    if args.max_candidates != 0:
        for sig in iter_signatures_for_adjudication(conn, settings, prioritize=False):
            raw_amount = sig["total_amount"] or 0
            amount = float(raw_amount)
            if amount < settings.min_total_amount or (args.max_total_amount is not None and amount > args.max_total_amount):
                continue
            if adjudication_export_shortcut(conn, sig, None, args):
                continue
            money = Decimal(str(raw_amount))
            for minimum in cutoffs:
                if amount < minimum or (isinstance(raw_amount, int) and raw_amount < minimum):
                    break
                counts = totals[minimum]
                counts[0] += 1
                counts[1] += int(sig["grant_count"] or 0)
                counts[2] += money
    return [
        dict(inclusive_minimum=minimum, eligible_signatures=count, associated_grants=grants, represented_dollars=str(amount))
        for minimum, (count, grants, amount) in totals.items()
    ]


def cmd_export_adjudication_packets(args: argparse.Namespace) -> None:
    """Export signatures+candidates for external/ChatGPT-assisted adjudication."""
    conn = connect(args.db, readonly=True)
    if not table_exists(conn, CAND_TABLE):
        raise RuntimeError(f"Missing {CAND_TABLE}. Run generate-candidates first.")
    if not table_exists(conn, SIG_TABLE):
        raise RuntimeError(f"Missing {SIG_TABLE}. Run build-signatures first.")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path = Path(args.summary_csv) if args.summary_csv else None
    summary_fh = None
    summary_writer = None
    if summary_path:
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_fh = summary_path.open("w", newline="", encoding="utf-8-sig")
        summary_writer = csv.writer(summary_fh)
        summary_writer.writerow([
            "signature_hash", "reported_ein", "recipient_name", "city", "state", "zip5",
            "grant_count", "total_amount", "candidate_count", "top_candidate_id", "top_candidate_ein",
            "top_candidate_name", "top_candidate_score", "first_pass_statuses_json", "warning_flags",
        ])

    # iter_signatures_for_adjudication expects args.regenerate/state/min_total_amount/limit.
    # Reuse it so export matches the adjudicate queue: has candidates and no existing decision unless --regenerate.
    exported = 0
    skipped_shortcut = 0
    started = time.time()
    with out_path.open("w", encoding="utf-8") as out_fh:
        try:
            for sig in iter_signatures_for_adjudication(conn, args):
                cands = candidates_for_signature(conn, sig["signature_hash"], args.max_candidates)
                if not cands:
                    continue
                if adjudication_export_shortcut(conn, sig, cands, args):
                    skipped_shortcut += 1
                    continue
                packet = export_packet_for_signature(sig, cands, include_schema=args.include_schema)
                if args.format == "jsonl":
                    out_fh.write(json.dumps(packet, ensure_ascii=False, sort_keys=True) + "\n")
                else:
                    raise RuntimeError("Only --format jsonl is currently supported")
                exported += 1
                if summary_writer:
                    top = cands[0]
                    summary_writer.writerow([
                        sig["signature_hash"], sig["reported_ein"], sig["recipient_name"], sig["city"], sig["state"], sig["zip5"],
                        sig["grant_count"], sig["total_amount"], len(cands), top["candidate_id"], top["ein"],
                        top["candidate_name"], top["candidate_score"], sig["first_pass_statuses_json"], sig["first_pass_warning_flags"],
                    ])
                if exported % args.progress_every == 0:
                    elapsed = max(1.0, time.time() - started)
                    print(f"Exported {exported:,} adjudication packets at {exported/elapsed:,.0f}/sec; skipped shortcut-eligible={skipped_shortcut:,}", flush=True)
        finally:
            if summary_fh:
                summary_fh.flush(); summary_fh.close()
    print(f"Adjudication packet export complete: {exported:,} packets -> {out_path}; skipped shortcut-eligible={skipped_shortcut:,}", flush=True)
    if summary_path:
        print(f"Summary CSV written to {summary_path}", flush=True)



def cmd_export_adjudication_batches(args: argparse.Namespace) -> None:
    """Export adjudication packets split into multiple JSONL files for remote AI processing.

    This is the Windows/source-DB side of the v1.26 batch workflow. It uses the
    same queue and shortcut/placeholder filters as export-adjudication-packets,
    but writes multiple files of --batch-size packets plus a manifest JSON.
    """
    conn = connect(args.db, readonly=True)
    try:
        _export_adjudication_batches(conn, args)
    finally:
        conn.close()


def _export_adjudication_batches(conn, args):
    if not table_exists(conn, CAND_TABLE):
        raise RuntimeError(f"Missing {CAND_TABLE}. Run generate-candidates first.")
    if not table_exists(conn, SIG_TABLE):
        raise RuntimeError(f"Missing {SIG_TABLE}. Run build-signatures first.")

    changed_since = getattr(args, "changed_since", None)
    if changed_since:
        attach_adjudication_parent(conn, changed_since)
        conn.execute("BEGIN")
    if getattr(args, "estimate_thresholds", None) is not None:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        print(json.dumps({"thresholds": estimate_adjudication_workload(conn, args)}, indent=2))
        return

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    packet_prefix = clean_text(args.prefix) or "adjudication_packets"
    batch_size = max(1, int(args.batch_size or 10000))
    manifest_path = Path(args.manifest) if args.manifest else out_dir / f"{packet_prefix}_manifest.json"
    summary_path = Path(args.summary_csv) if args.summary_csv else None

    existing = sorted(out_dir.glob(f"{packet_prefix}_*.jsonl"))
    if existing and not args.overwrite:
        raise RuntimeError(
            f"Found existing packet files matching {out_dir / (packet_prefix + '_*.jsonl')}. "
            "Use --overwrite or choose another --out-dir/--prefix."
        )
    if args.overwrite:
        for p in existing:
            try:
                p.unlink()
            except FileNotFoundError:
                pass

    summary_fh = None
    summary_writer = None
    if summary_path:
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_fh = summary_path.open("w", newline="", encoding="utf-8-sig")
        summary_writer = csv.writer(summary_fh)
        summary_writer.writerow([
            "batch_file", "batch_index", "signature_hash", "reported_ein", "recipient_name", "city", "state", "zip5",
            "grant_count", "total_amount", "candidate_count", "top_candidate_id", "top_candidate_ein",
            "top_candidate_name", "top_candidate_score", "first_pass_statuses_json", "warning_flags",
        ])

    exported = 0
    scanned = 0
    skipped_shortcut = 0
    skipped_no_candidates = 0
    skipped_above_max = 0
    skipped_below_min = 0
    batch_index = int(args.start_index or 1)
    current_count = 0
    current_path: Optional[Path] = None
    out_fh = None
    batches: List[Dict[str, Any]] = []
    started = time.time()

    def close_batch() -> None:
        nonlocal out_fh, current_path, current_count
        if out_fh is not None:
            out_fh.flush()
            out_fh.close()
            batches.append({
                "batch_index": len(batches) + int(args.start_index or 1),
                "file": str(current_path.name if current_path else ""),
                "path": str(current_path) if current_path else "",
                "records": current_count,
            })
        out_fh = None
        current_path = None
        current_count = 0

    try:
        for sig in iter_signatures_for_adjudication(conn, args):
            scanned += 1
            total_amount = float(sig["total_amount"] or 0)
            if args.max_total_amount is not None and total_amount > float(args.max_total_amount):
                skipped_above_max += 1
                continue
            # iter_signatures_for_adjudication already applies min_total_amount, but keep this
            # defensive check because future changes may bypass the SQL filter.
            if args.min_total_amount is not None and total_amount < float(args.min_total_amount):
                skipped_below_min += 1
                continue

            cands = candidates_for_signature(conn, sig["signature_hash"], args.max_candidates)
            if not cands:
                skipped_no_candidates += 1
                continue

            if adjudication_export_shortcut(conn, sig, cands, args):
                skipped_shortcut += 1
                continue

            if out_fh is None:
                current_path = out_dir / f"{packet_prefix}_{batch_index:06d}.jsonl"
                if current_path.exists() and not args.overwrite:
                    raise RuntimeError(f"Output file already exists: {current_path}; use --overwrite or change --start-index/--prefix")
                out_fh = current_path.open("w", encoding="utf-8")
                current_count = 0

            packet = export_packet_for_signature(sig, cands, include_schema=args.include_schema)
            packet["batch_export"] = {
                "batch_index": batch_index,
                "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "source_db": str(args.db),
                "exporter": "grant_ai_assist_v1_26_batch_adjudication",
            }
            out_fh.write(json.dumps(packet, ensure_ascii=False, sort_keys=True) + "\n")
            current_count += 1
            exported += 1

            if summary_writer:
                top = cands[0]
                summary_writer.writerow([
                    current_path.name if current_path else "", batch_index,
                    sig["signature_hash"], sig["reported_ein"], sig["recipient_name"], sig["city"], sig["state"], sig["zip5"],
                    sig["grant_count"], sig["total_amount"], len(cands), top["candidate_id"], top["ein"],
                    top["candidate_name"], top["candidate_score"], sig["first_pass_statuses_json"], sig["first_pass_warning_flags"],
                ])

            if current_count >= batch_size:
                close_batch()
                batch_index += 1

            if exported % args.progress_every == 0:
                elapsed = max(1.0, time.time() - started)
                print(
                    f"Exported {exported:,} packets in {len(batches) + (1 if out_fh else 0):,} batch file(s) "
                    f"at {exported/elapsed:,.0f}/sec; scanned={scanned:,}; skipped={skipped_shortcut + skipped_no_candidates + skipped_above_max + skipped_below_min:,}",
                    flush=True,
                )
    finally:
        close_batch()
        if summary_fh:
            summary_fh.flush(); summary_fh.close()

    manifest = {
        "format": "grant_ai_adjudication_batch_manifest_v1",
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source_db": str(args.db),
        "out_dir": str(out_dir),
        "prefix": packet_prefix,
        "filters": {
            "state": args.state,
            "changed_since": [str(path) for path in changed_since] if changed_since else None,
            "min_total_amount": args.min_total_amount,
            "max_total_amount": args.max_total_amount,
            "limit": args.limit,
            "regenerate": bool(args.regenerate),
            "max_candidates": args.max_candidates,
        },
        "batch_size": batch_size,
        "scanned": scanned,
        "exported": exported,
        "skipped_shortcut_or_nonadjudicable": skipped_shortcut,
        "skipped_no_candidates": skipped_no_candidates,
        "skipped_above_max_total_amount": skipped_above_max,
        "skipped_below_min_total_amount": skipped_below_min,
        "batches": batches,
        "decision_import_command_example": (
            "python grant_ai_assist_v1.py import-adjudication-decision-dir "
            "--in-dir imports\\ai_decisions --dry-run --audit-dir imports\\ai_decisions_audit"
        ),
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    print(f"Batch export complete: exported {exported:,} packets in {len(batches):,} files -> {out_dir}", flush=True)
    print(f"Manifest written to {manifest_path}", flush=True)
    if summary_path:
        print(f"Summary CSV written to {summary_path}", flush=True)
    if skipped_shortcut or skipped_no_candidates or skipped_above_max or skipped_below_min:
        print("Skipped:", flush=True)
        print(f"  shortcut/nonadjudicable/reported-EIN triage eligible: {skipped_shortcut:,}", flush=True)
        print(f"  no candidates: {skipped_no_candidates:,}", flush=True)
        print(f"  above max total amount: {skipped_above_max:,}", flush=True)
        print(f"  below min total amount: {skipped_below_min:,}", flush=True)


def cmd_import_adjudication_decision_dir(args: argparse.Namespace) -> None:
    """Import a directory of decision JSONL/JSON/CSV files by calling the existing importer per file."""
    in_dir = Path(args.in_dir)
    if not in_dir.exists():
        raise RuntimeError(f"Input directory not found: {in_dir}")
    files = sorted(in_dir.glob(args.glob))
    if not files:
        raise RuntimeError(f"No files matched {args.glob!r} in {in_dir}")
    audit_dir = Path(args.audit_dir) if args.audit_dir else None
    if audit_dir:
        audit_dir.mkdir(parents=True, exist_ok=True)
    processed = 0
    started = time.time()
    for path in files:
        audit_csv = str((audit_dir / f"{path.stem}_import_audit.csv") if audit_dir else Path(args.audit_csv or "external_decision_import_audit.csv"))
        print(f"Importing decision file {path} ...", flush=True)
        child = argparse.Namespace(
            db=args.db,
            in_file=str(path),
            require_input_fingerprint=getattr(args, "require_input_fingerprint", False),
            fail_on_invalid=getattr(args, "fail_on_invalid", False),
            source_model=args.source_model,
            regenerate=args.regenerate,
            dry_run=args.dry_run,
            audit_csv=audit_csv,
            max_candidates=args.max_candidates,
            auto_accept_threshold=args.auto_accept_threshold,
            commit_every=args.commit_every,
            progress_every=args.progress_every,
        )
        cmd_import_adjudication_decisions(child)
        processed += 1
    elapsed = max(1.0, time.time() - started)
    print(f"Directory import complete: processed {processed:,} files in {elapsed:,.1f}s", flush=True)

def selection_conflicts(conn):
    """Role-specific filing determinations and exclusions take priority over fresh AI."""
    protected = {}
    if filed_reviews.exists(conn):
        for sig, state, disposition, ein in conn.execute(
            f"SELECT signature_hash,state,disposition,selected_ein FROM main.{filed_reviews.TABLE}"
        ):
            protected.setdefault(sig, set()).add(ein if state == "current" and disposition == "confirmed" else None)
    excluded = set()
    if review_evidence.exists(conn, review_evidence.EXCLUSIONS):
        excluded.update((r[0], r[1]) for r in conn.execute(
            f"SELECT signature_hash,ein FROM main.{review_evidence.EXCLUSIONS}"))
    return protected, excluded


def hold_filed_conflict(validation, sig, conflicts):
    protected, excluded = conflicts
    ein = validation["selected_ein"]
    if ein and ((sig, ein) in excluded or (sig in protected and protected[sig] != {ein})):
        validation.update(auto_accept=0, review_hold="filed_recipient_conflict")


def cmd_import_adjudication_decisions(args: argparse.Namespace) -> None:
    """Import externally adjudicated decisions, validate them, and optionally store them."""
    conn = connect(args.db, readonly=args.dry_run)
    if not table_exists(conn, CAND_TABLE):
        raise RuntimeError(f"Missing {CAND_TABLE}. Run generate-candidates first.")
    if not table_exists(conn, SIG_TABLE):
        raise RuntimeError(f"Missing {SIG_TABLE}. Run build-signatures first.")
    if not args.dry_run:
        create_decision_schema(conn, full_refresh=False)
    has_decisions = table_exists(conn, DECISION_TABLE)
    filed_holds = selection_conflicts(conn)

    in_path = Path(args.in_file)
    if not in_path.exists():
        raise FileNotFoundError(in_path)
    manifest = load_external_decision_manifest(in_path)
    if manifest:
        print(f"Loaded decision run manifest: {manifest.get('_manifest_path')}", flush=True)
    audit_fh = None
    audit_writer = None
    if args.audit_csv:
        audit_path = Path(args.audit_csv)
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_fh = audit_path.open("w", newline="", encoding="utf-8-sig")
        audit_writer = csv.writer(audit_fh)
        audit_writer.writerow([
            "signature_hash", "decision", "candidate_id", "selected_ein", "selected_name", "confidence",
            "auto_accept", "validation_status", "validation_error", "needs_human_review", "explanation",
            "source_model", "model_options_json",
        ])

    run_args = external_import_row_args(args, manifest)
    processed = inserted = skipped_existing = invalid_missing = 0
    started = time.time()
    try:
        for record in iter_external_decision_records(in_path):
            row_args = decision_provenance(run_args, record)
            # The evidence check and the decision write share a snapshot. An
            # updater cannot rerank a candidate between validation and insert.
            if not conn.in_transaction:
                conn.execute("BEGIN" if args.dry_run else "BEGIN IMMEDIATE")
            processed += 1
            sig_hash, output = external_output_from_record(record)
            if not sig_hash:
                invalid_missing += 1
                if audit_writer:
                    audit_writer.writerow(["", output.get("decision"), output.get("candidate_id"), "", "", output.get("confidence"), 0, "invalid", "missing_signature_hash", output.get("needs_human_review"), output.get("explanation"), row_args.model, ""])
                continue
            sig = conn.execute(f"SELECT * FROM {SIG_TABLE} WHERE signature_hash=?", (sig_hash,)).fetchone()
            if sig is None:
                invalid_missing += 1
                if audit_writer:
                    audit_writer.writerow([sig_hash, output.get("decision"), output.get("candidate_id"), "", "", output.get("confidence"), 0, "invalid", "signature_not_found", output.get("needs_human_review"), output.get("explanation"), row_args.model, ""])
                continue
            if has_decisions and not args.regenerate and conn.execute(f"SELECT 1 FROM {DECISION_TABLE} WHERE signature_hash=? LIMIT 1", (sig_hash,)).fetchone():
                skipped_existing += 1
                continue
            cands = candidates_for_signature(conn, sig_hash, args.max_candidates)
            input_obj = build_ai_input(sig, cands)
            if "input_sha256" in record or getattr(args, "require_input_fingerprint", False) or row_args.provider == "codex":
                if record.get("input_sha256") != packet_input_sha256(input_obj):
                    invalid_missing += 1
                    reason = "packet_input_changed" if "input_sha256" in record else "missing_packet_fingerprint"
                    if audit_writer:
                        audit_writer.writerow([sig_hash, output.get("decision"), output.get("candidate_id"),
                                               "", "", "", 0, "skipped", reason, True, "", row_args.model, ""])
                    continue
            validation = validate_ai_output(output, cands, sig, args.auto_accept_threshold)
            hold_filed_conflict(validation, sig_hash, filed_holds)
            row = decision_row_tuple(sig_hash, input_obj, cands, output, validation, row_args)
            if audit_writer:
                audit_writer.writerow([
                    row[0], row[1], row[2], row[3], row[4], row[5], row[10], row[11], row[12], row[9], row[8], row[13], row[14]
                ])
            if getattr(args, "fail_on_invalid", False) and validation["validation_status"] != "ok":
                invalid_missing += 1
                continue
            if not args.dry_run:
                insert_decision(conn, row)
                inserted += 1
                if inserted % args.commit_every == 0:
                    conn.commit()
            if processed % args.progress_every == 0:
                elapsed = max(1.0, time.time() - started)
                print(f"Imported/validated {processed:,} external decisions at {processed/elapsed:,.0f}/sec; inserted={inserted:,}; skipped_existing={skipped_existing:,}", flush=True)
        if not args.dry_run:
            conn.commit()
    finally:
        if audit_fh:
            audit_fh.flush(); audit_fh.close()
        conn.close()
    mode = "validated only (dry run)" if args.dry_run else "inserted"
    print(f"External decision import complete: processed={processed:,}; {mode}={inserted:,}; skipped_existing={skipped_existing:,}; missing/invalid_input={invalid_missing:,}", flush=True)
    if getattr(args, "fail_on_invalid", False) and invalid_missing:
        raise ValueError(f"{invalid_missing} decision packet(s) require review. See the import audit.")


# ---------------------------------------------------------------------------
# Reviewed-decision migration after a clean database rebuild
# ---------------------------------------------------------------------------


DECISION_COLUMNS = [
    "signature_hash", "decision", "selected_candidate_id", "selected_ein", "selected_name", "confidence",
    "confidence_label", "reason_codes_json", "explanation", "needs_human_review", "auto_accept",
    "validation_status", "validation_error", "model", "model_options_json", "prompt_hash", "candidate_set_hash",
    "input_json", "output_json", "created_at",
]

MIGRATION_AUDIT_COLUMNS = [
    "signature_hash", "status", "target_action", "reasons", "decision", "model",
    "source_validation_status", "source_auto_accept", "retained_auto_accept",
    "selected_candidate_id", "selected_ein", "current_reported_ein",
    "source_candidate_set_hash", "derived_source_candidate_set_hash", "current_candidate_set_hash",
    "candidate_identity_equal", "target_existing_model", "decision_origin",
]

SQLITE_DB_COMPANION_SUFFIXES = ("-wal", "-shm", "-journal")
ROLLBACK_JOURNAL_MODES = {"delete", "truncate", "persist"}


def _normalized_file_path(path: str) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def _same_file_path(left: str, right: str) -> bool:
    if _normalized_file_path(left) == _normalized_file_path(right):
        return True
    try:
        return os.path.samefile(left, right)
    except (FileNotFoundError, OSError):
        return False


def _database_and_companion_paths(db_path: str) -> List[str]:
    """Return a DB path plus SQLite's adjacent journal/WAL companion names."""
    resolved = str(Path(db_path).expanduser().resolve())
    return [resolved, *(resolved + suffix for suffix in SQLITE_DB_COMPANION_SUFFIXES)]


def _reject_database_output_path(output_path: Path, database_paths: Sequence[str]) -> None:
    for database_path in database_paths:
        for protected_path in _database_and_companion_paths(database_path):
            if _same_file_path(str(output_path), protected_path):
                raise RuntimeError(
                    "Refusing to use a database or SQLite companion path as migration output: "
                    f"{output_path}"
                )


def _connect_main_readonly(db_path: str) -> sqlite3.Connection:
    """Open one SQLite database read-only, without attaching the configured work DB."""
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    if int(conn.execute("PRAGMA query_only").fetchone()[0]) != 1:
        conn.close()
        raise RuntimeError(f"Could not enforce read-only mode for source database: {path}")
    return conn


def _connect_migration_target(main_path: str, work_path: str, readonly: bool) -> sqlite3.Connection:
    """Open exactly the regenerated main/work pair used by decision migration."""
    main = Path(main_path).expanduser().resolve()
    work = Path(work_path).expanduser().resolve()
    if readonly:
        conn = sqlite3.connect(main.as_uri() + "?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(str(main))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-300000")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA mmap_size=2147483648")
        if readonly:
            work_uri = work.as_uri() + "?mode=ro"
            conn.execute(f"ATTACH DATABASE ? AS {GRANT_WORK_SCHEMA}", (work_uri,))
            conn.execute("PRAGMA query_only=ON")
            if int(conn.execute("PRAGMA query_only").fetchone()[0]) != 1:
                raise RuntimeError("Could not enforce query-only mode for the dry-run target connection.")
        else:
            conn.execute(f"ATTACH DATABASE ? AS {GRANT_WORK_SCHEMA}", (str(work),))
            conn.execute("PRAGMA main.locking_mode=EXCLUSIVE")
            conn.execute(f"PRAGMA {GRANT_WORK_SCHEMA}.locking_mode=EXCLUSIVE")
    except Exception:
        conn.close()
        raise
    return conn


def _migration_database_paths(conn: sqlite3.Connection) -> Dict[str, Path]:
    paths = {
        clean_text(row[1]): Path(clean_text(row[2])).expanduser().resolve()
        for row in conn.execute("PRAGMA database_list")
        if clean_text(row[1]) in {"main", GRANT_WORK_SCHEMA}
    }
    if set(paths) != {"main", GRANT_WORK_SCHEMA}:
        raise RuntimeError("Migration requires one file-backed main DB and one attached grant work DB.")
    if not all(path.is_file() for path in paths.values()):
        raise RuntimeError("Migration requires existing file-backed main and grant work databases.")
    if os.stat(paths["main"]).st_dev != os.stat(paths[GRANT_WORK_SCHEMA]).st_dev:
        raise RuntimeError(
            "Target main and grant work databases must be on the same filesystem for crash-atomic attached writes."
        )
    return paths


def _journal_mode(conn: sqlite3.Connection, schema: str) -> str:
    return clean_text(conn.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0]).lower()


def _set_journal_mode(conn: sqlite3.Connection, schema: str, mode: str) -> str:
    return clean_text(conn.execute(f"PRAGMA {schema}.journal_mode={mode}").fetchone()[0]).lower()


def _prepare_migration_journal_modes(conn: sqlite3.Connection) -> Dict[str, str]:
    """Force rollback journals so SQLite can use a super-journal for the pair."""
    _migration_database_paths(conn)
    original = {schema: _journal_mode(conn, schema) for schema in ("main", GRANT_WORK_SCHEMA)}
    changed: List[str] = []
    try:
        for schema in ("main", GRANT_WORK_SCHEMA):
            if original[schema] == "wal":
                checkpoint = conn.execute(f"PRAGMA {schema}.wal_checkpoint(TRUNCATE)").fetchone()
                if checkpoint is not None and int(checkpoint[0]) != 0:
                    raise RuntimeError(
                        f"Could not checkpoint {schema} WAL; stop all users of the repaired pair before migration."
                    )
            actual = _set_journal_mode(conn, schema, "DELETE")
            changed.append(schema)
            if actual not in ROLLBACK_JOURNAL_MODES:
                raise RuntimeError(
                    f"Could not force a rollback journal for {schema}; SQLite reported journal_mode={actual!r}."
                )
            conn.execute(f"PRAGMA {schema}.synchronous=FULL")
            if int(conn.execute(f"PRAGMA {schema}.synchronous").fetchone()[0]) < 2:
                raise RuntimeError(f"Could not enforce synchronous=FULL for {schema} during migration.")
        return original
    except Exception as exc:
        restore_failures: List[str] = []
        for schema in reversed(changed):
            try:
                actual = _set_journal_mode(conn, schema, original[schema])
                if actual != original[schema]:
                    restore_failures.append(
                        f"{schema}: expected {original[schema]}, got {actual}"
                    )
            except sqlite3.Error as restore_exc:
                restore_failures.append(f"{schema}: {type(restore_exc).__name__}: {restore_exc}")
        if restore_failures:
            raise RuntimeError(
                f"Migration journal preparation failed ({type(exc).__name__}: {exc}) and changed modes "
                "could not be restored: " + "; ".join(restore_failures)
            ) from exc
        raise


def _restore_migration_journal_modes(conn: sqlite3.Connection, original: Dict[str, str]) -> None:
    failures: List[str] = []
    for schema in (GRANT_WORK_SCHEMA, "main"):
        expected = original.get(schema, "delete")
        try:
            actual = _set_journal_mode(conn, schema, expected)
        except sqlite3.Error as exc:
            failures.append(f"{schema}: {type(exc).__name__}: {exc}")
            continue
        if actual != expected:
            failures.append(f"{schema}: expected {expected}, got {actual}")
    if failures:
        raise RuntimeError("Could not restore pre-migration SQLite journal modes: " + "; ".join(failures))


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    schema, table = _split_qualified_name(table_name)
    schema = schema or "main"
    return {clean_text(row[1]) for row in conn.execute(f"PRAGMA {schema}.table_info({table})")}


def _require_columns(conn: sqlite3.Connection, table_name: str, required: Sequence[str]) -> None:
    columns = _table_columns(conn, table_name)
    missing = sorted(set(required) - columns)
    if missing:
        raise RuntimeError(f"{table_name} is missing required columns: {', '.join(missing)}")


def _require_signature_grant_coverage(conn: sqlite3.Connection) -> None:
    """Require a complete signature -> mapping -> rebuilt grant relationship."""
    grant_filed_payees.verify_clear(conn, RESOLVED_TABLE, mapping=SIG_GRANT_TABLE)
    unmapped_signature = conn.execute(
        f"SELECT s.signature_hash FROM {SIG_TABLE} s "
        f"LEFT JOIN {SIG_GRANT_TABLE} sg ON sg.signature_hash=s.signature_hash "
        "WHERE sg.signature_hash IS NULL LIMIT 1"
    ).fetchone()
    if unmapped_signature is not None:
        raise RuntimeError(
            "Signature/grant mapping is incomplete; signature "
            f"{clean_text(unmapped_signature['signature_hash'])!r} has no mapped rebuilt grant."
        )

    orphan_signature_mapping = conn.execute(
        f"SELECT sg.signature_hash, sg.grant_id FROM {SIG_GRANT_TABLE} sg "
        f"LEFT JOIN {SIG_TABLE} s ON s.signature_hash=sg.signature_hash "
        "WHERE s.signature_hash IS NULL LIMIT 1"
    ).fetchone()
    if orphan_signature_mapping is not None:
        raise RuntimeError(
            "Signature/grant mapping is referentially invalid; mapping for signature "
            f"{clean_text(orphan_signature_mapping['signature_hash'])!r} has no signature row."
        )

    orphan_grant_mapping = conn.execute(
        f"SELECT sg.signature_hash, sg.grant_id FROM {SIG_GRANT_TABLE} sg "
        f"LEFT JOIN {RESOLVED_TABLE} r ON r.grant_id=sg.grant_id "
        "WHERE r.grant_id IS NULL LIMIT 1"
    ).fetchone()
    if orphan_grant_mapping is not None:
        raise RuntimeError(
            "Signature/grant mapping is referentially invalid; grant_id "
            f"{orphan_grant_mapping['grant_id']!r} for signature "
            f"{clean_text(orphan_grant_mapping['signature_hash'])!r} is absent from rebuilt resolution."
        )


def _candidate_readiness_recovery() -> str:
    return (
        " Rerun a clean fast candidate pass with --full-refresh, then rerun "
        "balanced mode for --queue-status no_candidates."
    )


def _has_leading_index_columns(
    conn: sqlite3.Connection,
    table_name: str,
    column_names: Sequence[str],
) -> bool:
    schema, table = _split_qualified_name(table_name)
    schema = schema or "main"
    required = [clean_text(column) for column in column_names]
    if not required:
        return False
    escaped_table = table.replace("'", "''")
    for index_row in conn.execute(f"PRAGMA {schema}.index_list('{escaped_table}')"):
        index_name = clean_text(index_row[1])
        escaped_index = index_name.replace("'", "''")
        extended = [
            row
            for row in conn.execute(f"PRAGMA {schema}.index_xinfo('{escaped_index}')")
            if int(row[5] or 0) == 1 and row[2] is not None
        ]
        if len(extended) < len(required):
            continue
        leading_names = [clean_text(row[2]) for row in extended[:len(required)]]
        leading_collations = [clean_text(row[4]).upper() for row in extended[:len(required)]]
        if leading_names == required and all(collation == "BINARY" for collation in leading_collations):
            return True
    return False


def _has_leading_index(
    conn: sqlite3.Connection,
    table_name: str,
    column_name: str,
) -> bool:
    return _has_leading_index_columns(conn, table_name, (column_name,))


def _require_candidate_streaming_indexes(conn: sqlite3.Connection) -> None:
    for table_name in (SIG_TABLE, CAND_TABLE):
        if not _has_leading_index(conn, table_name, "signature_hash"):
            raise RuntimeError(
                f"{table_name} needs an index beginning with signature_hash for "
                "bounded-memory migration readiness." + _candidate_readiness_recovery()
            )


def _parse_candidate_run_json(row: sqlite3.Row, field: str) -> Dict[str, Any]:
    try:
        value = json.loads(clean_text(row[field]))
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Candidate generation run {clean_text(row['run_id'])!r} has invalid {field}."
            + _candidate_readiness_recovery()
        ) from exc
    if not isinstance(value, dict):
        raise RuntimeError(
            f"Candidate generation run {clean_text(row['run_id'])!r} has non-object {field}."
            + _candidate_readiness_recovery()
        )
    return value


def _require_candidate_generation_run_chain(
    conn: sqlite3.Connection,
) -> Tuple[sqlite3.Row, sqlite3.Row]:
    """Require the exact completed full-fast -> balanced-no-candidates chain."""
    recovery = _candidate_readiness_recovery()
    if not table_exists(conn, CAND_RUN_TABLE):
        raise RuntimeError(
            "Target has no durable candidate-generation run ledger." + recovery
        )
    required = (
        "run_seq", "run_id", "generator_version", "workflow_phase",
        "candidate_mode", "run_status", "full_refresh", "regenerate",
        "scope_json", "config_json", "config_fingerprint", "signature_count",
        "signature_fingerprint", "selected_count", "processed_count",
        "with_candidates_count", "base_fast_run_id", "started_at",
        "completed_at", "error_message",
    )
    _require_columns(conn, CAND_RUN_TABLE, required)
    balanced = _latest_candidate_run(conn)
    if balanced is None:
        raise RuntimeError("Candidate-generation run ledger is empty." + recovery)
    if (
        clean_text(balanced["run_status"]) != "completed"
        or clean_text(balanced["workflow_phase"]) != "balanced_no_candidates"
        or clean_text(balanced["candidate_mode"]) != "balanced"
        or clean_text(balanced["generator_version"]) != CANDIDATE_GENERATION_VERSION
        or int(balanced["full_refresh"] or 0) != 0
        or int(balanced["regenerate"] or 0) != 0
        or not clean_text(balanced["completed_at"])
    ):
        raise RuntimeError(
            "Latest candidate-generation run is not a completed current-version "
            "balanced --queue-status no_candidates phase." + recovery
        )
    base_fast_run_id = clean_text(balanced["base_fast_run_id"])
    fast = conn.execute(
        f"SELECT * FROM {CAND_RUN_TABLE} WHERE run_id=?",
        (base_fast_run_id,),
    ).fetchone()
    if fast is None:
        raise RuntimeError(
            "Balanced candidate run does not reference an existing fast base run."
            + recovery
        )
    if (
        clean_text(fast["run_status"]) != "completed"
        or clean_text(fast["workflow_phase"]) != "fast_full"
        or clean_text(fast["candidate_mode"]) != "fast"
        or clean_text(fast["generator_version"]) != CANDIDATE_GENERATION_VERSION
        or int(fast["full_refresh"] or 0) != 1
        or int(fast["regenerate"] or 0) != 0
        or not clean_text(fast["completed_at"])
    ):
        raise RuntimeError(
            "Balanced candidate run references an invalid or incomplete fast base run."
            + recovery
        )
    if int(balanced["run_seq"]) != int(fast["run_seq"]) + 1:
        raise RuntimeError(
            "Candidate-generation phases are not an uninterrupted fast-to-balanced chain."
            + recovery
        )

    expected_fast_scope = {
        "full_refresh": True,
        "regenerate": False,
        "state": "",
        "min_total_amount": None,
        "queue_status": "",
        "limit": None,
    }
    expected_balanced_scope = {
        "full_refresh": False,
        "regenerate": False,
        "state": "",
        "min_total_amount": None,
        "queue_status": "no_candidates",
        "limit": None,
    }
    configs: List[Dict[str, Any]] = []
    for row, expected_scope, expected_mode in (
        (fast, expected_fast_scope, "fast"),
        (balanced, expected_balanced_scope, "balanced"),
    ):
        if _parse_candidate_run_json(row, "scope_json") != expected_scope:
            raise RuntimeError(
                f"Candidate run {clean_text(row['run_id'])!r} used a filtered/nonstandard scope."
                + recovery
            )
        config = _parse_candidate_run_json(row, "config_json")
        configs.append(config)
        expected_fingerprint = "CANDCFG_" + hashlib.sha256(
            clean_text(row["config_json"]).encode("utf-8")
        ).hexdigest()
        if clean_text(row["config_fingerprint"]) != expected_fingerprint:
            raise RuntimeError(
                f"Candidate run {clean_text(row['run_id'])!r} has a stale/invalid config fingerprint."
                + recovery
            )
        if (
            clean_text(config.get("generator_version")) != CANDIDATE_GENERATION_VERSION
            or clean_text(config.get("candidate_mode")) != expected_mode
        ):
            raise RuntimeError(
                f"Candidate run {clean_text(row['run_id'])!r} has incompatible configuration."
                + recovery
            )

    for shared_field in ("max_candidates", "min_candidate_score", "stable_order", "identity_sha256"):
        if configs[0].get(shared_field) != configs[1].get(shared_field):
            raise RuntimeError(
                f"Fast and balanced candidate runs disagree on {shared_field}." + recovery
            )
    for row in (fast, balanced):
        selected = row["selected_count"]
        processed = row["processed_count"]
        if selected is None or processed is None or int(selected) != int(processed):
            raise RuntimeError(
                f"Candidate run {clean_text(row['run_id'])!r} did not process its exact selected scope."
                + recovery
            )
    if int(fast["selected_count"]) != int(fast["signature_count"]):
        raise RuntimeError(
            "Fast candidate run did not select the entire signature population."
            + recovery
        )
    if (
        int(fast["signature_count"]) != int(balanced["signature_count"])
        or clean_text(fast["signature_fingerprint"])
        != clean_text(balanced["signature_fingerprint"])
    ):
        raise RuntimeError(
            "Fast and balanced candidate runs reference different signature populations."
            + recovery
        )
    return fast, balanced


def _candidate_consistency_scan_sql() -> Tuple[str, str]:
    signature_columns = list(CANDIDATE_SIGNATURE_FINGERPRINT_COLUMNS) + [
        "candidate_count",
        "ai_queue_status",
        "candidate_generation_phase",
        "candidate_generation_run_id",
        "candidate_generation_version",
    ]
    return (
        f"SELECT {', '.join(signature_columns)} FROM {SIG_TABLE} "
        "ORDER BY signature_hash",
        f"SELECT signature_hash, COUNT(*) AS actual_candidate_count "
        f"FROM {CAND_TABLE} GROUP BY signature_hash ORDER BY signature_hash",
    )


def _require_candidate_generation_consistency(
    conn: sqlite3.Connection,
    fast_run: sqlite3.Row,
    balanced_run: sqlite3.Row,
) -> None:
    """Stream exact counts and verify every signature's durable phase provenance."""
    recovery = _candidate_readiness_recovery()
    fast_run_id = clean_text(fast_run["run_id"])
    balanced_run_id = clean_text(balanced_run["run_id"])
    covered_by_fast = 0
    covered_by_balanced = 0
    population_count = 0
    population_digest = hashlib.sha256()

    def raw_hash(row: sqlite3.Row, source: str) -> str:
        value = row["signature_hash"]
        if value is None:
            raise RuntimeError(f"{source} contains a NULL signature_hash." + recovery)
        text = str(value)
        if not text.strip() or text != clean_text(text):
            raise RuntimeError(
                f"{source} contains a blank/malformed signature_hash {text!r}." + recovery
            )
        return text

    def require_signature_row(signature: sqlite3.Row, actual_count: int) -> None:
        nonlocal covered_by_fast, covered_by_balanced, population_count
        signature_hash = raw_hash(signature, "Signature table")
        _update_signature_population_digest(population_digest, signature)
        population_count += 1
        stored_count = signature["candidate_count"]
        queue_status = clean_text(signature["ai_queue_status"])
        phase = clean_text(signature["candidate_generation_phase"])
        run_id = clean_text(signature["candidate_generation_run_id"])
        version = clean_text(signature["candidate_generation_version"])
        issues: List[str] = []
        if stored_count is None or stored_count != actual_count:
            issues.append(
                f"stored candidate_count={stored_count!r} but candidate table has "
                f"{actual_count:,} row(s)"
            )
        if queue_status == "no_candidates" and actual_count != 0:
            issues.append("queue status 'no_candidates' requires zero candidate rows")
        if queue_status == "candidates_ready" and actual_count == 0:
            issues.append("queue status 'candidates_ready' requires at least one candidate row")
        if version != CANDIDATE_GENERATION_VERSION:
            issues.append("candidate-generation version is missing or stale")
        if phase == "fast" and run_id == fast_run_id:
            covered_by_fast += 1
            if actual_count == 0:
                issues.append("zero-candidate signatures require completed balanced coverage")
        elif phase == "balanced" and run_id == balanced_run_id:
            covered_by_balanced += 1
        else:
            issues.append("candidate phase/run does not belong to the certified fast/balanced chain")
        if issues:
            raise RuntimeError(
                "Target candidate generation is inconsistent; signature "
                f"{signature_hash!r}: " + "; ".join(issues) + "." + recovery
            )

    _require_candidate_streaming_indexes(conn)
    signature_sql, candidate_sql = _candidate_consistency_scan_sql()
    signature_cursor = conn.execute(signature_sql)
    candidate_cursor = conn.execute(candidate_sql)
    try:
        signature = signature_cursor.fetchone()
        candidate = candidate_cursor.fetchone()
        while signature is not None or candidate is not None:
            signature_hash = raw_hash(signature, "Signature table") if signature is not None else None
            candidate_hash = raw_hash(candidate, "Candidate table") if candidate is not None else None
            if signature is None or (
                candidate is not None and candidate_hash < signature_hash
            ):
                actual_count = int(candidate["actual_candidate_count"] or 0)
                raise RuntimeError(
                    "Candidate table is referentially invalid; signature "
                    f"{candidate_hash!r} has {actual_count:,} candidate row(s) "
                    "but no signature row." + recovery
                )
            if candidate is None or signature_hash < candidate_hash:
                require_signature_row(signature, 0)
                signature = signature_cursor.fetchone()
                continue
            require_signature_row(signature, int(candidate["actual_candidate_count"] or 0))
            signature = signature_cursor.fetchone()
            candidate = candidate_cursor.fetchone()
    finally:
        signature_cursor.close()
        candidate_cursor.close()

    population_fingerprint = "SIGPOP_" + population_digest.hexdigest()
    expected_count = int(fast_run["signature_count"])
    expected_fingerprint = clean_text(fast_run["signature_fingerprint"])
    if population_count != expected_count or population_fingerprint != expected_fingerprint:
        raise RuntimeError(
            "Current signature population does not match the certified candidate runs."
            + recovery
        )
    if covered_by_fast + covered_by_balanced != population_count:
        raise RuntimeError("Candidate phase coverage is incomplete." + recovery)
    if covered_by_balanced != int(balanced_run["selected_count"]):
        raise RuntimeError(
            "Balanced run selected/processed counts do not match per-signature coverage."
            + recovery
        )


def _require_adjudicated_decision_integrity(
    conn: sqlite3.Connection,
    decision_table_exists: bool,
) -> None:
    adjudicated = conn.execute(
        f"SELECT signature_hash FROM {SIG_TABLE} "
        "WHERE ai_queue_status='adjudicated' LIMIT 1"
    ).fetchone()
    if not decision_table_exists:
        if adjudicated is not None:
            raise RuntimeError(
                "Target has an adjudicated signature but no decision table."
            )
        return
    missing = conn.execute(
        f"SELECT s.signature_hash FROM {SIG_TABLE} s "
        f"LEFT JOIN {DECISION_TABLE} d ON d.signature_hash=s.signature_hash "
        "WHERE s.ai_queue_status='adjudicated' AND d.signature_hash IS NULL LIMIT 1"
    ).fetchone()
    if missing is not None:
        raise RuntimeError(
            "Target adjudication is inconsistent; signature "
            f"{clean_text(missing['signature_hash'])!r} has no matching decision row."
        )
    orphan_decision = conn.execute(
        f"SELECT d.signature_hash FROM {DECISION_TABLE} d "
        f"LEFT JOIN {SIG_TABLE} s ON s.signature_hash=d.signature_hash "
        "WHERE s.signature_hash IS NULL LIMIT 1"
    ).fetchone()
    if orphan_decision is not None:
        raise RuntimeError(
            "Target adjudication is inconsistent; decision for signature "
            f"{clean_text(orphan_decision['signature_hash'])!r} has no matching signature row."
        )
    invalid_select = conn.execute(
        f"""
        SELECT d.signature_hash
        FROM {DECISION_TABLE} d
        JOIN {SIG_TABLE} s ON s.signature_hash=d.signature_hash
        LEFT JOIN {CAND_TABLE} c
          ON c.signature_hash=d.signature_hash
         AND c.candidate_id=d.selected_candidate_id
         AND c.ein=d.selected_ein
        WHERE s.ai_queue_status='adjudicated'
          AND d.decision='SELECT_CANDIDATE'
          AND (
            TRIM(COALESCE(d.selected_candidate_id,''))=''
            OR TRIM(COALESCE(d.selected_ein,''))=''
            OR c.signature_hash IS NULL
          )
        LIMIT 1
        """
    ).fetchone()
    if invalid_select is not None:
        raise RuntimeError(
            "Target adjudication is inconsistent; SELECT_CANDIDATE decision for "
            f"signature {clean_text(invalid_select['signature_hash'])!r} does not "
            "reference an exact current candidate_id/EIN row."
        )
    invalid_nonselect = conn.execute(
        f"""
        SELECT d.signature_hash
        FROM {DECISION_TABLE} d
        JOIN {SIG_TABLE} s ON s.signature_hash=d.signature_hash
        WHERE s.ai_queue_status='adjudicated'
          AND d.decision IN ('NO_MATCH','AMBIGUOUS','HUMAN_REVIEW')
          AND (
            TRIM(COALESCE(d.selected_candidate_id,''))<>''
            OR TRIM(COALESCE(d.selected_ein,''))<>''
            OR TRIM(COALESCE(d.selected_name,''))<>''
          )
        LIMIT 1
        """
    ).fetchone()
    if invalid_nonselect is not None:
        raise RuntimeError(
            "Target adjudication is inconsistent; nonselect decision for signature "
            f"{clean_text(invalid_nonselect['signature_hash'])!r} retains selected identity fields."
        )
    invalid_kind = conn.execute(
        f"SELECT d.signature_hash FROM {DECISION_TABLE} d "
        f"JOIN {SIG_TABLE} s ON s.signature_hash=d.signature_hash "
        "WHERE s.ai_queue_status='adjudicated' "
        "AND COALESCE(d.decision,'') NOT IN "
        "('SELECT_CANDIDATE','KEEP_REPORTED_EIN','NO_MATCH','AMBIGUOUS','HUMAN_REVIEW') "
        "LIMIT 1"
    ).fetchone()
    if invalid_kind is not None:
        raise RuntimeError(
            "Target adjudication is inconsistent; decision for signature "
            f"{clean_text(invalid_kind['signature_hash'])!r} has an invalid decision value."
        )
    for keep in conn.execute(
        f"SELECT d.signature_hash, d.selected_ein, s.reported_ein "
        f"FROM {DECISION_TABLE} d JOIN {SIG_TABLE} s "
        "ON s.signature_hash=d.signature_hash "
        "WHERE s.ai_queue_status='adjudicated' "
        "AND d.decision='KEEP_REPORTED_EIN'"
    ):
        reported_ein = usable_reported_ein(keep["reported_ein"])
        if not reported_ein or digits9(keep["selected_ein"]) != reported_ein:
            raise RuntimeError(
                "Target adjudication is inconsistent; KEEP_REPORTED_EIN decision "
                f"for signature {clean_text(keep['signature_hash'])!r} does not "
                "match the current usable reported EIN."
            )


def _record_value(record: Any, key: str, default: Any = None) -> Any:
    if isinstance(record, dict):
        return record.get(key, default)
    try:
        return record[key] if key in record.keys() else default
    except (AttributeError, KeyError, TypeError):
        return default


def _record_dict(record: Any) -> Dict[str, Any]:
    if isinstance(record, dict):
        return dict(record)
    try:
        return {key: record[key] for key in record.keys()}
    except (AttributeError, KeyError, TypeError):
        return {}


def candidate_set_payload(candidates: Sequence[Any]) -> List[Dict[str, Any]]:
    """Return the exact compact candidate representation used by stored decision hashes."""
    payload: List[Dict[str, Any]] = []
    for candidate in candidates:
        score = _record_value(candidate, "candidate_score", None)
        if score is None:
            score = _record_value(candidate, "score", None)
        payload.append({
            "id": clean_text(_record_value(candidate, "candidate_id", _record_value(candidate, "id", ""))),
            "ein": clean_text(_record_value(candidate, "ein", "")),
            "score": score,
        })
    return payload


def candidate_set_fingerprint(candidates: Sequence[Any]) -> str:
    payload_json = json.dumps(candidate_set_payload(candidates), sort_keys=True)
    return stable_hash([payload_json], "CANDS_")


def candidate_set_identity(candidates: Sequence[Any]) -> List[Tuple[str, str]]:
    return [
        (
            clean_text(_record_value(candidate, "candidate_id", _record_value(candidate, "id", ""))),
            clean_text(_record_value(candidate, "ein", "")),
        )
        for candidate in candidates
    ]


def _json_dict(value: Any) -> Optional[Dict[str, Any]]:
    if isinstance(value, dict):
        return value
    text = clean_text(value)
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _source_output_for_revalidation(row: sqlite3.Row) -> Tuple[Optional[Dict[str, Any]], str]:
    raw_output = clean_text(row["output_json"])
    output = _json_dict(raw_output)
    if raw_output and output is None:
        return None, "invalid_source_output_json"
    if output is None:
        # Legacy hand-entered review rows may not have output_json. Reconstruct
        # only the validator fields while preserving the original blank value.
        output = {
            "decision": clean_text(row["decision"]),
            "candidate_id": clean_text(row["selected_candidate_id"]),
            "confidence": row["confidence"],
            "confidence_label": clean_text(row["confidence_label"]),
            "reason_codes": _reason_codes_from_any(row["reason_codes_json"]),
            "explanation": clean_text(row["explanation"]),
            "needs_human_review": _bool_from_any(row["needs_human_review"], default=True),
        }
        return output, "output_synthesized_from_columns"
    output = dict(output)
    output["reason_codes"] = _reason_codes_from_any(output.get("reason_codes"))
    output["needs_human_review"] = _bool_from_any(output.get("needs_human_review"), default=True)
    if "candidate_id" not in output and "selected_candidate_id" in output:
        output["candidate_id"] = clean_text(output.get("selected_candidate_id"))
    return output, ""


def _source_candidates_from_input(row: sqlite3.Row) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    raw_input = clean_text(row["input_json"])
    if not raw_input:
        return None, ""
    input_obj = _json_dict(raw_input)
    if input_obj is None:
        return None, "invalid_source_input_json"
    candidates = input_obj.get("candidates")
    if candidates is None:
        return None, ""
    if not isinstance(candidates, list) or any(not isinstance(candidate, dict) for candidate in candidates):
        return None, "invalid_source_candidate_list"
    return list(candidates), ""


def _source_signature_hash_from_input(row: sqlite3.Row) -> str:
    input_obj = _json_dict(row["input_json"])
    if not input_obj:
        return ""
    signature = input_obj.get("grant_recipient_signature")
    if not isinstance(signature, dict):
        return ""
    return clean_text(signature.get("signature_hash"))


def _review_evidence(packet: dict) -> dict:
    """Ignore changes in grant volume while preserving evidence about identity."""
    if not isinstance(packet.get("grant_recipient_signature"), dict) or not isinstance(packet.get("first_pass"), dict):
        return {}
    signature = dict(packet["grant_recipient_signature"])
    signature.pop("grant_count", None)
    signature.pop("total_amount", None)
    first = dict(packet.get("first_pass") or {})
    for field in ("statuses", "methods"):
        if isinstance(first.get(field), dict):
            first[field] = sorted(first[field])
    return {**packet, "grant_recipient_signature": signature, "first_pass": first}


def _verify_staged_decision_copy(source, target):
    """Permit reclassification only on a fresh stage copied from this exact source."""
    if target.execute(f"SELECT 1 FROM {SIG_TABLE} WHERE ai_queue_status='adjudicated' LIMIT 1").fetchone():
        raise ValueError("Staged update requires freshly generated candidate queues.")
    sql = f"SELECT {','.join(DECISION_COLUMNS)} FROM {DECISION_TABLE} ORDER BY signature_hash"
    if target.execute(f"SELECT 1 FROM {DECISION_TABLE} LIMIT 1").fetchone():
        for old, copied in zip_longest(source.execute(sql), target.execute(sql)):
            if old != copied:
                raise ValueError("Staged decisions differ from the read-only source. Preserve and reconcile the independent reviews.")


def _fetch_migration_batch_context(
    conn: sqlite3.Connection,
    signature_hashes: Sequence[str],
    max_candidates: int,
    decision_table_exists: bool,
) -> Tuple[Dict[str, sqlite3.Row], Dict[str, List[sqlite3.Row]], Dict[str, sqlite3.Row]]:
    placeholders = ",".join("?" for _ in signature_hashes)
    signatures = {
        row["signature_hash"]: row
        for row in conn.execute(
            f"SELECT * FROM {SIG_TABLE} WHERE signature_hash IN ({placeholders})",
            list(signature_hashes),
        )
    }
    # Older review workspaces predate the reported-EIN flag. Reproduce
    # their original top-N ballots without manufacturing source evidence.
    filed_clause = " OR reported_ein_match=1" if "reported_ein_match" in _table_columns(conn, CAND_TABLE) else ""
    candidate_rows = conn.execute(
        f"SELECT * FROM ("
        f"  SELECT c.*, ROW_NUMBER() OVER (PARTITION BY signature_hash ORDER BY candidate_rank) AS migration_rank "
        f"  FROM {CAND_TABLE} c WHERE signature_hash IN ({placeholders})"
        f") WHERE migration_rank <= ?{filed_clause} ORDER BY signature_hash, candidate_rank",
        [*signature_hashes, max_candidates],
    )
    candidates: Dict[str, List[sqlite3.Row]] = defaultdict(list)
    for row in candidate_rows:
        ballot = candidates[row["signature_hash"]]
        if row["migration_rank"] <= max_candidates:
            ballot.append(row)
        elif usable_reported_ein(row["ein"]) and not any(c["reported_ein_match"] for c in ballot):
            # Reconstruct exactly the same capped ballot as candidates_for_signature.
            ballot[-1] = row
    existing: Dict[str, sqlite3.Row] = {}
    if decision_table_exists:
        existing = {
            row["signature_hash"]: row
            for row in conn.execute(
                f"SELECT * FROM {DECISION_TABLE} WHERE signature_hash IN ({placeholders})",
                list(signature_hashes),
            )
        }
    return signatures, candidates, existing


def _ensure_decision_schema_in_transaction(conn: sqlite3.Connection) -> None:
    conn.execute(f"""
    CREATE TABLE IF NOT EXISTS {DECISION_TABLE} (
      signature_hash TEXT PRIMARY KEY,
      decision TEXT,
      selected_candidate_id TEXT,
      selected_ein TEXT,
      selected_name TEXT,
      confidence NUMERIC,
      confidence_label TEXT,
      reason_codes_json TEXT,
      explanation TEXT,
      needs_human_review INTEGER,
      auto_accept INTEGER,
      validation_status TEXT,
      validation_error TEXT,
      model TEXT,
      model_options_json TEXT,
      prompt_hash TEXT,
      candidate_set_hash TEXT,
      input_json TEXT,
      output_json TEXT,
      created_at TEXT
    )
    """)
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_ai_decision_auto ON {DECISION_TABLE}(auto_accept, confidence)")
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_ai_decision_selected_ein ON {DECISION_TABLE}(selected_ein)")
    _require_columns(conn, DECISION_TABLE, DECISION_COLUMNS)


def _upsert_migrated_decision(conn: sqlite3.Connection, row: Sequence[Any]) -> None:
    placeholders = ",".join("?" for _ in DECISION_COLUMNS)
    updates = ",".join(f"{column}=excluded.{column}" for column in DECISION_COLUMNS if column != "signature_hash")
    conn.execute(
        f"INSERT INTO {DECISION_TABLE} ({','.join(DECISION_COLUMNS)}) VALUES ({placeholders}) "
        f"ON CONFLICT(signature_hash) DO UPDATE SET {updates}",
        tuple(row),
    )
    _mark_migrated_signature_adjudicated(conn, clean_text(row[0]))


def _mark_migrated_signature_adjudicated(conn: sqlite3.Connection, signature_hash: str) -> None:
    conn.execute(
        f"UPDATE {SIG_TABLE} SET ai_queue_status='adjudicated', updated_at=? WHERE signature_hash=?",
        (now_stamp(), signature_hash),
    )


def _canonical_json_for_comparison(value: Any) -> str:
    text = clean_text(value)
    if not text:
        return ""
    try:
        return json.dumps(json.loads(text), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, json.JSONDecodeError):
        return text


def _normalized_migration_decision(record: Any) -> Tuple[Any, ...]:
    json_fields = {"reason_codes_json", "model_options_json", "input_json", "output_json"}
    bool_fields = {"needs_human_review", "auto_accept"}
    normalized: List[Any] = []
    for column in DECISION_COLUMNS:
        value = _record_value(record, column)
        if column in json_fields:
            value = _canonical_json_for_comparison(value)
        elif column in bool_fields:
            value = 1 if _bool_from_any(value, default=False) else 0
        elif column == "confidence":
            try:
                value = round(float(value), 12)
            except (TypeError, ValueError):
                value = None
        else:
            value = clean_text(value)
        normalized.append(value)
    return tuple(normalized)


def _decision_rows_same_normalized(expected_row: Sequence[Any], target: sqlite3.Row) -> bool:
    expected = dict(zip(DECISION_COLUMNS, expected_row))
    return _normalized_migration_decision(expected) == _normalized_migration_decision(target)


def reviewed_decision_digest(record):
    fields = dict(zip(DECISION_COLUMNS, _normalized_migration_decision(record)))
    # Migration refreshes this display name from the validated current candidate.
    fields.pop("selected_name")
    return review_evidence.digest(fields)


def _migration_row(
    source: sqlite3.Row,
    validation: Dict[str, Any],
    current_candidate_hash: str,
    retained_auto_accept: int,
) -> Tuple[Any, ...]:
    decision = clean_text(source["decision"])
    selected_name = clean_text(source["selected_name"])
    if decision in {"SELECT_CANDIDATE", "KEEP_REPORTED_EIN"} and validation.get("selected_name"):
        selected_name = clean_text(validation["selected_name"])
    return (
        clean_text(source["signature_hash"]),
        decision,
        clean_text(source["selected_candidate_id"]),
        clean_text(source["selected_ein"]),
        selected_name,
        source["confidence"],
        clean_text(source["confidence_label"]),
        source["reason_codes_json"],
        source["explanation"],
        1 if _bool_from_any(source["needs_human_review"], default=True) else 0,
        retained_auto_accept,
        "ok",
        "",
        source["model"],
        source["model_options_json"],
        source["prompt_hash"],
        current_candidate_hash,
        source["input_json"],
        source["output_json"],
        source["created_at"],
    )


def _atomic_output_paths(paths: Sequence[Path], overwrite: bool) -> Dict[Path, Path]:
    normalized = [_normalized_file_path(str(path)) for path in paths]
    if len(set(normalized)) != len(normalized):
        raise RuntimeError("Audit and quarantine output paths must be different files.")
    temp_paths: Dict[Path, Path] = {}
    nonce = f"{os.getpid()}-{time.time_ns()}"
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not overwrite:
            raise FileExistsError(f"Output already exists: {path}. Use --overwrite-audit to replace it.")
        temp_path = path.with_name(f".{path.name}.{nonce}.tmp")
        if temp_path.exists():
            raise FileExistsError(temp_path)
        temp_paths[path] = temp_path
    return temp_paths


def _flush_and_sync_output(handle: Any) -> None:
    handle.flush()
    os.fsync(handle.fileno())


def _commit_migration_transaction(conn: sqlite3.Connection) -> None:
    conn.commit()


def _publish_staged_migration_outputs(temp_paths: Dict[Path, Path]) -> None:
    for final_path, temp_path in temp_paths.items():
        os.replace(temp_path, final_path)


def _staged_recovery_message(temp_paths: Dict[Path, Path]) -> str:
    recoverable = [
        f"{temp_path} -> {final_path}"
        for final_path, temp_path in temp_paths.items()
        if temp_path.exists()
    ]
    published = [str(final_path) for final_path, temp_path in temp_paths.items() if not temp_path.exists()]
    parts: List[str] = []
    if recoverable:
        parts.append("staged recovery artifacts: " + "; ".join(recoverable))
    if published:
        parts.append("already-published outputs: " + "; ".join(published))
    return "; ".join(parts) or "no staged recovery artifact remains"


def _review_migration_batches(source, target, args, staged_update):
    active = source.execute(f"""SELECT * FROM {DECISION_TABLE}
        WHERE LOWER(TRIM(COALESCE(model,''))) NOT LIKE 'rule:%' ORDER BY signature_hash""")
    while rows := active.fetchmany(args.batch_size):
        yield rows, "active"
    if not staged_update:
        return
    waiting = iter(review_evidence.waiting_reviews(source, DECISION_TABLE))
    while batch := list(islice(waiting, args.batch_size)):
        keys = [r["signature_hash"] for r in batch]
        signatures, candidates, _ = _fetch_migration_batch_context(target, keys, args.max_candidates, False)
        marks = ",".join("?" for _ in keys)
        held = set()
        for table in (review_evidence.EXCLUSIONS, review_evidence.HISTORY, review_evidence.PROOFS):
            if review_evidence.exists(target, table):
                held.update(r[0] for r in target.execute(f"SELECT signature_hash FROM main.{table} WHERE signature_hash IN ({marks})", keys))
        eligible = []
        for row in batch:
            key = row["signature_hash"]
            ranked = candidates.get(key, [])
            if key in held or key not in signatures or candidate_set_fingerprint(ranked) != row["candidate_sha256"]:
                continue
            evidence = _review_evidence(build_ai_input(signatures[key], ranked))
            if review_evidence.digest(evidence) != row["evidence_sha256"]:
                continue
            saved = source.execute(f"""SELECT decision_json FROM main.{review_evidence.QUARANTINED}
                WHERE signature_hash=? AND decision_sha256=?""", (key, row["decision_sha256"])).fetchone()
            original = json.loads(saved[0])
            if (original["signature_hash"] != key or review_evidence.digest(original) != row["decision_sha256"]
                    or not clean_text(original["model"]) or clean_text(original["model"]).lower().startswith("rule:")):
                raise ValueError(f"Archived decision provenance is inconsistent for {key}.")
            eligible.append(original)
        if eligible:
            yield eligible, "archived_original"


def cmd_migrate_reviewed_decisions(args: argparse.Namespace) -> None:
    """Revalidate retained non-rule decisions against a regenerated target pair."""
    source_path = str(Path(args.source_db).expanduser().resolve())
    target_path = str(Path(args.db).expanduser().resolve())
    work_arg = clean_text(getattr(args, "work_db", ""))
    work_path = str(
        Path(work_arg or GRANT_WORK_DB_PATH or default_grant_work_db_path(args.db)).expanduser().resolve()
    )
    if _same_file_path(source_path, target_path):
        raise RuntimeError("Refusing decision migration because --source-db and --db are the same file.")
    if _same_file_path(source_path, work_path):
        raise RuntimeError("Refusing decision migration because --source-db and --work-db are the same file.")
    if _same_file_path(target_path, work_path):
        raise RuntimeError("Refusing decision migration because --db and --work-db are the same file.")
    if not Path(target_path).is_file():
        raise FileNotFoundError(target_path)
    if not Path(work_path).is_file():
        raise FileNotFoundError(
            f"Regenerated grant work database not found: {work_path}. "
            "Build signatures and candidates before migrating reviewed decisions."
        )
    if args.batch_size < 1 or args.batch_size > 900:
        raise ValueError("--batch-size must be between 1 and 900 for portable SQLite parameter limits.")
    if args.max_candidates < 1 or args.max_candidates > 100:
        raise ValueError("--max-candidates must be between 1 and 100.")

    audit_path = Path(args.audit_csv).expanduser().resolve()
    quarantine_path = Path(args.quarantine_jsonl).expanduser().resolve()
    for output_path in (audit_path, quarantine_path):
        _reject_database_output_path(output_path, (source_path, target_path, work_path))
    temp_paths = _atomic_output_paths([audit_path, quarantine_path], args.overwrite_audit)

    source_conn: Optional[sqlite3.Connection] = None
    target_conn: Optional[sqlite3.Connection] = None
    audit_fh = None
    quarantine_fh = None
    transaction_started = False
    database_committed = False
    outputs_published = False
    original_journal_modes: Optional[Dict[str, str]] = None
    journal_modes_restored = False
    counts: Counter = Counter()
    started = time.time()
    try:
        source_conn = _connect_main_readonly(source_path)
        source_conn.execute("BEGIN")
        if not table_exists(source_conn, DECISION_TABLE):
            raise RuntimeError(f"Source database is missing {DECISION_TABLE}: {source_path}")
        _require_columns(source_conn, DECISION_TABLE, DECISION_COLUMNS)

        target_conn = _connect_migration_target(target_path, work_path, readonly=not args.apply)
        if args.apply:
            original_journal_modes = _prepare_migration_journal_modes(target_conn)
            target_conn.execute("BEGIN EXCLUSIVE")
        else:
            target_conn.execute("BEGIN")
        transaction_started = True
        if not table_exists(target_conn, RESOLVED_TABLE):
            raise RuntimeError(
                f"Target is missing {RESOLVED_TABLE}. Run deterministic grant resolution before migrating reviewed decisions."
            )
        if (
            not table_exists(target_conn, SIG_TABLE)
            or not table_exists(target_conn, SIG_GRANT_TABLE)
            or not table_exists(target_conn, CAND_TABLE)
        ):
            raise RuntimeError(
                f"Target is missing {SIG_TABLE}, {SIG_GRANT_TABLE}, or {CAND_TABLE}. "
                "Build signatures, grant mappings, and candidates before migrating reviewed decisions."
            )
        _require_columns(
            target_conn,
            SIG_TABLE,
            [
                "signature_hash",
                "reported_ein",
                "recipient_name",
                "sample_grantor_ein",
                "candidate_count",
                "ai_queue_status",
                "candidate_generation_phase",
                "candidate_generation_run_id",
                "candidate_generation_version",
                "updated_at",
                *CANDIDATE_SIGNATURE_FINGERPRINT_COLUMNS,
            ],
        )
        _require_columns(
            target_conn,
            CAND_TABLE,
            ["signature_hash", "candidate_id", "candidate_rank", "ein", "candidate_name", "candidate_score"],
        )
        _require_columns(target_conn, SIG_GRANT_TABLE, ["signature_hash", "grant_id"])
        _require_columns(target_conn, RESOLVED_TABLE, ["grant_id"])
        _require_signature_grant_coverage(target_conn)
        pending_signature = target_conn.execute(
            f"SELECT signature_hash, ai_queue_status FROM {SIG_TABLE} "
            "WHERE COALESCE(ai_queue_status,'') NOT IN ('candidates_ready','no_candidates','adjudicated') LIMIT 1"
        ).fetchone()
        if pending_signature is not None:
            raise RuntimeError(
                "Target candidate generation is incomplete; signature "
                f"{pending_signature['signature_hash']} has queue status "
                f"{pending_signature['ai_queue_status']!r}."
            )
        fast_run, balanced_run = _require_candidate_generation_run_chain(target_conn)
        _require_candidate_generation_consistency(target_conn, fast_run, balanced_run)
        decision_table_exists = table_exists(target_conn, DECISION_TABLE)
        if decision_table_exists:
            _require_columns(target_conn, DECISION_TABLE, DECISION_COLUMNS)
        staged_update = getattr(args, "staged_update", False)
        has_proofs = staged_update and review_evidence.exists(source_conn, review_evidence.PROOFS)
        if staged_update and args.apply:
            review_evidence.retain_evidence_tables(source_conn, target_conn)
            review_evidence.create_table(target_conn, review_evidence.QUARANTINED)
            review_evidence.create_table(target_conn, review_evidence.WAITING)
        if staged_update and decision_table_exists:
            _verify_staged_decision_copy(source_conn, target_conn)
            if args.apply:
                # The prior version holds every original row. In this same
                # transaction restore only the reviews validated below.
                target_conn.execute(f"DELETE FROM {DECISION_TABLE}")
            decision_table_exists = False
        _require_adjudicated_decision_integrity(target_conn, decision_table_exists)
        if args.apply:
            _ensure_decision_schema_in_transaction(target_conn)
            decision_table_exists = True

        audit_fh = temp_paths[audit_path].open("x", newline="", encoding="utf-8-sig")
        quarantine_fh = temp_paths[quarantine_path].open("x", encoding="utf-8")
        audit_writer = csv.DictWriter(audit_fh, fieldnames=MIGRATION_AUDIT_COLUMNS)
        audit_writer.writeheader()

        for source_rows, origin in _review_migration_batches(source_conn, target_conn, args, staged_update):
            signature_hashes = [clean_text(row["signature_hash"]) for row in source_rows]
            signatures, candidates_by_signature, existing_by_signature = _fetch_migration_batch_context(
                target_conn,
                signature_hashes,
                args.max_candidates,
                decision_table_exists,
            )
            proofs = {}
            if has_proofs:
                marks = ",".join("?" for _ in signature_hashes)
                for item in source_conn.execute(f"SELECT * FROM {review_evidence.PROOFS} WHERE signature_hash IN ({marks})",
                                                signature_hashes):
                    proofs.setdefault(item["signature_hash"], {})[item["review_sha256"]] = item
            for source in source_rows:
                counts["examined"] += 1
                signature_hash = clean_text(source["signature_hash"])
                decision = clean_text(source["decision"])
                model = clean_text(source["model"])
                reasons: List[str] = []
                notes: List[str] = []
                signature = signatures.get(signature_hash)
                current_candidates = candidates_by_signature.get(signature_hash, [])
                current_candidate_hash = candidate_set_fingerprint(current_candidates)
                source_candidate_hash = clean_text(source["candidate_set_hash"])
                derived_source_hash = ""
                candidate_identity_equal = "unknown"
                current_reported_ein = usable_reported_ein(signature["reported_ein"]) if signature is not None else ""

                if not signature_hash:
                    reasons.append("missing_signature_hash")
                if not model:
                    reasons.append("missing_source_model_provenance")
                if signature is None:
                    reasons.append("orphan_signature_not_found")
                source_input_signature = _source_signature_hash_from_input(source)
                if source_input_signature and source_input_signature != signature_hash:
                    reasons.append("source_input_signature_mismatch")
                if staged_update and signature is not None:
                    original = _review_evidence(_json_dict(source["input_json"]) or {})
                    current = _review_evidence(build_ai_input(signature, current_candidates))
                    proof = None
                    if signature_hash in proofs:
                        proof = proofs[signature_hash].get(reviewed_decision_digest(source))
                    if proof is not None:
                        if review_evidence.verify_example(target_conn, proof, original, current, clean_text(source["selected_ein"])):
                            notes.append("original_filed_grant_verified")
                        else:
                            reasons.append("original_filed_grant_or_support_changed")
                    elif original != current or not original:
                        reasons.append("review_evidence_changed_or_incomplete")
                if clean_text(source["validation_status"]) != "ok":
                    reasons.append("source_validation_not_ok")
                if decision not in {"SELECT_CANDIDATE", "KEEP_REPORTED_EIN", "NO_MATCH", "AMBIGUOUS", "HUMAN_REVIEW"}:
                    reasons.append("invalid_source_decision")

                source_candidates, input_error = _source_candidates_from_input(source)
                if input_error:
                    reasons.append(input_error)
                if source_candidates is not None:
                    derived_source_hash = candidate_set_fingerprint(source_candidates)
                    candidate_identity_equal = "yes" if candidate_set_identity(source_candidates) == candidate_set_identity(current_candidates) else "no"
                    if candidate_identity_equal == "no":
                        reasons.append("candidate_identity_changed")
                if not source_candidate_hash:
                    reasons.append("missing_source_candidate_set_hash")
                elif derived_source_hash and derived_source_hash != source_candidate_hash:
                    reasons.append("source_candidate_set_hash_inconsistent")
                if source_candidate_hash and source_candidate_hash != current_candidate_hash:
                    reasons.append("candidate_set_changed")

                output, output_note = _source_output_for_revalidation(source)
                if output_note == "invalid_source_output_json":
                    reasons.append(output_note)
                elif output_note:
                    notes.append(output_note)
                validation: Dict[str, Any] = {
                    "selected_candidate_id": "",
                    "selected_ein": "",
                    "selected_name": "",
                    "confidence": 0.0,
                    "auto_accept": 0,
                    "validation_status": "invalid",
                    "validation_error": "not_validated",
                }
                if signature is not None and output is not None:
                    if clean_text(output.get("decision")) != decision:
                        reasons.append("source_output_decision_mismatch")
                    validation = validate_ai_output(output, current_candidates, signature, 0.0, historical=True)
                    if validation["validation_status"] != "ok":
                        reasons.append("current_validation_failed:" + clean_text(validation["validation_error"]))

                    source_candidate_id = clean_text(source["selected_candidate_id"])
                    source_selected_ein = clean_text(source["selected_ein"])
                    if decision == "SELECT_CANDIDATE":
                        if not source_candidate_id or not source_selected_ein:
                            reasons.append("select_candidate_missing_stored_identity")
                        if validation["selected_candidate_id"] != source_candidate_id:
                            reasons.append("select_candidate_id_changed")
                        if validation["selected_ein"] != source_selected_ein:
                            reasons.append("select_candidate_ein_changed")
                        exact_candidate = any(
                            clean_text(candidate["candidate_id"]) == source_candidate_id
                            and clean_text(candidate["ein"]) == source_selected_ein
                            for candidate in current_candidates
                        )
                        if not exact_candidate:
                            reasons.append("select_candidate_not_in_current_set")
                    elif decision == "KEEP_REPORTED_EIN":
                        if not current_reported_ein:
                            reasons.append("keep_reported_ein_current_value_invalid")
                        if source_selected_ein != current_reported_ein:
                            reasons.append("keep_reported_ein_value_changed")
                        if validation["selected_candidate_id"] != source_candidate_id:
                            reasons.append("keep_reported_ein_candidate_id_changed")
                        if validation["selected_ein"] and validation["selected_ein"] != current_reported_ein:
                            reasons.append("keep_reported_ein_candidate_changed")
                    else:
                        if source_candidate_id or source_selected_ein or clean_text(source["selected_name"]):
                            reasons.append("nonselect_decision_has_selected_identity")
                        if validation["auto_accept"]:
                            reasons.append("nonselect_decision_became_auto_accept")

                    try:
                        source_confidence = float(source["confidence"] or 0)
                    except (TypeError, ValueError):
                        source_confidence = -1.0
                    if abs(source_confidence - float(validation["confidence"] or 0)) > 0.00005:
                        reasons.append("source_confidence_inconsistent")

                retained_auto_accept = 1 if _bool_from_any(source["auto_accept"], default=False) else 0
                if retained_auto_accept and validation.get("auto_accept") != 1:
                    reasons.append("auto_accept_no_longer_valid")

                migration_row = _migration_row(
                    source,
                    validation,
                    current_candidate_hash,
                    retained_auto_accept,
                )

                target_existing = existing_by_signature.get(signature_hash)
                target_action = "insert"
                if target_existing is not None:
                    target_model = clean_text(target_existing["model"])
                    if _decision_rows_same_normalized(migration_row, target_existing):
                        target_action = (
                            "already_current"
                            if signature is not None and clean_text(signature["ai_queue_status"]) == "adjudicated"
                            else "refresh_work_status"
                        )
                    elif target_model.lower().startswith("rule:"):
                        target_action = "replace_rule"
                    elif args.replace_existing_reviewed:
                        target_action = "replace_reviewed"
                    else:
                        reasons.append("target_reviewed_decision_conflict")
                        target_action = "quarantine_conflict"
                else:
                    target_model = ""

                reasons = list(dict.fromkeys(reason for reason in reasons if reason))
                notes = list(dict.fromkeys(note for note in notes if note))
                if reasons:
                    status = "quarantined"
                    counts["quarantined"] += 1
                    if staged_update and args.apply:
                        review_evidence.archive_original(target_conn, source)
                        if origin == "active" and signature is not None and proof is None:
                            review_evidence.remember_changed_candidates(target_conn, source, reasons, original)
                    for reason in reasons:
                        counts["reason:" + reason] += 1
                    quarantine_record = {
                        "format": "grant_reviewed_decision_quarantine_v1",
                        "signature_hash": signature_hash,
                        "reasons": reasons,
                        "notes": notes,
                        "candidate_comparison": {
                            "source_hash": source_candidate_hash,
                            "derived_source_hash": derived_source_hash,
                            "current_hash": current_candidate_hash,
                            "identity_equal": candidate_identity_equal,
                        },
                        "source_decision": _record_dict(source),
                        "preexisting_target_decision": (
                            _record_dict(target_existing)
                            if target_existing is not None
                            else None
                        ),
                    }
                    quarantine_fh.write(json.dumps(quarantine_record, ensure_ascii=False, sort_keys=True, default=str) + "\n")
                else:
                    status = "eligible" if target_action != "already_current" else "already_current"
                    counts[status] += 1
                    if args.apply:
                        if target_action in {"replace_rule", "replace_reviewed"}:
                            replacement_record = {
                                "format": "grant_reviewed_decision_replacement_audit_v1",
                                "event_type": "preexisting_target_replacement",
                                "signature_hash": signature_hash,
                                "target_action": target_action,
                                "incoming_source_model": model,
                                "preexisting_target_decision": _record_dict(target_existing),
                            }
                            quarantine_fh.write(
                                json.dumps(replacement_record, ensure_ascii=False, sort_keys=True, default=str) + "\n"
                            )
                            counts["replacement_audits"] += 1
                        if target_action in {"insert", "replace_rule", "replace_reviewed"}:
                            _upsert_migrated_decision(target_conn, migration_row)
                            counts["written"] += 1
                        elif target_action == "refresh_work_status":
                            _mark_migrated_signature_adjudicated(target_conn, signature_hash)
                            counts["work_status_refreshed"] += 1

                audit_writer.writerow({
                    "signature_hash": signature_hash,
                    "status": status,
                    "target_action": target_action,
                    "reasons": ";".join(reasons or notes),
                    "decision": decision,
                    "model": model,
                    "source_validation_status": clean_text(source["validation_status"]),
                    "source_auto_accept": source["auto_accept"],
                    "retained_auto_accept": retained_auto_accept,
                    "selected_candidate_id": clean_text(source["selected_candidate_id"]),
                    "selected_ein": clean_text(source["selected_ein"]),
                    "current_reported_ein": current_reported_ein,
                    "source_candidate_set_hash": source_candidate_hash,
                    "derived_source_candidate_set_hash": derived_source_hash,
                    "current_candidate_set_hash": current_candidate_hash,
                    "candidate_identity_equal": candidate_identity_equal,
                    "target_existing_model": target_model,
                    "decision_origin": origin,
                })
                if args.progress_every and counts["examined"] % args.progress_every == 0:
                    elapsed = max(1.0, time.time() - started)
                    print(
                        f"Reviewed-decision migration examined {counts['examined']:,}; "
                        f"eligible={counts['eligible']:,}; quarantined={counts['quarantined']:,}; "
                        f"{counts['examined']/elapsed:,.0f}/sec",
                        flush=True,
                    )
                    audit_fh.flush()
                    quarantine_fh.flush()

        _flush_and_sync_output(audit_fh)
        _flush_and_sync_output(quarantine_fh)
        audit_fh.close()
        quarantine_fh.close()
        audit_fh = quarantine_fh = None
        if args.apply:
            _commit_migration_transaction(target_conn)
            transaction_started = False
            database_committed = True
            try:
                _restore_migration_journal_modes(target_conn, original_journal_modes or {})
                journal_modes_restored = True
            except Exception as exc:
                raise RuntimeError(
                    "DATABASE COMMITTED, but SQLite journal-mode restoration failed; reports remain staged; "
                    + _staged_recovery_message(temp_paths)
                ) from exc
        else:
            target_conn.rollback()
            transaction_started = False
        try:
            _publish_staged_migration_outputs(temp_paths)
            outputs_published = True
        except Exception as exc:
            if database_committed:
                raise RuntimeError(
                    "DATABASE COMMITTED, but migration report publication failed; do not rerun writes until "
                    "you recover/review the staged reports; "
                    + _staged_recovery_message(temp_paths)
                ) from exc
            raise
    except Exception as exc:
        if target_conn is not None and transaction_started:
            try:
                target_conn.rollback()
            finally:
                transaction_started = False
        if (
            target_conn is not None
            and original_journal_modes is not None
            and not journal_modes_restored
            and not database_committed
        ):
            try:
                _restore_migration_journal_modes(target_conn, original_journal_modes)
                journal_modes_restored = True
            except Exception as restore_exc:
                raise RuntimeError(
                    f"Migration failed ({type(exc).__name__}: {exc}) and pre-migration journal modes "
                    f"could not be restored ({type(restore_exc).__name__}: {restore_exc})."
                ) from exc
        raise
    finally:
        if audit_fh is not None:
            audit_fh.close()
        if quarantine_fh is not None:
            quarantine_fh.close()
        if not outputs_published and not database_committed:
            for temp_path in temp_paths.values():
                try:
                    temp_path.unlink()
                except FileNotFoundError:
                    pass
        if source_conn is not None:
            source_conn.close()
        if target_conn is not None:
            target_conn.close()

    mode = "APPLIED" if args.apply else "DRY RUN"
    print(
        f"Reviewed-decision migration {mode}: examined={counts['examined']:,}; "
        f"eligible={counts['eligible']:,}; already_current={counts['already_current']:,}; "
        f"quarantined={counts['quarantined']:,}; written={counts['written']:,}",
        flush=True,
    )
    print(f"Audit CSV: {audit_path}", flush=True)
    print(f"Quarantine JSONL: {quarantine_path}", flush=True)
    print("Rule-generated decisions were intentionally excluded; regenerate them against the repaired data.", flush=True)


# ---------------------------------------------------------------------------
# Narrow repair for legacy reported-EIN non-selection identity leakage
# ---------------------------------------------------------------------------


RULE_NONSELECTION_IDENTITY_REPAIR_SHAPES = {
    "rule:reported_ein_no_ai_review": {"HUMAN_REVIEW"},
    "rule:invalid_reported_ein_no_ai": {"HUMAN_REVIEW", "NO_MATCH"},
}

RULE_NONSELECTION_IDENTITY_REPAIR_AUDIT_COLUMNS = [
    "repair_status", "repair_reasons", "target_action", "current_reported_ein",
    "current_best_identity_name", "has_applied_row", *DECISION_COLUMNS,
]


def _strict_stored_boolean(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    return None


def _rule_nonselection_repair_assessment(conn: sqlite3.Connection, row: sqlite3.Row) -> List[str]:
    """Return fail-closed reasons why one malformed legacy rule row is unsafe to normalize."""
    reasons: List[str] = []
    signature_hash = row["signature_hash"] if isinstance(row["signature_hash"], str) else ""
    decision = row["decision"] if isinstance(row["decision"], str) else ""
    model = row["model"] if isinstance(row["model"], str) else ""
    selected_candidate_id = row["selected_candidate_id"] if isinstance(row["selected_candidate_id"], str) else None
    selected_ein = row["selected_ein"] if isinstance(row["selected_ein"], str) else None
    selected_name = row["selected_name"] if isinstance(row["selected_name"], str) else None
    current_reported_ein = clean_text(row["current_reported_ein"])

    allowed_decisions = RULE_NONSELECTION_IDENTITY_REPAIR_SHAPES.get(model)
    if allowed_decisions is None or decision not in allowed_decisions:
        reasons.append("unexpected_model_or_decision")
    if _strict_stored_boolean(row["auto_accept"]) is not False:
        reasons.append("auto_accept_not_canonical_false")
    if selected_candidate_id != "":
        reasons.append("selected_candidate_id_not_exact_blank")
    if not isinstance(selected_ein, str) or not isinstance(selected_name, str):
        reasons.append("selected_identity_not_text")
    if row["validation_status"] != "ok" or row["validation_error"] != "":
        reasons.append("decision_not_exact_clean_validation")
    expected_review = decision == "HUMAN_REVIEW"
    if _strict_stored_boolean(row["needs_human_review"]) != expected_review:
        reasons.append("needs_human_review_mismatch")
    if row["current_signature_hash"] != signature_hash:
        reasons.append("current_signature_missing_or_mismatch")
    if row["current_ai_queue_status"] != "adjudicated":
        reasons.append("current_signature_not_adjudicated")
    if int(row["has_applied_row"] or 0) != 0:
        reasons.append("unexpected_applied_row")

    input_obj = _json_dict(row["input_json"]) or {}
    expected_input_keys = {"task", "rules", "grant_recipient_signature", "reported_ein_triage"}
    expected_rules = [
        "The filing supplied a recipient EIN.",
        "Non-conflicting reported EINs should not be sent to Ollama for second-guessing.",
        "Only reported-EIN cases with strong contradiction signals should proceed to AI adjudication.",
    ]
    if set(input_obj) != expected_input_keys:
        reasons.append("input_keys_mismatch")
    if input_obj.get("task") != "reported_ein_triage_no_ollama":
        reasons.append("input_task_mismatch")
    if input_obj.get("rules") != expected_rules:
        reasons.append("input_rules_mismatch")
    input_signature = input_obj.get("grant_recipient_signature")
    expected_signature_keys = {
        "signature_hash", "reported_ein", "recipient_name", "street", "city", "state", "zip5",
        "grant_count", "total_amount", "first_pass_statuses_json", "first_pass_warning_flags",
    }
    if not isinstance(input_signature, dict):
        reasons.append("input_signature_missing")
        input_signature = {}
    elif set(input_signature) != expected_signature_keys:
        reasons.append("input_signature_keys_mismatch")
    exact_signature_fields = {
        "signature_hash": signature_hash,
        "reported_ein": digits9(current_reported_ein),
        "recipient_name": clean_text(row["current_recipient_name"]),
        "street": clean_text(row["current_street"]),
        "city": clean_text(row["current_city"]),
        "state": clean_text(row["current_state"]),
        "zip5": clean_text(row["current_zip5"]),
        "first_pass_statuses_json": clean_text(row["current_first_pass_statuses_json"]),
        "first_pass_warning_flags": clean_text(row["current_first_pass_warning_flags"]),
    }
    for field, expected in exact_signature_fields.items():
        if input_signature.get(field) != expected:
            reasons.append(f"input_{field}_mismatch")
    input_grant_count = input_signature.get("grant_count")
    if isinstance(input_grant_count, bool) or not isinstance(input_grant_count, int) or input_grant_count != int(row["current_grant_count"] or 0):
        reasons.append("input_grant_count_mismatch")
    input_total_amount = input_signature.get("total_amount")
    if not isinstance(input_total_amount, float) or input_total_amount != float(row["current_total_amount"] or 0):
        reasons.append("input_total_amount_mismatch")
    if not isinstance(row["input_json"], str) or row["input_json"] != json.dumps(input_obj, ensure_ascii=False, sort_keys=True):
        reasons.append("input_json_not_exact_producer_encoding")
    if row["prompt_hash"] != stable_hash([row["input_json"] if isinstance(row["input_json"], str) else ""], "PROMPT_"):
        reasons.append("prompt_hash_mismatch")
    if row["model_options_json"] != json.dumps({"rule": "reported_ein_triage"}, sort_keys=True):
        reasons.append("model_options_mismatch")

    try:
        row_reason_codes = json.loads(row["reason_codes_json"]) if isinstance(row["reason_codes_json"], str) else None
    except json.JSONDecodeError:
        row_reason_codes = None
    if not isinstance(row_reason_codes, list) or not all(isinstance(code, str) for code in row_reason_codes):
        reasons.append("reason_codes_json_invalid")
        row_reason_codes = []
    elif row["reason_codes_json"] != json.dumps(row_reason_codes, ensure_ascii=False, sort_keys=True):
        reasons.append("reason_codes_json_not_exact_producer_encoding")

    output_obj = _json_dict(row["output_json"]) or {}
    expected_output_keys = {
        "decision", "candidate_id", "confidence", "confidence_label", "reason_codes",
        "explanation", "needs_human_review",
    }
    if set(output_obj) != expected_output_keys:
        reasons.append("output_keys_mismatch")
    expected_confidence = 0.0 if expected_review else 1.0
    expected_confidence_label = "none" if expected_review else "high"
    if output_obj.get("decision") != decision:
        reasons.append("output_decision_mismatch")
    if output_obj.get("candidate_id") != "":
        reasons.append("output_candidate_id_not_exact_blank")
    output_review = output_obj.get("needs_human_review")
    if not isinstance(output_review, bool) or output_review != expected_review:
        reasons.append("output_review_flag_mismatch")
    if not isinstance(output_obj.get("confidence"), (int, float)) or isinstance(output_obj.get("confidence"), bool) or float(output_obj.get("confidence", -1)) != expected_confidence:
        reasons.append("output_confidence_mismatch")
    if output_obj.get("confidence_label") != expected_confidence_label:
        reasons.append("output_confidence_label_mismatch")
    if output_obj.get("reason_codes") != row_reason_codes:
        reasons.append("output_reason_codes_mismatch")
    if output_obj.get("explanation") != row["explanation"]:
        reasons.append("output_explanation_mismatch")
    if row["confidence"] != expected_confidence or row["confidence_label"] != expected_confidence_label:
        reasons.append("stored_confidence_mismatch")
    if not isinstance(row["output_json"], str) or row["output_json"] != json.dumps(output_obj, ensure_ascii=False, sort_keys=True):
        reasons.append("output_json_not_exact_producer_encoding")

    triage_input = input_obj.get("reported_ein_triage")
    if not isinstance(triage_input, dict):
        reasons.append("reported_ein_triage_input_missing")
        triage_input = {}
    if model == "rule:reported_ein_no_ai_review":
        usable_current_ein = usable_reported_ein(current_reported_ein)
        if not usable_current_ein or selected_ein != usable_current_ein:
            reasons.append("selected_ein_not_current_usable_reported_ein")
        if selected_ein and selected_ein not in raw_digits(str(row["explanation"] or "")):
            reasons.append("selected_ein_not_preserved_in_explanation")

        known_reasons = [
            "reported_ein_present", "reported_ein_known_but_name_disagrees",
            "ollama_skipped_nonconflicting_reported_ein",
        ]
        unknown_blank_reasons = [
            "reported_ein_present", "reported_ein_not_in_org_identity", "recipient_name_blank", "ollama_skipped",
        ]
        unknown_name_reasons = [
            "reported_ein_present", "reported_ein_not_in_org_identity", "recipient_name_present", "ollama_skipped",
        ]
        unhandled_reasons = ["reported_ein_present", "reported_ein_unhandled", "ollama_skipped"]
        input_recipient_name = input_signature.get("recipient_name") if isinstance(input_signature.get("recipient_name"), str) else None
        if row_reason_codes == known_reasons:
            if set(triage_input) != {"shortcut_reason", "identity_source"}:
                reasons.append("known_identity_triage_keys_mismatch")
            if triage_input.get("shortcut_reason") != "recipient_name_disagrees_with_reported_ein_identity":
                reasons.append("known_identity_shortcut_reason_mismatch")
            if triage_input.get("identity_source") != clean_text(row["current_best_identity_source"]):
                reasons.append("known_identity_source_mismatch")
            if selected_name != clean_text(row["current_best_identity_name"]) or not selected_name:
                reasons.append("known_identity_selected_name_mismatch")
            expected_explanation = (
                f"Reported recipient EIN {usable_current_ein} is known in org_identity as '{selected_name}', "
                "but the recipient name has weak agreement with that identity. Ollama was skipped because "
                "there was no strong first-pass contradiction flag; this should be reviewed manually."
            )
            if row["explanation"] != expected_explanation:
                reasons.append("known_identity_explanation_mismatch")
        elif row_reason_codes == unknown_blank_reasons or row_reason_codes == unknown_name_reasons:
            if set(triage_input) != {"shortcut_reason"} or triage_input.get("shortcut_reason") != "reported_ein_not_in_org_identity":
                reasons.append("unknown_identity_shortcut_input_mismatch")
            if row["current_best_identity_name"] not in {None, ""}:
                reasons.append("unknown_identity_now_has_current_identity")
            if selected_name != input_recipient_name:
                reasons.append("unknown_identity_selected_name_mismatch")
            if row_reason_codes == unknown_blank_reasons and input_recipient_name != "":
                reasons.append("unknown_blank_branch_recipient_not_blank")
            if row_reason_codes == unknown_name_reasons and not input_recipient_name:
                reasons.append("unknown_name_branch_recipient_blank")
            if row_reason_codes == unknown_blank_reasons:
                expected_explanation = (
                    f"The filing supplied recipient EIN {usable_current_ein}, but org_identity has no name for it and "
                    "the recipient name is blank. Ollama was skipped to avoid selecting unrelated same-address candidates; "
                    "this should be reviewed manually."
                )
            else:
                expected_explanation = (
                    f"The filing supplied recipient EIN {usable_current_ein}, but org_identity has no name for it. "
                    "Ollama was skipped because there was no strong reported-EIN contradiction; this should be reviewed manually."
                )
            if row["explanation"] != expected_explanation:
                reasons.append("unknown_identity_explanation_mismatch")
        elif row_reason_codes == unhandled_reasons:
            # This fallback exists defensively in the producer, but all known
            # shortcut return reasons are consumed by earlier branches.  There
            # is no independently reproducible legacy state for it, so do not
            # mutate such a row automatically.
            reasons.append("unhandled_branch_requires_manual_review")
        else:
            reasons.append("reported_ein_review_branch_not_exact")
    elif model == "rule:invalid_reported_ein_no_ai":
        expected_validity_reason = reported_ein_validity_reason(current_reported_ein)
        expected_invalid_reasons = ["reported_ein_invalid", expected_validity_reason, "ollama_skipped"]
        if selected_ein != "" or selected_candidate_id != "":
            reasons.append("invalid_ein_rule_has_candidate_or_ein")
        if expected_validity_reason == "ok":
            reasons.append("current_reported_ein_is_now_usable")
        if selected_name != input_signature.get("recipient_name") or not selected_name:
            reasons.append("invalid_ein_selected_name_not_exact_input_recipient")
        if set(triage_input) != {"shortcut_reason", "reported_ein_raw"}:
            reasons.append("invalid_ein_triage_keys_mismatch")
        if triage_input.get("reported_ein_raw") != current_reported_ein:
            reasons.append("invalid_ein_raw_input_mismatch")
        if triage_input.get("shortcut_reason") != expected_validity_reason:
            reasons.append("invalid_ein_shortcut_reason_mismatch")
        if row_reason_codes != expected_invalid_reasons:
            reasons.append("invalid_ein_reason_codes_mismatch")
        expected_explanation = (
            f"The filing-supplied recipient EIN value '{current_reported_ein}' is not a usable EIN "
            f"({expected_validity_reason}). It was not kept as a recipient EIN, and Ollama was skipped by policy."
        )
        if row["explanation"] != expected_explanation:
            reasons.append("invalid_ein_explanation_mismatch")

    current_candidates = list(
        conn.execute(
            f"SELECT candidate_id, ein, candidate_score FROM {CAND_TABLE} "
            "WHERE signature_hash=? ORDER BY candidate_rank",
            (signature_hash,),
        )
    )
    stored_candidate_hash = row["candidate_set_hash"] if isinstance(row["candidate_set_hash"], str) else ""
    prefix_lengths = range(1, len(current_candidates) + 1) if current_candidates else (0,)
    if not any(candidate_set_fingerprint(current_candidates[:prefix_len]) == stored_candidate_hash for prefix_len in prefix_lengths):
        reasons.append("candidate_set_hash_not_current_ordered_prefix")

    return reasons


def _iter_rule_nonselection_identity_repair_rows(conn: sqlite3.Connection) -> Iterator[sqlite3.Row]:
    applied_expr = (
        f"EXISTS (SELECT 1 FROM {APPLIED_TABLE} a WHERE a.signature_hash=d.signature_hash)"
        if table_exists(conn, APPLIED_TABLE)
        else "0"
    )
    yield from conn.execute(
        f"""
        SELECT d.*,
               s.signature_hash AS current_signature_hash,
               s.reported_ein AS current_reported_ein,
               s.recipient_name AS current_recipient_name,
               s.street AS current_street,
               s.city AS current_city,
               s.state AS current_state,
               s.zip5 AS current_zip5,
               s.grant_count AS current_grant_count,
               s.total_amount AS current_total_amount,
               s.first_pass_statuses_json AS current_first_pass_statuses_json,
               s.first_pass_warning_flags AS current_first_pass_warning_flags,
               s.ai_queue_status AS current_ai_queue_status,
               (
                 SELECT oi.display_name
                 FROM {ORG_IDENTITY_TABLE} oi
                 WHERE oi.ein=d.selected_ein
                   AND oi.display_name IS NOT NULL AND TRIM(oi.display_name) <> ''
                 ORDER BY
                   CASE
                     WHEN oi.source='returns_org_name' THEN 0
                     WHEN oi.source='bmf_name' THEN 1
                     WHEN oi.source='returns_dba_name' THEN 2
                     WHEN oi.source='bmf_sort_name' THEN 3
                     WHEN oi.source='bmf_ico' THEN 9
                     ELSE 5
                   END,
                   oi.source_rank ASC,
                   COALESCE(oi.tax_year,0) DESC,
                   oi.identity_id ASC
                 LIMIT 1
               ) AS current_best_identity_name,
               (
                 SELECT oi.source
                 FROM {ORG_IDENTITY_TABLE} oi
                 WHERE oi.ein=d.selected_ein
                   AND oi.display_name IS NOT NULL AND TRIM(oi.display_name) <> ''
                 ORDER BY
                   CASE
                     WHEN oi.source='returns_org_name' THEN 0
                     WHEN oi.source='bmf_name' THEN 1
                     WHEN oi.source='returns_dba_name' THEN 2
                     WHEN oi.source='bmf_sort_name' THEN 3
                     WHEN oi.source='bmf_ico' THEN 9
                     ELSE 5
                   END,
                   oi.source_rank ASC,
                   COALESCE(oi.tax_year,0) DESC,
                   oi.identity_id ASC
                 LIMIT 1
               ) AS current_best_identity_source,
               {applied_expr} AS has_applied_row
        FROM {DECISION_TABLE} d
        LEFT JOIN {SIG_TABLE} s ON s.signature_hash=d.signature_hash
        WHERE (d.decision IS NULL OR d.decision NOT IN ('SELECT_CANDIDATE', 'KEEP_REPORTED_EIN'))
          AND (
            COALESCE(TRIM(d.selected_candidate_id),'') <> ''
            OR COALESCE(TRIM(d.selected_ein),'') <> ''
            OR COALESCE(TRIM(d.selected_name),'') <> ''
          )
        ORDER BY d.signature_hash
        """
    )


def cmd_repair_rule_nonselect_identities(args: argparse.Namespace) -> None:
    """Audit and narrowly clear leaked identity columns from two legacy rule shapes."""
    main_path = str(Path(args.db).expanduser().resolve())
    work_arg = clean_text(getattr(args, "work_db", ""))
    work_path = str(
        Path(work_arg or GRANT_WORK_DB_PATH or default_grant_work_db_path(args.db)).expanduser().resolve()
    )
    if _same_file_path(main_path, work_path):
        raise RuntimeError("Refusing rule repair because --db and --work-db are the same file.")
    if not Path(main_path).is_file():
        raise FileNotFoundError(main_path)
    if not Path(work_path).is_file():
        raise FileNotFoundError(work_path)

    audit_path = Path(args.audit_csv).expanduser().resolve()
    _reject_database_output_path(audit_path, (main_path, work_path))
    temp_paths = _atomic_output_paths([audit_path], args.overwrite_audit)
    temp_path = temp_paths[audit_path]

    conn: Optional[sqlite3.Connection] = None
    audit_fh = None
    transaction_started = False
    database_committed = False
    output_published = False
    original_journal_modes: Optional[Dict[str, str]] = None
    journal_modes_restored = False
    counts: Counter = Counter()
    try:
        conn = _connect_migration_target(main_path, work_path, readonly=not args.apply)
        if not table_exists(conn, DECISION_TABLE):
            raise RuntimeError(f"Target database is missing {DECISION_TABLE}.")
        if not table_exists(conn, SIG_TABLE) or not table_exists(conn, CAND_TABLE) or not table_exists(conn, ORG_IDENTITY_TABLE):
            raise RuntimeError("Target work database is missing current signatures, candidates, or org identity rows.")
        _require_columns(conn, DECISION_TABLE, DECISION_COLUMNS)

        if args.apply:
            original_journal_modes = _prepare_migration_journal_modes(conn)
            conn.execute("BEGIN EXCLUSIVE")
        else:
            conn.execute("BEGIN")
        transaction_started = True

        audit_fh = temp_path.open("x", newline="", encoding="utf-8-sig")
        writer = csv.writer(audit_fh)
        writer.writerow(RULE_NONSELECTION_IDENTITY_REPAIR_AUDIT_COLUMNS)
        for row in _iter_rule_nonselection_identity_repair_rows(conn):
            counts["examined"] += 1
            reasons = _rule_nonselection_repair_assessment(conn, row)
            status = "eligible_known_legacy_bug" if not reasons else "refused_unexpected_shape"
            action = "clear_selected_identity" if not reasons else "leave_unchanged"
            counts["eligible" if not reasons else "refused"] += 1
            writer.writerow([
                status,
                ";".join(reasons),
                action,
                clean_text(row["current_reported_ein"]),
                clean_text(row["current_best_identity_name"]),
                int(row["has_applied_row"] or 0),
                *(row[column] for column in DECISION_COLUMNS),
            ])
        _flush_and_sync_output(audit_fh)
        audit_fh.close()
        audit_fh = None

        if counts["refused"]:
            conn.rollback()
            transaction_started = False
            if original_journal_modes is not None:
                _restore_migration_journal_modes(conn, original_journal_modes)
                journal_modes_restored = True
            _publish_staged_migration_outputs(temp_paths)
            output_published = True
            raise RuntimeError(
                f"Refusing rule repair: {counts['refused']:,} malformed non-selection decision(s) "
                f"did not match the verified legacy producer shape. No database rows changed; inspect {audit_path}."
            )

        if args.apply:
            update = conn.execute(
                f"""
                UPDATE {DECISION_TABLE}
                SET selected_candidate_id='', selected_ein='', selected_name=''
                WHERE auto_accept=0
                  AND (
                    (model='rule:reported_ein_no_ai_review' AND decision='HUMAN_REVIEW')
                    OR
                    (model='rule:invalid_reported_ein_no_ai' AND decision IN ('HUMAN_REVIEW','NO_MATCH'))
                  )
                  AND (
                    COALESCE(TRIM(selected_candidate_id),'') <> ''
                    OR COALESCE(TRIM(selected_ein),'') <> ''
                    OR COALESCE(TRIM(selected_name),'') <> ''
                  )
                """
            )
            if int(update.rowcount) != counts["eligible"]:
                raise RuntimeError(
                    f"Rule repair changed {int(update.rowcount):,} rows but audited {counts['eligible']:,}; rolling back."
                )
            _commit_migration_transaction(conn)
            transaction_started = False
            database_committed = True
            counts["written"] = int(update.rowcount)
        else:
            conn.rollback()
            transaction_started = False

        if original_journal_modes is not None:
            _restore_migration_journal_modes(conn, original_journal_modes)
            journal_modes_restored = True
        _publish_staged_migration_outputs(temp_paths)
        output_published = True
    except Exception as exc:
        if conn is not None and transaction_started:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        if conn is not None and original_journal_modes is not None and not journal_modes_restored:
            try:
                _restore_migration_journal_modes(conn, original_journal_modes)
                journal_modes_restored = True
            except Exception as restore_exc:
                if database_committed:
                    raise RuntimeError(
                        f"DATABASE COMMITTED, but journal restoration failed: {restore_exc}; "
                        + _staged_recovery_message(temp_paths)
                    ) from exc
                raise
        if database_committed and not output_published:
            raise RuntimeError(
                "DATABASE COMMITTED, but the repair audit could not be published; "
                + _staged_recovery_message(temp_paths)
            ) from exc
        raise
    finally:
        if audit_fh is not None:
            audit_fh.close()
        if not output_published and not database_committed:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
        if conn is not None:
            conn.close()

    mode = "APPLIED" if args.apply else "DRY RUN"
    print(
        f"Rule non-selection identity repair {mode}: examined={counts['examined']:,}; "
        f"eligible={counts['eligible']:,}; written={counts['written']:,}",
        flush=True,
    )
    print(f"Audit CSV: {audit_path}", flush=True)



# ---------------------------------------------------------------------------
# Ollama test / diagnostics
# ---------------------------------------------------------------------------


def cmd_test_ollama(args: argparse.Namespace) -> None:
    """Send one tiny structured adjudication request to Ollama and print diagnostics."""
    input_obj = {
        "task": "Choose the correct nonprofit EIN for this test grant recipient.",
        "rules": [
            "Choose only from provided candidates.",
            "Return JSON only.",
            "This is an exact core-name, exact address, exact ZIP test. Missing reported_ein is expected and must not make the answer ambiguous.",
            "The correct behavior is SELECT_CANDIDATE with candidate_id C1, high confidence, and needs_human_review=false.",
        ],
        "grant_recipient_signature": {
            "signature_hash": "SIG_TEST",
            "reported_ein": "",
            "name": "OREGON FOOD BANK",
            "name_norm": "OREGON FOOD BANK",
            "street": "7900 NE 33RD DR",
            "street_norm": "7900 NE 33RD DR",
            "city": "PORTLAND",
            "state": "OR",
            "zip5": "97211",
            "country": "US",
            "grant_count": 1,
            "total_amount": 1000,
            "sample_purpose": "GENERAL SUPPORT",
            "sample_grantor_ein": "000000000",
            "sample_grantor_name": "TEST GRANTOR",
        },
        "first_pass": {
            "statuses": {"unresolved": 1},
            "methods": {"none": 1},
            "warning_flags": "",
            "min_confidence": 0,
            "max_confidence": 0,
            "avg_confidence": 0,
        },
        "candidates": [
            {
                "candidate_id": "C1",
                "ein": "930782152",
                "name": "OREGON FOOD BANK INC",
                "source": "test",
                "street": "7900 NE 33RD DR",
                "city": "PORTLAND",
                "state": "OR",
                "zip5": "97211",
                "name_score": 1.0,
                "address_score": 1.0,
                "zip_match": True,
                "city_state_match": True,
                "state_match": True,
                "exact_name": True,
                "exact_address": True,
                "reported_ein_match": False,
                "candidate_score": 99.0,
                "candidate_reason": "test exact name/address/zip candidate",
            }
        ],
    }
    print(f"Testing Ollama endpoint: {args.ollama_url}", flush=True)
    print(f"Model: {args.model}; format mode: {args.format_mode}; think={bool(args.think)}; timeout: {args.timeout}s", flush=True)
    started = time.time()
    output = call_ollama(
        input_obj,
        model=args.model,
        url=args.ollama_url,
        timeout=args.timeout,
        num_ctx=args.num_ctx,
        num_predict=args.num_predict,
        format_mode=args.format_mode,
        debug_raw_path=args.debug_raw_out,
        think=args.think,
    )
    elapsed = time.time() - started
    print(f"Ollama call succeeded in {elapsed:,.2f} seconds.", flush=True)
    print(json.dumps(output, indent=2, ensure_ascii=False), flush=True)


# ---------------------------------------------------------------------------
# Incremental reported-EIN repair/backfill commands
# ---------------------------------------------------------------------------


def cmd_backfill_ein_names(args: argparse.Namespace) -> None:
    """Fill blank selected/resolved names from org_identity without rebuilding prior stages."""
    conn = connect(args.db, readonly=False, exclusive=True)
    if not table_exists(conn, ORG_IDENTITY_TABLE):
        raise RuntimeError(f"Missing {ORG_IDENTITY_TABLE}. Run build-identity first.")
    if not table_exists(conn, RESOLVED_TABLE):
        raise RuntimeError(f"Missing {RESOLVED_TABLE}. Run resolve_grant_recipients first.")
    n_id = create_best_identity_name_temp(conn)
    print(f"Prepared best-name lookup for {n_id:,} EINs from org_identity.", flush=True)

    updates: List[Tuple[str, int]] = []
    resolved_count = int(conn.execute(
        f"""
        SELECT COUNT(*) AS n
        FROM {RESOLVED_TABLE} rr
        JOIN tmp_best_identity_name b ON b.ein = rr.resolved_ein
        WHERE rr.resolved_ein IS NOT NULL AND TRIM(rr.resolved_ein) <> ''
          AND (rr.resolved_org_name IS NULL OR TRIM(rr.resolved_org_name) = '')
        """
    ).fetchone()["n"])
    updates.append((f"{RESOLVED_TABLE}.resolved_org_name", resolved_count))

    decision_count = 0
    if table_exists(conn, DECISION_TABLE):
        decision_count = int(conn.execute(
            f"""
            SELECT COUNT(*) AS n
            FROM {DECISION_TABLE} d
            JOIN tmp_best_identity_name b ON b.ein = d.selected_ein
            WHERE d.selected_ein IS NOT NULL AND TRIM(d.selected_ein) <> ''
              AND (d.selected_name IS NULL OR TRIM(d.selected_name) = '')
            """
        ).fetchone()["n"])
        updates.append((f"{DECISION_TABLE}.selected_name", decision_count))

    applied_count = 0
    if table_exists(conn, APPLIED_TABLE):
        applied_count = int(conn.execute(
            f"""
            SELECT COUNT(*) AS n
            FROM {APPLIED_TABLE} a
            JOIN tmp_best_identity_name b ON b.ein = a.selected_ein
            WHERE a.selected_ein IS NOT NULL AND TRIM(a.selected_ein) <> ''
              AND (a.selected_name IS NULL OR TRIM(a.selected_name) = '')
            """
        ).fetchone()["n"])
        updates.append((f"{APPLIED_TABLE}.selected_name", applied_count))

    print("Rows eligible for name backfill:", flush=True)
    for label, count in updates:
        print(f"  {label}: {count:,}", flush=True)
    if args.dry_run:
        print("Dry run only; no rows updated.", flush=True)
        return

    # Keep the revision change in the same transaction as all backfill writes.
    # Even a no-row run refreshes the visible final view when the applied table
    # exists, so every non-dry publication invalidates the prior snapshot first.
    rotate_risk_source_revision(conn)

    if resolved_count:
        conn.execute(
            f"""
            UPDATE {RESOLVED_TABLE}
            SET resolved_org_name = (
              SELECT b.display_name FROM tmp_best_identity_name b WHERE b.ein = {RESOLVED_TABLE}.resolved_ein
            )
            WHERE resolved_ein IS NOT NULL AND TRIM(resolved_ein) <> ''
              AND (resolved_org_name IS NULL OR TRIM(resolved_org_name) = '')
              AND EXISTS (SELECT 1 FROM tmp_best_identity_name b WHERE b.ein = {RESOLVED_TABLE}.resolved_ein)
            """
        )
    if decision_count:
        conn.execute(
            f"""
            UPDATE {DECISION_TABLE}
            SET selected_name = (
              SELECT b.display_name FROM tmp_best_identity_name b WHERE b.ein = {DECISION_TABLE}.selected_ein
            )
            WHERE selected_ein IS NOT NULL AND TRIM(selected_ein) <> ''
              AND (selected_name IS NULL OR TRIM(selected_name) = '')
              AND EXISTS (SELECT 1 FROM tmp_best_identity_name b WHERE b.ein = {DECISION_TABLE}.selected_ein)
            """
        )
    if applied_count:
        conn.execute(
            f"""
            UPDATE {APPLIED_TABLE}
            SET selected_name = (
              SELECT b.display_name FROM tmp_best_identity_name b WHERE b.ein = {APPLIED_TABLE}.selected_ein
            )
            WHERE selected_ein IS NOT NULL AND TRIM(selected_ein) <> ''
              AND (selected_name IS NULL OR TRIM(selected_name) = '')
              AND EXISTS (SELECT 1 FROM tmp_best_identity_name b WHERE b.ein = {APPLIED_TABLE}.selected_ein)
            """
        )
    if table_exists(conn, APPLIED_TABLE):
        refresh_final_view(conn)
    conn.commit()
    print("Name backfill complete.", flush=True)


def iter_signatures_for_reported_ein_shortcuts(conn: sqlite3.Connection, args: argparse.Namespace) -> Iterator[sqlite3.Row]:
    clauses = ["s.reported_ein IS NOT NULL", "TRIM(s.reported_ein) <> ''"]
    params: List[Any] = []
    if not args.regenerate and table_exists(conn, DECISION_TABLE):
        clauses.append(f"NOT EXISTS (SELECT 1 FROM {DECISION_TABLE} d WHERE d.signature_hash = s.signature_hash)")
    if getattr(args, "signature_hash", None):
        clauses.append("s.signature_hash=?")
        params.append(clean_text(args.signature_hash))
    if getattr(args, "reported_ein", None):
        reported_ein = usable_reported_ein(args.reported_ein)
        if not reported_ein:
            raise RuntimeError(f"--reported-ein is not a usable EIN: {args.reported_ein}")
        clauses.append("s.reported_ein=?")
        params.append(reported_ein)
    if args.state:
        clauses.append("s.state=?")
        params.append(args.state.upper())
    if args.min_total_amount is not None:
        clauses.append("s.total_amount >= ?")
        params.append(args.min_total_amount)
    if args.queue_status:
        clauses.append("s.ai_queue_status=?")
        params.append(args.queue_status)
    where = "WHERE " + " AND ".join(clauses)
    limit = f"LIMIT {int(args.limit)}" if args.limit else ""
    sql = f"""
    SELECT s.*
    FROM {SIG_TABLE} s
    {where}
    ORDER BY s.total_amount DESC, s.grant_count DESC
    {limit}
    """
    yield from conn.execute(sql, params)




def _sqlite_row_get(row: Any, key: str, default: Any = "") -> Any:
    """Safely fetch a field from sqlite.Row/dict-like objects."""
    try:
        if row is None:
            return default
        if hasattr(row, "keys") and key not in row.keys():
            return default
        v = row[key]
        return default if v is None else v
    except Exception:
        return default


def _candidate_by_candidate_id(candidates: Sequence[sqlite3.Row], candidate_id: str) -> Optional[sqlite3.Row]:
    cid = clean_text(candidate_id)
    if not cid:
        return None
    for c in candidates:
        if clean_text(_sqlite_row_get(c, "candidate_id")) == cid:
            return c
    return None


REPORTED_EIN_SHORTCUT_AUDIT_HEADERS = [
    # Decision summary
    "signature_hash", "shortcut_reason", "decision", "selected_candidate_id", "selected_ein", "selected_name",
    "confidence", "confidence_label", "auto_accept", "validation_status", "validation_error", "needs_human_review",
    # Raw/signature recipient evidence
    "reported_ein", "reported_ein_validity", "nonadjudicable_reason", "recipient_name", "recipient_name_norm", "recipient_street", "recipient_street_norm",
    "recipient_city", "recipient_state", "recipient_zip5", "recipient_country",
    "grant_count", "total_amount", "sample_purpose", "sample_grantor_ein", "sample_grantor_name",
    # First-pass deterministic evidence
    "first_pass_statuses_json", "first_pass_methods_json", "first_pass_warning_flags",
    "first_pass_min_confidence", "first_pass_avg_confidence", "first_pass_max_confidence", "queued_reason",
    "signature_candidate_count", "ai_queue_status", "loaded_candidate_count",
    # org_identity shortcut evidence
    "identity_id", "identity_source", "identity_source_detail", "identity_display_name", "identity_name_score",
    "identity_street", "identity_city", "identity_state", "identity_zip5",
    # Matching generated-candidate evidence, if there was a candidate row for the reported EIN
    "selected_candidate_rank", "selected_candidate_name", "selected_candidate_source", "selected_candidate_source_rank",
    "selected_candidate_score", "selected_candidate_reason", "selected_name_score", "selected_address_score",
    "selected_exact_name", "selected_exact_address", "selected_reported_ein_match", "selected_zip_match",
    "selected_city_state_match", "selected_state_match", "selected_candidate_street", "selected_candidate_city",
    "selected_candidate_state", "selected_candidate_zip5",
    # Explanation / raw JSON
    "reason_codes_json", "explanation", "input_json", "output_json",
]


def reported_ein_shortcut_audit_row(
    sig: sqlite3.Row,
    decision_row: Tuple[Any, ...],
    candidates: Sequence[sqlite3.Row],
    shortcut_reason: str,
) -> List[Any]:
    """Build a wide CSV audit row for a created reported-EIN shortcut decision.

    This row is intentionally redundant so the shortcut output can be reviewed
    in Excel without opening embedded JSON. Full, non-dry-run execution still
    stores the compact decision row in grant_recipient_ai_decision.
    """
    input_json = decision_row[17] if len(decision_row) > 17 else ""
    output_json = decision_row[18] if len(decision_row) > 18 else ""
    try:
        input_obj = json.loads(input_json or "{}")
    except Exception:
        input_obj = {}
    selected_identity = input_obj.get("selected_identity") if isinstance(input_obj, dict) else {}
    if not isinstance(selected_identity, dict):
        selected_identity = {}

    selected_cand = _candidate_by_candidate_id(candidates, clean_text(decision_row[2]))

    def sigv(key: str, default: Any = "") -> Any:
        return _sqlite_row_get(sig, key, default)

    def candv(key: str, default: Any = "") -> Any:
        return _sqlite_row_get(selected_cand, key, default)

    return [
        # Decision summary
        decision_row[0], shortcut_reason, decision_row[1], decision_row[2], decision_row[3], decision_row[4],
        decision_row[5], decision_row[6], decision_row[10], decision_row[11], decision_row[12], decision_row[9],
        # Raw/signature recipient evidence
        sigv("reported_ein"), reported_ein_validity_reason(sigv("reported_ein")), recipient_name_nonadjudicable_reason(sigv("recipient_name")), sigv("recipient_name"), sigv("recipient_name_norm"), sigv("street"), sigv("street_norm"),
        sigv("city"), sigv("state"), sigv("zip5"), sigv("country"), sigv("grant_count"), sigv("total_amount"),
        sigv("sample_purpose"), sigv("sample_grantor_ein"), sigv("sample_grantor_name"),
        # First-pass deterministic evidence
        sigv("first_pass_statuses_json"), sigv("first_pass_methods_json"), sigv("first_pass_warning_flags"),
        sigv("first_pass_min_confidence"), sigv("first_pass_avg_confidence"), sigv("first_pass_max_confidence"),
        sigv("queued_reason"), sigv("candidate_count"), sigv("ai_queue_status"), len(candidates),
        # org_identity shortcut evidence
        selected_identity.get("identity_id", ""), selected_identity.get("source", ""),
        selected_identity.get("source_detail", ""), selected_identity.get("display_name", ""),
        selected_identity.get("name_score", ""), selected_identity.get("street", ""),
        selected_identity.get("city", ""), selected_identity.get("state", ""), selected_identity.get("zip5", ""),
        # Matching generated-candidate evidence
        candv("candidate_rank"), candv("candidate_name"), candv("source"), candv("source_rank"),
        candv("candidate_score"), candv("candidate_reason"), candv("name_score"), candv("address_score"),
        candv("exact_name"), candv("exact_address"), candv("reported_ein_match"), candv("zip_match"),
        candv("city_state_match"), candv("state_match"), candv("street"), candv("city"), candv("state"), candv("zip5"),
        # Explanation / raw JSON
        decision_row[7], decision_row[8], input_json, output_json,
    ]


def reported_ein_skip_audit_row(
    sig: sqlite3.Row,
    candidates: Sequence[sqlite3.Row],
    skip_reason: str,
) -> List[Any]:
    """Build a wide CSV audit row for reported-EIN triage skips.

    The normal reported-ein triage dry-run CSV only contains created decisions.
    For diagnostics, this row keeps the same header shape but records a SKIP
    row with the reason and signature evidence so skipped buckets can be
    inspected without changing the database.
    """
    values = {h: "" for h in REPORTED_EIN_SHORTCUT_AUDIT_HEADERS}

    def sigv(key: str, default: Any = "") -> Any:
        return _sqlite_row_get(sig, key, default)

    recip_name = clean_text(sigv("recipient_name"))
    values.update({
        "signature_hash": sigv("signature_hash"),
        "shortcut_reason": skip_reason,
        "decision": "SKIP",
        "validation_status": "skipped",
        "validation_error": skip_reason,
        "reported_ein": sigv("reported_ein"),
        "reported_ein_validity": reported_ein_validity_reason(sigv("reported_ein")),
        "nonadjudicable_reason": recipient_name_nonadjudicable_reason(recip_name),
        "recipient_name": recip_name,
        "recipient_name_norm": sigv("recipient_name_norm"),
        "recipient_street": sigv("street"),
        "recipient_street_norm": sigv("street_norm"),
        "recipient_city": sigv("city"),
        "recipient_state": sigv("state"),
        "recipient_zip5": sigv("zip5"),
        "recipient_country": sigv("country"),
        "grant_count": sigv("grant_count"),
        "total_amount": sigv("total_amount"),
        "sample_purpose": sigv("sample_purpose"),
        "sample_grantor_ein": sigv("sample_grantor_ein"),
        "sample_grantor_name": sigv("sample_grantor_name"),
        "first_pass_statuses_json": sigv("first_pass_statuses_json"),
        "first_pass_methods_json": sigv("first_pass_methods_json"),
        "first_pass_warning_flags": sigv("first_pass_warning_flags"),
        "first_pass_min_confidence": sigv("first_pass_min_confidence"),
        "first_pass_avg_confidence": sigv("first_pass_avg_confidence"),
        "first_pass_max_confidence": sigv("first_pass_max_confidence"),
        "queued_reason": sigv("queued_reason"),
        "signature_candidate_count": sigv("candidate_count"),
        "ai_queue_status": sigv("ai_queue_status"),
        "loaded_candidate_count": len(candidates),
        "explanation": f"Reported-EIN triage did not create a decision: {skip_reason}",
    })
    return [values.get(h, "") for h in REPORTED_EIN_SHORTCUT_AUDIT_HEADERS]


def cmd_reported_ein_shortcuts(args: argparse.Namespace) -> None:
    """Create auto-accepted KEEP_REPORTED_EIN decisions from org_identity, no Ollama calls."""
    conn = connect(args.db, readonly=False, exclusive=True)
    if not table_exists(conn, SIG_TABLE):
        raise RuntimeError(f"Missing {SIG_TABLE}. Run build-signatures first.")
    if not table_exists(conn, ORG_IDENTITY_TABLE):
        raise RuntimeError(f"Missing {ORG_IDENTITY_TABLE}. Run build-identity first.")
    create_decision_schema(conn, full_refresh=False)

    out_fh = None
    writer = None
    if args.dry_run:
        out_path = Path(args.csv_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_fh = out_path.open("w", newline="", encoding="utf-8-sig")
        writer = csv.writer(out_fh)
        writer.writerow(REPORTED_EIN_SHORTCUT_AUDIT_HEADERS)
        print(f"Dry run enabled; writing reported-EIN shortcut CSV to {out_path}", flush=True)

    processed = 0
    created = 0
    skips = Counter()
    started = time.time()
    try:
        for sig in iter_signatures_for_reported_ein_shortcuts(conn, args):
            cands = candidates_for_signature(conn, sig["signature_hash"], args.max_candidates) if table_exists(conn, CAND_TABLE) else []
            row, reason = reported_ein_shortcut_decision_row(
                conn,
                sig,
                cands,
                min_name_score=args.min_name_score,
                allow_contradictions=args.allow_contradictions,
            )
            processed += 1
            if row is None:
                skips[reason] += 1
            else:
                created += 1
                if writer is not None:
                    writer.writerow(reported_ein_shortcut_audit_row(sig, row, cands, reason))
                    if created % args.flush_every == 0:
                        out_fh.flush()
                else:
                    insert_decision(conn, row)
                    if created % args.commit_every == 0:
                        conn.commit()
            if processed % args.progress_every == 0:
                elapsed = max(1.0, time.time() - started)
                print(f"Reported-EIN shortcuts scanned {processed:,}; created {created:,}; {processed/elapsed:,.0f}/sec", flush=True)
        if writer is None:
            conn.commit()
    finally:
        if out_fh is not None:
            out_fh.flush()
            out_fh.close()
    print(f"Reported-EIN shortcut complete: scanned {processed:,}; created {created:,}", flush=True)
    if skips:
        print("Skipped reasons:", flush=True)
        for k, v in skips.most_common():
            print(f"  {k}: {v:,}", flush=True)


def cmd_reported_ein_triage(args: argparse.Namespace) -> None:
    """Triage all reported-EIN signatures without Ollama.

    This is broader than reported-ein-shortcuts. It can:
      * auto-keep known reported EINs from org_identity;
      * auto-keep unverified filing-supplied EINs with real recipient names;
      * create HUMAN_REVIEW no-AI decisions for reported-EIN cases that should
        not be casually second-guessed by the model;
      * leave strong contradiction cases untouched so adjudicate/export can send
        them to Ollama if desired.
    """
    conn = connect(args.db, readonly=False, exclusive=True)
    if not table_exists(conn, SIG_TABLE):
        raise RuntimeError(f"Missing {SIG_TABLE}. Run build-signatures first.")
    # org_identity is needed for known-EIN triage, but unverified reported-EIN
    # triage can still run if org_identity exists but lacks the specific EIN.
    if not table_exists(conn, ORG_IDENTITY_TABLE):
        raise RuntimeError(f"Missing {ORG_IDENTITY_TABLE}. Run build-identity first.")
    create_decision_schema(conn, full_refresh=False)

    out_fh = None
    writer = None
    if args.dry_run:
        out_path = Path(args.csv_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_fh = out_path.open("w", newline="", encoding="utf-8-sig")
        writer = csv.writer(out_fh)
        writer.writerow(REPORTED_EIN_SHORTCUT_AUDIT_HEADERS)
        print(f"Dry run enabled; writing reported-EIN triage CSV to {out_path}", flush=True)

    processed = 0
    created = 0
    skips = Counter()
    by_decision = Counter()
    started = time.time()
    try:
        for sig in iter_signatures_for_reported_ein_shortcuts(conn, args):
            cands = candidates_for_signature(conn, sig["signature_hash"], args.max_candidates) if table_exists(conn, CAND_TABLE) else []
            row, reason = reported_ein_triage_decision_row(
                conn,
                sig,
                cands,
                min_name_score=args.min_name_score,
                allow_contradictions=args.allow_contradictions,
                unverified_action=args.unverified_action,
                unsafe_action=args.unsafe_action,
                unverified_confidence=args.unverified_confidence,
                invalid_ein_action=args.invalid_ein_action,
                placeholder_action=args.placeholder_action,
            )
            processed += 1
            if row is None:
                skips[reason] += 1
                if writer is not None and getattr(args, "include_skips_in_dry_run", False):
                    writer.writerow(reported_ein_skip_audit_row(sig, cands, reason))
                    if processed % args.flush_every == 0:
                        out_fh.flush()
            else:
                created += 1
                by_decision[row[1]] += 1
                if writer is not None:
                    writer.writerow(reported_ein_shortcut_audit_row(sig, row, cands, reason))
                    if created % args.flush_every == 0:
                        out_fh.flush()
                else:
                    insert_decision(conn, row)
                    if created % args.commit_every == 0:
                        conn.commit()
            if processed % args.progress_every == 0:
                elapsed = max(1.0, time.time() - started)
                print(f"Reported-EIN triage scanned {processed:,}; created {created:,}; {processed/elapsed:,.0f}/sec", flush=True)
        if writer is None:
            conn.commit()
    finally:
        if out_fh is not None:
            out_fh.flush()
            out_fh.close()
    print(f"Reported-EIN triage complete: scanned {processed:,}; created {created:,}", flush=True)
    if by_decision:
        print("Created decision types:", flush=True)
        for k, v in by_decision.most_common():
            print(f"  {k}: {v:,}", flush=True)
    if skips:
        print("Skipped reasons:", flush=True)
        for k, v in skips.most_common():
            print(f"  {k}: {v:,}", flush=True)


# ---------------------------------------------------------------------------
# Nonadjudicable recipient cleanup
# ---------------------------------------------------------------------------

NONADJ_AUDIT_HEADERS = [
    "signature_hash", "action", "nonadjudicable_reason", "decision", "confidence",
    "auto_accept", "validation_status", "recipient_name", "reported_ein",
    "city", "state", "zip5", "grant_count", "total_amount", "sample_purpose",
    "first_pass_statuses_json", "first_pass_warning_flags", "candidate_count",
]


def nonadjudicable_audit_row(sig: sqlite3.Row, action: str, reason: str, row: Optional[Tuple[Any, ...]] = None) -> List[Any]:
    return [
        sig["signature_hash"],
        action,
        reason,
        row[1] if row else "",
        row[5] if row else "",
        row[10] if row else "",
        row[11] if row else "",
        clean_text(sig["recipient_name"] if "recipient_name" in sig.keys() else ""),
        clean_text(sig["reported_ein"] if "reported_ein" in sig.keys() else ""),
        clean_text(sig["city"] if "city" in sig.keys() else ""),
        clean_text(sig["state"] if "state" in sig.keys() else ""),
        clean_text(sig["zip5"] if "zip5" in sig.keys() else ""),
        int(sig["grant_count"] or 0),
        _fnum(sig["total_amount"]),
        clean_text(sig["sample_purpose"] if "sample_purpose" in sig.keys() else ""),
        clean_text(sig["first_pass_statuses_json"] if "first_pass_statuses_json" in sig.keys() else ""),
        clean_text(sig["first_pass_warning_flags"] if "first_pass_warning_flags" in sig.keys() else ""),
        int(sig["candidate_count"] or 0) if "candidate_count" in sig.keys() else 0,
    ]


def iter_nonadjudicable_signatures(conn: sqlite3.Connection, args: argparse.Namespace) -> Iterator[sqlite3.Row]:
    clauses = [f"EXISTS (SELECT 1 FROM {CAND_TABLE} c WHERE c.signature_hash = s.signature_hash)"]
    params: List[Any] = []
    if not args.regenerate and table_exists(conn, DECISION_TABLE):
        clauses.append(f"NOT EXISTS (SELECT 1 FROM {DECISION_TABLE} d WHERE d.signature_hash = s.signature_hash)")
    if args.state:
        clauses.append("s.state=?")
        params.append(args.state.upper())
    if args.min_total_amount is not None:
        clauses.append("s.total_amount >= ?")
        params.append(float(args.min_total_amount))
    if args.queue_status:
        clauses.append("s.ai_queue_status=?")
        params.append(args.queue_status)
    where = "WHERE " + " AND ".join(clauses)
    limit = f"LIMIT {int(args.limit)}" if args.limit else ""
    sql = f"""
    SELECT s.*
    FROM {SIG_TABLE} s
    {where}
    ORDER BY s.total_amount DESC, s.grant_count DESC, s.signature_hash
    {limit}
    """
    yield from conn.execute(sql, params)


def cmd_nonadjudicable_recipient_triage(args: argparse.Namespace) -> None:
    """Create no-AI decisions for attachment/list/placeholder recipient signatures.

    These records are not good AI adjudication targets because the grant row does not
    identify one specific recipient organization.  The default decision is NO_MATCH
    with auto_accept=0, which removes the signature from the Ollama queue but does
    not add a resolved EIN.
    """
    conn = connect(args.db, readonly=False, exclusive=True)
    if not table_exists(conn, SIG_TABLE):
        raise RuntimeError(f"Missing {SIG_TABLE}. Run build-signatures first.")
    if not table_exists(conn, CAND_TABLE):
        raise RuntimeError(f"Missing {CAND_TABLE}. Run generate-candidates first.")
    create_decision_schema(conn, full_refresh=False)

    out_fh = None
    writer = None
    if args.dry_run:
        out_path = Path(args.csv_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_fh = out_path.open("w", newline="", encoding="utf-8-sig")
        writer = csv.writer(out_fh)
        writer.writerow(NONADJ_AUDIT_HEADERS)
        print(f"Dry run enabled; writing nonadjudicable-recipient CSV to {out_path}", flush=True)

    processed = created = skipped = batch = 0
    reason_counts: Counter = Counter()
    skipped_reasons: Counter = Counter()
    started = time.time()
    try:
        for sig in iter_nonadjudicable_signatures(conn, args):
            processed += 1
            recip_name = clean_text(sig["recipient_name"] if "recipient_name" in sig.keys() else "")
            reason = recipient_name_nonadjudicable_reason(recip_name)
            if not reason:
                skipped += 1
                skipped_reasons["recipient_specific_or_not_placeholder"] += 1
                continue
            if reason == "blank_recipient_name" and not args.include_blank_recipient_name:
                skipped += 1
                skipped_reasons["blank_recipient_name_excluded"] += 1
                continue
            cands = candidates_for_signature(conn, sig["signature_hash"], args.max_candidates)
            row, _shortcut_reason = nonadjudicable_recipient_decision_row(
                sig,
                cands,
                reason=reason,
                action=args.action,
            )
            if row is None:
                skipped += 1
                skipped_reasons[f"action_{args.action}_returned_no_decision"] += 1
                continue
            created += 1
            reason_counts[reason] += 1
            if writer is not None:
                writer.writerow(nonadjudicable_audit_row(sig, "create", reason, row))
                if created % args.flush_every == 0:
                    out_fh.flush()
            else:
                insert_decision(conn, row)
                batch += 1
                if batch >= args.commit_every:
                    conn.commit(); batch = 0
            if args.progress_every and processed % args.progress_every == 0:
                elapsed = max(1.0, time.time() - started)
                print(f"Nonadjudicable triage scanned {processed:,}; created {created:,}; skipped {skipped:,}; {processed/elapsed:,.0f}/sec", flush=True)
        if writer is None:
            conn.commit()
    finally:
        if out_fh is not None:
            out_fh.flush(); out_fh.close()
    print(f"Nonadjudicable-recipient triage complete: scanned {processed:,}; created {created:,}; skipped {skipped:,}", flush=True)
    if reason_counts:
        print("Created by reason:", flush=True)
        for k, v in reason_counts.most_common():
            print(f"  {k}: {v:,}", flush=True)
    if skipped_reasons:
        print("Skipped reasons:", flush=True)
        for k, v in skipped_reasons.most_common(25):
            print(f"  {k}: {v:,}", flush=True)

# ---------------------------------------------------------------------------
# Candidate rule diagnostics and rule-based decisions
# ---------------------------------------------------------------------------

CANDIDATE_RULES_DEFAULT = "exact_name_zip,exact_name_city_state,exact_address_zip_good_name"
CANDIDATE_RULES_LARGE_SAFE_REMAINING = {
    "same_ein_exact_name_geo",
    "same_ein_high_name_geo",
    "clear_top_exact_name_geo",
    "clear_top_high_name_geo",
}
# v1.24: next set of deterministic rules for the remaining same-EIN weak-name
# bucket. These intentionally require strong address/geography evidence plus
# at least moderate name similarity, and they only apply when the best-candidate
# row is the only candidate/EIN for the signature unless the user explicitly
# changes thresholds.
CANDIDATE_RULES_ADDRESS_NAME_REMAINING = {
    "same_ein_exact_address_zip_moderate_name",
    "same_ein_exact_address_city_state_moderate_name",
    "same_ein_high_address_geo_high_name",
}
CANDIDATE_RULES_EXACT_NAME_NO_GEO = {
    "distinctive_exact_name_no_geo",
}
CANDIDATE_RULE_ALIASES = {
    "large_safe_remaining": CANDIDATE_RULES_LARGE_SAFE_REMAINING,
    "remaining_large_safe": CANDIDATE_RULES_LARGE_SAFE_REMAINING,
    "address_name_remaining": CANDIDATE_RULES_ADDRESS_NAME_REMAINING,
    "remaining_address_name": CANDIDATE_RULES_ADDRESS_NAME_REMAINING,
    "exact_name_no_geo_distinctive": CANDIDATE_RULES_EXACT_NAME_NO_GEO,
    "distinctive_exact_name_no_geo_safe": CANDIDATE_RULES_EXACT_NAME_NO_GEO,
}
GUIDED_IMPORT_RULE_PHASES = (
    {
        "exact_name_zip",
        "exact_name_city_state",
        "exact_address_zip_good_name",
        "single_candidate_high_score",
        "exact_name_state_only",
        *CANDIDATE_RULES_LARGE_SAFE_REMAINING,
    },
    CANDIDATE_RULES_ADDRESS_NAME_REMAINING,
    CANDIDATE_RULES_EXACT_NAME_NO_GEO,
)
CANDIDATE_RULES_ALL = {
    "reported_ein_candidate",
    "single_candidate_high_score",
    "exact_address_zip_good_name",
    "exact_name_zip",
    "exact_name_city_state",
    "exact_name_state_only",
    "all_candidates_same_ein_high_score",
    "all_candidates_same_ein_strong_evidence",
    "same_ein_exact_name_geo",
    "same_ein_high_name_geo",
    "clear_top_exact_name_geo",
    "clear_top_high_name_geo",
    "exact_address_high_name_clear",
    "same_ein_exact_address_zip_moderate_name",
    "same_ein_exact_address_city_state_moderate_name",
    "same_ein_high_address_geo_high_name",
    "same_ein_zip_city_state_high_name",
    "distinctive_exact_name_no_geo",
    "clear_best_candidate",
}


def _fnum(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except Exception:
        return default


def _i01(value: Any) -> int:
    try:
        return 1 if int(value or 0) != 0 else 0
    except Exception:
        return 0


def parse_rule_list(text_value: str) -> set:
    rules = set()
    unknown = set()
    for token in (text_value or "").split(","):
        t = token.strip()
        if not t:
            continue
        if t in CANDIDATE_RULE_ALIASES:
            rules.update(CANDIDATE_RULE_ALIASES[t])
        elif t in CANDIDATE_RULES_ALL:
            rules.add(t)
        else:
            unknown.add(t)
    if unknown:
        valid = sorted(CANDIDATE_RULES_ALL | set(CANDIDATE_RULE_ALIASES))
        raise ValueError(f"Unknown candidate rule(s): {', '.join(sorted(unknown))}. Valid: {', '.join(valid)}")
    return rules


def classify_selected_candidate_rule(
    row: sqlite3.Row,
    args: argparse.Namespace,
    selected_rules: set,
) -> Tuple[str, str, float]:
    """Classify one row while preserving the guided workflow's rule phases.

    The historical guided import invoked four default-threshold rule groups,
    then the reviewed address/name group with two 0.70 thresholds, then the
    distinctive-name group with defaults.  Replaying those argument phases for
    each row produces the same decision priority without rerunning the large
    ranked-candidate SQL query for every phase.
    """
    if not getattr(args, "guided_import_rule_plan", False):
        bucket, skip_reason, confidence = classify_candidate_rule(row, args)
        if bucket not in selected_rules:
            skip_reason = skip_reason or (
                "rule_not_selected:" + (bucket or "needs_ai_or_review")
            )
        return bucket, skip_reason, confidence

    default_args = argparse.Namespace(**vars(args))
    address_args = argparse.Namespace(**vars(args))
    address_args.addr_name_min_name_score = 0.70
    address_args.high_address_geo_min_name_score = 0.70
    phase_args = (default_args, address_args, default_args)
    last_bucket = ""
    last_skip_reason = ""
    for phase_rules, current_args in zip(GUIDED_IMPORT_RULE_PHASES, phase_args):
        bucket, skip_reason, confidence = classify_candidate_rule(row, current_args)
        last_bucket = bucket
        last_skip_reason = skip_reason
        if bucket in phase_rules and bucket in selected_rules and not skip_reason:
            return bucket, "", confidence
    return (
        last_bucket,
        last_skip_reason
        or "rule_not_selected:" + (last_bucket or "needs_ai_or_review"),
        0.0,
    )


def iter_candidate_rule_best_rows(conn: sqlite3.Connection, args: argparse.Namespace) -> Iterator[sqlite3.Row]:
    clauses = []
    params: List[Any] = []
    if not getattr(args, "regenerate", False):
        clauses.append(f"NOT EXISTS (SELECT 1 FROM {DECISION_TABLE} d WHERE d.signature_hash = s.signature_hash)")
    if getattr(args, "state", None):
        clauses.append("s.state = ?")
        params.append(args.state.upper())
    if getattr(args, "min_total_amount", None) is not None:
        clauses.append("s.total_amount >= ?")
        params.append(float(args.min_total_amount))
    if getattr(args, "queue_status", None):
        clauses.append("s.ai_queue_status = ?")
        params.append(args.queue_status)
    where_sql = "WHERE " + " AND ".join(clauses) if clauses else ""
    limit_sql = f"LIMIT {int(args.limit)}" if getattr(args, "limit", None) else ""
    sql = f"""
    WITH ranked AS (
      SELECT
        s.signature_hash,
        s.reported_ein,
        s.recipient_name,
        s.recipient_name_norm,
        s.street,
        s.street_norm,
        s.city,
        s.state,
        s.zip5,
        s.country,
        s.grant_count,
        s.total_amount,
        s.sample_purpose,
        s.sample_grantor_ein,
        s.sample_grantor_name,
        s.first_pass_statuses_json,
        s.first_pass_methods_json,
        s.first_pass_warning_flags,
        s.first_pass_min_confidence,
        s.first_pass_avg_confidence,
        s.first_pass_max_confidence,
        s.queued_reason,
        s.candidate_count AS signature_candidate_count,
        s.ai_queue_status,
        c.candidate_id,
        c.ein AS candidate_ein,
        c.candidate_name,
        c.candidate_rank,
        c.identity_id,
        c.source AS candidate_source,
        c.source_rank AS candidate_source_rank,
        c.street AS candidate_street,
        c.city AS candidate_city,
        c.state AS candidate_state,
        c.zip5 AS candidate_zip5,
        c.candidate_score,
        c.name_score,
        c.address_score,
        c.exact_name,
        c.exact_address,
        c.reported_ein_match,
        c.zip_match,
        c.city_state_match,
        c.state_match,
        c.candidate_reason,
        ROW_NUMBER() OVER (
          PARTITION BY s.signature_hash
          ORDER BY c.candidate_score DESC, c.name_score DESC, c.address_score DESC, c.candidate_rank ASC
        ) AS rn,
        LEAD(c.candidate_score) OVER (
          PARTITION BY s.signature_hash
          ORDER BY c.candidate_score DESC, c.name_score DESC, c.address_score DESC, c.candidate_rank ASC
        ) AS second_score,
        COUNT(*) OVER (PARTITION BY s.signature_hash) AS candidate_count
      FROM {SIG_TABLE} s
      JOIN {CAND_TABLE} c
        ON c.signature_hash = s.signature_hash
      {where_sql}
    )
    SELECT *, ROUND(COALESCE(candidate_score,0) - COALESCE(second_score,0), 4) AS score_gap
    FROM ranked
    WHERE rn = 1
    ORDER BY total_amount DESC, grant_count DESC, signature_hash
    {limit_sql}
    """
    yield from conn.execute(sql, params)


def classify_candidate_rule(row: sqlite3.Row, args: argparse.Namespace) -> Tuple[str, str, float]:
    if needs_filed_identity_evidence(row):
        return "", "needs_filed_identity_evidence", 0.0
    recip_name = clean_text(row["recipient_name"])
    nonadj = recipient_name_nonadjudicable_reason(recip_name)
    if nonadj and not getattr(args, "include_nonadjudicable_placeholders", False):
        return "", f"nonadjudicable_recipient:{nonadj}", 0.0

    reported_ok = usable_reported_ein(clean_text(row["reported_ein"]))
    if reported_ok and not getattr(args, "include_reported_ein", False):
        return "", "reported_ein_present_excluded", 0.0

    flags = clean_text(row["first_pass_warning_flags"]).lower()
    statuses = clean_text(row["first_pass_statuses_json"]).lower()
    if not getattr(args, "include_contradictions", False):
        contradiction_markers = [
            "possible_bad_ein",
            "conflicting_ein",
            "reported_ein_points_to",
            "reported_ein_and_name_match_different_known_eins",
        ]
        if any(m in flags or m in statuses for m in contradiction_markers):
            return "", "contradiction_flagged", 0.0

    cscore = _fnum(row["candidate_score"])
    nscore = _fnum(row["name_score"])
    gap = _fnum(row["score_gap"], cscore)
    count = int(row["candidate_count"] or 0)
    exact_name = _i01(row["exact_name"])
    exact_address = _i01(row["exact_address"])
    reported_match = _i01(row["reported_ein_match"])
    zip_match = _i01(row["zip_match"])
    city_state = _i01(row["city_state_match"])

    if reported_match and cscore >= float(args.reported_ein_candidate_min_score):
        return "reported_ein_candidate", "", float(args.reported_ein_candidate_confidence)

    if count == 1 and cscore >= float(args.single_candidate_min_score):
        if exact_name or (exact_address and zip_match and nscore >= float(args.address_rule_min_name_score)) or nscore >= float(args.single_candidate_min_name_score):
            return "single_candidate_high_score", "", float(args.single_candidate_confidence)

    if exact_name and zip_match and cscore >= float(args.exact_name_zip_min_score):
        if count == 1 or gap >= float(args.exact_name_zip_min_gap):
            return "exact_name_zip", "", float(args.exact_name_zip_confidence)
        return "", "exact_name_zip_gap_too_small", 0.0

    if exact_name and city_state and cscore >= float(args.exact_name_city_state_min_score):
        if count == 1 or gap >= float(args.exact_name_city_state_min_gap):
            return "exact_name_city_state", "", float(args.exact_name_city_state_confidence)
        return "", "exact_name_city_state_gap_too_small", 0.0

    # v1.15: exact normalized name + exact street address + same state,
    # but no ZIP/city-state match. This catches cases where the grant row
    # has a bad/missing ZIP or a misspelled city, while the name/street/state
    # evidence is strong. We require exact_address by default to keep this
    # rule conservative.
    if exact_name and _i01(row["state_match"]) and not zip_match and not city_state:
        if (not getattr(args, "exact_name_state_require_address", True)) or exact_address:
            if cscore >= float(args.exact_name_state_min_score):
                if count == 1 or gap >= float(args.exact_name_state_min_gap):
                    return "exact_name_state_only", "", float(args.exact_name_state_confidence)
                return "", "exact_name_state_gap_too_small", 0.0

    # v1.23: large safe remaining bucket #1. Exactly one candidate EIN remains,
    # the normalized recipient name exactly matches, and at least state/geography
    # evidence agrees. This handles rows where ZIP/city/address may be stale or
    # omitted, but there is only one plausible EIN and the legal name is exact.
    if count == 1 and exact_name and _i01(row["state_match"]):
        if cscore >= float(args.same_ein_exact_name_geo_min_score) and nscore >= float(args.same_ein_exact_name_geo_min_name_score):
            return "same_ein_exact_name_geo", "", float(args.same_ein_exact_name_geo_confidence)

    # v1.23: large safe remaining bucket #2. Exactly one candidate EIN remains,
    # name similarity is very high, and there is at least state/geography/address
    # evidence. This is the high-similarity companion to exact-name same-EIN.
    if count == 1 and nscore >= float(args.same_ein_high_name_geo_min_name_score):
        if (zip_match or city_state or exact_address or _i01(row["state_match"])) and cscore >= float(args.same_ein_high_name_geo_min_score):
            return "same_ein_high_name_geo", "", float(args.same_ein_high_name_geo_confidence)

    # v1.23: large safe remaining bucket #3. Multiple distinct EINs exist, but
    # the top candidate has exact normalized name plus geo/address evidence and
    # is clearly ahead of the second candidate.
    if count > 1 and exact_name:
        if (zip_match or city_state or exact_address or _i01(row["state_match"])) and cscore >= float(args.clear_top_exact_name_geo_min_score) and gap >= float(args.clear_top_exact_name_geo_min_gap):
            return "clear_top_exact_name_geo", "", float(args.clear_top_exact_name_geo_confidence)

    # v1.23: large safe remaining bucket #4. Multiple distinct EINs exist, but
    # the top candidate has very high name similarity plus stronger geo/address
    # evidence and a wide score gap.
    if count > 1 and nscore >= float(args.clear_top_high_name_geo_min_name_score):
        if (zip_match or city_state or exact_address) and cscore >= float(args.clear_top_high_name_geo_min_score) and gap >= float(args.clear_top_high_name_geo_min_gap):
            return "clear_top_high_name_geo", "", float(args.clear_top_high_name_geo_confidence)

    # v1.24: same-EIN weak-name cleanup. These rules are for the remaining
    # one-candidate/same-EIN bucket after the stronger exact-name and high-score
    # rules have already run. They avoid broad ZIP/city-only guesses and require
    # strong address/geography evidence plus at least moderate name similarity.
    addr_name_min = float(args.addr_name_min_name_score)
    addr_name_score_min = float(args.addr_name_min_score)

    if count == 1 and exact_address and zip_match and nscore >= addr_name_min and cscore >= addr_name_score_min:
        return "same_ein_exact_address_zip_moderate_name", "", float(args.addr_name_confidence)

    if count == 1 and exact_address and city_state and nscore >= addr_name_min and cscore >= float(args.addr_name_city_state_min_score):
        return "same_ein_exact_address_city_state_moderate_name", "", float(args.addr_name_city_state_confidence)

    if count == 1 and _fnum(row["address_score"]) >= float(args.high_address_geo_min_address_score) and (zip_match or city_state):
        if nscore >= float(args.high_address_geo_min_name_score) and cscore >= float(args.high_address_geo_min_score):
            return "same_ein_high_address_geo_high_name", "", float(args.high_address_geo_confidence)

    # v1.25: distinctive exact-name/no-geography cleanup. This is intentionally
    # cautious: exactly one candidate, exact normalized name, no ZIP/city-state/
    # state/address match, and a distinctive U.S. recipient name. It is designed
    # for the remaining exact-name/no-geo bucket after all stronger geography-
    # backed rules have run.
    if count == 1 and exact_name and not exact_address and not zip_match and not city_state and not _i01(row["state_match"]):
        if cscore >= float(args.exact_name_no_geo_min_score) and is_distinctive_exact_name_no_geo(
            row["recipient_name"],
            row["state"],
            min_tokens=int(args.exact_name_no_geo_min_tokens),
            min_length=int(args.exact_name_no_geo_min_length),
            require_us_state=not bool(args.exact_name_no_geo_allow_non_us),
        ):
            return "distinctive_exact_name_no_geo", "", float(args.exact_name_no_geo_confidence)
        return "", "exact_name_no_geo_not_distinctive_or_score_too_low", 0.0

    # Optional, not part of the address_name_remaining alias by default:
    # strong name similarity plus ZIP+city/state evidence, but no address match.
    if count == 1 and zip_match and city_state and nscore >= float(args.zip_city_state_name_min_name_score) and cscore >= float(args.zip_city_state_name_min_score):
        return "same_ein_zip_city_state_high_name", "", float(args.zip_city_state_name_confidence)

    # v1.23 optional: exact address plus high name similarity, but only when
    # there is a strong score gap. This is not part of the large_safe_remaining
    # alias by default because the broader bucket had a low average gap.
    if exact_address and nscore >= float(args.exact_address_high_name_clear_min_name_score):
        if cscore >= float(args.exact_address_high_name_clear_min_score) and gap >= float(args.exact_address_high_name_clear_min_gap):
            return "exact_address_high_name_clear", "", float(args.exact_address_high_name_clear_confidence)

    # v1.20: after safer exact/address/single-candidate rules have been applied,
    # a large remaining bucket has exactly one candidate EIN, exact normalized
    # recipient-name agreement, and at least one geography/address signal. The
    # candidate_score can be modest because address fields are missing or stale,
    # but exact name + geography is strong enough to handle deterministically.
    if count == 1 and exact_name and _i01(row["state_match"]):
        if (zip_match or city_state or exact_address):
            if cscore >= float(args.same_ein_strong_min_score) and nscore >= float(args.same_ein_strong_min_name_score):
                return "all_candidates_same_ein_strong_evidence", "", float(args.same_ein_strong_confidence)

    # v1.20: tiny leftover bucket of one-candidate high-score rows that were
    # previously skipped mostly because placeholder detection was too broad
    # around legitimate names containing MULTIPLE.
    if count == 1 and cscore >= float(args.same_ein_high_min_score):
        if nscore >= float(args.same_ein_high_min_name_score) and (zip_match or city_state or exact_address or _i01(row["state_match"])):
            return "all_candidates_same_ein_high_score", "", float(args.same_ein_high_confidence)

    if exact_address and zip_match and nscore >= float(args.address_rule_min_name_score) and cscore >= float(args.address_rule_min_score):
        if count == 1 or gap >= float(args.address_rule_min_gap):
            return "exact_address_zip_good_name", "", float(args.address_rule_confidence)
        return "", "exact_address_zip_gap_too_small", 0.0

    if cscore >= float(args.clear_best_min_score) and gap >= float(args.clear_best_min_gap):
        if nscore >= float(args.clear_best_min_name_score) or exact_name or (exact_address and zip_match):
            return "clear_best_candidate", "", float(args.clear_best_confidence)

    return "needs_ai_or_review", "", 0.0


def candidate_rule_output(row: sqlite3.Row, bucket: str, confidence: float) -> Dict[str, Any]:
    cscore = _fnum(row["candidate_score"])
    gap = _fnum(row["score_gap"], cscore)
    reason_codes = ["candidate_rule_decision", bucket]
    if _i01(row["exact_name"]): reason_codes.append("exact_name")
    if _i01(row["exact_address"]): reason_codes.append("exact_address")
    if _i01(row["zip_match"]): reason_codes.append("zip_match")
    if _i01(row["city_state_match"]): reason_codes.append("city_state_match")
    if _i01(row["state_match"]): reason_codes.append("state_match")
    if _i01(row["reported_ein_match"]): reason_codes.append("reported_ein_match")
    if int(row["candidate_count"] or 0) == 1: reason_codes.append("single_candidate")
    if gap: reason_codes.append("score_gap_" + str(round(gap, 2)))
    explanation = (
        f"Rule {bucket} selected candidate {row['candidate_id']} / EIN {row['candidate_ein']} "
        f"({clean_text(row['candidate_name'])}) for recipient {clean_text(row['recipient_name'])}. "
        f"candidate_score={round(cscore, 4)}, name_score={round(_fnum(row['name_score']), 4)}, "
        f"address_score={round(_fnum(row['address_score']), 4)}, score_gap={round(gap, 4)}, "
        f"candidate_count={int(row['candidate_count'] or 0)}."
    )
    return {
        "decision": "SELECT_CANDIDATE",
        "candidate_id": clean_text(row["candidate_id"]),
        "confidence": round(confidence, 4),
        "confidence_label": "high" if confidence >= 0.92 else "medium",
        "reason_codes": reason_codes,
        "explanation": explanation,
        "needs_human_review": False,
    }


def candidate_rule_input_obj(row: sqlite3.Row, bucket: str, skip_reason: str = "") -> Dict[str, Any]:
    return {
        "task": "rule_based_candidate_decision",
        "signature_hash": row["signature_hash"],
        "rule_bucket": bucket,
        "skip_reason": skip_reason,
        "recipient_signature": {
            "reported_ein": clean_text(row["reported_ein"]),
            "recipient_name": clean_text(row["recipient_name"]),
            "street": clean_text(row["street"]),
            "city": clean_text(row["city"]),
            "state": clean_text(row["state"]),
            "zip5": clean_text(row["zip5"]),
            "grant_count": int(row["grant_count"] or 0),
            "total_amount": _fnum(row["total_amount"]),
            "first_pass_statuses_json": clean_text(row["first_pass_statuses_json"]),
            "first_pass_warning_flags": clean_text(row["first_pass_warning_flags"]),
        },
        "best_candidate": {
            "candidate_id": clean_text(row["candidate_id"]),
            "ein": clean_text(row["candidate_ein"]),
            "candidate_name": clean_text(row["candidate_name"]),
            "candidate_score": _fnum(row["candidate_score"]),
            "name_score": _fnum(row["name_score"]),
            "address_score": _fnum(row["address_score"]),
            "exact_name": bool(_i01(row["exact_name"])),
            "exact_address": bool(_i01(row["exact_address"])),
            "reported_ein_match": bool(_i01(row["reported_ein_match"])),
            "zip_match": bool(_i01(row["zip_match"])),
            "city_state_match": bool(_i01(row["city_state_match"])),
            "candidate_reason": clean_text(row["candidate_reason"]),
            "candidate_count": int(row["candidate_count"] or 0),
            "second_score": _fnum(row["second_score"], 0.0),
            "score_gap": _fnum(row["score_gap"], 0.0),
        },
    }


CANDIDATE_RULE_AUDIT_HEADERS = [
    "signature_hash", "action", "rule_bucket", "skip_reason", "decision", "selected_candidate_id",
    "selected_ein", "selected_name", "confidence", "auto_accept", "validation_status", "validation_error",
    "reported_ein", "reported_ein_validity", "nonadjudicable_reason", "recipient_name", "city", "state", "zip5",
    "grant_count", "total_amount", "first_pass_statuses_json", "first_pass_warning_flags", "candidate_count",
    "candidate_id", "candidate_ein", "candidate_name", "candidate_rank", "candidate_score", "second_score", "score_gap",
    "name_score", "address_score", "exact_name", "exact_address", "reported_ein_match", "zip_match",
    "city_state_match", "state_match", "candidate_reason", "output_json",
]


def candidate_rule_audit_row(row: sqlite3.Row, action: str, bucket: str, skip_reason: str, output: Optional[Dict[str, Any]], validation: Optional[Dict[str, Any]]) -> List[Any]:
    validation = validation or {}
    output = output or {}
    return [
        row["signature_hash"], action, bucket, skip_reason, clean_text(output.get("decision")),
        validation.get("selected_candidate_id", ""), validation.get("selected_ein", ""), validation.get("selected_name", ""),
        validation.get("confidence", ""), validation.get("auto_accept", ""), validation.get("validation_status", ""), validation.get("validation_error", ""),
        clean_text(row["reported_ein"]), reported_ein_validity_reason(row["reported_ein"]), recipient_name_nonadjudicable_reason(row["recipient_name"]),
        clean_text(row["recipient_name"]), clean_text(row["city"]), clean_text(row["state"]), clean_text(row["zip5"]),
        int(row["grant_count"] or 0), _fnum(row["total_amount"]), clean_text(row["first_pass_statuses_json"]), clean_text(row["first_pass_warning_flags"]), int(row["candidate_count"] or 0),
        clean_text(row["candidate_id"]), clean_text(row["candidate_ein"]), clean_text(row["candidate_name"]), int(row["candidate_rank"] or 0),
        _fnum(row["candidate_score"]), _fnum(row["second_score"], 0.0), _fnum(row["score_gap"], 0.0), _fnum(row["name_score"]), _fnum(row["address_score"]),
        _i01(row["exact_name"]), _i01(row["exact_address"]), _i01(row["reported_ein_match"]), _i01(row["zip_match"]), _i01(row["city_state_match"]), _i01(row["state_match"]),
        clean_text(row["candidate_reason"]), json.dumps(output, ensure_ascii=False, sort_keys=True) if output else "",
    ]


def cmd_candidate_rule_diagnostics(args: argparse.Namespace) -> None:
    conn = connect(args.db, readonly=True)
    if not table_exists(conn, SIG_TABLE) or not table_exists(conn, CAND_TABLE):
        raise RuntimeError(f"Missing {SIG_TABLE} or {CAND_TABLE}. Run build-signatures and generate-candidates first.")
    rules = parse_rule_list(args.rules) if args.rules else CANDIDATE_RULES_ALL
    counts: Counter = Counter(); grants: Counter = Counter(); amounts: Dict[str, float] = defaultdict(float)
    detail_fh = None; detail_writer = None
    if args.csv_out:
        detail_fh = open(args.csv_out, "w", newline="", encoding="utf-8-sig")
        detail_writer = csv.writer(detail_fh); detail_writer.writerow(CANDIDATE_RULE_AUDIT_HEADERS)
    processed = 0
    for row in iter_candidate_rule_best_rows(conn, args):
        processed += 1
        bucket, skip_reason, conf = classify_candidate_rule(row, args)
        if bucket and bucket in rules and not skip_reason:
            label = bucket; action = "would_decide"
        elif bucket and bucket not in rules:
            label = "rule_not_selected:" + bucket; action = "skip"
        elif skip_reason:
            label = "skip:" + skip_reason; action = "skip"
        else:
            label = "needs_ai_or_review"; action = "skip"
        counts[label] += 1; grants[label] += int(row["grant_count"] or 0); amounts[label] += _fnum(row["total_amount"])
        if detail_writer and (args.include_skipped or action == "would_decide"):
            output = candidate_rule_output(row, bucket, conf) if action == "would_decide" else {}
            detail_writer.writerow(candidate_rule_audit_row(row, action, bucket, skip_reason, output, None))
        if args.progress_every and processed % args.progress_every == 0:
            print(f"Scanned {processed:,} signatures...", flush=True)
    if detail_fh: detail_fh.close()
    rows = [[label, n, grants[label], round(amounts[label], 2)] for label, n in counts.most_common()]
    if args.summary_csv:
        with open(args.summary_csv, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh); w.writerow(["bucket_or_skip_reason", "signatures", "grants_represented", "total_amount"]); w.writerows(rows)
    print("Candidate rule diagnostics:", flush=True)
    for label, n, g, a in rows[:args.top_n]:
        print(f"  {label}: {n:,} signatures; {g:,} grants; ${a:,.2f}", flush=True)
    print(f"Scanned {processed:,} best-candidate signatures.", flush=True)


def cmd_candidate_rule_decisions(args: argparse.Namespace) -> None:
    conn = connect(args.db, readonly=False, exclusive=True)
    if not table_exists(conn, SIG_TABLE) or not table_exists(conn, CAND_TABLE):
        raise RuntimeError(f"Missing {SIG_TABLE} or {CAND_TABLE}. Run build-signatures and generate-candidates first.")
    create_decision_schema(conn, full_refresh=False)
    rules = parse_rule_list(args.rules)
    out_fh = None; writer = None
    if args.dry_run:
        out_fh = open(args.csv_out, "w", newline="", encoding="utf-8-sig")
        writer = csv.writer(out_fh); writer.writerow(CANDIDATE_RULE_AUDIT_HEADERS)
        print(f"Dry run enabled; writing candidate-rule audit CSV to {args.csv_out}", flush=True)
    model_args = argparse.Namespace(model="rule:candidate_evidence", num_ctx=0, num_predict=0, think=False)
    scanned = created = skipped = invalid = batch = 0
    skip_counts: Counter = Counter(); bucket_counts: Counter = Counter(); started = time.time()
    for row in iter_candidate_rule_best_rows(conn, args):
        scanned += 1
        bucket, skip_reason, confidence = classify_selected_candidate_rule(
            row, args, rules
        )
        if skip_reason:
            skipped += 1; skip_counts[skip_reason] += 1
            if writer and args.include_skipped: writer.writerow(candidate_rule_audit_row(row, "skip", bucket, skip_reason, None, None))
            continue
        cands = candidates_for_signature(conn, row["signature_hash"], args.max_candidates)
        output = candidate_rule_output(row, bucket, confidence)
        validation = validate_ai_output(output, cands, row, args.auto_accept_threshold, deterministic=True)
        if validation["validation_status"] != "ok" or validation["auto_accept"] != 1:
            invalid += 1; skip_counts["validation_not_auto_accept:" + validation.get("validation_error", "")] += 1
            if writer: writer.writerow(candidate_rule_audit_row(row, "validation_skip", bucket, "validation_not_auto_accept", output, validation))
            continue
        input_obj = candidate_rule_input_obj(row, bucket)
        decision_tuple = decision_row_tuple(row["signature_hash"], input_obj, cands, output, validation, model_args)
        if writer: writer.writerow(candidate_rule_audit_row(row, "create", bucket, "", output, validation))
        if not args.dry_run:
            insert_decision(conn, decision_tuple); batch += 1
            if batch >= args.commit_every:
                conn.commit(); batch = 0
        created += 1; bucket_counts[bucket] += 1
        if args.flush_every and out_fh and created % args.flush_every == 0: out_fh.flush()
        if args.progress_every and scanned % args.progress_every == 0:
            elapsed = max(1.0, time.time() - started)
            print(f"Candidate-rule decisions scanned {scanned:,}; created {created:,}; skipped {skipped:,}; {scanned/elapsed:,.0f}/sec", flush=True)
    if not args.dry_run: conn.commit()
    if out_fh: out_fh.close()
    print(f"Candidate-rule decision pass complete: scanned {scanned:,}; created {created:,}; skipped {skipped:,}; validation_skipped {invalid:,}", flush=True)
    if bucket_counts:
        print("Created by rule:", flush=True)
        for k, v in bucket_counts.most_common(): print(f"  {k}: {v:,}", flush=True)
    if skip_counts:
        print("Skipped reasons:", flush=True)
        for k, v in skip_counts.most_common(25): print(f"  {k}: {v:,}", flush=True)


# ---------------------------------------------------------------------------
# Apply decisions / final view
# ---------------------------------------------------------------------------


APPLIED_STAGING_TABLE = f"{APPLIED_TABLE}__building"


def create_applied_indexes(
    conn: sqlite3.Connection,
    table_name: str = APPLIED_TABLE,
    *,
    index_prefix: str = "idx_ai_applied",
    analyze: bool = True,
) -> None:
    statements = [
        f"CREATE INDEX IF NOT EXISTS {index_prefix}_selected_ein ON {table_name}(selected_ein);",
        f"CREATE INDEX IF NOT EXISTS {index_prefix}_sig ON {table_name}(signature_hash);",
    ]
    run_index_statements(conn, statements, "applied")
    if analyze:
        analyze_tables(conn, [table_name])


def _create_final_view(conn: sqlite3.Connection) -> None:
    hold_condition = ""
    if "match_status" in _table_columns(conn, RESOLVED_TABLE):
        hold_condition = f" AND rr.match_status IS NOT '{grant_filed_payees.STATUS}'"
    if "recipient_person_nm" in _table_columns(conn, "main.grants"):
        # Persistent views bind unqualified names to their own schema. A hard-coded
        # main prefix prevents opening this database under a read-only ATTACH alias.
        hold_condition += f" AND NOT EXISTS (SELECT 1 FROM grants person_payee WHERE person_payee.id=aa.grant_id AND {grant_filed_payees.person_only_sql('person_payee')})"
    references = nonspecific.refresh_catalog(conn)
    if references and not filed_reviews.exists(conn):
        filed_reviews.create_schema(conn)
    reviewed = filed_reviews.exists(conn)
    final = filed_reviews.final_values_sql(
        "rr", "aa", reviewed, references=references,
        guard_self="grantor_ein" in _table_columns(conn, RESOLVED_TABLE),
        has_status="match_status" in _table_columns(conn, RESOLVED_TABLE))
    review_join = filed_reviews.review_join("rr") if reviewed else ""
    if references:
        review_join += nonspecific.join("rr")
    conn.execute(f"""
    CREATE VIEW {FINAL_VIEW} AS
    SELECT
      rr.*,
      aa.selected_ein AS ai_resolved_ein,
      aa.selected_name AS ai_resolved_name,
      aa.ai_confidence AS ai_confidence,
      aa.ai_decision AS ai_decision,
      {final['ein']} AS final_resolved_ein,
      {final['name']} AS final_resolved_org_name,
      {final['source']} AS final_match_source,
      {final['confidence']} AS final_confidence
    FROM {RESOLVED_TABLE} rr
    LEFT JOIN {APPLIED_TABLE} aa ON aa.grant_id = rr.grant_id{hold_condition}
    {review_join}
    """)


def refresh_final_view(conn: sqlite3.Connection) -> None:
    try:
        conn.execute(f"DROP VIEW IF EXISTS {FINAL_VIEW}")
        _create_final_view(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _create_applied_table(
    conn: sqlite3.Connection,
    table_name: str,
    *,
    if_not_exists: bool = False,
) -> None:
    qualifier = "IF NOT EXISTS " if if_not_exists else ""
    conn.execute(f"""
    CREATE TABLE {qualifier}{table_name} (
      grant_id INTEGER PRIMARY KEY,
      signature_hash TEXT NOT NULL,
      selected_ein TEXT NOT NULL,
      selected_name TEXT,
      ai_confidence NUMERIC,
      ai_decision TEXT,
      model TEXT,
      applied_at TEXT
    )
    """)


def create_applied_schema_and_view(conn: sqlite3.Connection, full_refresh: bool = False, create_indexes: bool = True, create_view: bool = True) -> None:
    if full_refresh:
        raise RuntimeError("Full applied-layer refreshes must use the staged atomic rebuild path.")
    _create_applied_table(conn, APPLIED_TABLE, if_not_exists=True)
    conn.commit()
    if create_indexes:
        create_applied_indexes(conn)
    if create_view:
        refresh_final_view(conn)


def _require_table_object(conn: sqlite3.Connection, table_name: str) -> None:
    schema, table = _split_qualified_name(table_name)
    row = conn.execute(
        f"SELECT type FROM {_sqlite_master_name(schema)} WHERE name=? LIMIT 1",
        (table,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Missing required table {table_name}.")
    if clean_text(row[0]).lower() != "table":
        raise RuntimeError(f"Required object {table_name} is not a table.")


def _require_optional_object_type(
    conn: sqlite3.Connection,
    object_name: str,
    expected_type: str,
) -> None:
    schema, name = _split_qualified_name(object_name)
    row = conn.execute(
        f"SELECT type FROM {_sqlite_master_name(schema)} WHERE name=? LIMIT 1",
        (name,),
    ).fetchone()
    if row is not None and clean_text(row[0]).lower() != expected_type:
        raise RuntimeError(
            f"Existing object {object_name} must be a {expected_type}, not {clean_text(row[0]) or 'unknown'}."
        )


def _apply_decision_freshness_sql() -> str:
    return f"""
    SELECT d.signature_hash,
           d.decision,
           d.candidate_set_hash,
           d.model,
           d.auto_accept
    FROM {DECISION_TABLE} d
    ORDER BY d.signature_hash
    """


def _apply_candidate_freshness_sql() -> str:
    return f"""
    SELECT c.signature_hash,
           c.candidate_rank,
           c.candidate_id,
           c.ein,
           c.candidate_score
    FROM {CAND_TABLE} c
    JOIN {DECISION_TABLE} d ON d.signature_hash=c.signature_hash
    ORDER BY c.signature_hash, c.candidate_rank
    """


def _legacy_nonselection_candidate_prefix_allowed(row: sqlite3.Row) -> bool:
    """Permit only the audited, never-applied legacy repair shapes to use a prefix.

    Older reported-EIN triage commands could intentionally hash a configured
    ordered candidate prefix.  The narrow repair command independently verifies
    those exact producer shapes before clearing their leaked selected identity.
    They are non-selection decisions with auto_accept=0, so they can never enter
    the applied layer.  Every selectable/current rule or migrated decision must
    match the entire current candidate set.
    """
    model = clean_text(row["model"])
    decision = clean_text(row["decision"])
    return (
        _strict_stored_boolean(row["auto_accept"]) is False
        and decision in RULE_NONSELECTION_IDENTITY_REPAIR_SHAPES.get(model, set())
    )


def _require_current_decision_candidate_sets(conn: sqlite3.Connection) -> None:
    """Stream-prove every stored decision against its current ordered candidates.

    This deliberately merge-walks two index-ordered cursors with one SHA-1
    accumulator and constant memory.  It must not regress to per-decision
    candidate queries or a temp GROUP BY at production scale.
    """
    if not _has_leading_index(conn, DECISION_TABLE, "signature_hash"):
        raise RuntimeError(
            f"Applied-layer readiness requires {DECISION_TABLE} to have an index "
            "beginning with signature_hash for bounded candidate provenance validation."
        )
    if not _has_leading_index_columns(
        conn,
        CAND_TABLE,
        ("signature_hash", "candidate_rank"),
    ):
        raise RuntimeError(
            f"Applied-layer readiness requires {CAND_TABLE} to have an index beginning "
            "with (signature_hash, candidate_rank) for bounded candidate provenance validation."
        )
    for label, sql in (
        ("decision", _apply_decision_freshness_sql()),
        ("candidate", _apply_candidate_freshness_sql()),
    ):
        plan_details = [
            clean_text(row[3]).upper()
            for row in conn.execute("EXPLAIN QUERY PLAN " + sql)
        ]
        if any("TEMP B-TREE" in detail for detail in plan_details):
            raise RuntimeError(
                "Applied-layer readiness refused a non-streaming candidate provenance "
                f"plan for the {label} cursor: {'; '.join(plan_details)}. Rebuild/analyze "
                "the documented signature/candidate indexes before applying decisions."
            )

    checked = 0
    legacy_prefixes = 0
    decision_cursor = conn.execute(_apply_decision_freshness_sql())
    candidate_cursor = conn.execute(_apply_candidate_freshness_sql())
    try:
        candidate = candidate_cursor.fetchone()
        for decision_row in decision_cursor:
            raw_signature_hash = decision_row["signature_hash"]
            signature_hash = clean_text(raw_signature_hash)
            if (
                not isinstance(raw_signature_hash, str)
                or not signature_hash
                or raw_signature_hash != signature_hash
            ):
                raise RuntimeError(
                    "Applied-layer readiness failed; decision table contains a blank/malformed signature_hash."
                )
            stored_hash = (
                decision_row["candidate_set_hash"]
                if isinstance(decision_row["candidate_set_hash"], str)
                else ""
            )
            digest = hashlib.sha1()
            digest.update(b"[")
            candidate_count = 0
            matched_legacy_prefix = False
            allow_prefix = _legacy_nonselection_candidate_prefix_allowed(decision_row)
            while (
                candidate is not None
                and candidate["signature_hash"] == raw_signature_hash
            ):
                expected_rank = candidate_count + 1
                candidate_rank = candidate["candidate_rank"]
                if candidate_rank != expected_rank:
                    raise RuntimeError(
                        "Applied-layer readiness failed; current candidates for signature "
                        f"{signature_hash!r} are not ranked exactly 1..N (expected "
                        f"{expected_rank}, found {candidate_rank!r})."
                    )
                if candidate_count:
                    digest.update(b", ")
                payload = {
                    "id": clean_text(candidate["candidate_id"]),
                    "ein": clean_text(candidate["ein"]),
                    "score": candidate["candidate_score"],
                }
                digest.update(
                    json.dumps(payload, sort_keys=True).encode("utf-8", errors="ignore")
                )
                candidate_count += 1
                if allow_prefix and not matched_legacy_prefix:
                    prefix_digest = digest.copy()
                    prefix_digest.update(b"]")
                    matched_legacy_prefix = stored_hash == "CANDS_" + prefix_digest.hexdigest()
                candidate = candidate_cursor.fetchone()

            completed = digest.copy()
            completed.update(b"]")
            current_hash = "CANDS_" + completed.hexdigest()
            exact = stored_hash == current_hash
            legacy_prefix = not exact and matched_legacy_prefix
            if not exact and not legacy_prefix:
                raise RuntimeError(
                    "Applied-layer readiness failed; adjudicated decision for signature "
                    f"{signature_hash!r} has stale/invalid candidate_set_hash "
                    f"{stored_hash!r}; exact current hash is {current_hash!r} across "
                    f"{candidate_count:,} candidate row(s). Regenerate or revalidate the "
                    "decision against the current certified candidates before applying it."
                )
            checked += 1
            if legacy_prefix:
                legacy_prefixes += 1
            if checked % 250000 == 0:
                print(
                    f"Verified current candidate-set provenance for {checked:,} adjudicated decisions...",
                    flush=True,
                )
        if candidate is not None:
            raise RuntimeError(
                "Applied-layer readiness failed; index-ordered candidate provenance stream "
                f"fell out of sync at signature {clean_text(candidate['signature_hash'])!r}."
            )
    finally:
        decision_cursor.close()
        candidate_cursor.close()
    print(
        f"Verified exact current candidate-set provenance for {checked:,} adjudicated decisions"
        + (
            f" ({legacy_prefixes:,} audited legacy nonselection prefix exception(s))."
            if legacy_prefixes
            else "."
        ),
        flush=True,
    )


def _require_apply_decision_readiness(conn: sqlite3.Connection) -> None:
    """Fail before rebuilding unless decisions and their work mappings are current."""
    for table_name in (
        DECISION_TABLE,
        RESOLVED_TABLE,
        SIG_TABLE,
        SIG_GRANT_TABLE,
        CAND_TABLE,
    ):
        _require_table_object(conn, table_name)
    _require_columns(
        conn,
        DECISION_TABLE,
        (
            "signature_hash", "decision", "selected_candidate_id", "selected_ein",
            "selected_name", "confidence", "auto_accept", "validation_status", "model",
            "candidate_set_hash",
        ),
    )
    _require_columns(conn, RESOLVED_TABLE, ("grant_id", "resolved_ein", "resolved_org_name", "confidence"))
    _require_columns(conn, SIG_TABLE, ("signature_hash", "reported_ein", "ai_queue_status"))
    _require_columns(conn, SIG_GRANT_TABLE, ("signature_hash", "grant_id"))
    _require_columns(
        conn,
        CAND_TABLE,
        ("signature_hash", "candidate_id", "candidate_rank", "ein", "candidate_score"),
    )
    _require_optional_object_type(conn, APPLIED_TABLE, "table")
    _require_optional_object_type(conn, FINAL_VIEW, "view")

    _require_signature_grant_coverage(conn)
    _require_adjudicated_decision_integrity(conn, True)

    stale_decision = conn.execute(
        f"SELECT d.signature_hash FROM {DECISION_TABLE} d "
        f"JOIN {SIG_TABLE} s ON s.signature_hash=d.signature_hash "
        "WHERE COALESCE(s.ai_queue_status,'')<>'adjudicated' LIMIT 1"
    ).fetchone()
    if stale_decision is not None:
        raise RuntimeError(
            "Applied-layer readiness failed; decision for signature "
            f"{clean_text(stale_decision['signature_hash'])!r} is not marked adjudicated."
        )

    invalid_auto = conn.execute(
        f"""
        SELECT signature_hash
        FROM {DECISION_TABLE}
        WHERE auto_accept=1
          AND (
            COALESCE(validation_status,'')<>'ok'
            OR COALESCE(decision,'') NOT IN ('SELECT_CANDIDATE','KEEP_REPORTED_EIN')
            OR TRIM(COALESCE(selected_ein,''))=''
            OR confidence IS NULL
            OR confidence < 0
            OR confidence > 1
          )
        LIMIT 1
        """
    ).fetchone()
    if invalid_auto is not None:
        raise RuntimeError(
            "Applied-layer readiness failed; auto-accepted decision for signature "
            f"{clean_text(invalid_auto['signature_hash'])!r} is not valid and selectable."
        )

    duplicate_mapping = conn.execute(
        f"SELECT grant_id FROM {SIG_GRANT_TABLE} GROUP BY grant_id HAVING COUNT(*)<>1 LIMIT 1"
    ).fetchone()
    if duplicate_mapping is not None:
        raise RuntimeError(
            "Applied-layer readiness failed; rebuilt grant_id "
            f"{duplicate_mapping['grant_id']!r} is mapped to more than one signature."
        )

    _require_current_decision_candidate_sets(conn)


def _drop_stale_applied_staging(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE name=? LIMIT 1",
        (APPLIED_STAGING_TABLE,),
    ).fetchone()
    if row is None:
        return
    object_type = clean_text(row[0]).lower()
    if object_type == "table":
        conn.execute(f"DROP TABLE {APPLIED_STAGING_TABLE}")
    elif object_type == "view":
        conn.execute(f"DROP VIEW {APPLIED_STAGING_TABLE}")
    else:
        raise RuntimeError(
            f"Unexpected staging object type for {APPLIED_STAGING_TABLE}: {object_type or 'unknown'}"
        )
    conn.commit()


def _filed_correction_conflict(grant: str, shortcut: str) -> str:
    """A generic keep-reported-EIN shortcut cannot reverse this payment's filed correction."""
    return f"""({shortcut}.model IN ('rule:reported_ein_identity_lookup',
            'rule:reported_ein_address_location','rule:reported_ein_from_filing_unverified')
        AND {grant}.match_method IN ('{filed_identity.CORRECTED}','{filed_identity.SCHEDULE_CORRECTED}',
                                    '{filed_identity.OTHER_NAMED}')
        AND {grant}.match_status='name_address_high_confidence'
        AND {grant}.resolved_ein<>'' AND {grant}.recipient_reported_ein<>''
        AND {grant}.resolved_ein<>{grant}.recipient_reported_ein
        AND {shortcut}.selected_ein={grant}.recipient_reported_ein)"""


_FILED_CORRECTION_COLUMNS = {'match_method', 'match_status', 'recipient_reported_ein', 'resolved_ein'}


def remove_superseded_reported_shortcuts(conn: sqlite3.Connection) -> int:
    """Repair derived per-grant applications while preserving the source decision packet."""
    if not _FILED_CORRECTION_COLUMNS.issubset(_table_columns(conn, RESOLVED_TABLE)):
        return 0
    if not {'grant_id', 'selected_ein', 'model'}.issubset(_table_columns(conn, APPLIED_TABLE)):
        return 0
    # The full positive-method predicate also selects the existing partial index on the resolver.
    rows = conn.execute(f"""DELETE FROM main.{APPLIED_TABLE} WHERE grant_id IN (
        SELECT r.grant_id FROM main.{RESOLVED_TABLE} r CROSS JOIN main.{APPLIED_TABLE} a
          ON a.grant_id=r.grant_id WHERE r.match_method IN {filed_identity.FILED_METHODS_SQL}
          AND {_filed_correction_conflict('r','a')})""")
    return rows.rowcount


def _applied_source_sql(min_confidence: Optional[float], *, conn=None) -> Tuple[str, List[Any]]:
    where = "WHERE d.auto_accept=1 AND d.validation_status='ok' AND d.selected_ein IS NOT NULL AND d.selected_ein <> ''"
    columns = _table_columns(conn, RESOLVED_TABLE) if conn is not None else set()
    if "match_status" in columns:
        # Old decisions may cover several grants. Suppress only held members.
        where += f""" AND NOT EXISTS (
            SELECT 1 FROM main.{RESOLVED_TABLE} held
            WHERE held.grant_id=sg.grant_id AND held.match_status='{nonspecific.NATIONAL_HOLD}')"""
    if conn is not None and "recipient_person_nm" in _table_columns(conn, "main.grants"):
        where += f" AND NOT EXISTS (SELECT 1 FROM main.grants person_payee WHERE person_payee.id=sg.grant_id AND {grant_filed_payees.person_only_sql('person_payee')})"
    # A reviewed signature can span many grantmakers. Reject only this
    # donor's payment, leaving the decision and every other member intact.
    if "grantor_ein" in columns:
        where += f""" AND NOT EXISTS (
            SELECT 1 FROM main.{RESOLVED_TABLE} donor
            WHERE donor.grant_id=sg.grant_id AND donor.grantor_ein=d.selected_ein)"""
    if "match_method" in columns:
        blocked = "r.match_method='filed_identity_conflict'"
        if _FILED_CORRECTION_COLUMNS.issubset(columns):
            blocked += f" OR {_filed_correction_conflict('r', 'd')}"
        where += f""" AND (d.model NOT LIKE 'rule:%' OR NOT EXISTS (
            SELECT 1 FROM main.{RESOLVED_TABLE} r WHERE r.grant_id=sg.grant_id AND ({blocked})))"""
    params: List[Any] = []
    if min_confidence is not None:
        where += " AND d.confidence >= ?"
        params.append(min_confidence)
    return (
        f"""
        SELECT sg.grant_id, d.signature_hash, d.selected_ein, d.selected_name,
               d.confidence, d.decision, d.model
        FROM {DECISION_TABLE} d
        JOIN {SIG_GRANT_TABLE} sg ON sg.signature_hash = d.signature_hash
        {where}
        """,
        params,
    )


APPLIED_DIFFERENCE = """a.grant_id IS NULL OR a.signature_hash IS NOT e.signature_hash
    OR a.selected_ein IS NOT e.selected_ein OR a.selected_name IS NOT e.selected_name
    OR a.ai_confidence IS NOT e.confidence OR a.ai_decision IS NOT e.decision OR a.model IS NOT e.model"""


def _require_staged_applied_matches(
    conn: sqlite3.Connection,
    staging_table: str,
    source_sql: str,
    params: Sequence[Any],
) -> int:
    expected_count = int(
        conn.execute(f"SELECT COUNT(*) FROM ({source_sql})", tuple(params)).fetchone()[0]
    )
    staged_count = int(conn.execute(f"SELECT COUNT(*) FROM {staging_table}").fetchone()[0])
    if staged_count != expected_count:
        raise RuntimeError(
            "Applied-layer staging count changed before cutover: "
            f"expected {expected_count:,}, staged {staged_count:,}."
        )
    mismatch = conn.execute(
        f"""
        WITH expected AS ({source_sql})
        SELECT e.grant_id
        FROM expected e
        LEFT JOIN {staging_table} a ON a.grant_id=e.grant_id
        WHERE {APPLIED_DIFFERENCE}
        LIMIT 1
        """,
        tuple(params),
    ).fetchone()
    if mismatch is not None:
        raise RuntimeError(
            "Applied-layer staging no longer exactly matches current accepted decisions; "
            f"first mismatched grant_id={mismatch['grant_id']!r}."
        )
    return expected_count


def _install_staged_applied_layer(
    conn: sqlite3.Connection,
    source_sql: str,
    params: Sequence[Any],
    loaded_count: int,
) -> int:
    """Atomically replace the visible applied table/view after an exact recheck."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        expected_count = _require_staged_applied_matches(
            conn,
            APPLIED_STAGING_TABLE,
            source_sql,
            params,
        )
        if expected_count != loaded_count:
            raise RuntimeError(
                "Applied-layer install count changed unexpectedly before cutover: "
                f"loaded {loaded_count:,}, current expected {expected_count:,}."
            )
        # Rotate only at the atomic visible-layer cutover. Hidden staging work
        # is not queried by the network builder, and a failed cutover rolls this
        # revision change back together with the table/view swap.
        rotate_risk_source_revision(conn)
        conn.execute(f"DROP VIEW IF EXISTS {FINAL_VIEW}")
        conn.execute(f"DROP TABLE IF EXISTS {APPLIED_TABLE}")
        conn.execute(f"ALTER TABLE {APPLIED_STAGING_TABLE} RENAME TO {APPLIED_TABLE}")
        _create_final_view(conn)
        _check_filed_grant_exclusions(conn)
        conn.execute(f"ANALYZE {APPLIED_TABLE}")
        conn.commit()
        return expected_count
    except BaseException:
        conn.rollback()
        raise


def reported_grant_signature(example):
    if example.get("person_group"):
        return example["person_group"]
    return signature_from_parts(example["reported_ein"], normalize_name(example["name"]),
        normalize_address(example["street"]), example["city"], example["state"], example["zip5"], example["country"])


def _check_filed_grant_exclusions(conn):
    nonspecific.verify_catalog(conn)
    grant_filed_payees.verify_clear(conn, RESOLVED_TABLE, applied=APPLIED_TABLE)
    review_evidence.check_visible_exclusions(conn, FINAL_VIEW, reported_grant_signature)


def _hold_excluded_selections(conn):
    """Preserve a rejected selection and record a review hold for this signature and EIN only."""
    if not review_evidence.exists(conn, review_evidence.EXCLUSIONS):
        return
    conn.execute("SAVEPOINT filed_recipient_holds")
    try:
        for item in conn.execute(f"""SELECT x.signature_hash,x.ein,x.reason,x.evidence_json FROM {review_evidence.EXCLUSIONS} x
                CROSS JOIN {DECISION_TABLE} d ON d.signature_hash=x.signature_hash AND d.selected_ein=x.ein""").fetchall():
            key, ein, reason, evidence_json = item
            unresolved_alias = json.loads(evidence_json).get("kind") == "unsubstantiated_filing_alias"
            sig = conn.execute(f"SELECT * FROM {SIG_TABLE} WHERE signature_hash=?", (key,)).fetchone()
            candidates = conn.execute(f"SELECT * FROM {CAND_TABLE} WHERE signature_hash=? ORDER BY candidate_rank", (key,)).fetchall()
            prior = dict(conn.execute(f"SELECT * FROM {DECISION_TABLE} WHERE signature_hash=?", (key,)).fetchone())
            review_evidence.create_table(conn, review_evidence.HISTORY)
            conn.execute(f"INSERT INTO {review_evidence.HISTORY} VALUES (?,?,?,?) "
                         "ON CONFLICT(signature_hash,ein,decision_sha256) DO NOTHING",
                         (key, ein, review_evidence.digest(prior), json.dumps(prior, ensure_ascii=False, sort_keys=True)))
            output = {"decision": "HUMAN_REVIEW", "candidate_id": "", "confidence": 0.0, "confidence_label": "low",
                      "reason_codes": ["unsubstantiated_filing_alias" if unresolved_alias else "filed_recipient_conflicts_with_ein_owner"], "explanation": reason,
                      "needs_human_review": True}
            validation = validate_ai_output(output, candidates, sig, 0)
            if validation["validation_status"] != "ok" or validation["auto_accept"]:
                raise ValueError(f"Invalid source evidence hold for {key}.")
            row = decision_row_tuple(key, build_ai_input(sig, candidates), candidates, output, validation,
                                     argparse.Namespace(model="rule:unsubstantiated_filing_alias" if unresolved_alias else "rule:verified_recipient_conflict"))
            insert_decision(conn, row)
        conn.execute("RELEASE filed_recipient_holds")
    except BaseException:
        conn.execute("ROLLBACK TO filed_recipient_holds")
        conn.execute("RELEASE filed_recipient_holds")
        raise


def cmd_apply_decisions(args: argparse.Namespace) -> None:
    if not bool(getattr(args, "full_refresh", False)):
        raise RuntimeError(
            "apply-decisions requires --full-refresh; incremental application can retain "
            "stale or revoked matches and is intentionally disabled."
        )
    batch_size = int(args.batch_size)
    if batch_size < 1:
        raise ValueError("--batch-size must be at least 1.")
    min_confidence = args.min_confidence
    if min_confidence is not None and not 0.0 <= float(min_confidence) <= 1.0:
        raise ValueError("--min-confidence must be between 0 and 1.")

    main_path = _require_existing_database_file(args.db, "Main")
    work_arg = clean_text(getattr(args, "work_db", ""))
    work_path = _require_existing_database_file(
        work_arg or GRANT_WORK_DB_PATH or default_grant_work_db_path(str(main_path)),
        "Grant work",
    )
    try:
        same_database = main_path.samefile(work_path)
    except OSError:
        same_database = main_path == work_path
    if same_database:
        raise RuntimeError("Refusing applied-layer rebuild because --db and --work-db are the same file.")

    configure_grant_work_sidecar(str(main_path), str(work_path))
    conn = connect(
        str(main_path),
        readonly=False,
        exclusive=True,
        require_existing_db=True,
        require_existing_work_db=True,
    )
    try:
        _require_apply_decision_readiness(conn)
        _hold_excluded_selections(conn)
        source_sql, params = _applied_source_sql(min_confidence, conn=conn)
        print(
            "Full refresh: building and indexing a hidden applied-match table before atomic cutover...",
            flush=True,
        )
        _drop_stale_applied_staging(conn)
        _create_applied_table(conn, APPLIED_STAGING_TABLE)
        conn.commit()

        insert_sql = (
            f"INSERT INTO {APPLIED_STAGING_TABLE} "
            "(grant_id, signature_hash, selected_ein, selected_name, ai_confidence, "
            "ai_decision, model, applied_at) VALUES (?,?,?,?,?,?,?,?)"
        )
        count = 0
        batch: List[Tuple[Any, ...]] = []
        for row in conn.execute(source_sql, params):
            batch.append(
                (
                    row["grant_id"], row["signature_hash"], row["selected_ein"],
                    row["selected_name"], row["confidence"], row["decision"],
                    row["model"], now_stamp(),
                )
            )
            if len(batch) >= batch_size:
                conn.executemany(insert_sql, batch)
                count += len(batch)
                batch.clear()
                conn.commit()
                print(f"Applied {count:,} grant-level AI matches...", flush=True)
        if batch:
            conn.executemany(insert_sql, batch)
            count += len(batch)
            conn.commit()

        print("Bulk apply complete; indexing and validating the hidden table...", flush=True)
        index_token = f"{os.getpid()}_{time.time_ns()}"
        create_applied_indexes(
            conn,
            APPLIED_STAGING_TABLE,
            index_prefix=f"idx_ai_applied_build_{index_token}",
            analyze=False,
        )
        _install_staged_applied_layer(conn, source_sql, params, count)
        print(
            f"Applied {count:,} grant-level AI matches into {APPLIED_TABLE}; "
            f"final view is {FINAL_VIEW}",
            flush=True,
        )
    finally:
        conn.close()



# ---------------------------------------------------------------------------
# Stats / progress reporting
# ---------------------------------------------------------------------------


def _scalar(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return row[0]
    return row[0]


def _safe_count(conn: sqlite3.Connection, table: str) -> Optional[int]:
    if not table_exists(conn, table):
        return None
    return int(_scalar(conn, f"SELECT COUNT(*) FROM {table}") or 0)


def _fmt_num(x: Any) -> str:
    if x is None:
        return ""
    try:
        if isinstance(x, float):
            return f"{x:,.2f}"
        return f"{int(x):,}"
    except Exception:
        return str(x)


def _pct(part: Any, total: Any) -> Optional[float]:
    try:
        part_f = float(part or 0)
        total_f = float(total or 0)
        if total_f == 0:
            return None
        return round(100.0 * part_f / total_f, 2)
    except Exception:
        return None


def _add_stat(rows: List[Dict[str, Any]], section: str, metric: str, bucket: str = "",
              count: Any = None, total_amount: Any = None, pct_of_grants: Any = None,
              pct_of_section: Any = None, signatures: Any = None, grants_represented: Any = None,
              notes: str = "") -> None:
    rows.append({
        "section": section,
        "metric": metric,
        "bucket": bucket or "",
        "count": int(count) if isinstance(count, bool) is False and count is not None and str(count).replace('.', '', 1).isdigit() else count,
        "signatures": signatures,
        "grants_represented": grants_represented,
        "total_amount": round(float(total_amount), 2) if total_amount not in (None, "") else total_amount,
        "pct_of_grants": pct_of_grants,
        "pct_of_section": pct_of_section,
        "notes": notes,
    })


def _money_expr(prefix: str = "") -> str:
    pfx = prefix + "." if prefix else ""
    return f"COALESCE({pfx}cash_amount,0)+COALESCE({pfx}noncash_amount,0)"


def _raw_grants_money_expr() -> str:
    return "COALESCE(cash_grant_amt,0)+COALESCE(non_cash_assistance_amt,0)"


def _confidence_bucket_expr(col: str) -> str:
    return f"""
    CASE
      WHEN {col} IS NULL THEN 'missing'
      WHEN {col} = 0 THEN '0'
      WHEN {col} < 0.50 THEN '0.01-0.49'
      WHEN {col} < 0.70 THEN '0.50-0.69'
      WHEN {col} < 0.85 THEN '0.70-0.84'
      WHEN {col} < 0.90 THEN '0.85-0.89'
      WHEN {col} < 0.92 THEN '0.90-0.919'
      WHEN {col} < 0.95 THEN '0.92-0.949'
      ELSE '0.95-1.00'
    END
    """


def _candidate_count_bucket_expr(col: str = "candidate_count") -> str:
    return f"""
    CASE
      WHEN {col} IS NULL OR {col}=0 THEN '0'
      WHEN {col}=1 THEN '1'
      WHEN {col} BETWEEN 2 AND 5 THEN '2-5'
      WHEN {col} BETWEEN 6 AND 10 THEN '6-10'
      WHEN {col} BETWEEN 11 AND 20 THEN '11-20'
      ELSE '21+'
    END
    """


def _has_table_or_note(conn: sqlite3.Connection, rows: List[Dict[str, Any]], table: str, section: str) -> bool:
    if table_exists(conn, table):
        return True
    _add_stat(rows, section, "table_missing", table, notes=f"{table} has not been created yet")
    return False


def _top_group_rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
    return list(conn.execute(sql, params))


def _final_match_statistics(conn: sqlite3.Connection):
    # Evaluate the final-view joins once. Apply the confidence thresholds to the
    # grouped scores so a joined payment does not recalculate its final confidence at each threshold.
    rows = conn.execute(f"""
        WITH cells AS (
            SELECT COALESCE(final_match_source,'(missing)') AS source, final_confidence AS score,
                   COUNT(*) AS n, COUNT(*) FILTER (
                       WHERE final_resolved_ein IS NOT NULL AND TRIM(CAST(final_resolved_ein AS TEXT))<>''
                   ) AS resolved_rows
            FROM {FINAL_VIEW}
            GROUP BY 1,2
        ), by_source AS (
            SELECT source AS bucket, SUM(n) AS n, SUM(resolved_rows) AS resolved_rows
            FROM cells GROUP BY source ORDER BY n DESC, bucket DESC
        ), by_confidence AS (
            SELECT {_confidence_bucket_expr("score")} AS bucket, SUM(n) AS n
            FROM cells GROUP BY bucket
            ORDER BY CASE bucket
                WHEN 'missing' THEN 0 WHEN '0' THEN 1 WHEN '0.01-0.49' THEN 2 WHEN '0.50-0.69' THEN 3
                WHEN '0.70-0.84' THEN 4 WHEN '0.85-0.89' THEN 5 WHEN '0.90-0.919' THEN 6
                WHEN '0.92-0.949' THEN 7 ELSE 8 END
        )
        SELECT 'source' AS dimension, bucket, n, resolved_rows FROM by_source
        UNION ALL SELECT 'confidence', bucket, n, NULL FROM by_confidence
    """).fetchall()
    return ([row for row in rows if row["dimension"] == "source"],
            [row for row in rows if row["dimension"] == "confidence"])


def collect_stats(conn: sqlite3.Connection, top_n: int = 50, include_final_view: bool = True) -> List[Dict[str, Any]]:
    """Collect grant matching pipeline statistics.

    The report is intentionally tolerant of partially completed pipelines: if a
    table has not been created yet, the relevant section reports a missing table
    instead of failing.
    """
    stats: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Raw grants table
    # ------------------------------------------------------------------
    if _has_table_or_note(conn, stats, "grants", "raw_grants"):
        total_grants, total_amount, blank = conn.execute(f"""
            SELECT COUNT(*), COALESCE(SUM({_raw_grants_money_expr()}),0),
                   COUNT(*) FILTER (WHERE recipient_ein IS NULL OR TRIM(CAST(recipient_ein AS TEXT))='')
            FROM grants""").fetchone()
        _add_stat(stats, "raw_grants", "total_grants", count=total_grants, total_amount=total_amount, pct_of_grants=100.0)

        nonblank = total_grants - blank
        _add_stat(stats, "raw_grants", "reported_recipient_ein", "blank", count=blank, pct_of_grants=_pct(blank, total_grants))
        _add_stat(stats, "raw_grants", "reported_recipient_ein", "nonblank", count=nonblank, pct_of_grants=_pct(nonblank, total_grants))

        for r in _top_group_rows(conn, f"""
            SELECT COALESCE(NULLIF(TRIM(CAST(g.recipient_ein AS TEXT)),''),'(blank)') AS bucket,
                   COUNT(*) AS n,
                   SUM({_raw_grants_money_expr()}) AS amt
            FROM grants g
            GROUP BY bucket
            ORDER BY n DESC
            LIMIT ?
        """, (min(top_n, 25),)):
            # This top-EIN list is mostly useful for spotting blanks/placeholders.
            _add_stat(stats, "raw_grants", "top_reported_recipient_ein_values", r["bucket"], count=r["n"], total_amount=r["amt"], pct_of_grants=_pct(r["n"], total_grants))

        if table_exists(conn, "returns"):
            for r in _top_group_rows(conn, f"""
                SELECT COALESCE(r.return_type,'(missing)') AS bucket,
                       COUNT(*) AS n,
                       SUM({_raw_grants_money_expr()}) AS amt
                FROM grants g
                LEFT JOIN returns r ON r.filing_id = g.filing_id
                GROUP BY bucket
                ORDER BY n DESC
            """):
                _add_stat(stats, "raw_grants", "grant_rows_by_filer_return_type", r["bucket"], count=r["n"], total_amount=r["amt"], pct_of_grants=_pct(r["n"], total_grants))
    else:
        total_grants = None

    # ------------------------------------------------------------------
    # Deterministic first-pass resolver
    # ------------------------------------------------------------------
    if _has_table_or_note(conn, stats, RESOLVED_TABLE, "deterministic_resolver"):
        resolved_cond = "resolved_ein IS NOT NULL AND TRIM(CAST(resolved_ein AS TEXT))<>''"
        reported_blank_cond = "recipient_reported_ein IS NULL OR TRIM(CAST(recipient_reported_ein AS TEXT))=''"
        cases = {
            "reported_blank_and_resolved": "blank AND resolved",
            "reported_blank_and_unresolved": "blank AND NOT resolved",
            "reported_nonblank_and_resolved": "NOT blank AND resolved",
            "reported_nonblank_and_unresolved": "NOT blank AND NOT resolved",
        }
        review_pools = {
            "confidence_lt_0_70": "confidence < 0.70",
            "confidence_lt_0_85": "confidence < 0.85",
            "confidence_lt_0_90": "confidence < 0.90",
            "confidence_lt_0_92": "confidence < 0.92",
            "warnings_present": "warned",
            "unresolved_or_low_confidence_or_warning": "NOT resolved OR confidence < 0.92 OR warned",
        }
        case_totals = ", ".join(
            f"COUNT(*) FILTER (WHERE {condition}) AS {name}_rows, "
            f"COALESCE(SUM(total_amount) FILTER (WHERE {condition}),0) AS {name}_amount"
            for name, condition in (cases | review_pools).items()
        )
        totals = conn.execute(f"""
            WITH resolver_rows AS (
                SELECT ({resolved_cond}) AS resolved, ({reported_blank_cond}) AS blank,
                       (warning_flags IS NOT NULL AND TRIM(warning_flags)<>'') AS warned, confidence, total_amount
                FROM {RESOLVED_TABLE}
            )
            SELECT COUNT(*) AS rows, COALESCE(SUM(total_amount),0) AS amount,
                   COUNT(*) FILTER (WHERE resolved) AS resolved_rows, {case_totals}
            FROM resolver_rows""").fetchone()
        det_total, det_resolved = totals["rows"], totals["resolved_rows"]
        _add_stat(stats, "deterministic_resolver", "total_rows", count=det_total, total_amount=totals["amount"], pct_of_grants=_pct(det_total, total_grants))
        det_unresolved = det_total - det_resolved
        _add_stat(stats, "deterministic_resolver", "resolved_ein", "nonblank", count=det_resolved, pct_of_grants=_pct(det_resolved, total_grants), pct_of_section=_pct(det_resolved, det_total))
        _add_stat(stats, "deterministic_resolver", "resolved_ein", "blank_unresolved", count=det_unresolved, pct_of_grants=_pct(det_unresolved, total_grants), pct_of_section=_pct(det_unresolved, det_total))

        for label in cases:
            n, amt = totals[label + "_rows"], totals[label + "_amount"]
            _add_stat(stats, "deterministic_resolver", "reported_ein_vs_resolved", label, count=n, total_amount=amt, pct_of_grants=_pct(n, total_grants), pct_of_section=_pct(n, det_total))

        for r in _top_group_rows(conn, f"""
            SELECT COALESCE(match_status,'(missing)') AS bucket,
                   COUNT(*) AS n,
                   SUM(total_amount) AS amt,
                   SUM(CASE WHEN {resolved_cond} THEN 1 ELSE 0 END) AS resolved_n
            FROM {RESOLVED_TABLE}
            GROUP BY bucket
            ORDER BY n DESC
            LIMIT ?
        """, (top_n,)):
            _add_stat(stats, "deterministic_resolver", "match_status", r["bucket"], count=r["n"], total_amount=r["amt"], pct_of_grants=_pct(r["n"], total_grants), pct_of_section=_pct(r["n"], det_total), notes=f"resolved_rows={r['resolved_n']}")

        for r in _top_group_rows(conn, f"""
            SELECT COALESCE(match_method,'(missing)') AS bucket,
                   COUNT(*) AS n,
                   SUM(total_amount) AS amt
            FROM {RESOLVED_TABLE}
            GROUP BY bucket
            ORDER BY n DESC
            LIMIT ?
        """, (top_n,)):
            _add_stat(stats, "deterministic_resolver", "match_method", r["bucket"], count=r["n"], total_amount=r["amt"], pct_of_grants=_pct(r["n"], total_grants), pct_of_section=_pct(r["n"], det_total))

        bucket = _confidence_bucket_expr("confidence")
        for r in _top_group_rows(conn, f"""
            SELECT {bucket} AS bucket, COUNT(*) AS n, SUM(total_amount) AS amt
            FROM {RESOLVED_TABLE}
            GROUP BY bucket
            ORDER BY CASE bucket
              WHEN 'missing' THEN 0 WHEN '0' THEN 1 WHEN '0.01-0.49' THEN 2 WHEN '0.50-0.69' THEN 3
              WHEN '0.70-0.84' THEN 4 WHEN '0.85-0.89' THEN 5 WHEN '0.90-0.919' THEN 6
              WHEN '0.92-0.949' THEN 7 ELSE 8 END
        """):
            _add_stat(stats, "deterministic_resolver", "confidence_bucket", r["bucket"], count=r["n"], total_amount=r["amt"], pct_of_grants=_pct(r["n"], total_grants), pct_of_section=_pct(r["n"], det_total))

        for label in review_pools:
            n, amt = totals[label + "_rows"], totals[label + "_amount"]
            _add_stat(stats, "deterministic_resolver", "review_pool", label, count=n, total_amount=amt, pct_of_grants=_pct(n, total_grants), pct_of_section=_pct(n, det_total))

        for r in _top_group_rows(conn, f"""
            SELECT COALESCE(NULLIF(TRIM(warning_flags),''),'(none)') AS bucket,
                   COUNT(*) AS n,
                   SUM(total_amount) AS amt
            FROM {RESOLVED_TABLE}
            GROUP BY bucket
            ORDER BY n DESC
            LIMIT ?
        """, (top_n,)):
            _add_stat(stats, "deterministic_resolver", "warning_flags_string", r["bucket"], count=r["n"], total_amount=r["amt"], pct_of_grants=_pct(r["n"], total_grants), pct_of_section=_pct(r["n"], det_total))

    # ------------------------------------------------------------------
    # Organization identity layer
    # ------------------------------------------------------------------
    if table_exists(conn, ORG_IDENTITY_TABLE):
        n = int(_scalar(conn, f"SELECT COUNT(*) FROM {ORG_IDENTITY_TABLE}") or 0)
        distinct_eins = int(_scalar(conn, f"SELECT COUNT(DISTINCT ein) FROM {ORG_IDENTITY_TABLE}") or 0)
        _add_stat(stats, "org_identity", "identity_rows", count=n)
        _add_stat(stats, "org_identity", "distinct_eins", count=distinct_eins)
        for r in _top_group_rows(conn, f"""
            SELECT source AS bucket, COUNT(*) AS n, COUNT(DISTINCT ein) AS distinct_eins
            FROM {ORG_IDENTITY_TABLE}
            GROUP BY source
            ORDER BY n DESC
            LIMIT ?
        """, (top_n,)):
            _add_stat(stats, "org_identity", "source", r["bucket"], count=r["n"], notes=f"distinct_eins={r['distinct_eins']}")
    else:
        _add_stat(stats, "org_identity", "table_missing", ORG_IDENTITY_TABLE, notes="Run build-identity")

    if table_exists(conn, ORG_TOKEN_TABLE):
        _add_stat(stats, "org_identity", "token_rows", count=int(_scalar(conn, f"SELECT COUNT(*) FROM {ORG_TOKEN_TABLE}") or 0))
    if table_exists(conn, ORG_IDENTITY_FTS_TABLE):
        # FTS row count is often equal-ish to indexed docs; this is cheap enough.
        try:
            _add_stat(stats, "org_identity", "fts_rows", count=int(_scalar(conn, f"SELECT COUNT(*) FROM {ORG_IDENTITY_FTS_TABLE}") or 0))
        except sqlite3.Error as e:
            _add_stat(stats, "org_identity", "fts_rows", notes=f"could not count FTS rows: {e}")

    # ------------------------------------------------------------------
    # Signatures / AI work queue
    # ------------------------------------------------------------------
    if _has_table_or_note(conn, stats, SIG_TABLE, "signatures"):
        sig_total = int(_scalar(conn, f"SELECT COUNT(*) FROM {SIG_TABLE}") or 0)
        sig_grants = int(_scalar(conn, f"SELECT COALESCE(SUM(grant_count),0) FROM {SIG_TABLE}") or 0)
        sig_amt = _scalar(conn, f"SELECT COALESCE(SUM(total_amount),0) FROM {SIG_TABLE}") or 0
        _add_stat(stats, "signatures", "total_signatures", count=sig_total, grants_represented=sig_grants, total_amount=sig_amt, pct_of_grants=_pct(sig_grants, total_grants))

        for r in _top_group_rows(conn, f"""
            SELECT COALESCE(ai_queue_status,'(missing)') AS bucket,
                   COUNT(*) AS sigs,
                   SUM(grant_count) AS grants,
                   SUM(total_amount) AS amt
            FROM {SIG_TABLE}
            GROUP BY bucket
            ORDER BY sigs DESC
            LIMIT ?
        """, (top_n,)):
            _add_stat(stats, "signatures", "ai_queue_status", r["bucket"], signatures=r["sigs"], grants_represented=r["grants"], total_amount=r["amt"], pct_of_section=_pct(r["sigs"], sig_total), pct_of_grants=_pct(r["grants"], total_grants))

        bucket = _candidate_count_bucket_expr("candidate_count")
        for r in _top_group_rows(conn, f"""
            SELECT {bucket} AS bucket,
                   COUNT(*) AS sigs,
                   SUM(grant_count) AS grants,
                   SUM(total_amount) AS amt
            FROM {SIG_TABLE}
            GROUP BY bucket
            ORDER BY CASE bucket WHEN '0' THEN 0 WHEN '1' THEN 1 WHEN '2-5' THEN 2 WHEN '6-10' THEN 3 WHEN '11-20' THEN 4 ELSE 5 END
        """):
            _add_stat(stats, "signatures", "candidate_count_bucket", r["bucket"], signatures=r["sigs"], grants_represented=r["grants"], total_amount=r["amt"], pct_of_section=_pct(r["sigs"], sig_total), pct_of_grants=_pct(r["grants"], total_grants))

        bucket = _confidence_bucket_expr("first_pass_avg_confidence")
        for r in _top_group_rows(conn, f"""
            SELECT {bucket} AS bucket,
                   COUNT(*) AS sigs,
                   SUM(grant_count) AS grants,
                   SUM(total_amount) AS amt
            FROM {SIG_TABLE}
            GROUP BY bucket
            ORDER BY CASE bucket
              WHEN 'missing' THEN 0 WHEN '0' THEN 1 WHEN '0.01-0.49' THEN 2 WHEN '0.50-0.69' THEN 3
              WHEN '0.70-0.84' THEN 4 WHEN '0.85-0.89' THEN 5 WHEN '0.90-0.919' THEN 6
              WHEN '0.92-0.949' THEN 7 ELSE 8 END
        """):
            _add_stat(stats, "signatures", "first_pass_avg_confidence_bucket", r["bucket"], signatures=r["sigs"], grants_represented=r["grants"], total_amount=r["amt"], pct_of_section=_pct(r["sigs"], sig_total), pct_of_grants=_pct(r["grants"], total_grants))

        for r in _top_group_rows(conn, f"""
            SELECT COALESCE(queued_reason,'(missing)') AS bucket,
                   COUNT(*) AS sigs,
                   SUM(grant_count) AS grants,
                   SUM(total_amount) AS amt
            FROM {SIG_TABLE}
            GROUP BY bucket
            ORDER BY sigs DESC
            LIMIT ?
        """, (top_n,)):
            _add_stat(stats, "signatures", "queued_reason", r["bucket"], signatures=r["sigs"], grants_represented=r["grants"], total_amount=r["amt"], pct_of_section=_pct(r["sigs"], sig_total), pct_of_grants=_pct(r["grants"], total_grants))

    # ------------------------------------------------------------------
    # Candidate generation
    # ------------------------------------------------------------------
    if table_exists(conn, CAND_TABLE):
        cand_rows = int(_scalar(conn, f"SELECT COUNT(*) FROM {CAND_TABLE}") or 0)
        cand_sigs = int(_scalar(conn, f"SELECT COUNT(DISTINCT signature_hash) FROM {CAND_TABLE}") or 0)
        cand_eins = int(_scalar(conn, f"SELECT COUNT(DISTINCT ein) FROM {CAND_TABLE}") or 0)
        _add_stat(stats, "candidates", "candidate_rows", count=cand_rows)
        _add_stat(stats, "candidates", "signatures_with_candidates", signatures=cand_sigs)
        _add_stat(stats, "candidates", "distinct_candidate_eins", count=cand_eins)

        if table_exists(conn, SIG_TABLE):
            sig_total = int(_scalar(conn, f"SELECT COUNT(*) FROM {SIG_TABLE}") or 0)
            no_cand_sigs = int(_scalar(conn, f"SELECT COUNT(*) FROM {SIG_TABLE} WHERE COALESCE(candidate_count,0)=0") or 0)
            with_cand_sigs = sig_total - no_cand_sigs
            _add_stat(stats, "candidates", "signature_candidate_coverage", "with_candidates", signatures=with_cand_sigs, pct_of_section=_pct(with_cand_sigs, sig_total))
            _add_stat(stats, "candidates", "signature_candidate_coverage", "no_candidates", signatures=no_cand_sigs, pct_of_section=_pct(no_cand_sigs, sig_total))

        for r in _top_group_rows(conn, f"""
            SELECT COALESCE(source,'(missing)') AS bucket,
                   COUNT(*) AS n,
                   COUNT(DISTINCT signature_hash) AS sigs,
                   COUNT(DISTINCT ein) AS eins
            FROM {CAND_TABLE}
            GROUP BY bucket
            ORDER BY n DESC
            LIMIT ?
        """, (top_n,)):
            _add_stat(stats, "candidates", "candidate_source", r["bucket"], count=r["n"], signatures=r["sigs"], notes=f"distinct_eins={r['eins']}")

        for r in _top_group_rows(conn, f"""
            SELECT COALESCE(candidate_reason,'(missing)') AS bucket,
                   COUNT(*) AS n,
                   COUNT(DISTINCT signature_hash) AS sigs
            FROM {CAND_TABLE}
            GROUP BY bucket
            ORDER BY n DESC
            LIMIT ?
        """, (top_n,)):
            _add_stat(stats, "candidates", "candidate_reason", r["bucket"], count=r["n"], signatures=r["sigs"])

        score_bucket = """
            CASE
              WHEN candidate_score IS NULL THEN 'missing'
              WHEN candidate_score < 50 THEN '<50'
              WHEN candidate_score < 65 THEN '50-64.99'
              WHEN candidate_score < 80 THEN '65-79.99'
              WHEN candidate_score < 90 THEN '80-89.99'
              ELSE '90+'
            END
        """
        for r in _top_group_rows(conn, f"""
            SELECT {score_bucket} AS bucket, COUNT(*) AS n, COUNT(DISTINCT signature_hash) AS sigs
            FROM {CAND_TABLE}
            GROUP BY bucket
            ORDER BY CASE bucket WHEN 'missing' THEN 0 WHEN '<50' THEN 1 WHEN '50-64.99' THEN 2 WHEN '65-79.99' THEN 3 WHEN '80-89.99' THEN 4 ELSE 5 END
        """):
            _add_stat(stats, "candidates", "candidate_score_bucket", r["bucket"], count=r["n"], signatures=r["sigs"])
    else:
        _add_stat(stats, "candidates", "table_missing", CAND_TABLE, notes="Run generate-candidates")

    # ------------------------------------------------------------------
    # Ollama decisions
    # ------------------------------------------------------------------
    if table_exists(conn, DECISION_TABLE):
        dec_total = int(_scalar(conn, f"SELECT COUNT(*) FROM {DECISION_TABLE}") or 0)
        _add_stat(stats, "ai_decisions", "total_decisions", signatures=dec_total)
        for metric, col in [("decision", "decision"), ("validation_status", "validation_status"), ("auto_accept", "auto_accept"), ("needs_human_review", "needs_human_review")]:
            for r in _top_group_rows(conn, f"""
                SELECT COALESCE(CAST({col} AS TEXT),'(missing)') AS bucket,
                       COUNT(*) AS sigs
                FROM {DECISION_TABLE}
                GROUP BY bucket
                ORDER BY sigs DESC
                LIMIT ?
            """, (top_n,)):
                _add_stat(stats, "ai_decisions", metric, r["bucket"], signatures=r["sigs"], pct_of_section=_pct(r["sigs"], dec_total))

        bucket = _confidence_bucket_expr("confidence")
        for r in _top_group_rows(conn, f"""
            SELECT {bucket} AS bucket, COUNT(*) AS sigs
            FROM {DECISION_TABLE}
            GROUP BY bucket
            ORDER BY CASE bucket
              WHEN 'missing' THEN 0 WHEN '0' THEN 1 WHEN '0.01-0.49' THEN 2 WHEN '0.50-0.69' THEN 3
              WHEN '0.70-0.84' THEN 4 WHEN '0.85-0.89' THEN 5 WHEN '0.90-0.919' THEN 6
              WHEN '0.92-0.949' THEN 7 ELSE 8 END
        """):
            _add_stat(stats, "ai_decisions", "confidence_bucket", r["bucket"], signatures=r["sigs"], pct_of_section=_pct(r["sigs"], dec_total))

        auto_sig = int(_scalar(conn, f"SELECT COUNT(*) FROM {DECISION_TABLE} WHERE auto_accept=1 AND validation_status='ok'") or 0)
        _add_stat(stats, "ai_decisions", "auto_accepted_valid_signatures", signatures=auto_sig, pct_of_section=_pct(auto_sig, dec_total))
    else:
        _add_stat(stats, "ai_decisions", "table_missing", DECISION_TABLE, notes="Run adjudicate")

    # ------------------------------------------------------------------
    # Applied AI decisions and final view
    # ------------------------------------------------------------------
    if table_exists(conn, APPLIED_TABLE):
        applied_rows = int(_scalar(conn, f"SELECT COUNT(*) FROM {APPLIED_TABLE}") or 0)
        applied_sigs = int(_scalar(conn, f"SELECT COUNT(DISTINCT signature_hash) FROM {APPLIED_TABLE}") or 0)
        _add_stat(stats, "applied_ai", "applied_grant_rows", count=applied_rows, signatures=applied_sigs, pct_of_grants=_pct(applied_rows, total_grants))
        for r in _top_group_rows(conn, f"""
            SELECT COALESCE(ai_decision,'(missing)') AS bucket, COUNT(*) AS n, COUNT(DISTINCT signature_hash) AS sigs
            FROM {APPLIED_TABLE}
            GROUP BY bucket
            ORDER BY n DESC
            LIMIT ?
        """, (top_n,)):
            _add_stat(stats, "applied_ai", "ai_decision", r["bucket"], count=r["n"], signatures=r["sigs"], pct_of_grants=_pct(r["n"], total_grants))
    else:
        _add_stat(stats, "applied_ai", "table_missing", APPLIED_TABLE, notes="Run apply-decisions")

    if include_final_view:
        if table_exists(conn, FINAL_VIEW):
            source_counts, confidence_counts = _final_match_statistics(conn)
            final_total = sum(r["n"] for r in source_counts)
            final_resolved = sum(r["resolved_rows"] for r in source_counts)
            _add_stat(stats, "final_view", "total_rows", count=final_total, pct_of_grants=_pct(final_total, total_grants))
            _add_stat(stats, "final_view", "final_resolved_ein", "nonblank", count=final_resolved, pct_of_grants=_pct(final_resolved, total_grants), pct_of_section=_pct(final_resolved, final_total))
            _add_stat(stats, "final_view", "final_resolved_ein", "blank_unresolved", count=final_total - final_resolved, pct_of_grants=_pct(final_total - final_resolved, total_grants), pct_of_section=_pct(final_total - final_resolved, final_total))
            for r in source_counts:
                _add_stat(stats, "final_view", "final_match_source", r["bucket"], count=r["n"], pct_of_grants=_pct(r["n"], total_grants), pct_of_section=_pct(r["n"], final_total))
            for r in confidence_counts:
                _add_stat(stats, "final_view", "final_confidence_bucket", r["bucket"], count=r["n"], pct_of_grants=_pct(r["n"], total_grants), pct_of_section=_pct(r["n"], final_total))
        else:
            _add_stat(stats, "final_view", "view_missing", FINAL_VIEW, notes="Run apply-decisions")
    else:
        _add_stat(stats, "final_view", "skipped", notes="Use without --skip-final-view to include final view counts")

    return stats


def print_stats(rows: Sequence[Dict[str, Any]], section_filter: Optional[str] = None) -> None:
    sections: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if section_filter and row.get("section") != section_filter:
            continue
        sections[str(row.get("section", ""))].append(row)
    for section, items in sections.items():
        print(f"\n=== {section} ===")
        print(f"{'metric':32} {'bucket':42} {'count':>14} {'sigs':>10} {'grants':>14} {'pct_grants':>10} {'pct_section':>11} {'amount':>16} notes")
        print("-" * 170)
        for r in items:
            print(
                f"{str(r.get('metric',''))[:32]:32} "
                f"{str(r.get('bucket',''))[:42]:42} "
                f"{_fmt_num(r.get('count')):>14} "
                f"{_fmt_num(r.get('signatures')):>10} "
                f"{_fmt_num(r.get('grants_represented')):>14} "
                f"{'' if r.get('pct_of_grants') is None else f'{r.get('pct_of_grants'):.2f}%':>10} "
                f"{'' if r.get('pct_of_section') is None else f'{r.get('pct_of_section'):.2f}%':>11} "
                f"{_fmt_num(r.get('total_amount')):>16} "
                f"{r.get('notes','')}"
            )


GRANT_STATS_FIELDNAMES = [
    "section", "metric", "bucket", "count", "signatures",
    "grants_represented", "total_amount", "pct_of_grants",
    "pct_of_section", "notes",
]


def write_stats_csv(rows: Sequence[Dict[str, Any]], output_path: str) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=GRANT_STATS_FIELDNAMES)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in GRANT_STATS_FIELDNAMES})


def cmd_stats(args: argparse.Namespace) -> None:
    conn = connect(args.db, readonly=True)
    rows = collect_stats(conn, top_n=args.top_n, include_final_view=not args.skip_final_view)
    if args.csv_out:
        write_stats_csv(rows, args.csv_out)
        print(f"Wrote stats CSV: {args.csv_out}", flush=True)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2)
        print(f"Wrote stats JSON: {args.json_out}", flush=True)
    if not args.no_print:
        print_stats(rows, section_filter=args.section)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_common_db(p: argparse.ArgumentParser) -> None:
    p.add_argument("--db", default=DEFAULT_DB, help=f"SQLite database path (default: {DEFAULT_DB})")
    p.add_argument(
        "--work-db",
        default=None,
        help=(
            "Enhanced grant-matching sidecar database path. "
            "Defaults to IRS_GRANT_WORK_DB_PATH or grant_matching_work.db beside --db."
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AI/rule-assisted grant recipient matcher with v1.26 batch adjudication workflow")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("verify-bmf", help="Verify eo-bmf/eo1.csv ... eo4.csv exist")
    p.add_argument("--project-dir", default=DEFAULT_PROJECT_DIR, help=f"Main project folder containing eo-bmf/ (default: {DEFAULT_PROJECT_DIR})")
    p.add_argument("--bmf-dir", default=None, help="Explicit EO BMF directory")
    p.set_defaults(func=cmd_verify_bmf)

    p = sub.add_parser("build-identity", help="Build org_identity from returns and EO BMF CSVs")
    add_common_db(p)
    p.add_argument("--project-dir", default=DEFAULT_PROJECT_DIR, help=f"Main project folder containing eo-bmf/ (default: {DEFAULT_PROJECT_DIR})")
    p.add_argument("--bmf-dir", default=None, help="Explicit EO BMF directory")
    p.add_argument("--full-refresh", action="store_true", help="Drop and rebuild org_identity")
    p.add_argument("--skip-returns", action="store_true", help="Do not import identity rows from returns")
    p.add_argument("--skip-bmf", action="store_true", help="Do not import EO BMF files")
    p.add_argument("--include-bmf-ico", action="store_true", help="Also index BMF ICO as low-priority alias; off by default")
    p.add_argument("--no-tokens", action="store_true", help="Do not build org_identity_token")
    p.add_argument("--no-fts", action="store_true", help="Do not create/rebuild FTS5 table")
    p.add_argument("--batch-size", type=int, default=50000)
    p.set_defaults(func=cmd_build_identity)

    p = sub.add_parser("build-signatures", help="Build unique hard-case grant recipient signatures")
    add_common_db(p)
    p.add_argument("--full-refresh", action="store_true")
    p.add_argument("--statuses", default="unresolved,conflicting_ein_match,reported_ein_not_found_name_matched,address_unique,address_narrowed_name_match,fuzzy_probable", help="Comma-separated first-pass statuses to queue")
    p.add_argument("--low-confidence-threshold", type=float, default=0.90, help="Queue first-pass rows at or below this confidence")
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--state", default=None)
    p.add_argument("--min-grant-id", type=int, default=None)
    p.add_argument("--max-grant-id", type=int, default=None)
    p.add_argument("--limit", type=int, default=None, help="Limit source grant rows scanned")
    p.add_argument("--flush-every", type=int, default=250000)
    p.set_defaults(func=cmd_build_signatures)

    p = sub.add_parser("generate-candidates", help="Generate candidate EINs for signatures from org_identity")
    add_common_db(p)
    p.add_argument("--stable-order", action="store_true", help="Use deterministic cutoff ties and certify a staging baseline for later reuse")
    p.add_argument("--reuse-work-db", help="Reuse unaffected positive and empty candidate sets from a certified prior work database (read-only)")
    p.add_argument("--full-refresh", action="store_true", help="Drop/rebuild candidate table")
    p.add_argument("--regenerate", action="store_true", help="Regenerate candidates even if they already exist")
    p.add_argument("--state", default=None)
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--queue-status", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--min-candidate-score", type=float, default=45.0)
    p.add_argument("--candidate-mode", choices=["fast", "balanced", "broad"], default="fast",
                   help="fast=exact/EIN/address/name only; balanced=adds geo-constrained token fallback; broad=also allows FTS fallback")
    p.add_argument("--enough-candidates", type=int, default=8,
                   help="In balanced/broad mode, skip token/FTS fallback once this many distinct EINs are found")
    p.add_argument("--token-limit", type=int, default=50)
    p.add_argument("--no-fts", action="store_true", help="Disable FTS even in broad candidate mode")
    p.add_argument("--commit-every", type=int, default=5000)
    p.add_argument("--status-update-every", type=int, default=0,
                   help="Bulk-update signature candidate status/provenance every N processed signatures; default 0 uses a bounded automatic 100,000-row batch")
    p.set_defaults(func=cmd_generate_candidates)

    p = sub.add_parser("test-ollama", help="Send one tiny structured test request to Ollama and print diagnostics")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL)
    p.add_argument("--timeout", type=int, default=180)
    p.add_argument("--num-ctx", type=int, default=4096)
    p.add_argument("--num-predict", type=int, default=700)
    p.add_argument("--format-mode", choices=["schema", "json", "none"], default="schema")
    p.add_argument("--think", action="store_true", help="Enable Ollama thinking mode. Default is OFF for speed and to avoid empty content responses.")
    p.add_argument("--debug-raw-out", default=None, help="Optional text file to append raw Ollama responses for debugging")
    p.set_defaults(func=cmd_test_ollama)

    p = sub.add_parser("adjudicate", help="Ask local Ollama to adjudicate candidate lists")
    add_common_db(p)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL)
    p.add_argument("--timeout", type=int, default=180)
    p.add_argument("--num-ctx", type=int, default=8192)
    p.add_argument("--num-predict", type=int, default=500)
    p.add_argument("--full-refresh", action="store_true", help="Drop/rebuild decision table")
    p.add_argument("--regenerate", action="store_true", help="Regenerate decisions even if one exists")
    p.add_argument("--state", default=None)
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--auto-accept-threshold", type=float, default=0.0, help="Fresh AI minimum confidence (0.90 floor). Human review or missing corroboration blocks acceptance.")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--csv-out", default="ai_grant_decisions.csv")
    p.add_argument("--commit-every", type=int, default=50)
    p.add_argument("--flush-every", type=int, default=10)
    p.add_argument("--progress-every", type=int, default=10)
    p.add_argument("--format-mode", choices=["schema", "json", "none"], default="schema",
                   help="Ollama format parameter mode. Try 'json' if schema mode causes endpoint/model trouble.")
    p.add_argument("--think", action="store_true", help="Enable Ollama thinking mode. Default is OFF for speed and to avoid empty content responses.")
    p.add_argument("--ollama-retries", type=int, default=1, help="Retries per signature after an Ollama call failure")
    p.add_argument("--retry-sleep", type=float, default=2.0, help="Seconds to sleep between Ollama retries")
    p.add_argument("--max-call-failures", type=int, default=3,
                   help="Stop after this many total Ollama failures; use 0 to disable")
    p.add_argument("--max-consecutive-call-failures", type=int, default=3,
                   help="Stop after this many consecutive Ollama failures; use 0 to disable")
    p.add_argument("--fail-fast", action="store_true", help="Stop after the first Ollama call failure")
    p.add_argument("--debug-raw-out", default=None, help="Optional text file to append raw Ollama responses for debugging")
    p.add_argument("--no-reported-ein-shortcut", action="store_true",
                   help="Backward-compatible synonym for --no-reported-ein-triage")
    p.add_argument("--no-reported-ein-triage", action="store_true",
                   help="Disable pre-Ollama reported-EIN triage. Normally leave off so non-conflicting reported EINs skip Ollama.")
    p.add_argument("--reported-ein-shortcut-min-name-score", type=float, default=0.35,
                   help="Minimum weak name agreement required for known-EIN shortcut when recipient name is a real org name; blank/placeholder names bypass this")
    p.add_argument("--reported-ein-shortcut-allow-contradictions", action="store_true",
                   help="Allow reported-EIN triage even when first-pass warning/status suggests the reported EIN may be wrong; normally leave off")
    p.add_argument("--reported-ein-unverified-action", choices=["keep", "human_review", "skip", "ollama"], default="keep",
                   help="When reported EIN is not in org_identity but recipient name is real and no contradiction is flagged: keep=auto-keep filing EIN; human_review=store no-AI review decision; skip=do nothing; ollama=send to model")
    p.add_argument("--reported-ein-unsafe-action", choices=["human_review", "skip", "ollama"], default="human_review",
                   help="For non-contradictory reported-EIN cases unsafe for auto-keep, such as name disagreement or placeholder with unknown EIN")
    p.add_argument("--reported-ein-unverified-confidence", type=float, default=0.935,
                   help="Confidence assigned to auto-kept filing-supplied EINs not found in org_identity")
    p.add_argument("--invalid-reported-ein-action", choices=["ollama", "human_review", "skip", "no_match"], default="ollama",
                   help="For malformed/placeholder reported EINs with otherwise specific recipient names: default sends to model as if EIN were missing")
    p.add_argument("--nonadjudicable-action", choices=["no_match", "human_review", "skip", "ollama"], default="no_match",
                   help="For attachment/list/various-recipient rows: default stores NO_MATCH and skips Ollama")
    p.add_argument("--no-nonadjudicable-recipient-triage", action="store_true",
                   help="Disable pre-Ollama triage for See Attachment / Various / multi-recipient placeholder rows")
    p.set_defaults(func=cmd_adjudicate)

    p = sub.add_parser("backfill-ein-names", help="Incrementally fill blank resolved/selected org names from org_identity without rebuilding pipeline tables")
    add_common_db(p)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_backfill_ein_names)

    p = sub.add_parser("reported-ein-shortcuts", help="Create auto-accepted KEEP_REPORTED_EIN decisions from org_identity without calling Ollama")
    add_common_db(p)
    p.add_argument("--regenerate", action="store_true", help="Overwrite existing decisions for eligible signatures")
    p.add_argument("--signature-hash", default=None, help="Only process one grant_recipient_signature.signature_hash")
    p.add_argument("--reported-ein", default=None, help="Only process signatures with this filing-supplied recipient EIN")
    p.add_argument("--state", default=None)
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--queue-status", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--min-name-score", type=float, default=0.35)
    p.add_argument("--allow-contradictions", action="store_true", help="Allow shortcut even when first-pass warning/status suggests reported EIN may be wrong")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--csv-out", default="reported_ein_shortcuts.csv")
    p.add_argument("--commit-every", type=int, default=5000)
    p.add_argument("--flush-every", type=int, default=5000)
    p.add_argument("--progress-every", type=int, default=50000)
    p.set_defaults(func=cmd_reported_ein_shortcuts)



    p = sub.add_parser("reported-ein-triage", help="Triage all reported-EIN signatures before AI: keep safe reported EINs or park unsafe non-conflicts for human review")
    add_common_db(p)
    p.add_argument("--regenerate", action="store_true", help="Overwrite existing decisions for eligible signatures")
    p.add_argument("--signature-hash", default=None, help="Only process one grant_recipient_signature.signature_hash")
    p.add_argument("--reported-ein", default=None, help="Only process signatures with this filing-supplied recipient EIN")
    p.add_argument("--state", default=None)
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--queue-status", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--min-name-score", type=float, default=0.35)
    p.add_argument("--allow-contradictions", action="store_true", help="Allow triage even when first-pass warning/status suggests reported EIN may be wrong; normally leave off")
    p.add_argument("--unverified-action", choices=["keep", "human_review", "skip", "ollama"], default="keep",
                   help="When reported EIN is not in org_identity but recipient name is real and no contradiction is flagged")
    p.add_argument("--unsafe-action", choices=["human_review", "skip", "ollama"], default="human_review",
                   help="For non-contradictory reported-EIN cases unsafe for auto-keep, such as name disagreement or placeholder with unknown EIN")
    p.add_argument("--unverified-confidence", type=float, default=0.935)
    p.add_argument("--invalid-ein-action", choices=["ollama", "human_review", "skip", "no_match"], default="ollama",
                   help="For malformed/placeholder reported EINs with otherwise specific recipient names")
    p.add_argument("--placeholder-action", choices=["no_match", "human_review", "skip", "ollama"], default="no_match",
                   help="For See Attachment / Various / multi-recipient placeholder rows")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--csv-out", default="reported_ein_triage.csv")
    p.add_argument("--include-skips-in-dry-run", action="store_true",
                   help="When using --dry-run, also write skipped signatures to the CSV with decision=SKIP and validation_error set to the skip reason")
    p.add_argument("--commit-every", type=int, default=5000)
    p.add_argument("--flush-every", type=int, default=5000)
    p.add_argument("--progress-every", type=int, default=50000)
    p.set_defaults(func=cmd_reported_ein_triage)

    p = sub.add_parser("export-adjudication-packets", help="Export signatures+candidates as JSONL packets for offline/ChatGPT-assisted adjudication")
    add_common_db(p)
    p.add_argument("--out", default="adjudication_packets.jsonl", help="Output JSONL packet file")
    p.add_argument("--summary-csv", default=None, help="Optional human-readable CSV summary of exported packets")
    p.add_argument("--format", choices=["jsonl"], default="jsonl")
    p.add_argument("--regenerate", action="store_true", help="Include signatures that already have a decision")
    p.add_argument("--state", default=None)
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--limit", type=int, default=250)
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--include-schema", action="store_true", help="Include JSON schema in every packet; useful but increases file size")
    p.add_argument("--include-reported-ein-shortcut-eligible", action="store_true", help="Backward-compatible: include known reported-EIN shortcut cases in export")
    p.add_argument("--include-reported-ein-nonconflicts", action="store_true", help="Export non-conflicting reported-EIN cases that triage would otherwise keep or park without AI")
    p.add_argument("--reported-ein-shortcut-min-name-score", type=float, default=0.35)
    p.add_argument("--reported-ein-shortcut-allow-contradictions", action="store_true")
    p.add_argument("--reported-ein-unverified-action", choices=["keep", "human_review", "skip", "ollama"], default="keep")
    p.add_argument("--reported-ein-unsafe-action", choices=["human_review", "skip", "ollama"], default="human_review")
    p.add_argument("--reported-ein-unverified-confidence", type=float, default=0.935)
    p.add_argument("--invalid-reported-ein-action", choices=["ollama", "human_review", "skip", "no_match"], default="ollama")
    p.add_argument("--nonadjudicable-action", choices=["no_match", "human_review", "skip", "ollama"], default="no_match")
    p.add_argument("--include-nonadjudicable-placeholders", action="store_true",
                   help="Export See Attachment / Various / multi-recipient placeholder rows that are normally skipped")
    p.add_argument("--progress-every", type=int, default=10000)
    p.set_defaults(func=cmd_export_adjudication_packets)


    p = sub.add_parser("export-adjudication-batches", help="Export remaining adjudication packets into many JSONL batch files for Linux/Ollama processing")
    add_common_db(p)
    p.add_argument("--estimate-thresholds", type=float, nargs="+", metavar="DOLLARS",
                   help="Print eligible recipient groups, grants and dollars for each inclusive minimum in one read-only pass.")
    p.add_argument("--review-holds-csv", help="Exclude archive-only decisions awaiting reconciliation in this release's archive audit")
    p.add_argument("--changed-since", nargs=2, metavar=("PRIOR_MAIN", "PRIOR_WORK"),
                   help="Limit estimates and packets to new, changed or reopened groups compared with this read-only prior release.")
    p.add_argument("--out-dir", default="exports/ai_packets", help="Directory for packet JSONL batch files")
    p.add_argument("--prefix", default="adjudication_packets", help="Filename prefix; files are PREFIX_000001.jsonl, etc.")
    p.add_argument("--manifest", default=None, help="Manifest JSON path. Default: OUT_DIR/PREFIX_manifest.json")
    p.add_argument("--summary-csv", default=None, help="Optional summary CSV of exported packets")
    p.add_argument("--batch-size", type=int, default=10000, help="Packets per JSONL file")
    p.add_argument("--start-index", type=int, default=1)
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--format", choices=["jsonl"], default="jsonl")
    p.add_argument("--regenerate", action="store_true", help="Include signatures that already have a decision")
    p.add_argument("--state", default=None)
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--max-total-amount", type=float, default=None)
    p.add_argument("--limit", type=int, default=None, help="Max packets to export across all batch files")
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--include-schema", action="store_true")
    p.add_argument("--include-reported-ein-shortcut-eligible", action="store_true")
    p.add_argument("--include-reported-ein-nonconflicts", action="store_true")
    p.add_argument("--reported-ein-shortcut-min-name-score", type=float, default=0.35)
    p.add_argument("--reported-ein-shortcut-allow-contradictions", action="store_true")
    p.add_argument("--reported-ein-unverified-action", choices=["keep", "human_review", "skip", "ollama"], default="keep")
    p.add_argument("--reported-ein-unsafe-action", choices=["human_review", "skip", "ollama"], default="human_review")
    p.add_argument("--reported-ein-unverified-confidence", type=float, default=0.935)
    p.add_argument("--invalid-reported-ein-action", choices=["ollama", "human_review", "skip", "no_match"], default="ollama")
    p.add_argument("--nonadjudicable-action", choices=["no_match", "human_review", "skip", "ollama"], default="no_match")
    p.add_argument("--include-nonadjudicable-placeholders", action="store_true")
    p.add_argument("--progress-every", type=int, default=10000)
    p.set_defaults(func=cmd_export_adjudication_batches)

    p = sub.add_parser("import-adjudication-decisions", help="Import externally adjudicated JSONL/JSON/CSV decisions, validate, and store them")
    add_common_db(p)
    p.add_argument("--fail-on-invalid", action="store_true", help="Keep invalid decisions out of the database and fail the job after writing the audit")
    p.add_argument("--require-input-fingerprint", action="store_true",
                   help="Audit and skip legacy worker results without a packet input SHA-256.")
    p.add_argument("--in-file", required=True, help="Decision file from external adjudication: JSONL, JSON, or CSV")
    p.add_argument("--source-model", default="external:chatgpt", help="Model/source label stored in grant_recipient_ai_decision.model")
    p.add_argument("--regenerate", action="store_true", help="Overwrite existing decisions for imported signatures")
    p.add_argument("--dry-run", action="store_true", help="Validate import and write audit CSV, but do not insert decisions")
    p.add_argument("--audit-csv", default="external_decision_import_audit.csv")
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--auto-accept-threshold", type=float, default=0.0, help="Fresh AI minimum confidence (0.90 floor). Human review or missing corroboration blocks acceptance.")
    p.add_argument("--commit-every", type=int, default=5000)
    p.add_argument("--progress-every", type=int, default=10000)
    p.set_defaults(func=cmd_import_adjudication_decisions)



    p = sub.add_parser("import-adjudication-decision-dir", help="Import all decision files from a directory, validating each file with the existing importer")
    add_common_db(p)
    p.add_argument("--fail-on-invalid", action="store_true", help="Keep invalid decisions out of the database and fail the job after writing the audit")
    p.add_argument("--require-input-fingerprint", action="store_true",
                   help="Audit and skip legacy worker results without a packet input SHA-256.")
    p.add_argument("--in-dir", required=True, help="Directory containing decision JSONL/JSON/CSV files returned by the AI worker")
    p.add_argument("--glob", default="decisions_*.jsonl", help="File glob inside --in-dir")
    p.add_argument("--source-model", default="external:linux-ollama", help="Model/source label stored in grant_recipient_ai_decision.model")
    p.add_argument("--regenerate", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--audit-dir", default="imports/ai_decision_audits", help="Directory for per-file audit CSVs")
    p.add_argument("--audit-csv", default="external_decision_import_audit.csv", help="Fallback audit CSV if --audit-dir is blank")
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--auto-accept-threshold", type=float, default=0.0, help="Fresh AI minimum confidence (0.90 floor). Human review or missing corroboration blocks acceptance.")
    p.add_argument("--commit-every", type=int, default=5000)
    p.add_argument("--progress-every", type=int, default=10000)
    p.set_defaults(func=cmd_import_adjudication_decision_dir)

    p = sub.add_parser(
        "migrate-reviewed-decisions",
        help=(
            "Dry-run or apply a revalidated migration of retained non-rule AI/manual/review decisions "
            "from a read-only backup DB into regenerated signatures and candidates"
        ),
    )
    add_common_db(p)
    p.add_argument("--source-db", required=True, help="Read-only source/backup main SQLite DB containing reviewed decisions")
    p.add_argument("--staged-update", action="store_true",
                   help="Rebuild a fresh stage's decision layer from verified source reviews and quarantine changed evidence")
    p.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Write eligible decisions in one offline, exclusive target-pair transaction. "
            "Without this flag the command is a read-only dry run."
        ),
    )
    p.add_argument("--audit-csv", default="exports/reviewed_decision_migration_audit.csv")
    p.add_argument("--quarantine-jsonl", default="exports/reviewed_decision_migration_quarantine.jsonl")
    p.add_argument("--overwrite-audit", action="store_true", help="Atomically replace existing audit/quarantine output files")
    p.add_argument(
        "--replace-existing-reviewed",
        action="store_true",
        help="Replace a different non-rule target decision. Without this flag such conflicts are quarantined.",
    )
    p.add_argument("--batch-size", type=int, default=500, help="Bounded source rows per lookup batch (1-900)")
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--progress-every", type=int, default=10000)
    p.set_defaults(func=cmd_migrate_reviewed_decisions)

    p = sub.add_parser(
        "repair-rule-nonselect-identities",
        help=(
            "Audit and narrowly clear leaked selected identity columns from verified legacy "
            "reported-EIN HUMAN_REVIEW/NO_MATCH rule rows"
        ),
    )
    add_common_db(p)
    p.add_argument(
        "--apply",
        action="store_true",
        help="Apply the verified cleanup in one exclusive transaction; default is a read-only dry run.",
    )
    p.add_argument("--audit-csv", default="exports/rule_nonselect_identity_repair_audit.csv")
    p.add_argument("--overwrite-audit", action="store_true", help="Atomically replace an existing audit CSV.")
    p.set_defaults(func=cmd_repair_rule_nonselect_identities)

    p = sub.add_parser("nonadjudicable-recipient-triage", help="Create no-AI NO_MATCH/HUMAN_REVIEW decisions for See Attachment / Various / placeholder recipient signatures")
    add_common_db(p)
    p.add_argument("--regenerate", action="store_true", help="Overwrite/include signatures that already have a decision")
    p.add_argument("--state", default=None)
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--queue-status", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--action", choices=["no_match", "human_review", "skip", "ollama"], default="no_match",
                   help="Default no_match stores a no-AI NO_MATCH decision with auto_accept=0; use human_review to park them instead")
    p.add_argument("--include-blank-recipient-name", action="store_true",
                   help="Also create decisions for blank recipient-name signatures. Default skips blank names so you can inspect them separately.")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--csv-out", default="nonadjudicable_recipient_triage.csv")
    p.add_argument("--commit-every", type=int, default=5000)
    p.add_argument("--flush-every", type=int, default=5000)
    p.add_argument("--progress-every", type=int, default=50000)
    p.set_defaults(func=cmd_nonadjudicable_recipient_triage)

    p = sub.add_parser("candidate-rule-diagnostics", help="Summarize remaining candidate sets and show which can be resolved by deterministic candidate rules")
    add_common_db(p)
    p.add_argument("--regenerate", action="store_true", help="Include signatures that already have a decision")
    p.add_argument("--state", default=None)
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--queue-status", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--rules", default=",".join(sorted(CANDIDATE_RULES_ALL)), help="Comma-separated rule buckets to consider selected")
    p.add_argument("--include-reported-ein", action="store_true", help="Include signatures with valid reported EINs; default excludes them because reported-EIN triage handles those")
    p.add_argument("--include-contradictions", action="store_true", help="Include strong reported-EIN conflict/possible-bad-EIN cases")
    p.add_argument("--include-nonadjudicable-placeholders", action="store_true")
    p.add_argument("--csv-out", default=None, help="Optional row-level CSV. By default includes only would-decide rows unless --include-skipped is set")
    p.add_argument("--summary-csv", default="candidate_rule_diagnostics_summary.csv")
    p.add_argument("--include-skipped", action="store_true")
    p.add_argument("--top-n", type=int, default=50)
    p.add_argument("--progress-every", type=int, default=100000)
    p.add_argument("--reported-ein-candidate-min-score", type=float, default=120.0)
    p.add_argument("--reported-ein-candidate-confidence", type=float, default=0.965)
    p.add_argument("--single-candidate-min-score", type=float, default=98.0)
    p.add_argument("--single-candidate-min-name-score", type=float, default=0.82)
    p.add_argument("--single-candidate-confidence", type=float, default=0.955)
    p.add_argument("--exact-name-zip-min-score", type=float, default=92.0)
    p.add_argument("--exact-name-zip-min-gap", type=float, default=2.0)
    p.add_argument("--exact-name-zip-confidence", type=float, default=0.975)
    p.add_argument("--exact-name-city-state-min-score", type=float, default=90.0)
    p.add_argument("--exact-name-city-state-min-gap", type=float, default=5.0)
    p.add_argument("--exact-name-city-state-confidence", type=float, default=0.955)
    p.add_argument("--exact-name-state-min-score", type=float, default=87.0)
    p.add_argument("--exact-name-state-min-gap", type=float, default=10.0)
    p.add_argument("--exact-name-state-confidence", type=float, default=0.94)
    p.add_argument("--exact-name-state-no-require-address", dest="exact_name_state_require_address", action="store_false", help="Allow exact-name+state matches even without exact street-address evidence. Default requires exact_address=1.")
    p.set_defaults(exact_name_state_require_address=True)
    p.add_argument("--same-ein-strong-min-score", type=float, default=63.0, help="v1.20 all_candidates_same_ein_strong_evidence: minimum candidate score when exact_name + same-state + geo/address signal exist")
    p.add_argument("--same-ein-strong-min-name-score", type=float, default=0.98)
    p.add_argument("--same-ein-strong-confidence", type=float, default=0.94)
    p.add_argument("--same-ein-high-min-score", type=float, default=95.0)
    p.add_argument("--same-ein-high-min-name-score", type=float, default=0.80)
    p.add_argument("--same-ein-high-confidence", type=float, default=0.955)
    p.add_argument("--same-ein-exact-name-geo-min-score", type=float, default=57.0)
    p.add_argument("--same-ein-exact-name-geo-min-name-score", type=float, default=0.99)
    p.add_argument("--same-ein-exact-name-geo-confidence", type=float, default=0.94)
    p.add_argument("--same-ein-high-name-geo-min-score", type=float, default=57.0)
    p.add_argument("--same-ein-high-name-geo-min-name-score", type=float, default=0.90)
    p.add_argument("--same-ein-high-name-geo-confidence", type=float, default=0.93)
    p.add_argument("--clear-top-exact-name-geo-min-score", type=float, default=60.0)
    p.add_argument("--clear-top-exact-name-geo-min-gap", type=float, default=10.0)
    p.add_argument("--clear-top-exact-name-geo-confidence", type=float, default=0.925)
    p.add_argument("--clear-top-high-name-geo-min-score", type=float, default=65.0)
    p.add_argument("--clear-top-high-name-geo-min-name-score", type=float, default=0.92)
    p.add_argument("--clear-top-high-name-geo-min-gap", type=float, default=20.0)
    p.add_argument("--clear-top-high-name-geo-confidence", type=float, default=0.92)
    p.add_argument("--exact-address-high-name-clear-min-score", type=float, default=90.0)
    p.add_argument("--exact-address-high-name-clear-min-name-score", type=float, default=0.92)
    p.add_argument("--exact-address-high-name-clear-min-gap", type=float, default=10.0)
    p.add_argument("--exact-address-high-name-clear-confidence", type=float, default=0.925)
    p.add_argument("--addr-name-min-name-score", type=float, default=0.75, help="v1.24 address_name_remaining: minimum name_score for exact-address ZIP/city-state same-EIN rules")
    p.add_argument("--addr-name-min-score", type=float, default=80.0)
    p.add_argument("--addr-name-confidence", type=float, default=0.93)
    p.add_argument("--addr-name-city-state-min-score", type=float, default=65.0)
    p.add_argument("--addr-name-city-state-confidence", type=float, default=0.925)
    p.add_argument("--high-address-geo-min-address-score", type=float, default=0.90)
    p.add_argument("--high-address-geo-min-name-score", type=float, default=0.75)
    p.add_argument("--high-address-geo-min-score", type=float, default=70.0)
    p.add_argument("--high-address-geo-confidence", type=float, default=0.92)
    p.add_argument("--exact-name-no-geo-min-score", type=float, default=55.0, help="v1.25 distinctive_exact_name_no_geo: minimum exact-name/no-geography candidate score")
    p.add_argument("--exact-name-no-geo-min-tokens", type=int, default=3, help="v1.25 distinctive_exact_name_no_geo: minimum distinctive non-stopword token count")
    p.add_argument("--exact-name-no-geo-min-length", type=int, default=18, help="v1.25 distinctive_exact_name_no_geo: minimum normalized name length")
    p.add_argument("--exact-name-no-geo-allow-non-us", action="store_true", help="Allow exact-name/no-geo rule for blank/non-US recipient states. Default requires a U.S. state.")
    p.add_argument("--exact-name-no-geo-confidence", type=float, default=0.925)
    p.add_argument("--zip-city-state-name-min-name-score", type=float, default=0.80)
    p.add_argument("--zip-city-state-name-min-score", type=float, default=70.0)
    p.add_argument("--zip-city-state-name-confidence", type=float, default=0.91)
    p.add_argument("--address-rule-min-score", type=float, default=92.0)
    p.add_argument("--address-rule-min-name-score", type=float, default=0.78)
    p.add_argument("--address-rule-min-gap", type=float, default=5.0)
    p.add_argument("--address-rule-confidence", type=float, default=0.955)
    p.add_argument("--clear-best-min-score", type=float, default=100.0)
    p.add_argument("--clear-best-min-gap", type=float, default=25.0)
    p.add_argument("--clear-best-min-name-score", type=float, default=0.80)
    p.add_argument("--clear-best-confidence", type=float, default=0.935)
    p.set_defaults(func=cmd_candidate_rule_diagnostics)

    p = sub.add_parser("candidate-rule-decisions", help="Create rule-based SELECT_CANDIDATE decisions from high-confidence candidate evidence, without Ollama")
    add_common_db(p)
    p.add_argument("--regenerate", action="store_true", help="Overwrite existing decisions for eligible signatures")
    p.add_argument("--state", default=None)
    p.add_argument("--min-total-amount", type=float, default=None)
    p.add_argument("--queue-status", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--max-candidates", type=int, default=20)
    p.add_argument("--rules", default=CANDIDATE_RULES_DEFAULT, help="Comma-separated rule buckets. Aliases include large_safe_remaining, address_name_remaining, and exact_name_no_geo_distinctive (v1.25).")
    p.add_argument(
        "--guided-import-rule-plan",
        action="store_true",
        help="Evaluate the guided import's historical rule/threshold phases in one candidate-table scan",
    )
    p.add_argument("--include-reported-ein", action="store_true", help="Include signatures with valid reported EINs; default excludes them")
    p.add_argument("--include-contradictions", action="store_true", help="Include strong reported-EIN conflict/possible-bad-EIN cases")
    p.add_argument("--include-nonadjudicable-placeholders", action="store_true")
    p.add_argument("--auto-accept-threshold", type=float, default=0.0, help="Compatibility option. Deterministic rules have their own evidence thresholds.")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--csv-out", default="candidate_rule_decisions.csv")
    p.add_argument("--include-skipped", action="store_true")
    p.add_argument("--commit-every", type=int, default=5000)
    p.add_argument("--flush-every", type=int, default=5000)
    p.add_argument("--progress-every", type=int, default=50000)
    p.add_argument("--reported-ein-candidate-min-score", type=float, default=120.0)
    p.add_argument("--reported-ein-candidate-confidence", type=float, default=0.965)
    p.add_argument("--single-candidate-min-score", type=float, default=98.0)
    p.add_argument("--single-candidate-min-name-score", type=float, default=0.82)
    p.add_argument("--single-candidate-confidence", type=float, default=0.955)
    p.add_argument("--exact-name-zip-min-score", type=float, default=92.0)
    p.add_argument("--exact-name-zip-min-gap", type=float, default=2.0)
    p.add_argument("--exact-name-zip-confidence", type=float, default=0.975)
    p.add_argument("--exact-name-city-state-min-score", type=float, default=90.0)
    p.add_argument("--exact-name-city-state-min-gap", type=float, default=5.0)
    p.add_argument("--exact-name-city-state-confidence", type=float, default=0.955)
    p.add_argument("--exact-name-state-min-score", type=float, default=87.0)
    p.add_argument("--exact-name-state-min-gap", type=float, default=10.0)
    p.add_argument("--exact-name-state-confidence", type=float, default=0.94)
    p.add_argument("--exact-name-state-no-require-address", dest="exact_name_state_require_address", action="store_false", help="Allow exact-name+state matches even without exact street-address evidence. Default requires exact_address=1.")
    p.set_defaults(exact_name_state_require_address=True)
    p.add_argument("--same-ein-strong-min-score", type=float, default=63.0, help="v1.20 all_candidates_same_ein_strong_evidence: minimum candidate score when exact_name + same-state + geo/address signal exist")
    p.add_argument("--same-ein-strong-min-name-score", type=float, default=0.98)
    p.add_argument("--same-ein-strong-confidence", type=float, default=0.94)
    p.add_argument("--same-ein-high-min-score", type=float, default=95.0)
    p.add_argument("--same-ein-high-min-name-score", type=float, default=0.80)
    p.add_argument("--same-ein-high-confidence", type=float, default=0.955)
    p.add_argument("--same-ein-exact-name-geo-min-score", type=float, default=57.0)
    p.add_argument("--same-ein-exact-name-geo-min-name-score", type=float, default=0.99)
    p.add_argument("--same-ein-exact-name-geo-confidence", type=float, default=0.94)
    p.add_argument("--same-ein-high-name-geo-min-score", type=float, default=57.0)
    p.add_argument("--same-ein-high-name-geo-min-name-score", type=float, default=0.90)
    p.add_argument("--same-ein-high-name-geo-confidence", type=float, default=0.93)
    p.add_argument("--clear-top-exact-name-geo-min-score", type=float, default=60.0)
    p.add_argument("--clear-top-exact-name-geo-min-gap", type=float, default=10.0)
    p.add_argument("--clear-top-exact-name-geo-confidence", type=float, default=0.925)
    p.add_argument("--clear-top-high-name-geo-min-score", type=float, default=65.0)
    p.add_argument("--clear-top-high-name-geo-min-name-score", type=float, default=0.92)
    p.add_argument("--clear-top-high-name-geo-min-gap", type=float, default=20.0)
    p.add_argument("--clear-top-high-name-geo-confidence", type=float, default=0.92)
    p.add_argument("--exact-address-high-name-clear-min-score", type=float, default=90.0)
    p.add_argument("--exact-address-high-name-clear-min-name-score", type=float, default=0.92)
    p.add_argument("--exact-address-high-name-clear-min-gap", type=float, default=10.0)
    p.add_argument("--exact-address-high-name-clear-confidence", type=float, default=0.925)
    p.add_argument("--addr-name-min-name-score", type=float, default=0.75, help="v1.24 address_name_remaining: minimum name_score for exact-address ZIP/city-state same-EIN rules")
    p.add_argument("--addr-name-min-score", type=float, default=80.0)
    p.add_argument("--addr-name-confidence", type=float, default=0.93)
    p.add_argument("--addr-name-city-state-min-score", type=float, default=65.0)
    p.add_argument("--addr-name-city-state-confidence", type=float, default=0.925)
    p.add_argument("--high-address-geo-min-address-score", type=float, default=0.90)
    p.add_argument("--high-address-geo-min-name-score", type=float, default=0.75)
    p.add_argument("--high-address-geo-min-score", type=float, default=70.0)
    p.add_argument("--high-address-geo-confidence", type=float, default=0.92)
    p.add_argument("--exact-name-no-geo-min-score", type=float, default=55.0, help="v1.25 distinctive_exact_name_no_geo: minimum exact-name/no-geography candidate score")
    p.add_argument("--exact-name-no-geo-min-tokens", type=int, default=3, help="v1.25 distinctive_exact_name_no_geo: minimum distinctive non-stopword token count")
    p.add_argument("--exact-name-no-geo-min-length", type=int, default=18, help="v1.25 distinctive_exact_name_no_geo: minimum normalized name length")
    p.add_argument("--exact-name-no-geo-allow-non-us", action="store_true", help="Allow exact-name/no-geo rule for blank/non-US recipient states. Default requires a U.S. state.")
    p.add_argument("--exact-name-no-geo-confidence", type=float, default=0.925)
    p.add_argument("--zip-city-state-name-min-name-score", type=float, default=0.80)
    p.add_argument("--zip-city-state-name-min-score", type=float, default=70.0)
    p.add_argument("--zip-city-state-name-confidence", type=float, default=0.91)
    p.add_argument("--address-rule-min-score", type=float, default=92.0)
    p.add_argument("--address-rule-min-name-score", type=float, default=0.78)
    p.add_argument("--address-rule-min-gap", type=float, default=5.0)
    p.add_argument("--address-rule-confidence", type=float, default=0.955)
    p.add_argument("--clear-best-min-score", type=float, default=100.0)
    p.add_argument("--clear-best-min-gap", type=float, default=25.0)
    p.add_argument("--clear-best-min-name-score", type=float, default=0.80)
    p.add_argument("--clear-best-confidence", type=float, default=0.935)
    p.set_defaults(func=cmd_candidate_rule_decisions)

    p = sub.add_parser("apply-decisions", help="Apply accepted decisions to separate table and final view")
    add_common_db(p)
    p.add_argument(
        "--full-refresh",
        action="store_true",
        required=True,
        help="Required: atomically replace the complete applied layer; incremental application is unsafe and disabled.",
    )
    p.add_argument("--min-confidence", type=float, default=0.0, help="Optional minimum confidence for applying auto-accepted decisions. v1.28 default is 0.0 because valid AI SELECT_CANDIDATE decisions are accepted by policy.")
    p.add_argument("--batch-size", type=int, default=50000)
    p.set_defaults(func=cmd_apply_decisions)

    p = sub.add_parser("stats", help="Report raw grant, deterministic resolver, candidate, AI decision, and final-view statistics")
    add_common_db(p)
    p.add_argument("--top-n", type=int, default=50, help="Maximum rows for grouped breakdowns")
    p.add_argument("--section", default=None, choices=["raw_grants", "deterministic_resolver", "org_identity", "signatures", "candidates", "ai_decisions", "applied_ai", "final_view"], help="Print only one stats section")
    p.add_argument("--skip-final-view", action="store_true", help="Skip counting the final resolved view if it is expensive or not needed")
    p.add_argument("--csv-out", default=None, help="Optional CSV output path")
    p.add_argument("--json-out", default=None, help="Optional JSON output path")
    p.add_argument("--no-print", action="store_true", help="Do not print tables to console")
    p.set_defaults(func=cmd_stats)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if hasattr(args, "db"):
            configure_grant_work_sidecar(args.db, getattr(args, "work_db", None))
        args.func(args)
        return 0
    except Exception as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
