"""Compare verified, versioned filing evidence for one EIN.

Thresholds below prioritize document review. They are not regulatory thresholds.
No lookup, user data, API call or classification of misconduct belongs here.
"""

from collections import defaultdict
from datetime import date
import math
import re


_EXCESS = "Schedule L excess-benefit transaction"
_NO_GRANTS = "Grants paid total has no grant-detail rows"
_MISMATCH = "Grant detail does not reconcile to return total"
_AMENDMENT = "Amended return selected as canonical"


def _money(n):
    if n is None:
        return "unreported"
    return f"-${abs(n):,.0f}" if n < 0 else f"${n:,.0f}"


def _answer(value):
    return "unreported" if value is None else ("Yes" if value else "No")


def _share(amount, total):
    if amount is None or not total or total <= 0:
        return "unavailable"
    return f"{amount / total:.1%}"


def _line(r, *cells, marks=None):
    # Keep raw text out of HTML here. The queue escapes cells for each output.
    line = dict(filing_id=r["filing_id"],
                cells=["unreported" if v is None else str(v) for v in cells])
    if marks:
        line["marks"] = marks
    return line


def _table(title, columns, rows):
    return dict(title=title, columns=list(columns), rows=list(rows))


def _guidance(schedule):
    return (f"IRS Schedule {schedule} instructions", f"https://www.irs.gov/instructions/i990s{schedule.lower()}")


_FORM_GUIDE = ("IRS Form 990 instructions", "https://www.irs.gov/instructions/i990")


def _years(rows):
    return ", ".join(map(str, sorted({r["tax_year"] for r in rows})))


def _party(row):
    return row.get("business") or row.get("person") or row.get("name") or ""


def _label(row):
    return f"{row['tax_year']} " + ("amended" if row.get("amended") else "original")


def _add(items, rows, key, severity, category, title, evidence, why, action,
         alternative, resolution, *, track="Investigate", confidence="High", entity=None,
         tables=(), headline=None, explanations=(), priority_reason=None, guidance=()):
    item = dict(
        severity=severity, category=category, title=title, tax_year=max(r["tax_year"] for r in rows),
        evidence=evidence, why=why, next_step=action, alternative=alternative, resolution=resolution,
        track=track, confidence=confidence, filing_ids=list(dict.fromkeys(r["filing_id"] for r in rows)),
        event_key=key, evidence_years=sorted({r["tax_year"] for r in rows}),
        priority_override=severity == "High" and track == "Investigate",
    )
    if entity:
        item["entity_ein"] = entity
    if tables:
        item["tables"] = list(tables)
    if headline:
        item["headline"] = headline
    if explanations:
        item["explanations"] = list(explanations)
    if priority_reason:
        item["priority_reason"] = priority_reason
    if guidance:
        item["guidance"] = list(guidance)
    items.append(item)


def _remove(items, row, *titles):
    items[:] = [i for i in items
                if i.get("tax_year") != row["tax_year"] or i.get("title") not in titles]


def _versions(row):
    # Compare complete, same-period versions only. Do not pool their amounts.
    return [v for v in row.get("prior", []) if v.get("available")
            and v.get("filing_id") != row["filing_id"]
            and all(row.get(k) and v.get(k) == row[k]
                    for k in ("ein", "return_type", "tax_year", "period_start", "period_end"))]


def _adjacent(a, b):
    try:
        start, end, following, stop = (date.fromisoformat(r[k]) for r in (a, b)
                                       for k in ("period_start", "period_end"))
    except (ValueError, TypeError, KeyError):
        return False
    return ((following - end).days == 1
            and all(350 <= span.days + 1 <= 380 for span in (end - start, stop - following)))


def _ownership_tables(rows):
    """One checklist per filing, then one line per actual Part I entry."""
    checklist, entities = [], []
    for selected in rows:
        for r in [*_versions(selected), selected]:
            owners = r.get("ownership") or []
            related = r.get("schedule_r_related_rows")
            marks = {}
            if r is selected:
                if (r.get("disregarded_entity") is False and owners
                        or r.get("disregarded_entity") is True and not owners):
                    marks.update({0: "issue", 1: "issue"})
                if (r.get("related_entity") is False and related
                        or r.get("related_entity") is True and related == 0):
                    marks.update({2: "check", 3: "check"})
                if r.get("related_entity") is False and r.get("controlled_entity") is True:
                    marks.update({2: "check", 4: "check"})
            checklist.append(_line(r, _answer(r.get("disregarded_entity")), len(owners),
                                   _answer(r.get("related_entity")), related,
                                   _answer(r.get("controlled_entity")), marks=marks))
            for e in owners:
                entities.append(_line(r, e.get("name"), e.get("ein"), e.get("controller"),
                                      _money(e.get("assets")), _share(e.get("assets"), r.get("assets")),
                                      _money(e.get("income"))))
    tables = [_table("Form 990 Part IV and Schedule R",
                     ["33 · Owns a disregarded entity?", "Part I entries", "34 · Related organization?",
                      "Parts II–IV entries", "35a · Controlled entity?"], checklist)]
    if entities:
        tables.append(_table("Schedule R Part I · Disregarded entities",
                             ["Entity", "EIN", "Direct controller", "Year-end assets",
                              "Share of filer assets", "Income"], entities))
    return tables


def _ownership(items, rows):
    conflicts = []
    missing = []
    for r in rows:
        de = r.get("ownership") or []
        related = r.get("schedule_r_related_rows")
        if ((r.get("disregarded_entity") is False and de)
                or (r.get("related_entity") is False and (related or r.get("controlled_entity") is True))):
            conflicts.append(r)
        elif ((r.get("disregarded_entity") is True and not de)
              or (r.get("related_entity") is True and related == 0)):
            missing.append(r)
    if missing:
        comparisons = [p for r in missing for p in _versions(r)]
        _add(items, missing + comparisons, "r-detail", "Medium", "Data Quality", "Check Schedule R coverage",
             f"Part IV lines 33 or 34 indicate an entity, but the corresponding Schedule R rows are absent in {_years(missing)}.",
             "The source is insufficient to identify the entity.",
             "Check Schedule R Parts I–IV, source attachments and amended versions.",
             "The public copy or extraction may be incomplete.", "Locate the rows or document the missing schedule.",
             track="Data quality", tables=_ownership_tables(missing),
             headline="The filing indicates an entity but the corresponding details are missing",
             guidance=[_FORM_GUIDE, _guidance("R")])
    if not conflicts:
        return
    statements = []
    substantial = defaultdict(set)
    context = []
    entities = set()
    for r in conflicts:
        yr = r["tax_year"]
        context.extend(_versions(r))
        ownership = r.get("ownership") or []
        if r.get("disregarded_entity") is False and ownership:
            largest = max(ownership, key=lambda e: e.get("assets") or 0)
            changed = any(p.get("disregarded_entity") is True for p in _versions(r))
            prior = "changed from Yes to No" if changed else "is No"
            assets = largest.get("assets")
            total = r.get("assets")
            share = f" ({assets / total:.1%} of filer assets)" if assets is not None and total and total > 0 else ""
            statements.append(
                f"{yr} Part IV line 33 {prior}. Schedule R Part I lists {len(ownership)} "
                f"including {largest.get('name') or 'an unnamed entity'} ({largest.get('ein') or 'EIN unreported'}), "
                f"controller {largest.get('controller') or 'unreported'}, assets {_money(assets)}{share} "
                f"and income {_money(largest.get('income'))}.")
            for e in ownership:
                ein, amount = e.get("ein"), e.get("assets") or 0
                if ein:
                    entities.add(ein)
                if (ein and re.fullmatch(r"[0-9]{9}", ein) and len(set(ein)) > 1
                        and (amount >= 1_000_000 or (amount >= 100_000 and total and 0 < total <= 5 * amount))):
                    substantial[ein].add(yr)
        if r.get("related_entity") is False:
            if r.get("controlled_entity") is True:
                statements.append(f"{yr} line 34 is No and line 35a is Yes.")
            if r.get("schedule_r_related_rows"):
                statements.append(f"{yr} line 34 is No with {r['schedule_r_related_rows']} related rows in Parts II–IV.")
    recurring = sorted(ein for ein, years in substantial.items() if len(years) >= 2)
    if recurring:
        statements.append("Repeated substantial Part I assets for EIN " + ", ".join(recurring) + ".")
    focus = recurring if recurring else sorted(entities)
    explanations = []
    has_part_one = any(r.get("disregarded_entity") is False and r.get("ownership") for r in conflicts)
    has_control = any(r.get("related_entity") is False and r.get("controlled_entity") is True for r in conflicts)
    if has_part_one:
        headline = "The filer’s ownership answer conflicts with Schedule R Part I"
        explanations.append(("Line 33 conflicts with Part I",
                             "Line 33 asks about 100% ownership of an entity treated as part of the filer "
                             "for federal income tax. The filer answered No but listed at least one such entity "
                             "in Part I. Its assets and income count toward the filer’s totals. Adding them "
                             "again would double-count them."))
    elif has_control:
        headline = "The filer reported a controlled entity but no related organization"
    else:
        headline = "The filer reported no related organization but listed one on Schedule R"
    if has_control:
        explanations.append(("Lines 34 and 35a disagree",
                             "A controlled entity under section 512(b)(13) must be a related organization. "
                             "A disregarded entity of the filer does not count for line 35a. Naming a direct "
                             "controller in Part I does not explain a Yes on this line."))
    if any(r.get("related_entity") is False and r.get("schedule_r_related_rows") for r in conflicts):
        explanations.append(("Line 34 conflicts with Parts II–IV",
                             "These sections identify other related organizations. A Part I listing alone "
                             "would be consistent with No on line 34."))
    priority = "The conflict calls for checking which organizations the return covers."
    if recurring:
        priority = ("The same EIN met the app’s size test in at least two tax years with a line 33 conflict. "
                    "Each year requires at least $1 million in entity assets, or at least $100,000 and 20% "
                    "of the filer’s total assets. Prior versions serve only as comparisons.")
    elif has_part_one:
        priority += " No single EIN met the app’s recurring asset test in two years with a line 33 conflict."
    action = ("Check dated membership changes, the operating agreement, any buyout, tax classification "
              "elections and consolidation workpapers. For property, compare the deed, leases and rent ledger."
              if has_part_one else "Compare the entity register, tax classifications and voting rights to Schedule R.")
    if has_control:
        action += " Ask which entity line 35a covers and where it appears in the return."
    _add(items, conflicts + context, "r-ownership", "High" if recurring else "Medium",
         "Ownership", "Conflicting ownership and control disclosures", " ".join(statements),
         "The answers leave the scope of the filer’s financial reporting unclear.", action,
         "A checkbox error, change of classification or amendment could explain the difference.",
         "Verify ownership and accounting for each period and obtain the preparer's reconciliation.",
         entity=focus[0] if len(focus) == 1 else None, tables=_ownership_tables(conflicts),
         headline=headline, explanations=explanations, priority_reason=priority,
         guidance=[_FORM_GUIDE, _guidance("R")])


def _audit_and_board(items, rows):
    boards = []
    audits = []
    impossible = False
    sizable_gap = False
    for r in rows:
        voters, directors, independent = r.get("voting_members"), r.get("directors"), r.get("independent_members")
        if voters is not None and independent is not None and independent > voters:
            boards.append(r)
            impossible = True
        elif voters and directors is not None and directors < voters and r.get("officer_pay"):
            boards.append(r)
            sizable_gap |= voters - directors >= max(2, voters * .2)
        separate, group, audited = r.get("separate_audit"), r.get("consolidated_audit"), r.get("audited")
        basis = r.get("audit_basis")
        mismatch = (basis in ("separate", "consolidated", "both") and (
            (separate is not None and separate != (basis in ("separate", "both")))
            or (group is not None and group != (basis in ("consolidated", "both")))))
        if ((audited is False and True in (separate, group))
                or (audited is True and (mismatch or (separate is False and group is False)))):
            audits.append(r)
    repeated = any(_adjacent(a, b) for a, b in zip(boards, boards[1:]))
    if impossible or sizable_gap or repeated:
        counts = " ".join(f"{r['tax_year']} reported {r['voting_members']} voters "
                          f"({r.get('independent_members') if r.get('independent_members') is not None else 'unknown'} "
                          f"independent) and {r.get('directors') if r.get('directors') is not None else 'unknown'} "
                          "marked directors or trustees." for r in boards)
        _add(items, boards, "board-counts", "Medium" if impossible else "Low", "Governance",
             "Compare voting seats with the board roster",
             counts, "Part VI and Part VII count different roles and may cover different dates.",
             "Compare the year-end roster, voting rights, appointment dates and compensation approvals with Part VII.",
             "An officer may vote in another capacity, or membership may have changed.",
             "Account for each voting seat and verify independence at year end.",
             track="Investigate" if impossible else "Research", confidence="High" if impossible else "Medium",
             headline=("Independent voters exceed the reported number of voting members" if impossible else
                       "The number of voting members exceeds the marked directors and trustees"),
             tables=[_table("Board counts · Part VI lines 1a–b and Part VII",
                            ["Voting members", "Independent members", "Marked directors or trustees"],
                            (_line(r, r["voting_members"], r.get("independent_members"), r.get("directors"),
                                   marks={0: "issue", 1: "issue"} if r.get("independent_members") is not None
                                   and r["independent_members"] > r["voting_members"] else {0: "check", 2: "check"})
                             for r in boards))],
             priority_reason=("Independent voters are a subset of voting members. The counts cannot both "
                              "be correct for the same date." if impossible else
                              "A roster gap alone does not establish that a voting member was omitted."),
             guidance=[_FORM_GUIDE])
    if audits:
        detail = " ".join(f"{r['tax_year']} Part IV 12a separate {_answer(r.get('separate_audit'))}, "
                          f"12b consolidated {_answer(r.get('consolidated_audit'))}. "
                          f"Part XII 2b audited {_answer(r.get('audited'))}, basis {r.get('audit_basis') or 'unreported'}."
                          for r in audits)
        _add(items, audits, "audit-scope", "Medium", "Governance", "Conflicting financial audit disclosures",
             detail, "The answers leave the audit scope uncertain. Federal award audit obligations require a separate test.",
             "Obtain the signed opinion and consolidation note. Compare covered entities, dates and adjusting entries.",
             "The preparer may have selected a different basis in each part.",
             "Verify the entities and fiscal periods in the opinion and reconcile both answers.",
             headline="Two parts of the return disagree about the financial statement audit",
             tables=[_table("Audit answers · Parts IV and XII",
                            ["12a · Separate?", "12b · Consolidated?", "2b · Audited?", "2b · Audit basis"],
                            (_line(r, _answer(r.get("separate_audit")), _answer(r.get("consolidated_audit")),
                                   _answer(r.get("audited")), r.get("audit_basis")) for r in audits))],
             explanations=[("Which entities did the auditor cover?",
                            "Separate statements cover the filer alone. Consolidated statements include other "
                            "entities. Compare the scope in Part IV with the answer and basis in Part XII.")],
             guidance=[_FORM_GUIDE])


def _lobby_table(rows):
    return _table("Public funding and lobbying disclosures",
                  ["Government grants", "Total revenue", "Grant share", "IV 4 · Activity or election?",
                   "IX 11d · Lobbying fees", "Schedule C present?"],
                  (_line(r, _money(r.get("government_grants")), _money(r.get("revenue")),
                         _share(r.get("government_grants"), r.get("revenue")), _answer(r.get("lobbying")),
                         _money(r.get("lobbying_fees")), _answer(r.get("schedule_c"))) for r in rows))


def _lobbying(items, rows, name):
    screen = []
    for r in rows:
        if r.get("is_501c3") is not True:
            continue
        answer, fees = r.get("lobbying"), r.get("lobbying_fees")
        grants, revenue = r.get("government_grants"), r.get("revenue")
        if answer is False and (fees or 0) > 0:
            _add(items, [r], "lobby-fees", "Medium", "Lobbying / Political", "Reconcile lobbying fees with Part IV",
                 f"Part IV line 4 is No. Part IX line 11d reports {_money(fees)}.",
                 "Fees and the activity or election question cover different aspects of lobbying.",
                 "Check the applicable reporting method, contracts, invoices and activity descriptions.",
                 "Fee classification or an applicable exception could explain the difference.",
                 "Document what the fees covered and how they were reported.",
                 headline="The return reports lobbying fees despite a No answer on lobbying",
                 tables=[_lobby_table([r])], guidance=[_FORM_GUIDE, _guidance("C")])
        elif answer is True and r.get("schedule_c") is False:
            _add(items, [r], "lobby-attachment", "Medium", "Data Quality", "Check for missing Schedule C",
                 "Part IV line 4 is Yes with no Schedule C in the available filing.",
                 "The response may reflect a section 501(h) election even without expenditures.",
                 "Check the original return, attachments and any subsequent amendment.",
                 "Public copies may be incomplete.", "Locate Schedule C or document the missing attachment.",
                 track="Data quality", tables=[_lobby_table([r])], guidance=[_FORM_GUIDE, _guidance("C")])
        elif (answer is False and grants is not None and grants >= 1_000_000
              and revenue is not None and revenue > 0 and grants * 2 >= revenue):
            screen.append(r)
    if screen:
        total = sum(r["government_grants"] for r in screen)
        share = total / sum(r["revenue"] for r in screen)
        annual = ", ".join(f"{r['tax_year']} {_money(r['government_grants'])} "
                           f"({r['government_grants'] / r['revenue']:.1%})" for r in screen)
        _add(items, screen, "public-funding", "Low", "External Lead", "Check public legislative records",
             f"Part IV line 4 was No in the selected years. Government grants and share of revenue by filing — {annual}. "
             f"Selected years only, {_money(total)} ({share:.1%}). Schedule C appeared in "
             f"{sum(r.get('schedule_c') is True for r in screen)} of {len(screen)} filings.",
             "This research filter selects grants of at least $1 million and half of revenue. Funding alone "
             "does not indicate lobbying. An absent expense is not a reported zero.",
             f'Search state hearing logs, bills, testimony, lobbying registrations and public posts for "{name}" '
             'with "support", "oppose" or "testimony". Verify speaker, capacity, request, bill and date. '
             "Check Schedule C and any section 501(h) election. Assess funding restrictions separately.",
             "General education, personal statements and responses to technical requests may explain public appearances.",
             "Escalate only with attributable activity in the filing period after reviewing context and exceptions.",
             track="Research", tables=[_lobby_table(screen)],
             headline="Government grants fund at least half of revenue in years with a No on lobbying",
             explanations=[("What does line 4 cover?",
                            "The question includes lobbying activity or a section 501(h) election. The fees "
                            "line covers outside services. Schedule C may cover other activity too.")],
             guidance=[_FORM_GUIDE, _guidance("C")])


def _grant_detail(items, r, consistency):
    """Keep the organization coverage check independent of amounts paid to individuals."""
    g = r.get("grants_paid")
    aid = r.get("individual_aid") or []
    summary = consistency.get(r["tax_year"]) or {}
    # Preserve the duplicate-ingestion warning and flow exclusion when raw
    # recipient detail alone exceeds the overall return total.
    if summary.get("inflated") and not summary.get("org_excess"):
        return
    reported = r.get("schedule_i_org_total")
    org = summary.get("detail_total") or 0
    cash = sum(a.get("cash") or 0 for a in aid)
    in_kind = sum(a.get("noncash") or 0 for a in aid)
    foreign = r.get("grants_foreign")
    individual = r.get("grants_domestic_individual")
    domestic = r.get("grants_domestic_org")
    gap = None if g is None else g - org - cash - in_kind
    # Foreign awards and unitemized amounts may explain a residual. Never treat
    # a core foreign-total field as itemized evidence or subtract it twice.
    warning = any(i.get("tax_year") == r["tax_year"] and i.get("title") in (_NO_GRANTS, _MISMATCH)
                  for i in items)
    # Check both categories even if the imported recipient total equals Part I.
    # A smaller Part II alone can reflect itemization thresholds.
    conflict = (
        (individual is not None and abs(individual - cash - in_kind) >= max(10_000, .2 * individual))
        or (domestic is not None and reported is not None and reported - domestic >= max(10_000, .2 * domestic))
        or (gap is not None and gap <= -max(10_000, .2 * g) and (cash or in_kind))
    )
    if not conflict and (not warning or not (cash or in_kind or foreign)):
        return
    breakdown = (f"cash {_money(cash)} and noncash {_money(in_kind)}" if aid else "no rows available")
    detail = (f"Grants paid {_money(g)}. Imported recipient detail {_money(org)}, "
              f"Schedule I Part III {breakdown}. "
              f"Remaining difference {_money(gap)}. Part IX foreign grants {_money(foreign)}.")
    if summary.get("inflated"):
        detail += " Recipient detail is excluded from scored outgoing network conclusions for this filing year."
    supported = (gap == 0 and not foreign and (reported or 0) == org
                 and domestic in (None, org) and individual in (None, cash + in_kind))
    categories = _table("Part IX · Grants by recipient type",
                        ["Domestic organizations", "Domestic individuals", "Foreign", "Total grants paid"],
                        [_line(r, _money(domestic), _money(individual), _money(foreign), _money(g))])
    source = _table("Schedule I and imported detail",
                    ["Part II amounts", "Imported recipients", "Part III cash", "Part III noncash",
                     "Remaining difference"],
                    [_line(r, _money(reported), _money(summary.get("detail_total")),
                           _money(cash if any(a.get("cash") is not None for a in aid) else None),
                           _money(in_kind if any(a.get("noncash") is not None for a in aid) else None),
                           _money(gap))])
    if supported:
        _remove(items, r, _NO_GRANTS, _MISMATCH)
        _add(items, [r], "grants-reconciled", "Low", "Data Quality", "Individual assistance reconciles grant total",
             detail, "Schedule I reports individual assistance by category.",
             "Retain the Part III breakdown separately from recipient EIN matching.",
             "An exact dollar tie does not establish how the funds were used.",
             "Reopen if a different filing or corrected detail changes the reconciliation.", track="Resolved",
             tables=[categories, source], guidance=[_guidance("I")])
    else:
        _remove(items, r, _NO_GRANTS, _MISMATCH)
        material = conflict or (gap is not None and abs(gap) >= max(10_000, g * .2))
        _add(items, [r], "grants-residual", "Medium" if material else "Low",
             "Data Quality", "Reconcile assistance by recipient type", detail +
             f" Part IX domestic organizations {_money(r.get('grants_domestic_org'))}, "
             f"domestic individuals {_money(r.get('grants_domestic_individual'))}. "
             f"Schedule I Part II {_money(reported)}.",
             "A scope difference can persist after counting aggregate assistance.",
             "Compare Part IX lines 1–3 to Schedules I and F. Check itemization thresholds and valuation.",
             "Unitemized or foreign grants can fall outside the recipient records.",
             "Identify the uncovered amounts before assessing recipient matching.", track="Data quality",
             tables=[categories, source], guidance=[_guidance("I")],
             explanations=[("How to read the difference",
                            "The difference subtracts imported recipient detail and reported Part III aid "
                            "from total grants paid. Foreign and unitemized grants can remain in the difference.")])


def _aid_history(items, rows):
    signatures = defaultdict(list)
    for r in rows:
        for version in [r, *_versions(r)]:
            for a in version.get("individual_aid") or []:
                count, cash, kind = a.get("recipients"), a.get("cash") or 0, a.get("noncash") or 0
                if count and count >= 10 and cash + kind >= 10_000 and (cash + kind) % 100:
                    signatures[(count, cash, kind)].append((version, a))
    repeated = []
    lines = []
    context = []
    for (count, cash, kind), entries in signatures.items():
        if len({v["tax_year"] for v, _ in entries}) < 2:
            continue
        labels = ", ".join(dict.fromkeys(f"{_label(v)} {a.get('category') or 'unnamed category'}"
                                         for v, a in entries))
        lines.extend(_line(v, a.get("category"), f"{count:,}", _money(a.get("cash")),
                           _money(a.get("noncash")), _money(cash + kind)) for v, a in entries)
        repeated.append(f"{count:,} recipients and {_money(cash + kind)} in {labels}.")
        context.extend(v for v, _ in entries)
    if repeated:
        _add(items, context, "repeated-aid", "Low", "Grants", "Check repeated assistance counts and amounts",
             " ".join(repeated[:4]), "Schedule I Part III totals recur across reporting periods.",
             "Compare de-identified batch totals, period cutoffs, correction history and program definitions.",
             "Recurring program budgets or a reclassification could explain the same figures.",
             "Verify the period of each total. The pattern alone does not identify duplicate payments.",
             track="Research", confidence="Medium", guidance=[_guidance("I")],
             tables=[_table("Schedule I Part III · Repeated figures",
                            ["Assistance", "Recipients", "Cash", "Noncash", "Reported total"], lines)])
    negative = [r for r in rows if r.get("grant_records") is False and (r.get("grants_paid") or 0) > 0]
    if negative:
        later = [r for r in rows if r.get("grant_records") is True and r["tax_year"] > negative[-1]["tax_year"]]
        detail = f"Schedule I Part I line 1 was No in {_years(negative)}."
        if later:
            detail += f" Subsequent Yes answers in {_years(later)} may indicate improved controls."
        _add(items, negative + later, "grant-records", "Low" if later else "Medium", "Grants",
             "Check grant recordkeeping", detail, "The return reports assistance and a recordkeeping gap.",
             "Check monitoring procedures, eligibility rules and a sample of de-identified award records.",
             "Later improvements may have addressed the issue.", "Verify record coverage for the affected periods.",
             track="Research" if later else "Investigate", guidance=[_guidance("I")],
             tables=[_table("Schedule I Part I · Recordkeeping",
                            ["Grants paid", "Line 1 · Records maintained?"],
                            (_line(r, _money(r.get("grants_paid")), _answer(r.get("grant_records")),
                                   marks={1: "issue"} if r.get("grant_records") is False else None)
                             for r in negative + later))])


def _excess(items, r):
    rows = r.get("excess_transactions") or []
    valid = [e for e in rows if not e.get("placeholder")
             and (_party(e) or e.get("relationship") or e.get("description"))]
    ez = r.get("return_type") == "990EZ"
    answers = [r.get("excess_current")] if ez else [r.get("excess_current"), r.get("excess_prior")]
    question = "Form 990-EZ line 40b" if ez else "Form 990 Part IV lines 25a/b"
    negative = all(a is False for a in answers)
    if not rows and True not in answers:
        return
    _remove(items, r, _EXCESS)
    responses = _table("Excess-benefit responses",
                       ["990-EZ 40b · Answer"] if ez else ["IV 25a · This year?", "IV 25b · Unreported prior year?"],
                       [_line(r, *map(_answer, answers))])
    if valid:
        fixed = sum(e.get("corrected") is True for e in valid)
        names = ", ".join(dict.fromkeys(_party(e) for e in valid if _party(e)))
        detail = f"Schedule L Part I contains {len(valid)} substantive row(s), {fixed} marked corrected."
        if names:
            detail += f" Reported names include {names[:220]}."
        if negative:
            detail += f" Reconcile with negative answers on {question}."
        _add(items, [r], "excess-transaction", "Medium" if fixed == len(valid) else "High",
             "Interested Persons", _EXCESS, detail,
             "The return identifies a transaction involving a disqualified person.",
             "Read the transaction descriptions and verify the parties, correction dates and any excise tax reporting.",
             "A prior-year disclosure or a documented correction may explain the entry.",
             "Match each transaction to supporting records and evidence of correction.",
             tables=[responses, _table("Schedule L Part I · Reported excess benefits",
                                      ["Party", "Relationship", "Transaction", "Corrected?"],
                                      (_line(r, _party(e) or None, e.get("relationship"), e.get("description"),
                                             _answer(e.get("corrected"))) for e in valid))],
             guidance=[_guidance("L")])
    elif True in answers:
        _add(items, [r], "excess-detail", "High", "Interested Persons", "Reconcile affirmative excess-benefit answer",
             f"{question} includes Yes without substantive Schedule L Part I detail.",
             "The affirmative answer needs review even when the schedule lacks usable transaction fields.",
             "Check attachment completeness and obtain the transaction explanation and correction record.",
             "The disclosure may concern an earlier period or an omitted attachment.",
             "Establish which period and transaction the answer covers and verify corrective action.",
             tables=[responses], guidance=[_guidance("L")])
    elif not negative or any(e.get("corrected") is True for e in rows):
        _add(items, [r], "excess-check", "Low", "Data Quality", "Check incomplete Schedule L lines",
             f"No party or transaction detail was identified. Verify {question}.",
             "A correction checkbox alone cannot identify a transaction.",
             "Inspect the source attachment and the main-form responses.",
             "Unused lines can retain default checkbox values.", "Verify the original filing fields.",
             track="Data quality", tables=[responses], guidance=[_guidance("L")])


def _loans(items, rows):
    history = defaultdict(list)
    for r in rows:
        for loan in r.get("loans") or []:
            name = _party(loan)
            if name and not loan.get("placeholder"):
                history[(" ".join(name.upper().split()), loan.get("from_org"), loan.get("to_org"))].append((r, loan))
    for (name, from_org, to_org), entries in history.items():
        direction = "from filer" if from_org else "to filer" if to_org else "direction unknown"
        risks = []
        context = []
        for n, (r, loan) in enumerate(entries):
            reasons = [label for key, answer, label in (("default", True, "default reported"),
                                                        ("approved", False, "no approval reported"),
                                                        ("written", False, "no written agreement reported"))
                       if loan.get(key) is answer]
            balance = loan.get("balance")
            if n:
                prev, earlier = entries[n - 1]
                old = earlier.get("balance")
                if (old is not None and balance is not None and balance - old >= max(10_000, .2 * old)
                        and _adjacent(prev, r) and loan.get("original") is not None
                        and loan.get("original") == earlier.get("original")
                        and loan.get("purpose") == earlier.get("purpose")):
                    reasons.append(f"balance rose from {_money(old)} in {prev['tax_year']}")
                    context.append(prev)
            if reasons:
                risks.append(f"{r['tax_year']} balance {_money(balance)}, {', '.join(reasons)}.")
                context.append(r)
        if risks:
            for r in context:
                _contextualize(items, r, "Loans involving interested persons")
            source_ids = {r["filing_id"] for r in context}
            terms = _table("Schedule L Part II · Loan terms",
                           ["Party", "Direction", "Principal", "Balance", "Default?", "Approved?", "Written?"],
                           (_line(r, _party(loan), direction, _money(loan.get("original")),
                                  _money(loan.get("balance")), _answer(loan.get("default")),
                                  _answer(loan.get("approved")), _answer(loan.get("written")))
                            for r, loan in entries if r["filing_id"] in source_ids))
            _add(items, context, f"loan-{name}-{direction}", "Medium", "Interested Persons",
                 "Review interested-person loan terms", f"Schedule L Part II, {name}, {direction}. " + " ".join(risks),
                 "Control or balance changes merit review. Balances are snapshots.",
                 "Check lender, borrower, note, approval minutes, repayment schedule and subsequent cure.",
                 "Separate advances or a name match can make distinct loans appear continuous.",
                 "Verify each loan's identity, direction, authorization and payment status.", confidence="Medium",
                 tables=[terms], guidance=[_guidance("L")])


def _business_links(items, r):
    officers = {" ".join(_party(o).upper().split()) for o in r.get("officer_pay") or []
                if _party(o) and not o.get("former") and (o.get("director") or o.get("officer"))}
    for entry in r.get("business_transactions") or []:
        name = " ".join((entry.get("person") or "").upper().split())
        if (entry.get("placeholder") or len(name.split()) < 2 or name not in officers
                or (entry.get("amount") or 0) <= 0):
            continue
        _add(items, [r], "business-" + name, "Medium", "Interested Persons",
             "Verify interested-party transaction against officer roster",
             f"{name} appears in Part VII and Schedule L Part IV, amount {_money(entry['amount'])}.",
             "The filing identifies both a business transaction and a potential leadership role.",
             "Verify identity, period, services, contract, comparison bids and any recusal.",
             "Namesakes or an approved arm's-length contract may explain the match.",
             "Identify the decision-maker and document independent approval and terms.",
             track="Research", confidence="Medium", guidance=[_guidance("L")],
             tables=[_table("Part VII name match · Schedule L Part IV",
                            ["Reported name", "Relationship", "Transaction", "Amount"],
                            [_line(r, entry["person"], entry.get("relationship"), entry.get("description"),
                                   _money(entry["amount"]))])])


def _contextualize(items, row, title):
    # Keep the financial totals visible. A more specific lead already carries
    # the review priority for this period and role.
    for item in items:
        if item.get("title") == title and item.get("tax_year") == row["tax_year"]:
            item["track"] = "Research"


def _interested_groups(items, row):
    for field, title in (("loans", "Loans involving interested persons"),
                         ("insider_assistance", "Grants or assistance to interested persons"),
                         ("business_transactions", "Business transactions with interested persons")):
        lines = row.get(field) or []
        meaningful = [line for line in lines if not line.get("placeholder")]
        if lines and not meaningful:
            _remove(items, row, title)
        elif meaningful:
            for i in items:
                if i.get("title") == title and i.get("tax_year") == row["tax_year"]:
                    amount = "balance" if field == "loans" else "amount"
                    reported = [line[amount] for line in meaningful if line.get(amount) is not None]
                    i["tables"] = [_table(title,
                                          ["Reported party", "Relationship",
                                           {"loans": "Balance", "insider_assistance": "Cash grant"}.get(field, "Amount")],
                                          (_line(row, _party(line) or None, line.get("relationship"),
                                                 _money(line.get(amount))) for line in meaningful))]
                    i["guidance"] = [_guidance("L")]
                    i["evidence"] = f"{len(meaningful)} substantive row(s). "
                    if reported:
                        i["evidence"] += (f"{len(reported)} reported amount(s) totaling {_money(sum(reported))}, "
                                          f"largest {_money(max(reported))}.")
                    else:
                        i["evidence"] += "Amounts unreported."
                    names = list(dict.fromkeys(_party(line) for line in meaningful if _party(line)))
                    if names:
                        i["evidence"] += " Reported parties include " + ", ".join(names[:4]) + "."


def _part_vi_excerpt(row, line):
    notes = []
    for note in row.get("narratives") or []:
        reference = note.get("reference") or ""
        text = " ".join((note.get("text") or "").split())
        if text and re.search(rf"\bPART\s+VI\b[^\d]*?\bLINE\s*{line}\b", reference, re.I):
            notes.append(text)
    excerpt = " ".join(notes)
    return excerpt if len(excerpt) <= 300 else excerpt[:300].rsplit(" ", 1)[0] + "…"


def _oversight_narratives(items, row):
    # Quote the filer in context without inferring approval, recovery or closure.
    for item in items:
        if item.get("tax_year") != row["tax_year"]:
            continue
        if item.get("title") == "Governance policies reported absent":
            line = "15A"
            follow_up = "Check executive pay approvals, comparisons, recusals and board minutes."
        elif item.get("title") == "Material diversion or misuse reported":
            line = "5"
            item["why"] = "Part VI line 5 concerns the discovery year. The filer may be the victim."
            item["alternative"] = ("A later return may describe the same event or correct a checkbox. "
                                   "Repeated answers alone cannot establish separate incidents.")
            item["next_step"] = ("Check the full Schedule O, adjacent filings and amendments. Record the date "
                                 "of discovery, gross amount, insurance or restitution and remediation separately.")
            follow_up = "Check reported recoveries against supporting records."
        else:
            continue
        excerpt = _part_vi_excerpt(row, line)
        if excerpt:
            item["evidence"] += f' Schedule O, Part VI line {line}, filer statement — “{excerpt}”'
            item["next_step"] += " " + follow_up
        elif line == "5":
            item["evidence"] += " No matching Schedule O line reference located in loaded text."


def _diversion_amendment(items, row):
    """Retain a changed disclosure even when the selected answer is now No."""
    if not row.get("amended"):
        return
    versions = [*_versions(row), row]
    answers = [(v.get("governance") or {}).get("material_diversion") for v in versions]
    selected = answers[-1]
    if not isinstance(selected, bool) or not any(isinstance(a, bool) and a != selected for a in answers[:-1]):
        return
    details = [_line(v, _answer(a), _part_vi_excerpt(v, "5") or "No matching line reference located")
               for v, a in zip(versions, answers)]
    _add(items, versions, "diversion-amendment", "Medium", "Governance",
         "An amendment changed the diversion disclosure",
         f"{row['tax_year']} Part VI line 5 · available versions, selected return last · "
         + " → ".join(map(_answer, answers)) + ".",
         "The answers differ within one reporting period. The question concerns discovery during that year.",
         "Read all available versions and the full Schedule O amendment explanation. Check the discovery date, "
         "gross amount, recoveries and corrective actions separately.",
         "A corrected checkbox, a revised assessment or a change in the discovery year can explain the difference.",
         "Document which answer the records support. Check other years for the same event before counting incidents.",
         track="Research", guidance=[_FORM_GUIDE],
         tables=[_table("Same period · Part VI line 5", ["Diversion discovered?", "Schedule O excerpt"], details)])


def _amendment(items, row):
    versions = _versions(row)
    if not versions or not row.get("amended"):
        return
    prior = versions[-1]
    changes = []
    lines = []

    def compare(label, old, new):
        if old is not None and new is not None and abs(old - new) >= max(10_000, min(100_000, abs(old) * .05)):
            changes.append(f"{label} {_money(old)} to {_money(new)}")
            lines.append(_line(row, label, _money(old), _money(new), _money(new - old)))

    for field, label in (("grants_paid", "Grants paid"), ("government_grants", "Government grants"),
                         ("land_equipment", "Net land, buildings and equipment"), ("other_securities", "Other securities"),
                         ("assets", "Assets"), ("net_assets", "Net assets"), ("revenue", "Revenue"),
                         ("expenses", "Expenses"), ("prior_adjustment", "Prior-period adjustment")):
        compare(label, prior.get(field), row.get(field))
    for field, key, amount, label in (("ownership", "ein", "income", "Schedule R Part I income"),
                                      ("officer_pay", "name", "from_org", "Reportable pay from filer")):
        grouped = []
        for r in (prior, row):
            parties = defaultdict(list)
            for item in r.get(field) or []:
                if item.get(key):
                    parties[item[key]].append(item.get(amount))
            grouped.append({n: values[0] for n, values in parties.items() if len(values) == 1})
        before, after = grouped
        for name in sorted(before.keys() & after.keys()):
            compare(f"{label} ({name})", before[name], after[name])
    if changes:
        _remove(items, row, _AMENDMENT)
        summary = row.get("amendment_summary")
        remaining = f" {len(changes) - 12} additional amount changes." if len(changes) > 12 else ""
        _add(items, [prior, row], "amendment", "Medium", "Filing Status", "Material changes in amended return",
             ". ".join(changes[:12]) + "." + remaining + (" See Schedule O for the amendment explanation." if summary else ""),
             "These are changes to the same period. Never combine the two versions as separate activity.",
             "Compare the two versions with Schedule O, the adjusting entries and the following opening balances.",
             "An amendment can correct earlier errors or move amounts between classifications.",
             "Tie the changes to the corrected financial statements and confirm later balances.",
             track="Research", tables=[_table("Changes within the same filing period",
                                              ["Item", "Earlier amount", "Amended amount", "Change"], lines)],
             priority_reason="The comparison looks for changes of at least 5% of the earlier amount, "
                             "with a minimum threshold of $10,000 and a maximum threshold of $100,000.")


def _officer_amounts(row):
    # Reportable compensation follows the calendar year. A fiscal or short
    # return cannot be aligned with this single year's program spending.
    year = row["tax_year"]
    if row.get("period_start") != f"{year}-01-01" or row.get("period_end") != f"{year}-12-31":
        return {}
    entries = defaultdict(list)
    for officer in row.get("officer_pay") or []:
        name = " ".join((officer.get("name") or "").upper().split())
        if len(name.split()) >= 2:
            entries[name].append(officer)
    payments = {}
    for name, matches in entries.items():
        if len(matches) != 1:
            continue
        officer = matches[0]
        title = " ".join((officer.get("title") or "").upper().split())
        amount = officer.get("from_org")
        if (officer.get("officer") is True and not officer.get("former") and title
                and amount is not None and amount > 0):
            payments[(name, title)] = amount
    return payments


def _pay_vs_program(items, a, b):
    old, new = a.get("program_expenses"), b.get("program_expenses")
    if old is None or new is None or new < 0 or old - new < max(50_000, .2 * old):
        return
    before, after = _officer_amounts(a), _officer_amounts(b)
    for identity in sorted(before.keys() & after.keys()):
        prior, current = before[identity], after[identity]
        if current - prior < max(25_000, .25 * prior):
            continue
        name, title = identity
        _add(items, [a, b], f"pay-program-{name}-{title}", "Medium", "Compensation",
             "Officer pay rose while program spending fell",
             f"{a['tax_year']} to {b['tax_year']}, {name} ({title}). Part VII reportable pay from the filer "
             f"rose from {_money(prior)} to {_money(current)}. Part IX program spending fell from {_money(old)} "
             f"to {_money(new)}.",
             "The two changes concern the same calendar periods. Spending alone cannot measure service volume.",
             "Verify identity, full-year service, hours, Schedule J, board approval, benchmarks and service levels.",
             "An initial partial year, deferred pay, a one-time payment or a completed project could explain the change.",
             "Reconcile the payment and approval history, and verify program outcomes for both periods.",
             track="Research", confidence="Medium", guidance=[_FORM_GUIDE],
             tables=[_table(f"Parts VII and IX · {a['tax_year']} to {b['tax_year']}",
                            ["Name", "Title", "Reportable pay from filer", "Program spending"],
                            [_line(a, name, title, _money(prior), _money(old)),
                             _line(b, name, title, _money(current), _money(new))])])


def _program_costs(items, rows):
    comparisons = []
    for a, b in zip(rows, rows[1:]):
        if not _adjacent(a, b):
            continue
        _pay_vs_program(items, a, b)
        values = [(r.get("program_expenses"), r.get("management_expenses"), r.get("fundraising_expenses"))
                  for r in (a, b)]
        if any(n is None or n < 0 for amounts in values for n in amounts):
            continue
        old, new = (v[0] for v in values)
        before, after = (sum(v[1:]) for v in values)
        if (old - new >= max(50_000, .2 * old) and after - before >= max(50_000, .2 * before)
                and old / (old + before) - new / (new + after) >= .05):
            comparisons.append((a, b, f"{a['tax_year']} to {b['tax_year']} program {_money(old)} to {_money(new)}, "
                                      f"management and fundraising {_money(before)} to {_money(after)}."))
    if comparisons:
        periods = {r["filing_id"]: r for a, b, _ in comparisons for r in (a, b)}
        amounts = []
        for r in periods.values():
            program, management, fundraising = (r[k] for k in (
                "program_expenses", "management_expenses", "fundraising_expenses"))
            amounts.append(_line(r, _money(program), _money(management), _money(fundraising),
                                 _share(program, program + management + fundraising)))
        _add(items, list(periods.values()), "program-costs", "Medium", "Financial",
             "Program expense fell while supporting costs rose", " ".join(s for _, _, s in comparisons),
             "The program share dropped at least five percentage points while costs shifted in opposite directions.",
             "Review Part IX allocations, service volumes, project timing, payroll and the program narrative.",
             "A completed project or a change in cost allocation can produce this pattern.",
             "Compare like services across the two periods and verify the allocation basis.",
             track="Investigate" if len(comparisons) > 1 else "Research", guidance=[_FORM_GUIDE],
             tables=[_table("Part IX · Functional expenses",
                            ["Program", "Management", "Fundraising", "Program share"], amounts)])


def _reported_cost(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _fundraising(items, row, core):
    """Compare the selected return's summary with its own Part IX allocation."""
    if row.get("is_501c3") is not True:
        return
    fees = core.get("professional_fundraising_fees")
    summary = core.get("total_fundraising_expenses")
    allocated = row.get("fundraising_expenses")
    if not (_reported_cost(summary) and _reported_cost(allocated)):
        return
    if not _reported_cost(fees):
        fees = None
    mismatch = summary != allocated
    if not mismatch and (fees is None or fees <= allocated):
        return
    table = _table("Fundraising · Parts I and IX",
                   ["I 16a · Professional fees", "I 16b · Fundraising", "IX 25(D) · Fundraising"],
                   [_line(row, _money(fees), _money(summary), _money(allocated))])
    if mismatch:
        _add(items, [row], "fundraising-total", "Low", "Data Quality",
             "Two fundraising totals disagree",
             f"Part I line 16b reports {_money(summary)} and Part IX line 25(D) reports {_money(allocated)}.",
             "These lines should report the same total. The fee comparison is on hold.",
             "Check both amounts in the filed return, the source XML and any amendment.",
             "An extraction problem or a transcription error could explain the difference.",
             "Verify the same version and reconcile the two totals before reviewing fee allocations.",
             track="Data quality", tables=[table], guidance=[_FORM_GUIDE])
        return
    _add(items, [row], "fundraising-fees", "Low", "Financial",
         "Professional fees exceed reported fundraising expenses",
         f"Part I line 16a reports {_money(fees)} in professional fundraising fees. "
         f"Lines I 16b and IX 25(D) both report {_money(allocated)}, a difference of {_money(fees - allocated)}.",
         "Professional fundraising costs usually contribute to total fundraising expense.",
         "Trace Part IX lines 5, 6 and 11e across columns. Compare the contracts, invoices and "
         "Schedule G Part I if applicable with state campaign reports.",
         "Joint costs, offsets, bundled services or differences in classification may explain the amounts.",
         "Reconcile the professional services and expense allocations to the ledger. Check for corrections.",
         track="Research", tables=[table], guidance=[_FORM_GUIDE, _guidance("G")])


def _program_share(items, years, full):
    """Use only the latest three selected returns. Never slide past a coverage gap."""
    if len(full) < 3:
        return
    window = full[-3:]
    latest = sorted(years, key=lambda y: y.get("tax_year") or 0)[-3:]
    if ([r["filing_id"] for r in window] != [y.get("filing_id") for y in latest]
            or len({r["ein"] for r in window}) != 1
            or len({r["tax_year"] for r in window}) != 3
            or not all(_adjacent(a, b) for a, b in zip(window, window[1:]))):
        return
    details = []
    program = total = 0
    for r in window:
        amounts = [r.get(k) for k in ("program_expenses", "management_expenses", "fundraising_expenses")]
        if (r.get("is_501c3") is not True or not all(map(_reported_cost, amounts))
                or not sum(amounts) or sum(amounts) != r.get("expenses")):
            return
        program += amounts[0]
        total += r["expenses"]
        details.append(_line(r, *map(_money, amounts), _money(r["expenses"]), _share(amounts[0], r["expenses"])))
    if 10 * program >= 3 * total:
        return
    share = f"{program / total:.2%}"
    if share == "30.00%":
        share = "just under 30%"
    _add(items, window, "program-share", "Low", "Financial",
         "Program services accounted for under 30% of three years of expenses",
         f"Combined program expenses were {_money(program)} of {_money(total)} ({share}) in {_years(window)}.",
         "The screen divides combined program expenses by combined expenses. Larger spending years carry more weight.",
         "Compare service volumes, affiliate payments, fundraising agreements, allocation methods and audit notes.",
         "Startup costs, shared programs, restricted funds or a campaign for a future project can affect the ratio.",
         "Reconcile the three years to service records and audited statements. Check jurisdiction and exceptions separately.",
         track="Research", guidance=[_FORM_GUIDE],
         priority_reason=f"Program spending of {_money(program)} divided by {_money(total)} was {share}. "
                         "The percentage alone cannot establish effectiveness, "
                         "eligibility for tax deductions or legal compliance.",
         tables=[_table("Part IX line 25 allocations reconciled to Part I line 18",
                        ["Program", "Management", "Fundraising", "Expenses", "Program share"], details)])


def _adjustments(items, rows):
    changes = [r for r in rows if abs(r.get("prior_adjustment") or 0) >= 50_000]
    if not changes:
        return
    single_large = any(
        abs(r["prior_adjustment"]) >= max(100_000, (r.get("assets") or 0) * .1) for r in changes)
    if single_large or any(_adjacent(a, b) for a, b in zip(changes, changes[1:])):
        detail = ", ".join(f"{r['tax_year']} {_money(r['prior_adjustment'])}" for r in changes)
        _add(items, changes, "prior-adjustments", "Low", "Financial", "Check prior-period adjustments",
             "Part XI reports prior-period adjustments of " + detail + ".",
             "The adjustments enter the reconciliation of ending net assets.",
             "Trace the adjustments to audit entries, amended returns and the following opening balances.",
             "Corrections and reclassifications can explain reported adjustments without any loss of funds.",
             "Reconcile each entry to the supporting statements.", track="Research", guidance=[_FORM_GUIDE],
             tables=[_table("Prior-period adjustments · Part XI",
                            ["Adjustment", "Year-end assets", "Adjustment as share of assets"],
                            (_line(r, _money(r["prior_adjustment"]), _money(r.get("assets")),
                                   _share(r["prior_adjustment"], r.get("assets"))) for r in changes))])


def apply(indicators, years, evidence, *, grant_consistency=None):
    """Enrich or replace the applicable dashboard cards before ranking them."""
    records = []
    for year in years:
        fid = year.get("filing_id")
        r = (evidence or {}).get(fid) or {}
        if (fid and r.get("available") and r.get("filing_id") == fid
                and r.get("tax_year") == year.get("tax_year") and r.get("ein") == year.get("ein")):
            records.append(r)
    # On legacy releases the stored row may have lost a business name. Without
    # source detail, no excess-benefit conclusion can be drawn from a checkbox.
    for i in indicators:
        if i.get("title") == _EXCESS and i.get("placeholder_candidate"):
            i.update(severity="Low", category="Data Quality", track="Data quality",
                     title="Verify Schedule L source coverage",
                     evidence="The imported rows do not identify a party or transaction.",
                     why="The import does not establish that any transaction occurred.",
                     next_step="Inspect the original attachment and the corresponding main-form answers.")
    records.sort(key=lambda r: r["tax_year"])
    for r in records:
        _remove(indicators, r, "Verify Schedule L source coverage")
        _excess(indicators, r)
        _interested_groups(indicators, r)
        _amendment(indicators, r)
    _loans(indicators, records)
    full = [r for r in records if r.get("return_type") == "990"]
    core = {y.get("filing_id"): y for y in years}
    for r in full:
        _grant_detail(indicators, r, grant_consistency or {})
        _business_links(indicators, r)
        _oversight_narratives(indicators, r)
        _diversion_amendment(indicators, r)
        _fundraising(indicators, r, core[r["filing_id"]])
    _program_share(indicators, years, full)
    _aid_history(indicators, full)
    _ownership(indicators, full)
    _audit_and_board(indicators, full)
    _program_costs(indicators, full)
    _adjustments(indicators, full)
    if full:
        _lobbying(indicators, full, years[0].get("org_name") or full[-1]["ein"])
