"""Bounded, read-only evidence for filing, grant and Schedule R questions."""
from contextlib import closing
import re

import common
from queries import _filters, _org_names, lobbying_political_activity, ngo_related_orgs_sched_r
from queries._ask_types import Answer


def _money(value):
    if value is None:
        return "blank"
    return f"${value:,.2f}" if value % 1 else f"${value:,.0f}"


def _conditions(plan, key, year):
    # Field names are constants supplied by these adapters. Bind every user value.
    conditions, args = [], []
    if plan.get("eins"):
        args.extend(plan["eins"])
        conditions.append(f"{key} IN ({','.join('?' for _ in args)})")
    for field, op in [("start", ">="), ("end", "<=")]:
        if plan.get(field) is not None:
            conditions.append(f"{year} {op} ?")
            args.append(plan[field])
    return conditions, args


def _page(db, sql, args, limit):
    cursor = db.execute(sql + " LIMIT ?", [*args, limit + 1])
    names = [col[0] for col in cursor.description]
    rows = cursor.fetchall()
    return names, rows[:limit], len(rows) > limit


def _names(db, headers, rows, key="org_name"):
    # Only resolve filing names after limiting the result (may consult local XML).
    names = _org_names.NameLookup(db).by_filing(row[-1] for row in rows)
    i = headers.index(key)
    return [(*row[:i], names[row[-1]].legal, *row[i + 1:]) if row[-1] in names else row
            for row in rows]


def _versions(db, plan, limit):
    where, args = _conditions(plan, "r.ein", "r.tax_year")
    headers, rows, more = _page(db, f"""
        SELECT r.ein, r.org_name, r.tax_year, r.return_type, r.period_end,
               CASE WHEN c.filing_id IS NOT NULL THEN 'Selected' ELSE 'Other filing' END annual_use,
               r.amended_return_ind, r.return_ts, h.total_revenue, h.government_grants,
               h.total_expenses, r.filing_id
          FROM returns r
          LEFT JOIN canonical_by_ein_year c ON c.filing_id=r.filing_id
          LEFT JOIN core_hot h ON h.filing_id=r.filing_id
         WHERE {' AND '.join(where)}
         ORDER BY r.ein, r.tax_year DESC, r.return_ts DESC, r.filing_id""", args, limit)
    rows = _names(db, headers, rows)
    summary = f"Showing {len(rows):,} filing versions. Only the selected version counts in annual figures."
    if len(rows) == 2 and rows[0][0] == rows[1][0] and rows[0][2] == rows[1][2] and not more:
        selected = [row for row in rows if row[5] == "Selected"]
        if selected:
            summary = (f"Two filings for {rows[0][2]}. The selected filing reports "
                       f"{_money(selected[0][8])} in revenue.")
    return Answer(summary, headers, rows, "IRS returns and annual filing selection",
                  truncated=more, module="filings_by_eins")


# Preserve an explicit No separately from a missing answer or an inapplicable
# question. 990-PF legislative questions have different wording and scope.
_ACTIVITY = f"""
    CASE WHEN r.return_type IN ('990', '990EZ') THEN
      CASE WHEN UPPER(TRIM(COALESCE(f.lobbying_activities_ind, ez.lobbying_activities_ind)))
                     IN {lobbying_political_activity._TRUTHY} THEN 'Yes'
           WHEN UPPER(TRIM(COALESCE(f.lobbying_activities_ind, ez.lobbying_activities_ind)))
                     IN ('0','FALSE','F','NO','N') THEN 'No' END
    END"""
_SHARE = "CASE WHEN h.total_revenue>0 THEN 100.0*h.government_grants/h.total_revenue END"
_RANKS = {"share": _SHARE, "revenue": "h.total_revenue", "expenses": "h.total_expenses",
          "grants": "h.government_grants"}


def _financials(db, plan, limit):
    ranking = plan["topic"] == "ranking"
    start, end, state = plan.get("start"), plan.get("end"), plan.get("state")
    if ranking and (not start or start != end):
        raise ValueError("Choose a single tax year for this ranking.")
    source, initial = _filters.filing_source(db, state, start, end, targeted=bool(plan.get("eins")))
    where, args = _conditions(plan, "c.ein", "c.tax_year")
    if state:
        where.append("r.state=?")
        args.append(state)
    for metric, expr in (("grants", "h.government_grants"), ("share", _SHARE)):
        if plan.get("min_" + metric) is not None:
            op = ">" if plan.get(metric + "_strict") else ">="
            where.append(f"{expr} {op} ?")
            args.append(plan["min_" + metric])
    if plan.get("lobbying"):
        where.append(_ACTIVITY + " = ?")
        args.append(plan["lobbying"].title())

    order = "c.tax_year DESC, c.ein"
    sort = plan.get("sort") or "grants"
    if ranking and sort == "ein":
        order = "c.ein"
    elif ranking:
        if sort not in _RANKS:
            raise ValueError("Rank by government grants, revenue, expenses or government share.")
        where.append(_RANKS[sort] + " IS NOT NULL")
        order = _RANKS[sort] + " DESC, c.ein"
    # core_hot.lobbying_expense is computed by the importer from Schedule C.
    # It is never used to infer the answer to the separate activity question.
    headers, rows, more = _page(db, f"""
        SELECT c.ein, r.org_name, c.tax_year, h.government_grants, h.total_revenue,
               ROUND({_SHARE}, 2) AS government_share_pct, {_ACTIVITY} AS lobbying_activity,
               h.lobbying_expense, h.total_expenses, h.contributions, h.grants_paid, h.net_assets_eoy,
               r.state, c.return_type, c.period_end, c.amended_return_ind, c.filing_id
        {source}
        LEFT JOIN core_hot h ON h.filing_id=c.filing_id
        LEFT JOIN irs990_root f ON f.filing_id=c.filing_id
        LEFT JOIN irs990_ez_root ez ON ez.filing_id=c.filing_id
        WHERE {' AND '.join(where)}
        ORDER BY {order}""", initial + args, limit)
    rows = _names(db, headers, rows)
    notes = [
        "One selected return per EIN and tax year. Share uses government grants divided by positive total revenue.",
        "Activity is the 990 or 990-EZ answer. Expense comes from Schedule C. Blank fields are unknown or inapplicable."
    ]
    if not rows:
        summary = "No annual filings matched these filters."
    elif ranking and sort == "ein":
        summary = f"Showing {len(rows):,} organizations for {start}, ordered by EIN."
    elif ranking:
        metric = {"share": "government share of revenue", "revenue": "total revenue",
                  "expenses": "total expenses", "grants": "government grants"}[sort]
        summary = f"Showing {len(rows):,} organizations for {start}, highest {metric} first."
    elif len(plan["eins"]) == 1:
        first = dict(zip(headers, rows[0]))
        pct = first["government_share_pct"]
        share = f" ({pct:g}% of revenue)" if pct is not None else ""
        summary = (f"{first['org_name'] or first['ein']} · {first['tax_year']} — "
                   f"Revenue {_money(first['total_revenue'])}, expenses {_money(first['total_expenses'])}. "
                   f"Government grants {_money(first['government_grants'])}{share}. "
                   f"Lobbying activity {first['lobbying_activity'] or 'unavailable'}, "
                   f"expense {_money(first['lobbying_expense'])}.")
    else:
        summary = f"Showing {len(rows):,} annual filings, newest first."
    return Answer(summary, headers, rows, "IRS annual returns and Schedule C", notes, more,
                  "lobbying_political_activity" if plan.get("lobbying") else "ngo_core_data_lookup",
                  list(dict.fromkeys(row[0] for row in rows)))


def _payments(db, plan, limit):
    if not common.GRANT_REVIEW_DB_PATH:
        raise ValueError("Reviewed payment data is unavailable. Check the grant module for filed records.")
    received = plan["topic"] == "received"
    key = "recipient_ein" if received else "grantor_ein"
    where, args = _conditions(plan, key, "yr")
    condition = " AND ".join(where)
    # Aggregate the indexed payment selection before fetching detail. A row
    # limit must never turn a preview subtotal into the full donor amount.
    status = """CASE WHEN pending THEN 'Pending'
                     WHEN NULLIF(recipient_ein,'') IS NULL THEN 'Unlinked' ELSE 'Linked' END"""
    totals = {k: (n, amount) for k, n, amount in db.execute(f"""
        SELECT {status}, COUNT(*), SUM(amount) FROM grant_review.payment
        WHERE {condition} GROUP BY 1 LIMIT 3""", args)}
    pending = plan.get("pending_only")
    if pending:
        condition += " AND pending=1"
    # Rank on the payment index first. Only the limited detail rows need
    # the original filing, corrected fields, payee explanation and name.
    headers, rows, more = _page(db, f"""
        WITH selected AS MATERIALIZED (
           SELECT id, {status} AS attribution FROM grant_review.payment
           WHERE {condition} ORDER BY amount DESC, id LIMIT ?
        )
        SELECT p.tax_year AS donor_tax_year, p.total_amount, s.attribution, p.pending,
               p.grantor_ein, p.grantor_name, p.final_resolved_ein AS recipient_ein,
               p.final_resolved_org_name AS recipient_name, p.recipient_reported_name,
               p.recipient_reported_ein, p.match_method, p.final_confidence, p.review_reason,
               p.review_hold, p.purpose, p.grant_id, p.filing_id
          FROM selected s CROSS JOIN temp.grant_recipient_resolved_plus_ai_v1 p ON p.grant_id=s.id
         ORDER BY p.total_amount DESC, p.grant_id""", args + [limit + 1], limit)
    rows = _names(db, headers, rows, "grantor_name")
    labels = {"Linked": "linked without pending review", "Pending": "pending payee review",
              "Unlinked": "unlinked to a recipient EIN"}
    parts = [f"{totals[k][0]:,} {labels[k]} ({_money(totals[k][1])})"
             for k in labels if k in totals and (not pending or k == "Pending")]
    if parts:
        summary = ". ".join(parts) + "."
        if not received and not pending:
            paid = sum(amount for _, amount in totals.values())
            summary = f"Itemized donor payments totaled {_money(paid)}. " + summary
    else:
        summary = "No matching payments pending review." if pending else "No matching payments."
    notes = ["Itemized payments use donor tax years. An organization's own annual grant figures may differ.",
             "Payee matches reflect attribution evidence. Actual receipt requires independent evidence.",
             "Pending payments are separate from the linked subtotal. Unlinked payments remain in donor records."]
    if more:
        notes.append(f"Totals include all matching payments. Details show the largest {limit:,}.")
    return Answer(summary, headers, rows, "IRS reviewed grant payments", notes, more,
                  "ngo_grants_in" if received else "ngo_grants_out")


def _related(db, plan, limit):
    where, args = _conditions(plan, "c.ein", "c.tax_year")
    # Reuse the six-part report's per-filing indexes and name projection.
    # Part VI is explicitly unrelated and does not belong in this answer.
    parts = " UNION ALL ".join(ngo_related_orgs_sched_r._parts(db, False))
    keys = ["filer_ein", "filer_tax_year", "relationship_category", "related_name", "related_ein",
            "primary_activities", "direct_controlling_entity", "ownership_pct", "controlled_org_ind",
            "total_income_amt", "end_of_year_assets_amt", "transaction_type", "involved_amt", "filing_id"]
    columns = ", ".join(f"{ngo_related_orgs_sched_r.COLUMNS[k]} AS {k}" for k in keys)
    only = plan.get("disregarded_only")
    part_filter = "WHERE sr.relationship_category='Disregarded Entity'" if only else ""
    headers, rows, more = _page(db, f"""
        WITH candidates AS MATERIALIZED (
            SELECT c.ein, c.tax_year, c.filing_id FROM canonical_by_ein_year c
            WHERE {' AND '.join(where)}
        ), sr AS ({parts})
        SELECT {columns} FROM sr {part_filter}
        ORDER BY sr.filer_tax_year DESC, sr.filer_ein, sr.relationship_category,
                 end_of_year_assets_amt DESC, related_name, related_ein, involved_amt, transaction_type""",
        args, limit)
    notes = ["Part I includes entities with blank EINs. Do not add their assets or income to the parent’s totals.",
             "Counts refer to entries in the displayed filings. An entity may recur across years."]
    if only:
        summary = f"Showing {len(rows):,} disregarded entity entries."
        if not more and rows and len({row[-1] for row in rows}) == 1:
            assets = [row[headers.index("end_of_year_assets_amt")] for row in rows]
            if None not in assets:
                summary += f" Combined year-end assets {_money(sum(assets))}."
    else:
        transactions = sum(row[2] == "Transactions with Related Org" for row in rows)
        summary = (f"Showing {len(rows) - transactions:,} entity entries and "
                   f"{transactions:,} separate transaction entries.")
    return Answer(summary, headers, rows, "IRS Schedule R, Parts I–V", notes, more,
                  "ngo_related_orgs_sched_r")


def _profile(db, plan, limit):
    where, args = _conditions(plan, "c.ein", "c.tax_year")
    headers, rows, more = _page(db, f"""
        SELECT c.ein, r.org_name, c.tax_year,
               COALESCE(f.website_address_txt,ez.website_address_txt,pf.website_address_txt,r.website) AS website,
               h.mission_desc,
               h.employees_count, h.volunteers_count, h.investment_income,
               h.membership_dues, h.program_service_revenue, c.filing_id
          FROM canonical_by_ein_year c
          JOIN returns r ON r.filing_id=c.filing_id
          LEFT JOIN core_hot h ON h.filing_id=c.filing_id
          LEFT JOIN irs990_root f ON f.filing_id=c.filing_id
          LEFT JOIN irs990_ez_root ez ON ez.filing_id=c.filing_id
          LEFT JOIN irs990_pf_root pf ON pf.filing_id=c.filing_id
         WHERE {' AND '.join(where)}
         ORDER BY c.tax_year DESC, c.ein""", args, limit)
    return Answer(f"Organization profile · {len(rows)} annual filing" + ("" if len(rows) == 1 else "s"),
                  headers, _names(db, headers, rows), "IRS annual returns",
                  ["One return per EIN and tax year. Blank counts and amounts are unknown or inapplicable."],
                  more, "ngo_core_data_lookup")


_ADAPTERS = {"profile": _profile, "financials": _financials, "ranking": _financials, "versions": _versions,
             "received": _payments, "paid": _payments, "related": _related}


def execute(plan: dict) -> Answer:
    topic = plan["topic"]
    if topic not in _ADAPTERS:
        raise ValueError("Unknown filing question.")
    eins = plan.get("eins") or []
    if not eins and topic != "ranking":
        raise ValueError("Choose at least one EIN.")
    if len(eins) > 500 or any(not re.fullmatch("[0-9]{9}", ein) for ein in eins):
        raise ValueError("Use up to 500 nine-digit EINs.")
    limit = max(1, min(500, int(plan.get("limit") or 500)))
    with closing(common.connect_ro(with_schedule_r=topic == "related", disk_temp=True)) as db:
        return _ADAPTERS[topic](db, plan, limit)
