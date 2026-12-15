"""Bounded, local research adapters. All identifiers are chosen by code, never by the model."""
from __future__ import annotations

from contextlib import closing
import re
import sqlite3
import time

import common
import fac_bulk
import query_name_index
from queries import (
    _olms_payments, _org_names, _risk_network, _risk_screening,
    fraud_risk_dashboard, olms_union_deep_dive, people_lookup,
)
from queries._ask_types import Answer


def _in_range(plan, year):
    if not plan.get("start") and not plan.get("end"):
        return True
    return str(year).isdigit() and (plan.get("start") or 0) <= int(year) <= (plan.get("end") or 9999)


def _answer(plan, summary, headers, rows, source, module, notes=(), *, truncated=False):
    limit = plan["limit"]
    return Answer(summary, headers.split(), rows[:limit], source, list(notes),
                  truncated or len(rows) > limit, module)


def _count(n, name):
    return f"{n:,} {name}" + ("" if n == 1 else "s")


def _fac_excerpts(db, report, reference):
    # Avoid a many-to-many join between narrative entries and award findings.
    if not reference:
        return (None, None)
    result = []
    for table, field, kind in (("fac_findings_text", "finding_text", "narrative"),
                                ("fac_corrective_action_plans", "planned_action", "action")):
        sql = (f"SELECT substr({field},1,1000) FROM {table} WHERE report_id=? AND finding_ref_number=? "
               "ORDER BY rowid LIMIT 3")
        texts = [row[0] for row in db.execute(sql, (report["report_id"], reference))]
        result.append(fraud_risk_dashboard._fac_detail_text({"general": dict(report)}, texts, kind))
    return result


def _audits(plan):
    questioned = bool(plan.get("questioned_costs"))
    kind = plan.get("audit_detail") or ("findings" if questioned else "reports")
    fields = {
        "findings": "reference_number award_reference type_requirement is_questioned_costs "
                    "is_material_weakness is_significant_deficiency is_repeat_finding",
        "awards": "award_reference federal_program_name amount_expended is_direct is_major findings_count",
        "reports": "total_amount_expended gaap_results is_going_concern_included is_material_noncompliance_disclosed",
    }
    if kind not in fields or (questioned and kind != "findings"):
        raise ValueError("Ask for audit findings, award expenditures or report summaries separately.")
    headers = "ein audit_year match_basis auditee_ein auditee_name fy_end_date " + fields[kind]
    if kind == "findings":
        headers += " finding_excerpt corrective_action_excerpt"
    headers += " report_id"
    rows, missing, outside = [], [], []
    matched = 0
    single_report = None
    truncated = False
    notes = ["Audit year and auditee fiscal period apply. Additional-EIN matches describe the auditee as a whole."]
    if len(plan["eins"]) > 1:
        notes.append("Follow-up questions retain every selected EIN, including any without a matching report.")
    if kind == "findings":
        notes.append("A finding can recur across awards. Check the reference number and full audit before relying on excerpts.")
    elif kind == "awards":
        notes.append("Amounts are expenditures reported under federal awards. These differ from Form 990 government grant revenue.")
    notes.append("Flags use 1 for yes, 0 for no and blank for unknown.")
    # Resolve current submissions first. Fetch details only for the selected periods
    # so an older audit cannot be lost to a five-report dashboard preview.
    with closing(common.interruptible_read(fac_bulk.connect_fac_readonly(fac_bulk.DEFAULT_FAC_DB_PATH))) as db:
        stamp = db.execute("SELECT value FROM fac_metadata WHERE key='source_as_of_date'").fetchone()
        for ein in plan["eins"]:
            reports = fac_bulk._reports_for_ein(db, ein, 101)
            if not reports:
                missing.append(ein)
                continue
            if len(reports) > 100:
                notes.append(f"{ein} was limited to the latest 100 reports before period filtering.")
                truncated = True
            window = [r for r in reports[:100] if _in_range(plan, r["audit_year"])]
            matched += len(window)
            if len(window) == 1:
                single_report = window[0]
            if not window:
                outside.append(ein)
            for report in window:
                if len(rows) > plan["limit"]:
                    break
                base = (ein, report["audit_year"], report["ein_match"], report["auditee_ein"],
                        report["auditee_name"], report["fy_end_date"])
                if kind == "reports":
                    rows.append((*base, *(report[key] for key in fields[kind].split()), report["report_id"]))
                    continue
                table = "fac_awards" if kind == "awards" else "fac_findings"
                condition = " AND is_questioned_costs=1" if questioned else ""
                sql = (f"SELECT {','.join(fields[kind].split())} FROM {table} "
                       f"WHERE report_id=?{condition} ORDER BY rowid LIMIT ?")
                for row in db.execute(sql, (report["report_id"], plan["limit"] + 1 - len(rows))):
                    if kind == "findings":
                        req = fraud_risk_dashboard._fac_requirement_text(row["type_requirement"])
                        excerpts = _fac_excerpts(db, report, row["reference_number"])
                        rows.append((*base, *row[:2], req, *row[3:], *excerpts, report["report_id"]))
                    else:
                        rows.append((*base, *row, report["report_id"]))
    if missing:
        notes.append("No local FAC match for " + ", ".join(missing) + ". This does not establish an absence of federal awards.")
    if outside:
        notes.append("Reports found outside the requested audit years for " + ", ".join(outside) + ".")
    label = "findings flagged for questioned costs" if questioned else kind
    if not matched:
        summary = "No matching audit reports in the requested local coverage."
    elif not rows:
        summary = f"No matching {label} in {_count(matched, 'matched audit report')}."
    elif kind == "reports":
        summary = f"Showing {_count(min(plan['limit'], len(rows)), 'audit report')}."
    else:
        noun = "award record" if kind == "awards" else "finding record"
        visible = min(plan["limit"], len(rows))
        count = _count(visible, noun)
        qualifier = " flagged for questioned costs" if questioned else ""
        summary = f"Showing {count}{qualifier} from {_count(matched, 'matched report')}."
    if matched == 1 and single_report is not None and kind != "findings":
        amount = single_report["total_amount_expended"]
        if amount is not None:
            dollars = f"${amount:,.2f}" if amount % 1 else f"${amount:,.0f}"
            summary += f" The auditee reported {dollars} in total federal expenditures."
    source = "Federal Audit Clearinghouse" + (f" · snapshot {stamp[0]}" if stamp and stamp[0] else "")
    return _answer(plan, summary, headers, rows, source, "fraud_risk_dashboard", notes, truncated=truncated)


def _union(plan):
    ein = plan["eins"][0]
    fnum = olms_union_deep_dive._selected_fnum({"ein": ein})
    if fnum is None:
        raise ValueError("No unique accepted OLMS link for this EIN. Check the OLMS IRS Match Audit for candidates.")
    kind = plan.get("union_detail") or ""
    if kind not in ("", "grants", "vendors"):
        raise ValueError("Choose union reports, grants or vendor payments.")
    notes = ["Accepted union match. Periods follow the end of the OLMS reporting period and use its latest filing."]
    low, high = plan.get("start") or 1, plan.get("end") or 9999
    with closing(common.connect_olms_ro()) as db:
        if kind:
            sql, params = _olms_payments.build_sql(
                {"scope": "all", "f_nums": str(fnum), "min_year": low, "max_year": high},
                grants=kind == "grants",
            )
            # Some filings include empty category placeholders without payee or amounts.
            sql = f"""SELECT * FROM ({sql})
                      WHERE NULLIF(TRIM(payee_name),'') IS NOT NULL OR total_amount IS NOT NULL
                         OR itemized_amount IS NOT NULL OR non_itemized_amount IS NOT NULL
                      ORDER BY period_end DESC,total_amount DESC,payee_name,rpt_id,counterparty_id"""
            fields = ("matched_union_ein union_name f_num period_end payee_name matched_recipient_ein "
                      "disbursement_category itemized_amount non_itemized_amount total_amount rpt_id")
            indices = [_olms_payments.SUMMARY_HEADERS.index(name) for name in fields.split()]
            rows = [tuple(row[i] for i in indices) for row in db.execute(sql + " LIMIT ?", [*params, plan["limit"] + 1])]
            module = "olms_grants_paid" if kind == "grants" else "olms_vendors_paid"
            notes.append("Annual payee summaries omit blank rows with no payee or amounts. "
                         "Category 503 includes contributions, gifts and grants. Vendor results exclude 503.")
        else:
            fields = "ein union_name f_num period_start period_end form_type members receipts disbursements assets liabilities rpt_id"
            rows = db.execute("""
                SELECT ?,o.display_name,p.f_num,p.period_start,p.period_end,p.latest_form_type,
                       f.members,f.ttl_receipts,f.ttl_disbursements,f.ttl_assets,f.ttl_liabilities,p.latest_rpt_id
                FROM filing_periods p JOIN filings f ON f.rpt_id=p.latest_rpt_id
                JOIN organizations o ON o.f_num=p.f_num
                WHERE p.f_num=? AND CAST(strftime('%Y',p.period_end) AS INTEGER) BETWEEN ? AND ?
                ORDER BY p.period_end DESC,p.latest_rpt_id DESC LIMIT ?
            """, (ein, fnum, low, high, plan["limit"] + 1)).fetchall()
            module = "olms_union_deep_dive"
    noun = {"grants": "grant record", "vendors": "vendor payment", "": "filing"}[kind]
    summary = f"EIN {ein} matches OLMS file {fnum}. Showing {_count(min(plan['limit'], len(rows)), noun)}."
    return _answer(plan, summary, fields, rows, "OLMS · accepted IRS matches", module, notes)


def _role_condition(role):
    flag = {"officer": "is_officer", "director": "is_director", "key_employee": "is_key_employee"}.get(role)
    if not flag:
        raise ValueError("Select officers, directors or key employees.")
    return f"UPPER(TRIM(CAST(t.{flag} AS TEXT))) IN ('X','1','TRUE','T','YES','Y')"


def _shared_role_matches(edges, role):
    # Confirm both flags in the source returns. Titles and name matches alone
    # cannot establish that two entities listed the same kind of office.
    def key(edge, prefix):
        row_id = str(edge.get(prefix + "provenance_row_id"))
        if edge.get(prefix + "provenance_table") == "officers" and row_id.isdecimal():
            return edge[prefix + "filing_id"], int(row_id)
        return None

    witnesses = [(edge, key(edge, ""), key(edge, "focal_")) for edge in edges]
    condition = _role_condition(role)
    ids = {record[1] for _, left, right in witnesses if left and right for record in (left, right)}
    matches = set()
    with closing(common.connect_ro()) as db:
        for batch in _org_names.batches(ids):
            placeholders = ",".join("?" for _ in batch)
            sql = f"SELECT t.filing_id,t.id FROM officers t WHERE t.id IN ({placeholders}) AND {condition}"
            matches.update(db.execute(sql, batch))
    return [edge for edge, left, right in witnesses if left in matches and right in matches]


def _network(plan):
    ein = plan["eins"][0]
    kind = plan.get("network_detail") or ""
    types = {"people": "person", "addresses": "address", "contractors": "contractor"}
    if kind not in ("", "shared", *types):
        raise ValueError("Choose shared people, addresses or contractors.")
    main = common.current_db_path()
    cap = plan["limit"] + 1
    data = _risk_network.network_for_ein(
        _risk_network.risk_network_path(main), ein, main_db_path=main,
        min_tax_year=plan.get("start"), max_tax_year=plan.get("end"),
        incoming_limit=cap, outgoing_limit=cap, shared_edge_limit=max(1000, cap),
    )
    notes = ["Scored connections only. Shared names or addresses are leads, not proof of identity. "
             "Common hubs are suppressed in shared matches. Do not total this sample."]
    if not data["coverage"].get("requested_window_has_coverage"):
        notes.append("The index has no focal filing for the requested period. Other filers may still refer to this EIN.")
    if kind == "people" and plan.get("executive_role"):
        role = plan["executive_role"]
        data["shared_neighbors"] = _shared_role_matches(data["shared_neighbors"], role)
        notes.append(f"Both Part VII records must mark the {role.replace('_', ' ')} role. "
                     "The network uses one representative filing per shared name for the requested EIN.")
    groups = ("shared_neighbors",) if kind else ("incoming", "outgoing", "shared_neighbors")
    rows = []
    for group in groups:
        for edge in data[group]:
            if kind in types and edge["target_type"] != types[kind]:
                continue
            rows.append((ein, group, edge["tax_year"], edge["edge_type"], edge["source_ein"], edge["source_name"],
                         edge["target_ein"], edge["target_name"], edge["amount"], edge["amount_kind"],
                         edge["confidence_basis"], edge["provenance_table"], edge["provenance_row_id"],
                         edge.get("focal_tax_year"), edge.get("focal_filing_id"), edge["filing_id"]))
    rows.sort(key=lambda row: -(row[2] or 0))
    truncated = any(v for k, v in data["truncated"].items() if not kind or k.startswith("shared"))
    if truncated:
        notes.append("The network reached a source limit before filtering. Narrow the tax years for better coverage.")
    noun = "shared name match" if kind == "people" else "relationship record"
    visible = min(len(rows), plan["limit"])
    count = f"{visible} shared name matches" if kind == "people" and visible != 1 else _count(visible, noun)
    return _answer(plan, f"Showing {count} for {ein}.",
                   "ein direction tax_year relationship source_ein source_name target_ein target_name amount "
                   "amount_kind match_basis source_table record_id focal_year focal_filing_id filing_id",
                   rows, "Indexed relationship network", "fraud_risk_dashboard", notes, truncated=truncated)


def _screening(plan):
    if plan.get("start") or plan.get("end"):
        raise ValueError("IRS screening uses the installed snapshots. Remove the year filter to check status.")
    data = _risk_screening.lookup_irs_status(plan["eins"][0], limit=25)
    if not data.get("available"):
        raise ValueError("The IRS screening snapshot is unavailable.")
    fields = "ein primary_name dataset_key status status_date reinstatement_date source_date source_record_id"
    rows = [tuple(r[k] for k in fields.split()) for r in data["results"]]
    notes = ["Exact EIN only. Historical revocations may be followed by reinstatement. Missing records cannot establish eligibility."]
    notes.extend(f"{r['title']} · {r.get('source_date') or 'source date unavailable'}" for r in data["coverage"])
    if {"irs_pub78", "irs_auto_revocation"} - {r["dataset_key"] for r in data["coverage"] if r["complete_snapshot"]}:
        notes.append("One or both IRS snapshots are unavailable or marked incomplete.")
    return _answer(plan, f"Showing {_count(min(len(rows), plan['limit']), 'IRS screening record')}.",
                   fields, rows, "IRS Publication 78 and automatic revocations", "fraud_risk_dashboard",
                   notes, truncated=len(rows) == 25)


def _risk(plan):
    ein = plan["eins"][0]
    report = fraud_risk_dashboard._build_report({"ein": ein, "external_mode": "local"})
    if report.get("error"):
        raise ValueError(report["error"])
    priority = plan.get("risk_detail") or ""
    if priority not in ("", "high", "medium", "low"):
        raise ValueError("Choose high, medium or low priority.")
    notes = ["Local dashboard leads require investigation. Related years are retained for context. No live checks ran."]
    rows = []
    for lead in report["leads"]:
        if priority and lead["severity"].lower() != priority:
            continue
        if (plan.get("start") or plan.get("end")) and not any(_in_range(plan, year) for year in lead["years"]):
            continue
        evidence = " | ".join(f"{yr} {detail}".strip() for yr, detail in lead["history"])
        rows.append((ein, lead["severity"], lead["track"], lead["title"], ", ".join(map(str, lead["years"])),
                     lead["confidence"], evidence, lead["alternative"], lead["next_step"], lead["lead_id"],
                     ", ".join(lead["filing_ids"])))
    return _answer(plan, f"{_count(len(rows), 'matching lead')} for {report['org_name']}.",
                   "ein priority track title years confidence evidence alternative next_step lead_id filing_ids",
                   rows, "Fraud & Risk Indicators · local sources", "fraud_risk_dashboard", notes)


def _irs_scope(plan):
    placeholders = ",".join("?" for _ in plan["eins"])
    filters = ["c.tax_year BETWEEN ? AND ?"]
    params = [plan.get("start") or 1, plan.get("end") or 9999]
    if placeholders:
        filters.append(f"c.ein IN ({placeholders})")
        params.extend(plan["eins"])
    if plan.get("state"):
        filters.append("r.state=?")
        params.append(plan["state"])
    return " AND ".join(filters), params


def _compensation(plan):
    """Use the full Part VII roster, avoiding duplicate highest-paid and former subsets."""
    scope, params = _irs_scope(plan)
    contractors = plan["topic"] == "contractors"
    with closing(common.connect_ro()) as db:
        if contractors:
            table = "vw_contractors"
            columns = f"{_org_names.contractor_sql(db, 't')},t.services_desc,t.compensation_amt"
            headers = "contractor_name services_desc compensation_amt"
            notes = ["Canonical returns. Amounts are the reported compensation for each contractor entry."]
            module, source = "ngo_contractors_out", "IRS contractor disclosures"
        else:
            table = "officers"
            columns = ("t.person_name,t.title_txt,t.comp_from_org,t.comp_from_related,t.other_compensation,"
                       "t.is_officer,t.is_director,t.is_key_employee,t.is_former")
            headers = ("person_name title comp_from_org comp_from_related other_compensation "
                       "is_officer is_director is_key_employee is_former")
            notes = ["Form 990 Part VII includes officers, directors, key and highly compensated employees. "
                     "Ranked by compensation from the filer. Related and other compensation are shown separately."]
            role = plan.get("executive_role")
            if role:
                scope += " AND " + _role_condition(role)
                notes.append(f"Only rows with the {role.replace('_', ' ')} box checked are included.")
            module, source = "people_lookup_v2", "IRS Form 990 · Part VII"
        sql = f"""
            SELECT c.ein,r.org_name,c.tax_year,{columns},c.filing_id
            FROM canonical_by_ein_year c
            CROSS JOIN {table} t ON t.filing_id=c.filing_id
            JOIN returns r ON r.filing_id=c.filing_id
            WHERE {scope}
            ORDER BY 6 DESC,c.tax_year DESC,c.ein,4,c.filing_id,t.id LIMIT ?
        """
        rows = db.execute(sql, [*params, plan["limit"] + 1]).fetchall()
        headers = f"ein org_name tax_year {headers} filing_id"
        rows = _org_names.project_rows(db, headers.split(), rows)
    noun = "contractor" if contractors else "Part VII compensation"
    return _answer(plan, f"Showing {_count(min(len(rows), plan['limit']), noun + ' record')}.", headers,
                   rows, source, module, notes)


def _people(plan):
    person = (plan.get("person") or "").strip()
    if not plan["eins"] and (len(person) < 3 or len(person) > 150):
        raise ValueError("Enter an EIN or quote an exact full name for People Lookup.")
    detail = plan.get("people_detail") or ""
    if detail not in ("", "schedule_j", "schedule_l"):
        raise ValueError("Choose Schedule J or Schedule L to narrow the search.")
    scope, params = _irs_scope(plan)
    headers = "ein org_name tax_year found_in detail filing_id"
    notes = ["Canonical filings only. The same name can refer to different people. "
             "A person may appear in more than one role or source."]
    if detail == "schedule_l":
        notes.append("Only named individuals on Schedule L are shown. Business names and placeholder rows are omitted.")
    if person:
        notes.append("Exact name match, ignoring case. Payment recipients and contractors can be organizations.")
    rows, skipped = [], []
    with closing(common.connect_ro()) as db:
        deadline = time.monotonic() + 8
        interrupted = common.read_interrupt.get()
        db.set_progress_handler(lambda: time.monotonic() > deadline or bool(interrupted and interrupted()), 10000)
        indexed = not plan["eins"] and not detail and query_name_index.attach(db)
        for table, col, label, key in people_lookup.CURATED:
            if detail and f"_{detail}_" not in table:
                continue
            if len(rows) > plan["limit"]:
                break
            payment = table in ("vw_contractors", "grants_compat_v1")
            if payment and not person:
                continue
            if not people_lookup._has_col(db, table, col):
                skipped.append(label)
                continue
            conditions = [scope, f"TRIM(t.{col})<>''"]
            bindings = list(params)
            if key.startswith("sched_l_") and people_lookup._has_col(db, table, "placeholder_ind"):
                conditions.append("UPPER(CAST(COALESCE(t.placeholder_ind,'0') AS TEXT)) NOT IN ('1','TRUE','X')")
            if person:
                hit = _org_names.contractor_sql(db, "t") if table == "vw_contractors" else f"t.{col}"
                conditions.append(f"UPPER({hit})=UPPER(?)")
                bindings.append(person)
            if payment and not plan["eins"]:
                if not indexed:
                    skipped.append(label)
                    continue
                conditions.append(query_name_index.candidate_filter(table, "t"))
                bindings.append(person)
                if table == "grants_compat_v1":
                    table = query_name_index.recipient_source()
            # Use filing indexes for restricted lists and name indexes across filers.
            if plan["eins"]:
                source = f"canonical_by_ein_year c CROSS JOIN {table} t ON t.filing_id=c.filing_id"
            else:
                source = f"{table} t CROSS JOIN canonical_by_ein_year c ON c.filing_id=t.filing_id"
            detail_sql = people_lookup._detail_expr(db, table, "t", key, col)
            sql = f"""
                SELECT c.ein,r.org_name,c.tax_year,?,{detail_sql},c.filing_id
                FROM {source} CROSS JOIN returns r ON r.filing_id=c.filing_id
                WHERE {' AND '.join(conditions)}
                ORDER BY c.tax_year DESC,c.ein,c.filing_id,5 LIMIT ?
            """
            rows.extend(db.execute(sql, [label, *bindings, plan["limit"] + 1 - len(rows)]))
        rows = _org_names.project_rows(db, headers.split(), rows)
    if skipped:
        notes.append("Unavailable or missing name index for " + ", ".join(skipped) + ".")
    if person and not detail:
        notes.append("Recipient matches may be provisional. Check Grants Received for review status.")
    return _answer(plan, f"Showing {_count(min(len(rows), plan['limit']), 'matching name and role record')}.",
                   headers, rows, "IRS People Lookup", "people_lookup_v2", notes)


_HANDLERS = {
    "audits": _audits, "union": _union, "risk": _risk, "network": _network, "screening": _screening,
    "people": _people, "executives": _compensation, "contractors": _compensation,
}


def execute(plan: dict) -> Answer:
    """Dispatch a validated plan to approved local sources, keeping absent data explicit."""
    topic = plan["topic"]
    if topic not in _HANDLERS:
        raise ValueError("Unknown research source.")
    eins = list(dict.fromkeys(plan.get("eins") or []))
    maximum = {"audits": 25, "executives": 25, "contractors": 25, "people": 10}.get(topic, 1)
    if any(not re.fullmatch(r"[0-9]{9}", e) for e in eins):
        raise ValueError("Use nine digits per EIN.")
    if len(eins) > maximum or (not eins and topic != "people"):
        raise ValueError("Choose one EIN." if maximum == 1 else f"Choose up to {maximum} EINs for this source.")
    plan = dict(plan, eins=eins, limit=max(1, min(500, int(plan.get("limit") or 100))))
    try:
        return _HANDLERS[topic](plan)
    except sqlite3.OperationalError as exc:
        if str(exc) == "interrupted":
            raise ValueError("This lookup reached its time limit. Narrow the year range or EIN list.") from exc
        raise ValueError(f"The local {topic} data could not be read. Check the installed release.") from exc
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        raise ValueError(f"The local {topic} data is unavailable or out of date. Check the installed release.") from exc
