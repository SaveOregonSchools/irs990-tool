"""Opt-in answer checks for ask_benchmark.py. Never execute model SQL on the user's data."""
from dataclasses import dataclass
import re
import sqlite3
import statistics
import time
from unittest.mock import patch

from queries import ask_database as ask


@dataclass(frozen=True)
class Case:
    question: str
    fields: tuple[str, ...]
    expected: tuple[tuple, ...]
    limit: int | None = None


SQL_CASES = (
    Case("Show the mission for EIN 12-3456789 in 2024.", ("mission_desc",), (("Research Gardens",),)),
    Case("Show the volunteer count for EIN 12-3456789 in 2024.", ("volunteers_count",), ((73,),)),
    Case("Show the investment income for EIN 12-3456789 in 2024.", ("investment_income",), ((3842,),)),
    Case("Show the membership dues for EIN 12-3456789 in 2024.", ("membership_dues",), ((7352,),)),
    Case("How much did 01-2345678 report as membership dues in 2024?", ("membership_dues",), ((None,),)),
    Case("What were membership dues for 01-2345678 for tax year 2023?", ("membership_dues",), ((0,),)),
    Case("List tax year and membership dues for 01-2345678 for 2023 and 2024, most recent first.",
         ("tax_year", "membership_dues"), ((2024, None), (2023, 0))),
    Case("Show total revenue and total expenses for EIN 12-3456789 in 2024.",
         ("total_revenue", "total_expenses"), ((901000, 601000),)),
    Case("What percent of total revenue came from government grants for 01-2345678 in 2024? "
         "Round to two decimal places.", ("percent",), ((42.45,),)),
    Case("List the top two Oregon nonprofits by total revenue in 2024. "
         "Show EIN and total revenue, highest first.",
         ("ein", "total_revenue"), (("123456789", 901000), ("012345678", 400000)), 2),
    Case("List the highest paid officer of 12-3456789 for 2024 by compensation from the organization. "
         "Show person name and amount. Limit to 1 row.",
         ("person_name", "comp_from_org"), (("Ada Example", 98712),), 1),
    Case("List the two highest-paid independent contractors for 12-3456789 in 2024 by compensation, "
         "showing contractor names and compensation amounts, highest first.",
         ("contractor_name", "compensation_amt"), (("Roof Co", 70866), ("Paint Co", 52211)), 2),
)


def fixture(**options):
    """Provide a fresh, bounded query-only connection per attempt, including repairs."""
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE returns(filing_id TEXT PRIMARY KEY, ein TEXT, tax_year INTEGER, state TEXT,
                             org_name TEXT, return_type TEXT DEFAULT '990');
        INSERT INTO returns(filing_id, ein, tax_year, state, org_name) VALUES
          ('B','012345678',2024,'OR','Arts'), ('A','123456789',2024,'OR','Gardens'),
          ('C','012345678',2023,'OR','Arts'), ('D','123456789',2023,'OR','Gardens'),
          ('E','987654321',2024,'WA','Neighbor'), ('F','987612345',2024,'OR','Campus'),
          ('G','123456789',2024,'OR','Gardens');
        CREATE VIEW filer_names AS SELECT *, org_name AS first_line FROM returns;
        -- G is superseded. It wins several rankings if the canonical filter is lost.
        CREATE VIEW canonical_by_ein_year AS
          SELECT filing_id, ein, tax_year, return_type, CASE WHEN filing_id='A' THEN 'X' END AS amended_return_ind
          FROM returns WHERE filing_id != 'G';
        CREATE TABLE core_hot(filing_id TEXT, membership_dues NUMERIC, total_revenue NUMERIC,
                              government_grants NUMERIC, total_expenses NUMERIC, mission_desc TEXT,
                              volunteers_count INTEGER, investment_income NUMERIC);
        INSERT INTO core_hot VALUES
          ('A',7352,901000,188000,601000,'Research Gardens',73,3842),
          ('B',NULL,400000,169800,56000,'Arts',34,108),
          ('C',0,326600,55000,56000,'Arts',34,108),
          ('D',8800,3300000,22000,56000,'Gardens',34,108),
          ('E',1400,2400000,35100,56000,'Neighbor',34,108),
          ('F',950,95000,8100,56000,'Campus',34,108),
          ('G',12345,5200000,171000,56000,'Gardens',34,108);
        CREATE TABLE officers(filing_id TEXT, person_name TEXT, comp_from_org NUMERIC,
                              is_officer TEXT, title_txt TEXT, comp_from_related NUMERIC);
        INSERT INTO officers VALUES
          ('A','Jill Example',56000,'X','Treasurer',80000), ('A','Ada Example',98712,'X','President',0),
          ('A','Rae Example',112000,NULL,'Director',0), ('G','Other Example',183000,'X','President',0);
        CREATE TABLE vw_contractors(filing_id TEXT, contractor_name TEXT, compensation_amt NUMERIC,
          business_name_line1_txt TEXT, business_name_line2_txt TEXT, services_desc TEXT,
          city TEXT, region TEXT, country TEXT);
        INSERT INTO vw_contractors(filing_id,contractor_name,compensation_amt) VALUES
          ('A','Door Co',11211), ('A','Paint Co',52211), ('A','Roof Co',70866), ('G','Other Co',96000);
        PRAGMA query_only=ON;
    """)
    db.set_progress_handler(lambda: 1, 500_000)
    return db


def check_answer(case, sql, headers, rows):
    """Compare the required columns by name, including nulls, row count and ordering."""
    if case.limit and ask._sql_limit(sql) != case.limit:
        return "wrong LIMIT"
    if case.limit and not re.search(r"\border\s+by\b", ask._strip_sql_comments(sql), re.I):
        return "missing ranking order"
    columns = [name.lower() for name in headers]
    indices = []
    for field in case.fields:
        matches = [i for i, col in enumerate(columns) if col == field]
        if field == "percent":
            matches = [i for i, col in enumerate(columns) if re.search("percent|pct|%", col)]
        elif field == "comp_from_org":
            matches = [i for i, col in enumerate(columns) if col in ("comp_from_org", "comp_from_organization")]
        if len(matches) != 1:
            return f"missing or ambiguous column {field}"
        indices.append(matches[0])
    actual = tuple(tuple(row[i] for i in indices) for row in rows)
    return "pass" if actual == case.expected else "wrong values or order"


def benchmark_sql(model, cases=SQL_CASES):
    durations = []
    correct = 0
    # CLI only. Production validation, authorizer and one-repair policy remain in effect.
    with patch.object(ask, "connect_ro", fixture):
        for case in cases:
            started = time.monotonic()
            try:
                with ask.runs.running(None):
                    result = ask._sql_result({}, model, ask.DEFAULT_COMPLEXITY, case.question)
                status = check_answer(case, result.sql, result.answer.headers, result.answer.rows)
            except (ValueError, sqlite3.Error) as exc:
                status = f"rejected ({exc})"
            durations.append(time.monotonic() - started)
            correct += status == "pass"
            print(f"{model} SQL {status} {durations[-1]:.2f}s  {case.question}", flush=True)
    print(f"{model} SQL {correct}/{len(cases)} correct, median {statistics.median(durations):.2f}s")
    return correct == len(cases)
