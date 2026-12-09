"""Bounded same-building discovery for supervised review, never a match.

Use only indexed source facts. A new report-only EIN still needs a legal
identity. A missing unit, department, abbreviation or code is never proof.
The caller retains all prior holds and independently verifies the evidence.
"""

import re

from grant_evidence_keys import label_risk, name_key, valid_ein
from grant_review_retrieval import _relation, _STATES, _UNIT


_LIMIT = 1024
_MAX_LEADS = 12
_MAX_CHECKS = 128
_PROFILES = """
    SELECT place,label,ein,yr,kind,ref,active FROM profile INDEXED BY profile_site
    WHERE place<>'' AND place>=? AND place<? LIMIT ?
"""
_REPORTS = """
    SELECT place,label,ein,yr,id FROM witness INDEXED BY witness_site
    WHERE place<>'' AND place>=? AND place<? LIMIT ?
"""
# Check both filed name lines and the source exclusions before admitting a lead.
# Neither the witness canonical flag nor a prior resolution is independent.
_PAYMENT = """
    SELECT filing,donor,yr,reported,name1,name2 FROM payment WHERE id=?
"""
_CAMPUS = re.compile(r" (?:COLLEGE|SCHOOL|DEPARTMENT) OF [A-Z ]{3,64} CAMPUS$")
_CODE = re.compile(r"^\s*\((\d{1,3})\)\s+(.+)$")
_NUMBERED = re.compile(r"\b(?:CHAPTER|DISTRICT|BRANCH|LOCAL|LODGE|POST|TROOP|UNIT|"
                       r"COUNCIL|CLUB|LEAGUE|ACCOUNT|FUND NO|NUMBER)\b")


def _search_site(place, label):
    # Keep the filed campus name intact. Only an exact institutional name can
    # use the alternate street, never a named campus or a different suite.
    if {"UNIVERSITY", "COLLEGE"} & set(label.split()):
        campus = _CAMPUS.search(place)
        if campus and not re.search(r"\b(?:FOUNDATION|TRUST|FUND|HOSPITAL|INC|DBA|FBO)\b", campus[0]):
            street = place[:campus.start()]
            if re.search(r" (?:ST|RD|DR|AVE|BLVD|WAY|LN|CT|PL|PKWY)$", street):
                return street, True
    return _UNIT.sub("", place), False


def _without_code(item):
    # A short parenthesized prefix may be an internal list number. Never
    # discard a bare numeral, chapter qualifier or a number inside a name.
    raw = _CODE.match(item.get("name") or "")
    if not raw or name_key(item["name"]) != item["label"]:
        return ""
    stripped = name_key(raw[2])
    if (len(stripped.split()) < 3 or label_risk(stripped) or re.search(r"\d", stripped)
            or _NUMBERED.search(stripped)):
        return ""
    return stripped


def _variant(label, other, state, city, report):
    if not other or len(other) > 192 or re.findall(r"\d+", label) != re.findall(r"\d+", other):
        return ""
    relation = _relation(label, other, state)
    if relation:
        return relation
    # Full-word substitutions only, preserving the rest of the legal name.
    expanded = re.sub(r"\bBDS\b", "BOARDS", label)
    expanded = re.sub(r"\bHS\b", "HIGH SCHOOL", expanded)
    if expanded == other:
        return "abbreviation"
    if other.endswith(" EDUCATION") and expanded.endswith("ED"):
        if expanded[:-2].rstrip() == other.removesuffix(" EDUCATION"):
            return "compressed_education"
    # A donor might omit the denomination in the name of the local diocese.
    # Keep an office, another denomination or another locality distinct.
    if report and label == "CATHOLIC DIOCESE OF " + city:
        local = "DIOCESE OF " + city
        if other == local or (other.startswith(local + " IN ")
                              and other[len(local) + 4:].replace(" ", "") == _STATES.get(state)):
            return "local_diocese"
    return ""


def discover(evidence, item):
    """Map additional EINs to retrieval reasons, without changing the input.

    The two ranges use the existing building indexes. Overflow, incomplete
    exclusions or mixed source groups return no new leads, never a partial
    ranking. Each dated observation must be within three years of an actual
    grant year, even for groups spanning long gaps.
    """
    label, place = item["label"], item["place"]
    years = set(item.get("years", ()))
    if (not label or len(label) > 192 or label_risk(label)
            or not place or not re.fullmatch(r"[A-Z]{2}\d{5}\|[^|]+\|[^|]*\d[^|]*", place)
            or item.get("mismatch") or item.get("noncanonical") or not years
            or not item.get("donors") or not item.get("filings")
            or not item.get("excluded_ids")):
        return {}
    donors = {valid_ein(e) for e in (*item["donors"], *item.get("target_donors", ()))}
    if "" in donors:
        return {}
    skip = set(item["eids"]) | donors
    excluded = set(item["filings"])
    ids = set(map(int, (*item["excluded_ids"], *item.get("ids", ()))))
    state, city = place[:2], place.split("|")[1]
    base, campus = _search_site(place, label)
    stripped = _without_code(item)
    args = base, base + "~", _LIMIT + 1
    profiles = evidence.execute(_PROFILES, args).fetchall()
    if len(profiles) > _LIMIT:
        return {}
    reports = evidence.execute(_REPORTS, args).fetchall()
    if len(reports) > _LIMIT:
        return {}
    continued = {(e, ref) for _, _, e, _, kind, ref, _ in profiles if kind == "continuation"}

    def reason(addr, other, ein, year, report):
        if ein in skip or not ein or valid_ein(ein) != ein:
            return ""
        if year is not None and not any(abs(year - y) <= 3 for y in years):
            return ""
        if campus:
            return "campus_street" if addr == base and other == label else ""
        if addr != place and not (
            (place != base and addr == base) or (place == base and _UNIT.sub("", addr) == base)
        ):
            return ""
        if stripped and other == stripped and addr == place:
            return "parenthesized_code"
        relation = _variant(label, other, state, city, report)
        return relation + ("_site" if addr == place else "_missing_unit") if relation else ""

    # Prefer a direct delivery point over a missing unit. Rows were already
    # bounded by the two range seeks so no SQL sort or large scan is needed.
    def missing_unit(row):
        return row[0] != place

    leads = {}
    for addr, other, ein, year, kind, ref, active in sorted(profiles, key=missing_unit):
        if (not active or not ref or ref in excluded
                or kind not in {"return", "continuation", "bmf_name"}
                or (kind != "bmf_name" and not year)
                or (kind == "return" and (ein, ref) in continued)):
            continue
        why = reason(addr, other, ein, year, False)
        if why:
            leads[ein] = "discovery_profile_" + why
            skip.add(ein)
    checks = 0
    for addr, other, ein, year, gid in sorted(reports, key=missing_unit):
        if not year or gid in ids:
            continue
        why = reason(addr, other, ein, year, True)
        if not why:
            continue
        checks += 1
        if checks > _MAX_CHECKS:
            return {}
        row = evidence.execute(_PAYMENT, (gid,)).fetchone()
        if not row:
            continue
        filing, donor, filed_year, reported, first, second = row
        donor = valid_ein(donor)
        if (not filing or filing in excluded or not donor or donor in donors or donor == ein
                or year != filed_year or valid_ein(reported) != ein
                or name_key(" ".join((first or "", second or ""))) != other):
            continue
        leads[ein] = "discovery_report_" + why
        skip.add(ein)
    return dict(sorted(leads.items())) if len(leads) <= _MAX_LEADS else {}
