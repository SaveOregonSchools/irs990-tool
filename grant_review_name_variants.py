"""Narrow name alternatives for supervised review, never first-pass assignments."""
import re
from xml.etree import ElementTree as ET

from grant_evidence_keys import TYPE_WORDS, label_risk, name_key, relationship, valid_ein
from grant_evidence_verify import related_label
from grant_pilot_evidence import MAX_SITE, _shared_institution
from grant_review_footprint import _same
from grant_shared_address_review import _dba, equal, titles

_DBA = re.compile(r"\b(?:DBA|D\s*/\s*B\s*/\s*A|DOING BUSINESS AS)\b[\s:.-]+", re.I)
# Preserve word order, location, legal role and identifiers. Never accept
# arbitrary prefixes, initialisms, edit distance, or a subset of the words.
_WORDS = {
    "GOVT": "GOVERNMENT", "EDU": "EDUCATION", "SOC": "SOCIETY",
    "ASSOC": "ASSOCIATION", "INST": "INSTITUTE", "THEATRE": "THEATER",
    "MGMT": "MANAGEMENT", "DEV": "DEVELOPMENT", "TECH": "TECHNOLOGY",
    "DEVEL": "DEVELOPMENT", "ACAD": "ACADEMY", "FNDN": "FOUNDATION",
}
_ENDINGS = frozenset("""
    FOUNDATION ASSOCIATION INSTITUTE TELECOMMUNICATIONS SERVICES INTERNATIONAL
    CONSORTIUM COMMUNICATIONS RESEARCH PARTNERSHIP EDUCATION JUSTICE CENTER
    ADMINISTRATORS STUDIES PROGRAMS RIGHTS SOLUTIONS JOURNALISM TOMORROW
""".split())
_ARTICLES = {"THE", "OF", "FOR", "A"}


def variation(label, legal):
    """Compare normalized full titles. The caller must verify the same dated site."""
    if not label or not legal or label_risk(label) or label_risk(legal):
        return ""
    a, b = label.split(), legal.split()
    if min(len(a), len(b)) < 2 or min(len(label), len(legal)) < 14:
        return ""
    if re.findall(r"\d+", label) != re.findall(r"\d+", legal):
        return ""
    if relationship(label, legal) == "truncated" and b[-1] in _ENDINGS and len(label) >= 25:
        # Pluralizing a complete institutional role is not a cutoff.
        if b[-1] != a[-1] + "S" and a[-1] not in TYPE_WORDS:
            return "cut_final_word"
    if a == b:
        return ""
    if len(a) == len(b):
        diff = [(x, y) for x, y in zip(a, b) if x != y]
        if len(diff) == 1:
            x, y = diff[0]
            if _WORDS.get(x, x) == _WORDS.get(y, y):
                return "word_expansion"
            # One doubled or missing repeated letter in a long word. No
            # substitutions, phonetic guesses, geographic or role deletion.
            if min(len(x), len(y)) >= 7 and x.isalpha() and y.isalpha():
                long, short = sorted((x, y), key=len, reverse=True)
                if any(long[i] == long[i-1] and long[:i] + long[i+1:] == short
                       for i in range(1, len(long))):
                    return "repeated_letter"
    if abs(len(a)-len(b)) == 1 and min(len(a), len(b)) >= 3:
        long, short = sorted((a, b), key=len, reverse=True)
        if any(w in _ARTICLES and 0 < i < len(long)-1 and long[:i]+long[i+1:] == short
               for i, w in enumerate(long)):
            return "connecting_word"
    return ""


def _titles(root, header):
    """Read only the recipient's own header and direct Form 990 trade-name field."""
    raw = header["name"]
    parts = _DBA.split(raw)
    if len(parts) > 2:
        raise ValueError("multiple trade names")
    legal = name_key(parts[0])
    body, sha = _dba(root / header["path"])
    aliases = {name_key(z) for z in [*parts[1:], header.get("dba"), body] if z}
    if not legal or any(not x for x in aliases) or len({x.replace(" ", "") for x in aliases}) > 1:
        raise ValueError("conflicting filed names")
    return legal, sorted(aliases), sha


def match(root, item, header):
    """An alternative must join a complete dated recipient title to the same address."""
    if not header or not _same(item["place"], header.get("place", "")):
        return None
    payee = item["label"]
    if not payee or not header.get("path"):
        return None
    try:
        legal, aliases, sha = _titles(root, header)
    except (OSError, ValueError, ET.ParseError):
        return None
    main, alias = titles(payee)
    reason = ""
    if alias and len(alias.replace(" ", "")) >= 7 and any(equal(alias, x) for x in aliases):
        if not main or equal(main, legal):
            reason = "filed_dba"
    elif not main and aliases and equal(payee, legal) and not label_risk(payee):
        reason = "legal_before_dba"
    elif not main and " DBA " not in payee:
        reason = variation(payee, legal)
    if not reason:
        return None
    return dict(kind=reason, legal=legal, aliases=aliases, filing=header["filing"], sha256=sha)


def competing(evidence, root, item, owner, variants, dates, header):
    """Check co-located filers outside the shortlist under full legal and DBA names."""
    wanted = {item["label"]}
    for v in variants.values():
        wanted.add(v["legal"])
        wanted.update(v["aliases"])
    place = item["place"]
    places = {re.sub(r" (?:STE|NO) (\d+)$", r" " + unit + r" \1", place) for unit in ("STE", "NO")}
    seen = 0
    for site in sorted(places):
        rows = evidence.execute("""SELECT ein,kind,yr,ref,label FROM profile INDEXED BY profile_site
            WHERE place<>'' AND place=? AND ein<>?
            AND (kind='return' OR (kind='bmf_name' AND active=1)) LIMIT ?""",
            (site, owner, MAX_SITE+1)).fetchall()
        seen += len(rows)
        if seen > MAX_SITE:
            return "crowded_address"
        for eid, kind, year, ref, label in rows:
            if not eid or valid_ein(eid) != eid:
                return "unidentified_neighbor"
            names = {label}
            if kind == "return":
                if year not in dates:
                    continue
                other = header(eid, year)
                if not other:
                    return "unverified_neighbor"
                if other["filing"] != ref:
                    continue
                try:
                    legal, aliases, _ = _titles(root, other)
                except (OSError, ValueError, ET.ParseError):
                    return "unverified_neighbor"
                names.update([legal, *aliases])
            for left in wanted:
                for right in names:
                    if right and (equal(left, right) or variation(left, right)
                                  or related_label(left, right) or _shared_institution(left, right)):
                        return "shared_site_name_variant"
    return ""
