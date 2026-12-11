"""Pure, bounded factual features for scoring a grant/candidate pair.

Call after XML header verification. The evidence assembler already filters
held-out sources and counts distinct independent donors. No candidate ranks,
identifiers, prior matches, reviewer decisions or model output are inputs.
These similarities never establish identity or override a review hold.
"""

import re

from grant_evidence_keys import TYPE_WORDS, name_key, retrieval_name


FEATURES = (
    "legal_identity", "active_registry", "dated_return",
    "legal_name_exact", "legal_name_equivalent", "name_tokens", "name_trigrams",
    "distinctive_tokens", "role_conflict", "name_number_conflict", "campus_relation",
    "alias_similarity", "alias_at_site",
    "same_state", "same_city", "same_zip", "same_building", "same_site",
    "unit_missing", "unit_conflict", "street_number_conflict",
    "name_at_site", "name_at_building", "campus_street",
    "return_recency", "return_year_coverage", "name_site_year_coverage",
    "independent_donors", "multiple_donors", "report_year_coverage",
)
_ROLES = TYPE_WORDS | set("PARISH DIOCESE ELEMENTARY MIDDLE HIGH PROJECT SCHOOL DISTRICT".split())
_GENERIC = _ROLES | set("THE OF IN AND FOR A TO AT ON BY FROM SAINT COMMUNITY NATIONAL".split())
_UNIVERSITY = {"COLLEGE", "UNIVERSITY"}
_UNIT = re.compile(r" (STE|SUITE|UNIT|NO|FL|RM|APT|BLDG) ([A-Z0-9-]+)$")
_CAMPUS = re.compile(r" (?:SCHOOL|COLLEGE|DEPARTMENT) OF [A-Z ]{3,64} CAMPUS$")
_NUMBER = re.compile(r"\d+")


def _dice(a, b):
    return 2.0 * len(a & b) / (len(a) + len(b)) if a and b else 0.0


def _name(text):
    key = name_key(text)
    expanded = re.sub(r"\bHS\b", "HIGH SCHOOL", retrieval_name(key))
    words = set(expanded.split())
    compact = expanded.replace(" ", "")
    grams = {compact[i:i + 3] for i in range(len(compact) - 2)}
    anchors = {w for w in words - _GENERIC if len(w) >= 3 and w.isalpha()}
    return key, compact, words, grams, anchors, _NUMBER.findall(key)


def _place(text):
    parts = (text or "").split("|")
    if len(parts) == 3 and re.fullmatch(r"[A-Z]{2}\d{5}", parts[0]):
        area, city, street = parts
        state, zipcode = area[:2], area[2:]
    elif len(parts) == 4:
        # Partial BMF locations carry separate state and ZIP fields. Use
        # their geography, never call an incomplete address a delivery site.
        state, zipcode, city, _ = parts
        street = ""
    else:
        return "", "", "", "", ""
    unit = _UNIT.search(street)
    if unit:
        designation = "STE" if unit[1] in {"STE", "SUITE", "NO"} else unit[1]
        return state, zipcode, city, street[:unit.start()], (designation, unit[2])
    return state, zipcode, city, street, ""


def _coverage(years, evidence):
    return (sum(any(abs(y - z) <= 1 for z in evidence) for y in years) / len(years)
            if years and evidence else 0.0)


def features(item, entry):
    """Return one float in [0,1] per FEATURES column, independent of row order.

    Coverage is the share of distinct grant years with a source within a year.
    Joint name/site measures must come from a single source, never a name
    from one year and a matching address from another. Conflict flags retain
    contrary observations even if a later record agrees.
    """
    key, compact, words, grams, anchors, numbers = _name(item.get("label") or "")
    state, zipcode, city, street, unit = _place(item.get("place"))
    targets = set(item.get("years") or ())
    years, matched = set(), set()
    result = dict.fromkeys(FEATURES, 0.0)
    institution = bool(words & _UNIVERSITY)
    campus = _CAMPUS.sub("", street) if institution else street
    for row in (*entry.get("returns", ()), *entry.get("bmf", ())):
        kind = row.get("kind")
        if kind not in {"returns_org_name", "returns_dba_name", "bmf_name", "bmf_sort_name"}:
            continue
        name, flat, other, trigrams, unique, digits = _name(row.get("name") or "")
        if not name or not any(c.isalpha() for c in name):
            continue
        region, postal, town, base, suite = _place(row.get("place"))
        local = bool(state and state == region)
        city_match = bool(local and city and city == town)
        zip_match = bool(local and zipcode and zipcode == postal and zipcode != "00000")
        nearby = city_match and zip_match and bool(street and base and _NUMBER.search(street))
        building = nearby and street == base
        site = building and unit == suite
        same = bool(compact and compact == flat and numbers == digits)
        tokens = _dice(words, other)
        chars = _dice(grams, trigrams)
        similarity = 1.0 if same else (tokens + chars) / 2
        if kind in {"returns_dba_name", "bmf_sort_name"}:
            result["alias_similarity"] = max(result["alias_similarity"], similarity)
            if site:
                result["alias_at_site"] = max(result["alias_at_site"], similarity)
            continue

        result["legal_identity"] = 1.0
        if kind == "bmf_name" and row.get("status") == "01":
            result["active_registry"] = 1.0
        if kind == "returns_org_name" and row.get("year"):
            years.add(row["year"])
            if site and same:
                matched.add(row["year"])
        for column, value in (
            ("legal_name_exact", name == key), ("legal_name_equivalent", same),
            ("name_tokens", tokens), ("name_trigrams", chars),
            ("distinctive_tokens", _dice(anchors, unique)),
            ("role_conflict", (words & _ROLES) != (other & _ROLES) and bool(words)),
            ("name_number_conflict", bool(key) and numbers != digits),
            ("campus_relation", institution and bool(words & other & _UNIVERSITY)
             and bool(anchors & unique) and ("CAMPUS" in words | other or campus != street)),
            ("same_state", local), ("same_city", city_match), ("same_zip", zip_match),
            ("same_building", building), ("same_site", site),
            ("unit_missing", building and bool(unit) != bool(suite)),
            ("unit_conflict", building and bool(unit and suite) and unit != suite),
            ("street_number_conflict", nearby and street != base
             and re.sub(r"^\d+ ", "", street) == re.sub(r"^\d+ ", "", base)
             and bool(re.match(r"\d+ ", street) and re.match(r"\d+ ", base))),
            ("name_at_site", similarity if site else 0.0),
            ("name_at_building", similarity if building else 0.0),
            ("campus_street", nearby and campus != street and campus == base and same),
        ):
            result[column] = max(result[column], float(value))

    result["dated_return"] = float(bool(years))
    if targets and years:
        result["return_recency"] = 1 / (1 + min(abs(y - z) for y in targets for z in years))
    result["return_year_coverage"] = _coverage(targets, years)
    result["name_site_year_coverage"] = _coverage(targets, matched)
    # Distinct external grantmakers, including omitted examples. Never
    # count repeated rows or infer independence from a list of reports.
    count = max(0, int(entry.get("donors", 0)))
    result["independent_donors"] = min(4, count) / 4
    result["multiple_donors"] = float(count >= 2)
    if count:
        reported = {z["year"] for z in entry.get("reports", ()) if z.get("year")}
        result["report_year_coverage"] = _coverage(targets, reported)
    return tuple(result[k] for k in FEATURES)
