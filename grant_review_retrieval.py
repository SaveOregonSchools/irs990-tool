"""Read-only name expansion for the supervised review queue. Never decide an EIN."""

import re

from grant_evidence_keys import TYPE_WORDS, label_risk, retrieval_name, valid_ein

# Search the building, including suites, in existing lexical index order. A
# large building gets a narrower ZIP/name lookup, never a partial winner.
_LIMIT = 512
_BUILDING = """
    SELECT ein,label,place,kind,ref,active FROM profile INDEXED BY profile_site
    WHERE place<>'' AND place>=? AND place<?
    ORDER BY place,label,ein,yr,k LIMIT ?
"""
_AREA = """
    SELECT ein,label,place,kind,ref,active FROM profile INDEXED BY profile_area
    WHERE place<>'' AND substr(place,1,7)=? AND label>=? AND label<?
    ORDER BY label,ein,k LIMIT ?
"""
_UNIT = re.compile(r" (?:STE|UNIT|NO|APT|RM|FL|BLDG) [A-Z0-9-]+$")
# A local state abbreviation is allowed in the name, never a different state.
_STATES = dict(pair.split(":") for pair in """
AL:ALABAMA AK:ALASKA AZ:ARIZONA AR:ARKANSAS CA:CALIFORNIA CO:COLORADO
CT:CONNECTICUT DE:DELAWARE DC:DISTRICTOFCOLUMBIA FL:FLORIDA GA:GEORGIA
HI:HAWAII ID:IDAHO IL:ILLINOIS IN:INDIANA IA:IOWA KS:KANSAS KY:KENTUCKY
LA:LOUISIANA ME:MAINE MD:MARYLAND MA:MASSACHUSETTS MI:MICHIGAN MN:MINNESOTA
MS:MISSISSIPPI MO:MISSOURI MT:MONTANA NE:NEBRASKA NV:NEVADA NH:NEWHAMPSHIRE
NJ:NEWJERSEY NM:NEWMEXICO NY:NEWYORK NC:NORTHCAROLINA ND:NORTHDAKOTA
OH:OHIO OK:OKLAHOMA OR:OREGON PA:PENNSYLVANIA RI:RHODEISLAND SC:SOUTHCAROLINA
SD:SOUTHDAKOTA TN:TENNESSEE TX:TEXAS UT:UTAH VT:VERMONT VA:VIRGINIA
WA:WASHINGTON WV:WESTVIRGINIA WI:WISCONSIN WY:WYOMING
""".split())
_SHORT = {
    "ASSOCIATION": ("ASSO", "ASSOC", "ASSN"),
    "COMMUNITY": ("CMTY", "CMNTY", "COMMNTY"),
    "DEPARTMENT": ("DEPT",),
    "DEVELOPMENT": ("DEV", "DEVT", "DEVLPMT", "DEVEL", "DEVLP"),
    "EDUCATION": ("EDUC",),
    "FOUNDATION": ("FDN", "FNDN", "FDTN", "FOUNDATN"),
    "FUND": ("FD",),
    "FUNDS": ("FDS", "FD"),
    "HOSPITAL": ("HOSP",),
    "INSTITUTE": ("INST",),
    "INTERNATIONAL": ("INTL",),
    "MEDICAL": ("MED",),
    "NATIONAL": ("NATL",),
    "ORGANIZATION": ("ORG",),
    "PARTNERSHIPS": ("PARTNERSHP", "PARTNERSHPS"),
    "PRESERVATION": ("PRESERVATN",),
    "SCHOOL": ("SCH", "SCHL"),
    "SERVICES": ("SVCS",),
    "UNIVERSITY": ("UNIV",),
}
_PROTECTED = TYPE_WORDS | set(
    "NORTH SOUTH EAST WEST NORTHERN SOUTHERN EASTERN WESTERN CENTRAL "
    "NORTHEAST NORTHWEST SOUTHEAST SOUTHWEST ELEMENTARY MIDDLE HIGH "
    "PARISH DIOCESE PROJECT PROJECTS PARTNERSHIP PARTNERSHIPS".split()
)


def _omitted_vowels(short, word):
    """A compression must preserve every consonant and the order of all letters."""
    pos = 0
    for letter in word:
        if pos < len(short) and short[pos] == letter:
            pos += 1
        elif letter not in "AEIOU":
            return False
    return pos == len(short)


def _compressed(compact, words):
    # Match from one end to the other. Keep every legal word, including roles,
    # chapter numbers and location qualifiers, even across lost spaces.
    offsets = {0}
    for word in words:
        ends = set()
        for start in offsets:
            for variant in (word, *_SHORT.get(word, ())):
                if compact.startswith(variant, start):
                    ends.add(start + len(variant))
            if len(word) >= 7 and word.isalpha():
                for drop in range(1, min(3, len(word) - 5) + 1):
                    stop = start + len(word) - drop
                    if stop <= len(compact) and _omitted_vowels(compact[start:stop], word):
                        ends.add(stop)
        if not ends:
            return False
        offsets = ends
    return len(compact) in offsets


def _typo(a, b):
    # Allow a single local spelling error, never a wholesale token substitution.
    if min(len(a), len(b)) < 6 or not (a.isalpha() and b.isalpha()):
        return False
    if a in _PROTECTED or b in _PROTECTED or abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = next((i for i, ch in enumerate(a) if ch != b[i]), len(a))
    if len(a) < len(b):
        return a[i:] == b[i + 1:]
    return (0 < i < len(a) - 1 and a[i + 1:] == b[i + 1:]) or (
        i < len(a) - 1 and a[i:i + 2] == b[i:i + 2][::-1] and a[i + 2:] == b[i + 2:]
    )


def _relation(label, legal, state):
    if not legal or len(legal) > 192 or re.findall(r"\d+", label) != re.findall(r"\d+", legal):
        return ""
    if label == legal:
        return "exact"
    a, b = retrieval_name(label), retrieval_name(legal)
    if a == b:
        return "abbreviation"
    compact = a.replace(" ", "")
    if compact == b.replace(" ", ""):
        return "spacing"
    left, right = a.split(), b.split()
    if _compressed(compact, right):
        return "compressed"
    if state in label.split() and state in _STATES:
        expanded = "".join(_STATES[state] if t == state else retrieval_name(t) for t in label.split())
        if _compressed(expanded, right):
            return "state_abbreviation"
    if len(right) >= 5 and right.count("FOR") == 1 and "FOR" not in left:
        if _compressed(compact, [t for t in right if t != "FOR"]):
            return "omitted_for"
    if len(left) == len(right) and len(left) >= 2:
        changed = [(x, y) for x, y in zip(left, right) if x != y]
        if len(changed) == 1 and _typo(*changed[0]):
            return "spelling"
    return ""


def expand(work, evidence, item):
    """Return additional review leads only. The profile index already combines
    return headers and BMF identities, so no grant-workspace decisions are read.
    Both item and the underlying indexes remain unchanged.
    """
    label, place = item["label"], item["place"]
    if not place or item.get("mismatch") or not label or len(label) > 192 or label_risk(label):
        return {}
    base = _UNIT.sub("", place)
    if not re.fullmatch(r"[A-Z]{2}\d{5}\|[^|]+\|[^|]+", base):
        return {}
    rows = evidence.execute(_BUILDING, (base, base + "~", _LIMIT + 1)).fetchall()
    if len(rows) > _LIMIT:
        prefix = label[:5]
        rows = evidence.execute(_AREA, (base[:7], prefix, prefix + "~", _LIMIT + 1)).fetchall()
        if len(rows) > _LIMIT:
            return {}

    skip = set(item["eids"]) | set(item["donors"]) | set(item.get("target_donors", ()))
    excluded = set(item["filings"])
    continuing = {(e, ref) for e, _, _, kind, ref, _ in rows if kind == "continuation"}
    found = {}
    for ein, legal, addr, kind, ref, active in rows:
        if not active or ein in skip or ref in excluded or not ein or valid_ein(ein) != ein:
            continue
        if kind not in {"return", "bmf_name", "continuation"}:
            continue
        if kind == "return" and (ein, ref) in continuing:
            continue
        # A missing unit is a clue only. Two different explicit units conflict.
        if addr != place and not (
            (addr == base and place != base) or (place == base and _UNIT.sub("", addr) == base)
        ):
            continue
        reason = _relation(label, legal, place[:2])
        if reason:
            rank = (addr != place, reason != "exact", reason)
            found[ein] = min(found.get(ein, rank), rank)
    # Never pick one arbitrary legal identity in an overflowing tie.
    if len(found) > 12:
        return {}
    return {
        ein: reason + ("_missing_unit" if missing else "_site")
        for ein, (missing, _, reason) in sorted(found.items())
    }
