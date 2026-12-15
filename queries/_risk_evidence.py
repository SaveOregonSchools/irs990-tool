"""Filing-level context for investigator leads. Display only, no scoring or lookups online."""

from collections import defaultdict
from datetime import date
from urllib.parse import urlsplit


def _money(value):
    if value is None:
        return "Unreported"
    return f"-${abs(value):,.0f}" if value < 0 else f"${value:,.0f}"


def filing_index(conn, evidence):
    """Join only verified versions to their own header. Never copy signer or preparer names."""
    records = {}
    for selected in evidence.values():
        for rec in [*selected.get("prior", []), selected]:
            if rec.get("available") and rec.get("filing_id") and rec.get("tax_year"):
                records[rec["filing_id"]] = rec
    index = {}
    for fid, rec in records.items():
        prior = fid not in evidence
        version = "amended" if rec.get("amended") else "original" if prior else "return"
        if prior and rec.get("amended"):
            version = "earlier amendment"
        index[fid] = dict(year=rec["tax_year"], form=rec.get("return_type"), label=f"{rec['tax_year']} {version}",
                          earlier=prior, signature=None, order=len(index))
    fields = {r[1] for r in conn.execute("PRAGMA main.table_info(return_header_all)")}
    if not {"filing_id", "signature_dt", "tax_period_begin_dt", "tax_period_end_dt"} <= fields:
        return index
    for fid, rec in records.items():
        if not rec.get("period_start") or not rec.get("period_end"):
            continue
        row = conn.execute(
            "SELECT signature_dt FROM main.return_header_all WHERE filing_id=? "
            "AND tax_period_begin_dt=? AND tax_period_end_dt=?",
            (fid, rec["period_start"], rec["period_end"]),
        ).fetchone()
        if row and row[0]:
            try:
                index[fid]["signature"] = date.fromisoformat(str(row[0])).isoformat()
            except ValueError:
                pass
    return index


def add_balance_context(items, evidence):
    """The entity's Schedule R amounts are subsets. Compare whole-filer balances separately."""
    records = {r["filing_id"]: r for selected in evidence.values()
               for r in [*selected.get("prior", []), selected] if r.get("available")}
    for item in items:
        if item.get("event_key") != "r-ownership":
            continue
        relevant = [records[f] for f in item["filing_ids"] if f in records]
        if not any(r.get("ownership") for r in relevant):
            continue
        if not any(r.get("other_securities") is not None or r.get("land_equipment") is not None
                   for r in relevant):
            continue
        rows = [dict(filing_id=r["filing_id"], cells=[
            _money(r.get(k)) for k in ("other_securities", "land_equipment", "assets")])
            for r in relevant]
        item.setdefault("tables", []).append(dict(
            title="Filer balance sheet at year end · Form 990 Part X",
            columns=["Other securities · 12", "Net land, buildings and equipment · 10c", "Total assets · 16"],
            rows=rows))
        item.setdefault("explanations", []).append((
            "Trace changes in the balance sheet",
            "These are whole-filer balances. Compare Schedule D Parts VI and VII and the fixed asset register "
            "with any amendment. A shift between accounts alone cannot establish a transfer of property."))


# Prompts describe where to verify an observation, without assuming the outcome.
_RECORDS = {
    "Financial": "Compare the statement of activities, balance sheet, debt notes and restrictions on available cash.",
    "Operations": "Check payroll reports, staffing contracts and any shared-service agreement for the same period.",
    "Trend": "Compare both returns with audit notes on unusual grants, mergers, restatements and accounting changes.",
    "Governance": "Compare Part VI and Schedule O with board minutes, signed policies and any corrective action.",
    "Grants": "Match the award letter, recipient identity and payment dates to the grant ledger and restrictions.",
    "Network": "Compare both parties’ grant ledgers and approval minutes. Check payment dates before inferring a sequence.",
    "Contractors": "Match contracts, bids and paid invoices to the vendor register and board disclosures.",
    "Compensation": "Compare pay periods, compensation approvals, related employers and comparable pay studies.",
    "Interested Persons": "Compare Schedule L with the agreement, conflict disclosures and dated recusal minutes.",
    "Ownership": "Look for the state’s business filings, including information changes between annual reports. "
                 "A deed can identify the owner of a building. Check separately who owned the business.",
    "Related Organizations": "Read Schedule R Part V with the agreements, payment ledger and approval minutes.",
    "Data Quality": "Match the exact return, tax period and amendment status before comparing source attachments.",
    "Disclosure Context": "Check which form and schedule apply to this filer and year. Review the original footnotes.",
    "External Coverage": "Confirm the source’s coverage dates and identifiers. Record any unsearched periods.",
    "Lobbying / Political": "Match specific legislation, activity dates and expense records to the relevant Schedule C section.",
    "Federal Audit": "Match the audit period and finding reference to the auditor’s report and corrective action plan.",
    "External Compliance": "Match the award period to the federal expenditure schedule, auditor report and submission receipt.",
    "Federal Exclusions": "Verify the entity identifier, effective dates and program scope in the official exclusion record.",
    "IRS Status": "Compare the effective dates on the determination, revocation and any reinstatement letters.",
    "Filing Status": "Check the exact reporting period and the explanation of changes on the amended return.",
    "Peer comparison": "Review the comparison group’s reporting periods, activities and cost allocations.",
}

# Keep the underlying rule names stable for deduplication and saved lead links.
_TITLES = {
    "Operating deficit": "Expenses exceeded revenue",
    "Negative net assets": "The return reported negative net assets",
    "High liability-to-asset ratio": "Liabilities reached at least 80% of assets",
    "Grants dominate expenses": "Grants accounted for at least 75% of expenses",
    "Compensation concentration": "Reported pay accounts for a large share of expenses",
    "Independent members are a minority": "Fewer than half of voting members were independent",
    "Reciprocal grant relationship": "Grant records link the organizations in both directions",
    "Material diversion or misuse reported": "The filer reported a material diversion of assets",
    "Amended return selected as canonical": "The selected filing is an amended return",
    "Grant recipient EIN conflicts": "The recipient EIN has a matching warning",
    "OFAC or HHS exclusion name candidates require identity verification": "A name matched an exclusion list. Verify the identity.",
}

_THRESHOLDS = {
    "Operating deficit": "A deficit of at least $10,000 or 25% of the larger of revenue and expenses receives Medium priority.",
    "Contractor payments are a large share of expenses": "Listed payments reached 30% of expenses.",
    "Single contractor concentration": "One listed payment reached 20% of expenses.",
    "Compensation concentration": "Reported pay from the filer reached 25% of expenses overall or 20% for one person.",
    "Grant concentration in one recipient": "A recipient accounted for at least 60% of listed assistance totaling $10,000 or more.",
    "Material related-organization transaction amount": "Reported transactions reached at least 20% of expenses.",
    "Material lobbying expense": "The screen starts at 5% of expenses and rises to High at 20%.",
    "No independent voting members reported": "The filer reported voting members and an explicit zero independent members.",
    "Independent members are a minority": "Fewer than half the reported voting members were independent.",
    "Material diversion or misuse reported": "The filer answered Yes to the diversion question. Amounts and recovery require verification.",
    "Required federal grant audit reported as not performed": "The filer reported that the audit was required and incomplete.",
    "High expenses with zero employees": "The filing reports at least $500,000 in expenses and zero employees.",
}


def add_financial_context(items, years):
    """Present the original financial inputs. A blank amount never becomes a displayed zero."""
    by_year = {row["tax_year"]: row for row in years}
    measures = {
        "Operating deficit": ("Revenue", "total_revenue", "Expenses", "total_expenses",
                              "Net income", "revenue_less_expenses"),
        "Negative net assets": ("Assets", "total_assets_eoy", "Liabilities", "total_liabilities_eoy",
                                "Net assets", "net_assets_eoy"),
        "High liability-to-asset ratio": ("Liabilities", "total_liabilities_eoy", "Assets", "total_assets_eoy"),
        "Grants dominate expenses": ("Grants paid", "grants_paid", "Expenses", "total_expenses"),
        "Material lobbying expense": ("Lobbying", "lobbying_expense", "Expenses", "total_expenses"),
    }
    for item in items:
        metrics = measures.get(item["title"])
        row = by_year.get(item.get("tax_year"))
        if not metrics or not row or item.get("tables"):
            continue
        columns = list(metrics[::2])
        amounts = [row.get(key) for key in metrics[1::2]]
        cells = [_money(value) for value in amounts]
        if len(cells) == 2:
            columns.append("Share")
            amount, total = amounts
            cells.append(f"{amount / total:.1%}" if amount is not None and total and total > 0 else "Unavailable")
        item["tables"] = [dict(title="Amounts reported by the filer", columns=columns,
                               rows=[dict(label=str(row["tax_year"]), filing_id=row.get("filing_id"), cells=cells)])]


def _guidance(url):
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc == "www.irs.gov" and "\\" not in url
    except ValueError:
        return False


def enrich(lead, group, index):
    """Combine repeated observations without dropping identical payments within a return."""
    tables, explanations, guides, reasons = {}, [], [], []
    for item in group:
        for table in item.get("tables", []):
            key = (table["title"], tuple(table["columns"]))
            target = tables.setdefault(key, dict(table, rows=[]))
            target["rows"].extend(dict(row) for row in table["rows"])
        for pair in item.get("explanations", []):
            if pair not in explanations:
                explanations.append(pair)
        for label, url in item.get("guidance", []):
            if _guidance(url) and (label, url) not in guides:
                guides.append((label, url))
        reason = item.get("priority_reason") or _THRESHOLDS.get(item["title"])
        if reason and reason not in reasons:
            reasons.append(reason)
    sources = {fid: index[fid] for fid in lead["filing_ids"] if fid in index}
    for table in tables.values():
        for row in table["rows"]:
            meta = sources.get(row.get("filing_id"), {})
            row["label"] = meta.get("label") or row.get("label") or row.get("filing_id") or "Record"
            row["signature"] = meta.get("signature")
        table["rows"].sort(key=lambda r: (
            sources.get(r.get("filing_id"), {}).get("year") or 0,
            sources.get(r.get("filing_id"), {}).get("order") or 0,
        ))
    signed = defaultdict(set)
    for meta in sources.values():
        if meta.get("signature") and not meta["earlier"]:
            signed[meta["signature"]].add(meta["year"])
    context = []
    for day, years in sorted(signed.items()):
        if len(years) > 1:
            periods = ", ".join(map(str, sorted(years)))
            context.append(f"One signature date ({day}) covers multiple tax years ({periods}). "
                           "They may reflect a single preparation decision.")
    if not tables:
        observations = []
        for year, value in lead["history"]:
            filings = [fid for fid, meta in sources.items()
                       if str(meta["year"]) == year and not meta["earlier"]]
            fid = filings[0] if len(filings) == 1 else None
            meta = sources.get(fid, {})
            label = year or ", ".join(map(str, lead["years"])) or "Source check"
            observations.append(dict(label=meta.get("label", label), filing_id=fid,
                                     signature=meta.get("signature"), cells=[value]))
        tables["observations"] = dict(title="Evidence by period", first_column="Period",
                                      columns=["What the record shows"], rows=observations)
    if not guides and sources and all(meta.get("form") == "990" for meta in sources.values()):
        schedule = {"Lobbying / Political": "C", "Interested Persons": "L", "Related Organizations": "R",
                    "Grants": "I"}.get(lead["category"])
        if schedule:
            guides.append((f"IRS Schedule {schedule} instructions",
                           f"https://www.irs.gov/instructions/i990s{schedule.lower()}"))
        elif lead["category"] in ("Governance", "Compensation", "Contractors", "External Compliance"):
            guides.append(("IRS Form 990 instructions", "https://www.irs.gov/instructions/i990"))
    if not reasons:
        reasons.append(lead["why"])
    lead.update(tables=list(tables.values()), explanations=explanations, guidance=guides,
                show_detail="observations" not in tables,
                context=context, filing_labels=sources,
                headline=lead.get("headline") or _TITLES.get(lead["title"], lead["title"]),
                priority_reason=" ".join(reasons), records=_RECORDS.get(lead["category"], ""))


def as_text(lead):
    """One labeled line per filing or source, retaining the legacy export columns."""
    lines = []
    for table in lead["tables"]:
        lines.append(table["title"])
        for row in table["rows"]:
            label = row["label"]
            if row.get("signature"):
                label += f" (signed {row['signature']})"
            lines.append(" | ".join([label] + [f"{k} = {v}" for k, v in zip(table["columns"], row["cells"])]))
    return "\n".join(lines)
