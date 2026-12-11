"""Bounded, read-only source facts. No scores, address disclosures or decisions."""

from pathlib import Path
import re
from xml.etree import ElementTree as ET

from grant_evidence_keys import name_key, site, valid_ein
from grant_pilot_headers import _text, _verify
from grant_sponsor_review import _CANONICAL


_MAX_BODY = 1536 * 1024


def _same(a, b):
    # Never drop a missing or conflicting suite. Only a final, numbered
    # subdivision of an otherwise identical street can use NO for STE.
    def normalized(value):
        return re.sub(r" (?:NO|STE) (\d+)$", r" STE \1", value)
    return bool(a and b and normalized(a) == normalized(b))


def _address(node, path):
    rows = node.findall(path)
    if len(rows) != 1:
        return ""
    row = rows[0]
    return site(_text(row, "AddressLine1Txt"), _text(row, "AddressLine2Txt"),
                _text(row, "CityNm"), _text(row, "StateAbbreviationCd"),
                _text(row, "ZIPCd", "ZipCd"))


def _body(path, ein, year, first, place):
    # Large returns still contribute verified header facts. Never parse an
    # unbounded donation schedule to look for optional contact information.
    with path.open("rb") as src:
        raw = src.read(_MAX_BODY + 1)
    if len(raw) > _MAX_BODY or b"<!DOCTYPE" in raw:
        return set()
    doc = ET.fromstring(raw)
    for node in doc.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    if (doc.tag != "Return" or _text(doc, "ReturnHeader/Filer/EIN") != ein
            or _text(doc, "ReturnHeader/TaxYr", "ReturnHeader/TaxYear") != str(year)
            or len(doc.findall("ReturnData/IRS990")) != 1):
        return set()
    form = doc.find("ReturnData/IRS990")
    found = set()
    for tag, kind in (("USAddress", "contact_site"), ("BooksInCareOfDetail/USAddress", "books_site")):
        if _same(_address(form, tag), place):
            found.add(kind)
    formed = _text(form, "FormationYr")
    if re.fullmatch("[0-9]{4}", formed) and first < int(formed) <= year:
        found.add("formed_later")
    schedules = doc.findall("ReturnData/IRS990ScheduleA")
    if len(schedules) == 1:
        schedule = schedules[0]
        if (_text(schedule, "SupportingOrganization509a3Ind").lower() in {"x", "1", "true"}
                and any(valid_ein(node.text) not in ("", ein)
                        for node in schedule.findall("SupportedOrgInformationGrp/EIN"))):
            found.add("supporting_organization")
    return found


def collect(main, root, record, owners):
    """Return EIN -> list of {filing, year, kind} for up to four candidates.

    Kinds describe individual canonical filings, never independent votes.
    historical_name_site means both legal name (or explicit DBA) and delivery
    match. former_site requires a later header with a different address.
    formed_later compares declared formation with the earliest payment year.
    supporting_organization describes the filer's own Schedule A role only,
    without inferring any beneficiary, successor, or relationship to a rival.
    Missing evidence is neutral. Limit the lookup to 16 distinct grant years.
    """
    item = record["input"]
    selected = list(dict.fromkeys(owners))
    if len(selected) > 4:
        raise ValueError("at most four candidate EINs")
    candidates = set(item.get("eids", ()))
    donors = set(item.get("donors", ())) | set(item.get("target_donors", ()))
    years = sorted({y for y in item.get("years", ()) if type(y) is int and 1900 <= y <= 2100})
    if not years:
        return {}
    place = item.get("place") or ""
    name = name_key(item.get("name") or item.get("label") or "")
    root = Path(root).resolve()
    result = {}
    for ein in selected:
        if not valid_ein(ein) or ein not in candidates or ein in donors:
            continue
        facts = result[ein] = []
        later = set()
        for year in reversed(years if len(years) <= 16 else years[:8] + years[-8:]):
            rows = main.execute(_CANONICAL, (ein, year)).fetchall()
            if len(rows) != 1:
                continue
            filing, source = rows[0]
            if filing in item.get("filings", ()):
                continue
            _, header = _verify((root, filing, source, ein, year, {(ein, year)}))
            if header["issue"]:
                continue
            kinds = set()
            if _same(header["place"], place):
                if name and name in (name_key(header["name"]), name_key(header["dba"])):
                    kinds.add("historical_name_site")
                elif any(not _same(p, place) for p in later):
                    kinds.add("former_site")
            if header["place"]:
                later.add(header["place"])
            try:
                kinds.update(_body(root / header["path"], ein, year, years[0], place))
            except (OSError, ValueError, LookupError, ET.ParseError):
                pass  # A body failure cannot create additional evidence.
            facts.extend(dict(filing=filing, year=year, kind=k) for k in sorted(kinds))
    return result
