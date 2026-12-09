"""Retrieve archived BMF alternate names as local review leads, never as decisions."""

import re

from grant_ai_assist_v1 import normalize_name
from grant_evidence_keys import TYPE_WORDS, label_risk, name_key, site, valid_ein
from grant_review_intake import inspect_payments

# Limit the indexed range itself, before filtering on source or eligibility.
# A crowded search must not leave an apparently unique partial result.
_LEGAL = """
    SELECT ein,legal_name,street,zip5,source,status
    FROM org_identity INDEXED BY idx_org_identity_name_city_state
    WHERE name_norm=? AND city=? AND state=? ORDER BY identity_id LIMIT ?
"""
_PROFILE = """
    SELECT ein,label,kind,active FROM profile INDEXED BY profile_site
    WHERE place<>'' AND place=? ORDER BY place,label,ein,yr,k LIMIT ?
"""
_MAX_ROWS = 192
_MAX_SITES = 16
_MAX_GRANTS = 64
_MAX_PURPOSE = 1024
_NOISE = TYPE_WORDS | set(
    "A AN AND AT BY FOR FROM IN OF ON OR THE TO WITH AMERICA AMERICAN NATIONAL LOCAL "
    "AREA GREATER STATE CITY COUNTY NORTH SOUTH EAST WEST CENTRAL DISTRICT COMMUNITY "
    "GENERAL OPERATING SUPPORT CAPITAL PROGRAM PROJECT GRANT BUILDING FIELD SERVICES "
    "ANNUAL RENOVATION RENOVATIONS EDUCATION SCHOOL YOUTH SCHOLARSHIP DEVELOPMENT".split()
)


def _alias_phrases(alias, parent, city):
    """Resolve initials from the registered parent only, preserving branch words."""
    # A leading registry code is not evidence from the donor. Retain explicit
    # post, lodge and chapter numbers in the rest of the alternate name.
    alias = re.sub(r"^\d{4,8} ", "", alias)
    words = alias.split()
    if len(words) < 2 or len(alias) > 128:
        return
    if not any(len(t) >= 4 and t.isalpha() and t not in _NOISE and t not in parent
               and t not in city for t in words):
        return
    # A sort name can also be a trustee or an officer. Require an explicit
    # parent or organization term, or a parent-derived acronym below.
    if set(words) & ((set(parent) | TYPE_WORDS) - {"THE", "OF", "AND", "IN", "FOR"}):
        yield alias
    # Match a full phrase, not an isolated city, sport or program keyword.
    # An acronym can abbreviate a contiguous portion of a longer parent name.
    for i, token in enumerate(words):
        if not (2 <= len(token) <= 5 and token.isalpha() and token not in _NOISE):
            continue
        for start in range(len(parent) - len(token) + 1):
            span = parent[start:start + len(token)]
            if token == "".join(t[0] for t in span):
                yield alias
                yield " ".join(words[:i] + span + words[i + 1:])


def _registry(evidence, address):
    rows = evidence.execute(_PROFILE, (address, _MAX_ROWS + 1)).fetchall()
    if len(rows) > _MAX_ROWS:
        return None
    legal = {}
    for ein, label, kind, active in rows:
        if kind == "bmf_name" and active and label and ein and valid_ein(ein) == ein:
            legal.setdefault(ein, set()).add(label)
    return [(ein, next(iter(legal[ein])), alias) for ein, alias, kind, active in rows
            if kind == "bmf_sort_name" and active and alias and len(legal.get(ein, ())) == 1]


def _same_payment(row, address, label):
    filed = " ".join(filter(None, (row["name1"], row["name2"])))
    return row.get("place") == address and name_key(filed) == label


def purpose_leads(work, evidence, item, original):
    """Return additional EIN -> fixed reason. Filing text stays local.

    Mode one requires the full registered alternate name at the filed site.
    Mode two allows a different delivery point in the same city, but requires
    the exact filed legal parent and its distinctive branch name in every
    verified purpose. Neither route constitutes independent corroboration.
    """
    address, label = item["place"], item["label"]
    if (not address or not re.fullmatch(r"[A-Z]{2}\d{5}\|[^|]+\|[^|]+", address)
            or not label or len(label) > 192 or label_risk(label)
            or not original or not original.get("verified")
            or not 0 < len(original.get("grants", ())) <= _MAX_GRANTS):
        return {}
    if inspect_payments(item, original)["holds"]:
        return {}
    rows = original["grants"]
    if not all(_same_payment(row, address, label) for row in rows):
        return {}
    state_zip, city, _ = address.split("|")
    state = state_zip[:2]
    skip = set(item["eids"]) | set(item["donors"]) | set(item["target_donors"])
    local = _registry(evidence, address)
    if local is None:
        return {}
    found = {e: "bmf_alternate_exact_site" for e, parent, alias in local
             if e not in skip and alias == label and parent != label}
    purposes = [row.get("purpose") or "" for row in rows]
    if all(0 < len(p) <= _MAX_PURPOSE for p in purposes):
        texts = {" " + name_key(p) + " " for p in purposes}
        keys = (normalize_name(item["name"]), city, state, _MAX_ROWS + 1)
        identities = work.execute(_LEGAL, keys).fetchall()
        if len(identities) > _MAX_ROWS:
            return {}
        sites = {}
        for ein, legal, street, zipcode, source, status in identities:
            if (source != "bmf_name" or status != "01" or ein in skip
                    or name_key(legal) != label or not valid_ein(ein)):
                continue
            registered = site(street, "", city, state, zipcode)
            if registered:
                sites.setdefault(registered, set()).add(ein)
        if len(sites) > _MAX_SITES:
            return {}
        for registered, owners in sites.items():
            profiles = local if registered == address else _registry(evidence, registered)
            if profiles is None:
                return {}
            for ein, parent, alias in profiles:
                if ein not in owners or parent != label:
                    continue
                prefix = re.match(r"^(\d{4,8}) ", alias)
                if prefix and any(code != prefix[1] for text in texts for code in re.findall(
                        r"\b(?:CHAPTER|POST|UNIT|BRANCH|LODGE|NO) (\d{4,8})\b", text)):
                    continue
                phrases = _alias_phrases(alias, parent.split(), city.split())
                if any(all(" " + phrase + " " in text for text in texts) for phrase in phrases):
                    reason = "purpose_bmf_alternate_site" if registered == address else "purpose_bmf_alternate_city"
                    found.setdefault(ein, reason)
    return dict(sorted(found.items())) if len(found) <= 8 else {}
