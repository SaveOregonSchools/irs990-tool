"""Conservative identity keys for staged recipient evidence, independent of model scores."""

import re
from functools import lru_cache

from grant_ai_assist_v1 import PLACEHOLDER_EINS, US_STATES, USPS_STREET

WORDS = re.compile(r"[A-Z0-9]+")
EIN = re.compile(r"[0-9]{9}")
ZIP = re.compile(r"([0-9]{5})(?:[- ]?[0-9]{4})?")
SUFFIX = {"INC", "INCORPORATED", "CORPORATION", "CORP"}
# Do not remove words like foundation, school, friends, fund, or chapter.
LONG = {
    "UNIV": "UNIVERSITY",
    "SCH": "SCHOOL",
    "SCHL": "SCHOOL",
    "CTR": "CENTER",
    "CNTR": "CENTER",
    "ASSN": "ASSOCIATION",
    "FDN": "FOUNDATION",
    "FDTN": "FOUNDATION",
    "DEPT": "DEPARTMENT",
    "INTL": "INTERNATIONAL",
    "NATL": "NATIONAL",
    "HOSP": "HOSPITAL",
    "MED": "MEDICAL",
    "CMNTY": "COMMUNITY",
    "COMMNTY": "COMMUNITY",
    "EDUC": "EDUCATION",
    "SVCS": "SERVICES",
    "ORG": "ORGANIZATION",
}
# Ambiguous abbreviations are useful for finding candidates, never sufficient
# by themselves to award a match.
SEARCH_ONLY = {
    "CO": "COUNTY",
    "ST": "SAINT",
    "MT": "MOUNT",
    "UMC": "UNITED METHODIST CHURCH",
    "ASSOC": "ASSOCIATION",
    "INST": "INSTITUTE",
}
STREET = {
    **USPS_STREET,
    "FIRST": "1ST",
    "SECOND": "2ND",
    "THIRD": "3RD",
    "FOURTH": "4TH",
    "FIFTH": "5TH",
    "SIXTH": "6TH",
    "SEVENTH": "7TH",
    "EIGHTH": "8TH",
    "NINTH": "9TH",
    "TENTH": "10TH",
    "ELEVENTH": "11TH",
    "TWELFTH": "12TH",
    "SUITES": "STE",
    "ROOM": "RM",
}
TYPE_WORDS = frozenset(
    """
FOUNDATION FUND ENDOWMENT FRIENDS AUXILIARY TRUST TRUSTEES ALUMNI ALUMNAE CHAPTER
BRANCH LODGE CLUB ASSOCIATION AFFILIATE SOCIETY COUNCIL FEDERATION LEAGUE NETWORK
HOSPITAL CLINIC HEALTHCARE MEDICAL UNIVERSITY COLLEGE SCHOOL CAMPUS DEPARTMENT
DISTRICT INSTITUTE ACADEMY CENTER RESEARCH MINISTRY CHURCH SERVICES SYSTEM
""".split()
)
DELIVERY = re.compile(
    r"(?:^|\s)(?:C/O|C O|CARE OF|ATTN|ATTENTION|DBA|D/B/A|FBO|FISCAL (?:AGENT|SPONSOR))(?:\s|:|$)"
)
BOX = re.compile(r"^(?:P[. ]*O[. ]*|POST OFFICE )BOX[ #]*", re.I)


@lru_cache(maxsize=131072)
def valid_ein(raw):
    text = str(raw or "").strip()
    if re.fullmatch(r"\d\d-\d{7}", text):
        text = text.replace("-", "")
    if not EIN.fullmatch(text) or text.startswith("00") or text in PLACEHOLDER_EINS:
        return ""
    return text


@lru_cache(maxsize=131072)
def name_key(raw):
    upper = (raw or "").upper().replace("’", "").replace("'", "").replace("&", " AND ")
    words = WORDS.findall(upper)
    if words and words[0] == "THE":
        words = words[1:]
    if words and words[-1] in SUFFIX:
        words.pop()
    return " ".join(LONG.get(w, w) for w in words)


def retrieval_name(key):
    return " ".join(SEARCH_ONLY.get(t, t) for t in key.split())


@lru_cache(maxsize=131072)
def street_key(line1, line2):
    # Keep building/unit identifiers, even when supplied on a separate line.
    text = " ".join(((line1 or "").strip(), (line2 or "").strip())).strip().upper()
    if not text or not line1 or DELIVERY.search(text):
        return ""
    text = BOX.sub("PO BOX ", text).replace("#", " STE ")
    text = re.sub(r"\b(?:SUITE|STE)\s+STE\b", "STE", text)
    tokens = WORDS.findall(text)
    if len(tokens) < 2 or not any(c.isdigit() for c in text):
        return ""
    if tokens[-1] in ("SUITE", "STE", "UNIT", "APT", "RM", "BOX"):
        return ""
    tokens = [STREET.get(t, t) for t in tokens]
    # Suite numbers often follow the street type without a marker. Never
    # collapse a missing or different unit into the same delivery point.
    direction = {"N", "S", "E", "W", "NE", "NW", "SE", "SW"}
    types = {"ST", "AVE", "RD", "BLVD", "DR", "PKWY", "WAY", "LN", "CT", "PL"}
    if (
        len(tokens) >= 4
        and (tokens[-2] in types or (tokens[-2] in direction and tokens[-3] in types))
        and re.fullmatch(r"(?:\d+[A-Z]?|[A-Z])", tokens[-1])
        and tokens[-1] not in direction
    ):
        tokens.insert(-1, "STE")
    return " ".join(tokens)


@lru_cache(maxsize=32768)
def location(city, state, zipcode):
    state = (state or "").strip().upper()
    z = ZIP.fullmatch((zipcode or "").strip())
    town = " ".join(WORDS.findall((city or "").upper()))
    if state not in US_STATES or not town or not z or z[1] == "00000":
        return ""
    return state + z[1] + "|" + town


def site(line1, line2, city, state, zipcode):
    loc = location(city, state, zipcode)
    street = street_key(line1, line2) if loc else ""
    return loc + "|" + street if street else ""


def label_risk(label):
    words = label.split()
    generic = TYPE_WORDS | {"AND", "OF", "THE", "FOR", "IN", "A", "GENERAL", "COMMUNITY", "NATIONAL"}
    return len(label.replace(" ", "")) < 7 or not any(
        len(w) >= 3 and w not in generic and not w.isdigit() for w in words
    )


def relationship(left, right):
    """Describe the best textual support. No edit-distance cutoff can accept an EIN."""
    if not left or not right:
        return "missing"
    if left == right:
        return "exact"
    if retrieval_name(left) == retrieval_name(right):
        return "abbreviation"
    if left.replace(" ", "") == right.replace(" ", ""):
        return "spacing"
    # Truncation must stop inside the final word. Never add an extra
    # organization qualifier to a presumptive parent.
    a, b = left.split(), right.split()
    if (
        len(left) >= 16
        and len(a) == len(b)
        and len(a) >= 3
        and a[:-1] == b[:-1]
        and len(a[-1]) >= 4
        and b[-1].startswith(a[-1])
    ):
        return "truncated"
    if TYPE_WORDS.intersection(a) != TYPE_WORDS.intersection(b):
        return "different_role"
    return "different_name"
