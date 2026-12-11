"""Read-only grant-period checks for former or liquidating recipients.

The reporting period is an interval, not a payment date. A distribution in
Schedule N identifies an asset recipient, never an automatic grant successor.
"""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from xml.parsers import expat

from grant_evidence_keys import valid_ein
from grant_pilot_headers import _read_header, _text

_FORMS = {"IRS990", "IRS990EZ", "IRS990PF"}
_FINAL = {"FinalReturnInd", "FinalReturn", "FinalReturnOrTerminationInd"}
_POSSIBLE = {"TerminateOperationsInd", "OrganizationDissolvedEtcInd", "OrganizationDissolvedEtc"}
_DETAILS = {"LiquidationOfAssetsDetail", "LiquidationOfAssetsDetailGrp"}
_TRUE = {"x", "true", "1"}


def _date(text):
    try:
        return date.fromisoformat(text or "").isoformat()
    except ValueError:
        return ""


def _status(stream):
    """Stream through the form and Schedule N without retaining the grant tables."""
    parser = expat.ParserCreate(namespace_separator="}")
    path, chars = [], []
    signals, transfers = set(), set()
    transfer = None

    def start(tag, attrs):
        nonlocal transfer
        tag = tag.rsplit("}", 1)[-1]
        path.append(tag)
        chars.clear()
        if tag in _DETAILS and "IRS990ScheduleN" in path:
            transfer = {}

    def data(text):
        if transfer is not None or path[-1] in _FINAL or path[-1] in _POSSIBLE:
            chars.append(text)

    def end(tag):
        nonlocal transfer
        name = path[-1]
        text = "".join(chars).strip()
        if len(path) == 4 and path[1] == "ReturnData" and path[2] in _FORMS:
            if name in _FINAL | _POSSIBLE and text.lower() in _TRUE:
                signals.add(name)
        if transfer is not None:
            if name in {"DistributionDt", "EIN", "RecipientEIN"}:
                transfer[name] = text
            if name in _DETAILS:
                recipient = valid_ein(transfer.get("EIN") or transfer.get("RecipientEIN"))
                transfers.add((_date(transfer.get("DistributionDt")), recipient))
                transfer = None
        chars.clear()
        path.pop()

    def reject(*args):
        raise ValueError("unexpected_dtd")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    parser.StartDoctypeDeclHandler = reject
    stream.seek(0)
    while block := stream.read(128 * 1024):
        parser.Parse(block, False)
    parser.Parse(b"", True)
    if not signals and not transfers:
        return None
    return {
        "kind": "final_return" if signals & _FINAL else "possible_termination",
        "signals": sorted(signals),
        "transfers": [dict(date=dt, ein=ein) for dt, ein in sorted(transfers)],
    }


def _source(job):
    root, row, check_status = job
    filing, source, ein, year, end = row
    facts = dict(filing=filing, begin="", end="", issue="")
    try:
        if not source:
            raise ValueError("missing_xml")
        raw = Path(source)
        path = (raw if raw.is_absolute() else root / raw).resolve(strict=True)
        if root not in path.parents or path.suffix.lower() != ".xml" or path.stem != filing:
            raise ValueError("unexpected_xml_path")
        with path.open("rb") as stream:
            h = _read_header(stream).find("ReturnHeader")
            if not ein or valid_ein(_text(h, "Filer/EIN")) != ein:
                raise ValueError("ein_mismatch")
            if _text(h, "TaxYr", "TaxYear") != str(year):
                raise ValueError("year_mismatch")
            begin = _date(_text(h, "TaxPeriodBeginDt", "TaxPeriodBeginDate"))
            finish = _date(_text(h, "TaxPeriodEndDt", "TaxPeriodEndDate"))
            if not begin or not finish or begin > finish or (end and finish != end):
                raise ValueError("unknown_period")
            facts.update(begin=begin, end=finish)
            if check_status:
                event = _status(stream)
                if event:
                    facts.update(event)
    except (OSError, expat.ExpatError, LookupError):
        facts["issue"] = "unreadable_xml"
    except ValueError as problem:
        facts["issue"] = str(problem)
    return facts


def _chunks(values, n=250):
    for start in range(0, len(values), n):
        yield values[start:start + n]


def _grant_periods(main, root, ids, pool):
    # Resolve each unique donor header once, even across signatures.
    payments, sources, facts = {}, {}, {}
    for batch in _chunks(ids):
        marks = ",".join("?" for _ in batch)
        rows = main.execute(
            "SELECT g.id,g.filer_ein,g.filing_id,r.source_file,r.ein,r.tax_year,r.period_end "
            "FROM grants g LEFT JOIN returns r ON r.filing_id=g.filing_id "
            f"WHERE g.id IN ({marks})", batch,
        )
        for gid, donor, *row in rows:
            payments[gid] = (row[0], donor == row[2])
            sources[row[0]] = row
    for batch in _chunks(list(sources.values())):
        for result in pool.map(_source, [(root, row, False) for row in batch]):
            facts[result["filing"]] = result
    for gid in ids:
        fid, same = payments.get(gid, ("", False))
        if not same:
            yield gid, dict(id=gid, filing=fid, begin="", end="", issue="unbound_grant")
        else:
            yield gid, dict(id=gid, **facts[fid])


def _history(main, root, eins, pool):
    # Do not restrict this to the displayed returns. A short final return
    # can share a tax year with another filing. T-only closures concern tax
    # reporting, not necessarily the existence of the organization.
    history = defaultdict(list)
    for batch in _chunks(eins):
        marks = ",".join("?" for _ in batch)
        cursor = main.execute(
            "SELECT filing_id,source_file,ein,tax_year,period_end FROM returns "
            f"WHERE ein IN ({marks}) AND return_type IN ('990','990EZ','990PF')", batch,
        )
        while rows := cursor.fetchmany(128):
            for row, fact in zip(rows, pool.map(_source, [(root, r, True) for r in rows])):
                history[row[2]].append(fact)
    return history


def _assess(periods, history):
    events = sorted((f for f in history if f.get("kind")), key=lambda f: (f["end"], f["filing"]))
    issues = sorted({f["issue"] for f in history if f["issue"]})
    result = dict(
        hold=False, reason="", events=events, issues=issues, filings_checked=len(history),
        before_ids=[], overlap_ids=[], after_ids=[], unknown_ids=[],
    )
    if events:
        # Preserve contradictory original/amended filings. They cannot
        # establish a safe closure date or authorize a successor.
        first = events[0]
        if any(
            not f["issue"] and (f["begin"] > first["end"]
            or (f["end"] == first["end"] and not f.get("kind"))) for f in history
        ):
            issues.append("conflicting_returns")
    for p in periods:
        if p["issue"] or any(f["issue"] for f in history):
            result["unknown_ids"].append(p["id"])
        elif events:
            if p["end"] < first["begin"]:
                result["before_ids"].append(p["id"])
            elif p["begin"] > first["end"]:
                result["after_ids"].append(p["id"])
            else:
                result["overlap_ids"].append(p["id"])
    if not periods or result["unknown_ids"]:
        result.update(hold=True, reason="incomplete_dates")
    elif result["overlap_ids"] or result["after_ids"]:
        split = bool(result["before_ids"]) or bool(result["overlap_ids"] and result["after_ids"])
        result.update(hold=True, reason="split_periods" if split else "review_termination")
    elif not history:
        result["reason"] = "no_filing_history"
    return result


def build_dates(main, xml_root, audit):
    """Return case -> periods + per-EIN date findings without modifying audit.

    IDs are divided into before/overlap/after only if an event was found.
    Unknown source dates trigger review. No filings is absence of evidence,
    never affirmative support. Cache only per call, never across revisions.
    """
    root = Path(xml_root).resolve(strict=True)
    ids = sorted({gid for case in audit.values() for gid in case["input"]["ids"]})
    eins = sorted({ein for case in audit.values() for ein in case["facts"]["candidates"]})
    with ThreadPoolExecutor(max_workers=4) as pool:
        periods = dict(_grant_periods(main, root, ids, pool))
        history = _history(main, root, eins, pool)
    results = {}
    for key, case in audit.items():
        target = [periods[gid] for gid in case["input"]["ids"]]
        records = {ein: _assess(target, history[ein]) for ein in case["facts"]["candidates"]}
        results[key] = dict(periods=target, candidates=records)
    return results


def date_warning(record, ein):
    """Public wording only. Never expose IDs, paths, XML or recipient keys."""
    finding = record["candidates"][ein]
    if not finding["hold"]:
        return ""
    if finding["reason"] == "incomplete_dates":
        return "Filing periods could not be verified. Review before linking."
    if "conflicting_returns" in finding["issues"]:
        return "Returns disagree on closure. Review the periods separately."
    if finding["events"][0]["kind"] != "final_return":
        return "Possible termination or liquidation. Review affected grant periods."
    if finding["reason"] == "split_periods":
        return "Grant periods span a final return. Review separately before linking."
    if finding["after_ids"]:
        return "Grant periods start after a final return. Review the recipient."
    return "Grant periods overlap a final return. Review the recipient."
