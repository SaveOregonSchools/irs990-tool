"""Bounded recovery of external donor leads, never automatic recipient links.

Two independent grantmakers must agree at the complete delivery site. Their
claims are not a legal or fiscal-role determination. Never consult match flags,
decisions, control answers, prior scores or the witness canonical indicator.
"""
from collections import defaultdict
import re

from grant_evidence_keys import label_risk, name_key, valid_ein
from grant_review_intake import group_label, identifier
from grant_review_retrieval import _STATES


_LIMIT = 256
_MAX_REPORTS = 384
_BY_NAME = "SELECT id FROM lookup WHERE name=? LIMIT ?"
_BY_SITE = """SELECT id FROM witness INDEXED BY witness_site
               WHERE place<>'' AND place=? AND label>=? AND label<? LIMIT ?"""
_REPORT = """SELECT w.place,w.label,w.ein,w.yr,p.filing,p.donor,p.reported,p.name1,p.name2
             FROM witness w CROSS JOIN payment p ON p.id=w.id
             WHERE w.id=? AND p.yr=w.yr AND p.donor=w.donor"""
_ABBREVIATIONS = {
    "MGMT": "MANAGEMENT", "MGT": "MANAGEMENT", "ADMIN": "ADMINISTRATION",
    "ADMINSTRN": "ADMINISTRATION", "ASSOC": "ASSOCIATION", "FNDN": "FOUNDATION",
    "DEVMT": "DEVELOPMENT", "EDUCN": "EDUCATION", "PRESERV": "PRESERVATION",
    "REHAB": "REHABILITATION", "GOVT": "GOVERNMENT",
}
_COUNTY = re.compile(r"([A-Z ]{3,48}) COUNTY(?: A)? POLITICAL SUBDIVISION OF (?:THE )?STATE OF ([A-Z ]+)")
_NON_AGENCY = re.compile(
    r"\b(?:FUND|FOUNDATION|TRUST|FRIENDS|COALITION|ASSOCIATION|AUXILIARY|ALUMNI|"
    r"SUPPORTERS|CHAPTER|AFFILIATE|SOCIETY|BOARD|PARTNERS|FOUNDED|INC|LLC|DBA|FBO)\b"
)


def _forms(label, state):
    """Only alter complete headings. Keep jurisdiction, function and all role words."""
    region = _STATES.get(state)
    if not region:
        return None
    county = _COUNTY.fullmatch(label)
    if county:
        place, jurisdiction = county.groups()
        if jurisdiction.replace(" ", "") != region or _NON_AGENCY.search(place):
            return None
        base = place + " COUNTY"
        return "county_government", {
            label, base, base + " GOVERNMENT", "COUNTY OF " + place,
            base + " BOARD OF COUNTY COMMISSIONERS",
            "COUNTY OF " + place + " BOARD OF COUNTY COMMISSIONERS",
        }, None
    if label.startswith("STATE OF "):
        # Resolve multiword state names from the actual address. A department
        # name may contain stacked administrative headings, not extra programs.
        words = label.split()[2:]
        cut = next((n for n in range(1, min(4, len(words))) if "".join(words[:n]) == region), 0)
        if not cut or _NON_AGENCY.search(label):
            return None
        jurisdiction, rest = " ".join(words[:cut]), " ".join(words[cut:])
        forms = {label, jurisdiction + " " + rest}
        for _ in range(2):
            match = re.fullmatch(r"(?:DEPARTMENT|DIVISION|BUREAU|OFFICE) OF (.+)", rest)
            if not match:
                break
            rest = match[1]
            forms.update((jurisdiction + " " + rest, "STATE OF " + jurisdiction + " " + rest))
        if len(forms) < 3 or len(rest) < 5 or rest in ("GOVERNMENT", "DEPARTMENT", "DIVISION"):
            return None
        return "state_agency", forms, None
    words = label.split()
    expanded = [_ABBREVIATIONS.get(w, w) for w in words]
    if words == expanded or len(words) < 3:
        return None
    full = " ".join(expanded)
    # A long ending cut mid-word can confirm another donor's full expansion,
    # but can never supply an EIN by itself or erase a qualifier after it.
    tail = None
    if words[-1] != expanded[-1] and len(full) >= 28:
        tail = (" ".join(expanded[:-1]) + " ", expanded[-1])
    return "expanded_word", {label, full}, tail


def _ids(evidence, names, forms, tail, place):
    ids = set()
    for form in sorted(forms):
        rows = names.index.execute(_BY_NAME, (form.replace(" ", ""), _LIMIT + 1)).fetchall()
        if len(rows) > _LIMIT:
            return None
        ids.update(gid for gid, in rows)
    if tail:
        prefix = tail[0] + tail[1][:4]
        rows = evidence.execute(_BY_SITE, (place, prefix, prefix+"~", _LIMIT+1)).fetchall()
        if len(rows) > _LIMIT:
            return None
        ids.update(gid for gid, in rows)
    return ids if len(ids) <= _MAX_REPORTS else None


def discover(evidence, item, names, *, proof=None):
    """Return new leads only. Optional local proof pointers must stay out of model input."""
    if proof is not None and (not isinstance(proof, dict) or proof):
        raise ValueError("Expected an empty proof dictionary")
    if names is None:
        return {}
    if names.evidence is not evidence:
        raise ValueError("Name index belongs to different evidence")
    label, place = item.get("label"), item.get("place")
    if (not label or len(label) > 192 or not re.fullmatch("[A-Z0-9 ]+", label)
            or label_risk(label) or group_label(label) or identifier(label)[0]
            or not place or not re.fullmatch(r"[A-Z]{2}\d{5}\|[^|]+\|[^|]*\d[^|]*", place)
            or item.get("mismatch") or item.get("noncanonical") or item.get("quarantined_count")
            or (item.get("name") and name_key(item["name"]) != label)):
        return {}
    if not isinstance(item.get("eids"), (list, tuple, set, frozenset)):
        return {}
    variants = _forms(label, place[:2])
    if not variants:
        return {}
    for field in ("donors", "target_donors", "filings", "ids", "excluded_ids", "years"):
        if not isinstance(item.get(field), (list, tuple, set, frozenset)) or not item[field]:
            return {}
    donors = {valid_ein(e) for e in (*item["donors"], *item["target_donors"])}
    filings, years = set(item["filings"]), set(item["years"])
    if ("" in donors or not all(filings)
            or any(type(y) is not int or not 1900 <= y <= 2200 for y in years)):
        return {}
    try:
        excluded = {int(x) for x in (*item["ids"], *item["excluded_ids"])}
    except (ValueError, TypeError):
        return {}
    why, forms, tail = variants
    ids = _ids(evidence, names, forms, tail, place)
    if not ids:
        return {}
    by_ein = defaultdict(set)
    sources = set()
    reports = []
    complete = set()
    for gid in sorted(ids - excluded):
        row = evidence.execute(_REPORT, (gid,)).fetchone()
        if not row:
            continue
        addr, other, ein, year, filing, donor, reported, first, second = row
        if (not filing or filing in filings or addr != place or type(year) is not int
                or not any(abs(year-y) <= 3 for y in years)
                or not ein or valid_ein(ein) != ein or ein in donors
                or not donor or valid_ein(donor) != donor or donor in donors or donor == ein
                or valid_ein(reported) != ein or name_key(" ".join((first or "", second or ""))) != other):
            continue
        if other in forms:
            complete.add(ein)
        elif not (tail and other.startswith(tail[0]) and len(other) >= len(tail[0])+4
                  and tail[1].startswith(other[len(tail[0]):])):
            continue
        by_ein[ein].add(donor)
        sources.add(filing)
        if proof is not None:
            reports.append(dict(id=gid, donor=donor, year=year, filing=filing,
                                label=" ".join(filter(None, (first, second)))))
    # Keep existing candidates in the conflict check. Removing them earlier
    # could convert a disputed claim into an apparently unique new owner.
    if len(by_ein) != 1:
        return {}
    ein, votes = next(iter(by_ein.items()))
    if len(votes) < 2 or len(sources) < 2 or ein not in complete or ein in item["eids"]:
        return {}
    if proof is not None:
        proof[ein] = reports
    return {ein: "reported_site_" + why}
