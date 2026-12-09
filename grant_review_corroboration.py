"""Reconcile same-site donor evidence with canonical Schedule I payment rows.

The retained data are private source pointers. Only fixed descriptions, counts and
years are passed to a reviewer. Missing evidence cannot establish a negative.
"""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from grant_evidence_keys import name_key, relationship, valid_ein, site
from grant_review_documents import _address, _name
from grant_review_lookups import _public
from grant_review_retrieval import _relation

_SITE = """SELECT w.id,w.ein,w.donor,w.label,w.yr,p.filing,p.name1,p.name2
FROM witness w INDEXED BY witness_site CROSS JOIN payment p ON p.id=w.id
WHERE w.place<>'' AND w.place=? AND p.donor=w.donor AND p.yr=w.yr
AND p.reported=w.ein LIMIT 385"""
_PROOF = """SELECT r.source_file, g.cash_grant_amt,g.non_cash_assistance_amt,
 g.business_name_line1_txt,g.business_name_line2_txt,
 g.us_address_line1_txt,g.us_address_line2_txt,g.us_city_nm,g.us_state_abbreviation_cd,g.us_zip_cd
 FROM grants g CROSS JOIN returns r ON r.filing_id=g.filing_id
 CROSS JOIN canonical_by_ein_year c ON c.filing_id=r.filing_id AND c.ein=r.ein AND c.tax_year=r.tax_year
 WHERE g.id=? AND g.filing_id=? AND g.recipient_ein=? AND g.filer_ein=r.ein AND r.ein=? AND r.tax_year=?"""
_LIMIT = 16 * 1024 * 1024
_COMPOUND = re.compile(r"\b(?:CHAPTER|AUXILIARY|ENDOWMENT|FOUNDATION|HOSPITAL|FUND|TRUSTEES|NETWORK|ALUMNI)\b")
_KINDS = {
    "exact": "used the reported name",
    "expanded": "used a fuller name consistent with this short or truncated label",
    "short": "used a shorter form of the name",
    "variant": "used a spelling or abbreviation variant",
    "locality": "included the matching city in the name",
    "alias": "reported both this label and the legal organization name in one payee line",
    "agency": "used a variant of the full reported organization or agency name",
    "legal": "used the candidate legal name at this delivery site",
}


def _compare(label, other, legal, place):
    if not _public(other, place) or not label:
        return ""
    if label == other:
        return "exact"
    city = place.split("|")[1]
    if other == label + " " + city or label == other + " " + city:
        return "locality"
    if _relation(label, other, place[:2]):
        return "variant"
    # A combined alias is a donor assertion, never a filed DBA.
    packed = other.replace(" ", "")
    if len(label) >= 6:
        for title in legal:
            if len(title) < 10 or title == label:
                continue
            for suffix in ("", " DBA ", " INC DBA "):
                if packed in ((title + suffix + label).replace(" ", ""),
                              (label + suffix + title).replace(" ", "")):
                    return "alias"
    if other in legal and len(label) >= 16 and len(label.split()) >= 3:
        if (other.startswith(label) and len(label.split()[-1]) >= 4
                and not re.search(r"\d", other[len(label):])):
            # Adding a different legal role is not just spelling out a short name.
            if re.search(r"\b(?:FOUNDATION|TRUST|FRIENDS|CHURCH|PARISH|CHAPTER|FUND|AUXILIARY|"
                         r"ASSOCIATION|AFFILIATE|ALUMNI|SOCIETY|AT)\b", other[len(label):]):
                return ""
            return "expanded"
    if (len(other) >= 10 and label.endswith(" BY " + other)
            and label in legal and not _COMPOUND.search(label[:-len(other)])):
        return "short"
    if other in legal and (label in legal or label.replace(" ", "") == other.replace(" ", "")):
        return "legal"
    return ""


def _amount(v):
    if v is None or not str(v).strip():
        return None
    q = Decimal(str(v).strip())
    if not q.is_finite():
        raise ValueError("Invalid grant amount")
    return q


def _xml(root, filename, row, expected):
    from grant_review_large import _matching_row, verify_large

    path = (root / filename).resolve(strict=True)
    if root not in path.parents or path.stem != row["filing"] or path.suffix.lower() != ".xml":
        return None
    if path.stat().st_size > 1024 * 1024:
        return verify_large(path, root, row, expected, _amount)
    with path.open("rb") as f:
        raw = f.read(_LIMIT + 1)
    if len(raw) > _LIMIT or b"\0" in raw or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        return None
    doc = ET.fromstring(raw)
    for node in doc.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    if (doc.tag != "Return" or len(doc.findall("ReturnHeader")) != 1
            or len(doc.findall("ReturnHeader/Filer")) != 1 or len(doc.findall("ReturnData")) != 1
            or len(doc.findall("ReturnHeader/Filer/EIN")) != 1 or len(doc.findall("ReturnHeader/TaxYr")) != 1
            or len(doc.findall("ReturnData/IRS990ScheduleI")) != 1
            or doc.findtext("ReturnHeader/Filer/EIN") != row["donor"]
            or doc.findtext("ReturnHeader/TaxYr") != str(row["year"])):
        return None
    matches = []
    for ordinal, node in enumerate(doc.findall("ReturnData/IRS990ScheduleI/RecipientTable"), 1):
        if _matching_row(node, row, expected, _amount):
            matches.append(ordinal)
    if len(matches) != 1:
        return None
    return dict(row, ordinal=matches[0], path=path.relative_to(root).as_posix(),
                sha256=sha256(raw).hexdigest())


_NO_AMOUNT = object()


def verify(main, root, row):
    """Only verified positive payments can supply corroboration."""
    result = _verify_claim(main, root, row, check_empty=False)
    return None if result is _NO_AMOUNT else result


def _verify_claim(main, root, row, *, check_empty):
    data = main.execute(_PROOF, (row["id"], row["filing"], row["ein"], row["donor"], row["year"])).fetchall()
    if len(data) != 1:
        return None
    filename, cash, noncash, first, second, *addr = data[0]
    if (not filename or name_key(" ".join((first or "", second or ""))) != row["label"]
            or site(*addr) != row["place"]):
        return None
    try:
        amounts = (_amount(cash), _amount(noncash))
        if check_empty and cash is None and noncash is None:
            # Some Schedule I entries only describe a supported organization.
            # Confirm the exact canonical XML row before treating it as neutral.
            return _NO_AMOUNT if _xml(root, filename, row, amounts) else None
        # Reversals or mixed-sign adjustments cannot establish a positive payment.
        if (any(v is not None and v < 0 for v in amounts)
                or not any(v is not None and v > 0 for v in amounts)):
            return None
        return _xml(root, filename, row, amounts)
    except (ET.ParseError, OSError, ValueError, InvalidOperation, OverflowError):
        return None


def candidates(db, record, additions):
    item = record["input"]
    label, place = item["label"], item["place"]
    if (item["noncanonical"] or item["mismatch"] or item.get("quarantined_count")
            or not item["years"] or not item["target_donors"] or not item["filings"]
            or not _public(label, place)):
        return {}, False
    sites = [place]
    # Only expand a full street token and retain all numbers, unit and locality.
    parts = place.split("|")
    if re.search(r"\bWM\b", parts[2]):
        sites.append("|".join(parts[:2] + [re.sub(r"\bWM\b", "WILLIAM", parts[2])]))
    rows = [(loc, row) for loc in sites for row in db.execute(_SITE, (loc,))]
    if len(rows) > 384:
        return {}, True
    extra = {(k, r["id"]) for k, values in additions.items() for r in values}
    blocked = set(item["donors"]) | set(item["target_donors"])
    excluded = set(item["ids"]) | set(item["excluded_ids"])
    by_ein = defaultdict(list)
    for loc, (gid, ein, donor, other, yr, fid, first, second) in rows:
        if (gid in excluded or not fid or fid in item["filings"] or not yr or donor in blocked
                or ein in blocked or not valid_ein(ein) or valid_ein(donor) != donor or not donor
                or donor == ein or valid_ein(ein) != ein or not _public(other, place)
                or name_key(" ".join((first or "", second or ""))) != other
                or min(abs(yr-y) for y in item["years"]) > 3):
            continue
        entry = record["facts"]["candidates"].get(ein, {})
        legal = {name_key(z["name"]) for z in entry.get("returns", []) + entry.get("bmf", [])
                 if z["kind"] in ("bmf_name", "returns_org_name")}
        kind = _compare(label, other, legal, place)
        if not kind and (ein, gid) in extra:
            kind = "agency"
        if not kind:
            continue
        by_ein[ein].append(dict(id=gid, ein=ein, donor=donor, label=other, filing=fid,
                                year=yr, place=loc, kind=kind, street_variant=loc != place))
    return dict(by_ein), False


def collect(evidence, main, root, record, additions):
    """At most 18 payment checks. Contested or incomplete coverage is a warning."""
    raw, limit = candidates(evidence, record, additions)
    item = record["input"]
    answers = {}
    attempts = 0
    root = Path(root).resolve()
    for ein, rows in sorted(raw.items(), key=lambda pair: (-len({z["donor"] for z in pair[1]}), pair[0])):
        donors, seen = set(), set()
        by_year = sorted(rows, key=lambda x: (x["kind"] != "alias", x["kind"] == "legal",
                                             min(abs(x["year"]-y) for y in item["years"]), -x["year"], x["id"]))
        # Include early and late claims as well as strong aliases. Repeated
        # years from one donor still count as only one independent source.
        if len(item["years"]) > 1 and by_year:
            anchors = [min(by_year, key=lambda r: abs(r["year"] - target))
                       for target in (min(item["years"]), max(item["years"]))]
            by_year = anchors + [r for r in by_year if r not in anchors]
        for row in by_year:
            if len(donors) >= 4:
                break
            if row["donor"] in donors or row["filing"] in seen:
                continue
            if attempts >= 18:
                limit = True
                break
            attempts += 1
            verified = verify(main, root, row)
            if verified:
                answers.setdefault(ein, []).append(verified)
                donors.add(row["donor"])
                seen.add(row["filing"])
    return dict(verified=answers, crowded=limit, attempts=attempts, competing=len(raw) > 1,
                unverified=sorted(set(raw) - set(answers)))


def collect_dated(evidence, main, root, record, owner):
    """Check all relevant claims for deterministic proof, independently of model sampling.

    The indexed site limit and three-year rival screen in candidates still apply.
    Each canonical donor return can support multiple target years. Keep one row
    per donor and reporting year, then let dated_proof count each donor once in
    each target year's window. Never substitute a good row for a failed check.
    """
    raw, crowded = candidates(evidence, record, {})
    competing = bool(set(raw) - {owner})
    if crowded or competing:
        return dict(verified={}, crowded=crowded, attempts=0, competing=competing,
                    unverified=sorted(raw))

    item = record["input"]
    years = {y + offset for y in item["years"] for offset in (-1, 0, 1)}
    root = Path(root).resolve()
    checked = {}
    attempts = 0
    for row in raw.get(owner, ()):
        if row["year"] not in years:
            continue
        attempts += 1
        proof = _verify_claim(main, root, row, check_empty=True)
        if proof is _NO_AMOUNT:
            continue
        if not proof:
            return dict(verified={}, crowded=False, attempts=attempts, competing=False,
                        unverified=[owner])
        # A variant from the same return must not displace an exact match.
        exact = (proof["place"] == item["place"]
                 and relationship(item["label"], proof["label"]) in {"exact", "spacing"})
        key = proof["donor"], proof["year"]
        priority = (not exact, proof["id"])
        if key not in checked or priority < checked[key][0]:
            checked[key] = priority, proof
    answers = {owner: [checked[k][1] for k in sorted(checked)]} if checked else {}
    return dict(verified=answers, crowded=False, attempts=attempts, competing=False, unverified=[])


def messages(proof, candidates):
    """Model sees fixed evidence descriptions without source identifiers or raw XML."""
    labels = {c["ein"]: c["id"] for c in candidates}
    if proof["crowded"]:
        yield "Site review reached a search limit. Do not assume uniqueness."
    if proof["competing"] or set(proof["verified"]) - set(labels):
        yield "Other donor evidence includes competing identities. Check legal roles."
    for ein, rows in proof["verified"].items():
        if ein not in labels:
            continue
        kinds = sorted({_KINDS[row["kind"]] for row in rows})
        years = ", ".join(map(str, sorted({row["year"] for row in rows})))
        count = len({row["donor"] for row in rows})
        site_label = ("a spelling variant or exact site" if any(r.get("street_variant") for r in rows)
                      else "this exact site")
        yield (f"{labels[ein]}: original filings of {count} other grantmaker(s) at {site_label} "
               f"({years}) " + " and ".join(kinds) + ". These are reports, not a legal registration.")
