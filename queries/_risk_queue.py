"""Build investigator leads from observations. No network, model or persistent case writes."""

from collections import defaultdict
from hashlib import sha256
from html import escape
import json
import re

from queries import _risk_evidence, _risk_filing_rules


VERSION = "2.2"
TRACKS = ("Investigate", "Research", "Data quality", "Resolved")
ROUTES = {"Data Quality": "Data quality", "Disclosure Context": "Research",
          "External Lead": "Research", "External Coverage": "Research"}
WEIGHTS = {"High": 20, "Medium": 9, "Low": 3}
HEADERS = ["ein", "org_name", "lead_id", "track", "priority", "confidence", "category",
           "title", "tax_years", "evidence", "why", "alternative", "next_step", "resolution",
           "points", "filing_ids", "sources", "related_ein", "rule_version", "evidence_version",
           "finding", "evidence_by_period", "explanations", "filing_context", "priority_reason",
           "score_explanation", "records_to_check", "reference_links"]


def track(item):
    lane = item.get("track")
    if lane in TRACKS:
        return lane
    return ROUTES.get(item.get("category"), "Investigate")


def _identity(item):
    # Network events belong to counterparties, audit events to individual reports.
    return (track(item), item.get("category"), item.get("event_key") or item.get("title"),
            item.get("network_ein") or item.get("entity_ein") or "", item.get("report_id") or "")


def _years(item):
    numbers = item.get("evidence_years") or item.get("network_years") or [item.get("tax_year")]
    return {int(n) for n in numbers if str(n).isdigit() and 1900 <= int(n) <= 2200}


def _rank(item):
    return (TRACKS.index(track(item)), -bool(item.get("priority_override")),
            -WEIGHTS.get(item.get("severity"), 0), -max(_years(item), default=0),
            item.get("category") or "", item.get("title") or "")


def _groups(items):
    groups = defaultdict(list)
    for item in sorted(items, key=_rank):
        groups[_identity(item)].append(item)
    return groups


def _allocations(groups):
    """Calculate and explain the same allocation, including both limits."""
    points = {}
    notes = {}
    categories = defaultdict(int)
    total = 0
    for key, group in groups.items():
        lane, category = key[:2]
        if lane != "Investigate" or category in ROUTES:
            notes[key] = f"{lane} is outside the investigation score."
            continue
        weight = max(WEIGHTS.get(i.get("severity"), 0) for i in group)
        periods = {year for i in group for year in _years(i)}
        recurring = max(0, len(periods) - 1) if len(group) > 1 else 0
        bonus = min(8, recurring * (2 if weight == WEIGHTS["High"] else 1))
        remaining = 30 - categories[category]
        value = min(weight + bonus, remaining, 100 - total)
        note = f"{weight} base points"
        if bonus:
            note += f" plus {bonus} for recurrence"
            if group[0]["title"] == "Material diversion or misuse reported":
                note += " across disclosure years, which may describe the same incident"
        if value < weight + bonus:
            limit = "30-point category" if remaining <= 100 - total else "100-point overall"
            note += f", limited to {value} by the {limit} cap"
        notes[key] = note + "."
        points[key] = value
        total += value
        categories[category] += value
    return total, points, notes


def score(items):
    return _allocations(_groups(items))[:2]


def source_url(ein, fid):
    match = re.fullmatch(r"(\d{18})_public", str(fid))
    if match and re.fullmatch(r"\d{9}", str(ein)):
        return f"https://projects.propublica.org/nonprofits/organizations/{ein}/{match[1]}/full"
    return ""


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=True, sort_keys=True).encode()).hexdigest()[:20]


def prepare(items, years, filing_index=None):
    """Group recurrence while retaining dated evidence and original filing references."""
    groups = _groups(items)
    total, allocations, notes = _allocations(groups)
    by_year = {str(y.get("tax_year")): y.get("filing_id") for y in years}
    ein = years[0].get("ein") if years else ""
    leads = []
    for key, group in groups.items():
        lead = dict(group[0])
        if len(group) > 1:
            # A single observation's layout cannot represent merged evidence.
            lead.pop("display_tables", None)
        lane = key[0]
        dates = set()
        ids, history, links = [], [], []
        for item in group:
            dates.update(_years(item))
            year = item.get("tax_year")
            # Multi-year comparisons contain their own source dates.
            evidence = (str(year or "") if len(_years(item)) == 1 else "", item.get("evidence", ""))
            if evidence not in history:
                history.append(evidence)
            filings = item.get("filing_ids") or []
            if not filings and not item.get("snapshot") and item.get("category") not in (
                    "Federal Audit", "Federal Exclusions", "External Lead", "IRS Status", "Network"):
                filings = [by_year.get(str(year))]
            for fid in filings:
                if fid and str(fid) not in ids:
                    ids.append(str(fid))
            for url in item.get("source_urls") or []:
                if isinstance(url, str) and url.startswith("https://") and url not in links:
                    links.append(url)
        for fid in ids:
            if fid in by_year.values() or lead.get("category") != "Network":
                url = source_url(ein, fid)
                if url and url not in links:
                    links.append(url)
        lead.update(
            track=lane, lead_id=_digest([ein, *key]), points=allocations.get(key, 0),
            years=sorted(dates, reverse=True), history=history, filing_ids=ids, sources=links,
            score_explanation=notes[key],
        )
        _risk_evidence.enrich(lead, group, filing_index or {})
        lead.setdefault("confidence", "Low" if lane == "Research" else "Medium")
        lead.setdefault("alternative", _alternative(lead))
        lead.setdefault("resolution", "Record the source, period and explanation that reconcile the reported figures or justify further review.")
        lead["evidence_version"] = _digest([
            VERSION, history, ids, links, lead["severity"], lead["tables"], lead["context"],
            lead["explanations"], lead["priority_reason"], lead["guidance"], lead["filing_labels"],
        ])
        leads.append(lead)
    return total, leads


def _alternative(lead):
    category = lead.get("category")
    if category in {"Financial", "Trend"}:
        return "Check timing, reporting periods, one-time grants and reclassifications."
    if category in {"Network", "Grants", "Contractors", "Interested Persons"}:
        return "Check for distinct namesakes, fiscal sponsorship, disclosed affiliations and documented approvals."
    if category == "Governance":
        return "A later filing, corrective action or an explanatory Schedule O statement may change the assessment."
    if category in {"Lobbying / Political", "External Lead"}:
        return "Identity, reporting periods and the scope of the disclosure may differ."
    if category == "Data Quality":
        return "An incomplete source or a difference in reporting scope can explain this result."
    return "Check filing scope, corrections and later records before reaching a conclusion."


def _safe_cell(value):
    if isinstance(value, str) and (value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value


def export(report):
    for lead in report.get("leads", []):
        row = (
            report["ein"], report["org_name"], lead["lead_id"], lead["track"], lead["severity"],
            lead["confidence"], lead["category"], lead["title"], ", ".join(map(str, lead["years"])),
            " | ".join(f"{yr} {text}".strip() for yr, text in lead["history"]), lead["why"],
            lead["alternative"], lead["next_step"], lead["resolution"], lead["points"],
            ", ".join(lead["filing_ids"]), " ".join(lead["sources"]),
            lead.get("network_ein") or lead.get("entity_ein") or "", VERSION, lead["evidence_version"],
            lead["headline"], _risk_evidence.as_text(lead),
            "\n".join(f"{name} · {text}" for name, text in lead["explanations"]),
            " ".join(lead["context"]), lead["priority_reason"], lead["score_explanation"],
            lead["records"], " ".join(url for _, url in lead["guidance"]),
        )
        yield tuple(map(_safe_cell, row))


def governance(years, evidence):
    records = []
    counts = dict(requested=0, missing=0, quarantined=0, parse_errors=0, empty=0)
    for row in years:
        if row.get("return_type") != "990":
            continue
        counts["requested"] += 1
        fid = row.get("filing_id")
        data = evidence.get(fid) or {}
        if not data.get("available"):
            reason = data.get("reason")
            if reason in {"identity_mismatch", "parse_error"}:
                counts["parse_errors"] += 1
            else:
                counts["quarantined" if reason == "quarantined" else "missing"] += 1
            continue
        values = data.get("governance") or {}
        if any(v is not None for v in values.values()):
            records.append(dict(values, tax_year=row["tax_year"], filing_id=fid))
        else:
            counts["empty"] += 1
    return dict(available=bool(records), records=records, **counts,
                coverage=dict(counts, loaded=len(records)), source="IRS Form 990 XML")


def _h(value):
    return escape(str(value if value is not None else ""), quote=True)


def _table(table, ein, sources):
    headers = "".join(f'<th scope="col">{_h(c)}</th>' for c in table["columns"])
    rows = []
    for row in table["rows"]:
        label = _h(row["label"])
        link = source_url(ein, row.get("filing_id") or "")
        if link and link in sources:
            label = f'<a href="{_h(link)}" target="_blank" rel="noopener noreferrer">{label}</a>'
        if row.get("signature"):
            label += f'<small>Signed {_h(row["signature"])}</small>'
        cells = []
        for i, (col, value) in enumerate(zip(table["columns"], row["cells"])):
            marks = row.get("marks", {})
            mark = marks.get(i) or marks.get(str(i))
            body = _h(value)
            if mark in ("issue", "check"):
                body = f'<strong class="rq-mark-{mark}">{body}</strong>'
            cells.append(f'<td data-caption="{_h(col)}"><span>{body}</span></td>')
        rows.append(f'<tr><th scope="row">{label}</th>{"".join(cells)}</tr>')
    return f"""<table class="rq-evidence"><caption>{_h(table["title"])}</caption>
        <thead><tr><th scope="col">{_h(table.get("first_column", "Return"))}</th>{headers}</tr></thead>
        <tbody>{''.join(rows)}</tbody></table>"""


def _lead(lead, opened, print_mode, source_labels, ein):
    tag = lead["severity"] if lead["track"] == "Investigate" else lead["track"]
    style = lead["severity"].lower() if lead["track"] == "Investigate" else "context"
    periods = ", ".join(map(str, lead["years"])) or "Coverage"
    display = lead.get("display_tables", {})
    tables = "".join(_table(display.get(t["title"], t), ein, lead["sources"]) for t in lead["tables"])
    detail = ""
    if lead["show_detail"]:
        values = "".join(f'<li><b>{_h(yr)} · </b>{_h(value)}</li>' if yr else f'<li>{_h(value)}</li>'
                         for yr, value in lead["history"])
        detail = (f'<details class="rq-original" {"open" if print_mode else ""}>'
                  f'<summary>Supporting detail</summary><ul>{values}</ul></details>')
    context = "".join(f'<p class="rq-context">{_h(note)}</p>' for note in lead["context"])
    explanations = "".join(f'<div><b>{_h(name)}</b><p>{_h(text)}</p></div>'
                           for name, text in lead["explanations"])
    if explanations:
        explanations = f'<div class="rq-explain">{explanations}</div>'
    references = " ".join(
        f'<a href="{_h(url)}" target="_blank" rel="noopener noreferrer">{_h(name)}</a>'
        for name, url in lead["guidance"])
    if references:
        references = f'<div class="rq-ref"><b>Reference</b>{references}</div>'
    records = f'<b>Records to check</b><p>{_h(lead["records"])}</p>' if lead["records"] else ""
    why = "" if lead["priority_reason"] == lead["why"] else f'<b>Why review it</b><p>{_h(lead["why"])}</p>'
    refs = " ".join(
        f'<a href="{_h(url)}" target="_blank" rel="noopener noreferrer">{_h(source_labels.get(url) or (url.split("/")[-2] if "propublica.org/" in url else "Source record"))}</a>'
        for url in lead["sources"]
    )
    ids = ", ".join(str(x) for x in lead["filing_ids"])
    focus = lead.get("network_ein") or lead.get("entity_ein")
    if not print_mode and focus and re.fullmatch(r"[0-9]{9}", str(focus)):
        refs += f' <a href="#risk-network" data-risk-focus="{focus}">Locate EIN {focus} in network</a>'
    if not print_mode and lead.get("snapshot"):
        refs += ' <a href="#risk-screening">View screening records</a>'
    elif not print_mode and lead.get("category") in {"External Lead", "Federal Audit", "Federal Exclusions", "External Coverage"}:
        refs += ' <a href="#risk-external">View external records</a>'
    severity = f'{_h(lead["severity"])} · ' if lead["track"] != "Investigate" else ""
    return f"""
      <details class="rq-item rq-{style}" id="lead-{lead['lead_id']}" data-lead="{lead['lead_id']}"
               data-years="{' '.join(map(str, lead['years']))}" {'open' if opened else ''}>
        <summary><span class="rq-priority">{_h(tag)}</span>
          <span class="rq-title">{_h(lead["headline"])}<small>{severity}{_h(lead['category'])} · {_h(periods)}</small></span>
          <span class="rq-points">{'+' + str(lead['points']) if lead['points'] else '—'}</span>
        </summary>
        <div class="rq-detail">
          <div class="rq-kicker">{_h(lead['confidence'])} confidence in the observation</div>
          {context}{tables}{explanations}
          <div class="rq-rationale"><b>Why this priority</b>
            {_h(lead['priority_reason'])} {_h(lead['score_explanation'])}</div>
          {detail}
          <div class="rq-ref">{refs}</div>
          {references}
          <div class="rq-columns">
            <div>{why}<b>What else might explain it</b><p>{_h(lead["alternative"])}</p></div>
            <div><b>Next step</b><p>{_h(lead["next_step"])}</p>
            {records}
            <b>How to resolve it</b><p>{_h(lead["resolution"])}</p></div>
          </div>
          <small>Rule · {_h(lead["title"])} · {VERSION} · Lead {lead["lead_id"]}</small>
          {'<small>Filing IDs · ' + _h(ids) + '</small>' if ids else ''}
        </div>
      </details>"""


def render(report, print_mode=False):
    leads = report.get("leads", [])
    source_labels = {}
    for fid, status in (report.get("source_status") or {}).items():
        year = status.get("year")
        if not year:
            continue
        version = "amended" if status.get("amended") else "selected" if status.get("prior") else "return"
        source_labels[source_url(report["ein"], fid)] = f"{year} {version}"
        for index, (prior, _) in enumerate(status.get("prior") or [], start=1):
            source_labels[source_url(report["ein"], prior)] = f"{year} earlier filing {index}"
    group_names = (*TRACKS, "All")
    filters = []
    blocks = []
    for lane in group_names:
        matches = [lead for lead in leads if lane == "All" or lead["track"] == lane]
        filters.append(f'<button type="button" class="secondary" data-lane="{lane}" aria-pressed="false">{lane} <span>{len(matches)}</span></button>')
        if lane == "All" or not matches:
            continue
        rows = "".join(_lead(lead, print_mode or i == 0, print_mode, source_labels, report.get("ein", ""))
                       for i, lead in enumerate(matches))
        blocks.append(f'<section data-group="{lane}"><h4>{lane} · {len(matches)}</h4>{rows}</section>')
    years = sorted({yr for lead in leads for yr in lead["years"]}, reverse=True)
    options = "".join(f'<option>{yr}</option>' for yr in years)
    controls = "" if print_mode else f"""
       <div class="rq-filter" hidden>
         <div role="group" aria-label="Filter leads">{''.join(filters)}</div>
         <label>Period <select data-period><option value="">All years</option>{options}</select></label>
       </div>
       <p class="rq-count" aria-live="polite" hidden></p>"""
    if not blocks:
        blocks.append('<p class="empty-note">No leads from available records. Check source coverage before drawing conclusions.</p>')
    jump = "" if print_mode else """
       <nav aria-label="Report sections" class="rq-links">
         <a href="#risk-years">Filing history</a><a href="#risk-network">Relationship network</a>
         <a href="#risk-external">External records</a><a href="#risk-coverage">Coverage</a>
       </nav>"""
    top = [lead for lead in leads if lead["track"] == "Investigate"][:3]
    def pick(lead):
        party = lead.get("network_ein") or lead.get("report_id")
        label = lead["headline"] + (f" · {party}" if party else "")
        return f'<a href="#lead-{lead["lead_id"]}" data-pick="{lead["lead_id"]}">{_h(label)}</a>'

    shortlist = "".join(f"<li>{pick(x)}</li>" for x in top)
    research = next((x for x in leads if x.get("event_key") == "public-funding"), None)
    return f"""
    <section class="risk-panel rq" id="risk-queue">
      <div class="panel-title-row"><h3>Investigator queue</h3>{jump}</div>
      {'<div class="rq-top"><b>Start here</b><ol>' + shortlist + '</ol></div>' if top and not print_mode else ''}
      {'<p class="rq-prompt"><b>Unscored research</b> · ' + pick(research) + '</p>' if research and not print_mode else ''}
      {controls}
      <p class="panel-footnote">Priority guides follow-up. Confidence describes the underlying observation.
      Neither measures the likelihood of wrongdoing. Signed dates come from filing headers when available.
      Points show each lead’s contribution after grouping and caps. A dash means no additional points.</p>
      <details class="rq-original" {'open' if print_mode else ''}>
        <summary>How to verify a lead before a referral or legal review</summary>
        <div class="rq-detail">
          <p>Save the filing ID, version, page or line and date. Separate what each source says from your
          inference. Look for an amendment, a different entity, timing differences or an authorized exception.
          Record contrary evidence and what you still need.</p>
          <div class="rq-columns">
            <div><b>Tax-exempt organization concern</b>
              <p>Identify the specific tax issue, period, parties and amounts. Compare the applicable instructions,
              original records and independent evidence. Keep the filer’s explanation with the discrepancy.</p>
              <a href="https://www.irs.gov/charities-non-profits/irs-complaint-process-tax-exempt-organizations"
                 target="_blank" rel="noopener noreferrer">IRS referral guidance</a>
            </div>
            <div><b>Federal payment concern</b>
              <p>Trace the funding to a particular request for payment. Which statement was inaccurate?
              What did the submitter know then? Why would it affect payment? Check invoices, service records,
              corrections and the agency’s response. The federal False Claims Act excludes tax-code filings.</p>
              <a href="https://www.law.cornell.edu/uscode/text/31/3729" target="_blank"
                 rel="noopener noreferrer">31 USC § 3729</a> ·
              <a href="https://www.law.cornell.edu/uscode/text/31/3730" target="_blank"
                 rel="noopener noreferrer">§ 3730</a>
            </div>
          </div>
          <p>If considering a private False Claims Act suit, seek confidential legal advice before publicizing
          allegations. Public disclosures, prior suits and sealing rules may affect your options.
          This report makes no referral.</p>
        </div>
      </details>
      {''.join(blocks)}
    </section>"""


def peer_panel(peers):
    if not peers:
        return ""
    message = peers.get("message") or peers["criteria"]
    rows = "".join(
        f'<tr><td>{_h(m["name"])}</td><td>{m["subject"]:.1%}</td><td>{m["median"]:.1%}</td><td>{m["n"]}</td></tr>'
        for m in peers.get("metrics", [])
    )
    body = (f'<div class="table-scroll"><table class="risk-table"><thead><tr><th>Measure</th><th>Filer</th><th>Median</th><th>Peers</th></tr></thead><tbody>{rows}</tbody></table></div>'
            if rows else "")
    return f"""<section class="risk-panel"><h3>Peer context</h3><p>{_h(message)}</p>{body}
        <p class="panel-footnote">{peers.get("count", 0)} other filers matched. Medians require 10 reported values.
        Classification uses the current BMF snapshot. Comparisons are unscored.</p></section>"""


def coverage(evidence):
    """Leave the compressed evidence and any personal details out of the report cache."""
    return {fid: {"status": (v.get("source") if v.get("available") else v.get("reason")) or "missing",
                  "year": v.get("tax_year"), "amended": v.get("amended"),
                  "prior": [(r.get("filing_id"), r.get("source") if r.get("available") else r.get("reason"))
                            for r in v.get("prior", [])]}
            for fid, v in evidence.items()}


def compare_peers(conn, row, bmf, identities):
    """Optional, indexed local comparison. Use an identical operating model and fiscal year."""
    from statistics import median

    ntee = str(bmf.get("ntee_cd") or "").upper()[:2]
    year, state = row.get("tax_year"), row.get("state")
    spend = row.get("total_expenses") or 0
    if not (identities and re.fullmatch("[A-Z][0-9]", ntee) and row.get("return_type") == "990"
            and spend > 0 and state and year and bmf.get("subsection") and row.get("total_revenue", 0)
            and row["total_revenue"] > 0):
        return {"message": "Comparison requires a full Form 990, positive revenue and expenses, state, subsection and NTEE classification."}
    if not conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='index' AND name='idx_returns_state_year'").fetchone():
        return {"message": "An indexed state and tax-year lookup is unavailable for this release."}
    grantmaker = (row.get("grants_paid") or 0) >= spend / 2
    sql = f"""SELECT h.total_expenses, h.total_revenue, h.government_grants, i.cysalaries_comp_emp_bnft_paid_amt
         FROM main.returns r INDEXED BY idx_returns_state_year
         CROSS JOIN main.canonical_by_ein_year c ON c.filing_id=r.filing_id
         CROSS JOIN main.core_hot h ON h.filing_id=r.filing_id
         CROSS JOIN main.irs990_root i ON i.filing_id=r.filing_id
         WHERE r.state=? AND r.tax_year=? AND r.return_type='990' AND r.ein<>?
           AND h.total_expenses BETWEEN ? AND ? AND h.total_revenue>0
           AND (coalesce(h.grants_paid,0) >= h.total_expenses * 0.5)=?
           AND EXISTS (SELECT 1 FROM {identities} b WHERE b.ein=r.ein AND b.source='bmf_name'
                       AND b.subsection=? AND upper(substr(b.ntee_cd,1,2))=?)"""
    peers = list(conn.execute(sql, (state, year, row["ein"], spend / 2, 2 * spend, grantmaker, bmf["subsection"], ntee)))
    label = (f"{year} · {state} · NTEE {ntee} · same BMF subsection · 0.5–2× expenses · "
             f"grants {'at least' if grantmaker else 'below'} half of expenses (blank treated as no listed grants)")
    result = dict(criteria=label, count=len(peers), metrics=[])
    for label, value, comparisons in (
        ("Government grants / revenue", row.get("government_grants"),
         [g / r for e, r, g, w in peers if g is not None]),
        ("Payroll and benefits / expenses", row.get("salaries_comp_emp_benefits"),
         [w / e for e, r, g, w in peers if w is not None]),
    ):
        if len(comparisons) < 10 or value is None:
            continue
        ratio = value / (row["total_revenue"] if label.startswith("Government") else spend)
        result["metrics"].append(dict(name=label, subject=ratio, median=median(comparisons), n=len(comparisons)))
    return result


def ez_balance_gap(row, period):
    assets, liabilities, net = (row.get(f"{key}_{period}") for key in
                                ("total_assets", "total_liabilities", "net_assets"))
    if assets is None or liabilities is None:
        return "assets or liabilities unavailable"
    if net is not None and assets - liabilities != net:
        return f"assets ${assets:,.0f} less liabilities ${liabilities:,.0f} differ from net assets ${net:,.0f}"
    return ""


def _historical_finances(items, years):
    """Keep older routine metrics as context only after two comparable later filings."""
    if len(years) < 3:
        return
    current, prior = years[:2]
    if (current.get("return_type") != prior.get("return_type")
            or not _risk_filing_rules._adjacent(prior, current)):
        return
    cutoff = int(prior["tax_year"])
    recent = {i["title"] for i in items if int(i.get("tax_year") or 0) >= cutoff}
    flows = {"Large year-over-year revenue change": "total_revenue",
             "Large year-over-year expenses change": "total_expenses",
             "Large year-over-year grants paid change": "grants_paid",
             "Operating deficit": "revenue_less_expenses"}
    for item in items:
        field = flows.get(item.get("title"))
        if (not field or item["title"] in recent or item.get("severity") == "High"
                or not item.get("tax_year") or int(item["tax_year"]) >= cutoff
                or any(r.get(field) is None or r[field] < 0 for r in (prior, current))):
            continue
        item.update(track="Research", why=item["why"] +
                    f" Historical context only. This signal did not recur in {cutoff} or {current['tax_year']}.")


def add_context(items, years, evidence, peers):
    if not years:
        return
    latest = years[0]
    _historical_finances(items, years)
    political = {item["tax_year"]: WEIGHTS[item["severity"]] for item in items
                 if item.get("title") == "Schedule C political or section 527 expenditures"}
    for item in items:
        if (item.get("title") == "Political campaign activity flag"
                and political.get(item["tax_year"], 0) >= WEIGHTS[item["severity"]]):
            item["track"] = "Research"
        if item.get("title") == "Amended return selected as canonical":
            item["track"] = "Research"
        if item.get("category") == "Governance" and item.get("title") == "Material diversion or misuse reported":
            item.update(priority_override=True, confidence="High",
                        resolution="Document diverted assets, recovery and oversight response. Keep unresolved losses visible.")
        if item.get("title") == "Required federal grant audit reported as not performed":
            item.update(priority_override=True, confidence="High")
    for metric in (peers or {}).get("metrics", []):
        if abs(metric["subject"] - metric["median"]) >= 0.25:
            items.append(dict(
                severity="Low", category="Peer comparison", title=metric["name"], track="Research",
                tax_year=latest["tax_year"], confidence="Medium",
                evidence=(f"Filer {metric['subject']:.1%} versus {metric['median']:.1%} median among {metric['n']} peers. "
                          + peers["criteria"]),
                why="A gap of at least 25 percentage points is a prompt to understand the funding or staffing model.",
                alternative="Different use of contractors, in-kind support and government contracts can explain a difference.",
                next_step="Compare the program descriptions, funding mix, staffing model and the next filing.",
                resolution="Document structural differences and whether the peer group fairly reflects operations.",
            ))
    for year in years:
        if year.get("return_type") != "990EZ":
            continue
        issues = [label + " · " + gap for label, period in (("Opening", "boy"), ("Closing", "eoy"))
                  if (gap := ez_balance_gap(year, period))]
        if issues:
            items.append(dict(
                severity="Low", category="Data Quality", title="Check EZ balance sheet coverage",
                tax_year=year["tax_year"], confidence="High", evidence=". ".join(issues) + ".",
                why="An incomplete or inconsistent closing balance prevents a reliable leverage comparison.",
                next_step="Read both columns of Part II lines 25 and 26 in the original return.",
                resolution="Verify assets less liabilities against line 27. Leave any missing amount unknown.",
            ))
