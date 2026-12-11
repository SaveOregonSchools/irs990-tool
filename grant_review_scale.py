"""Bounded tax-year comparisons for source review only. No recipient decisions.

Only fixed warnings leave this module. A fiscal year, grant recognition and
contribution classification can differ, so a warning is not a rejection and
missing, unreadable or out-of-budget documents are never affirmative evidence.
"""
from collections import Counter, defaultdict
from decimal import Decimal
import hashlib
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from grant_evidence_keys import name_key, valid_ein
from grant_review_documents import _address, _name, _priority


REVENUE = "Same-year grants exceed reported revenue. Fiscal periods or recognition timing may differ."
CONTRIBUTIONS = "Same-year grants exceed reported contributions. Timing or classification may differ."
AFFILIATE = "Candidate lists the named payee at this site as a related organization with another EIN."
OFFICE = "Donor funds an externally managed office. Candidate describes a signatory forum. Verify legal roles."
_MAX_GRANTS, _MAX_FILINGS, _MAX_YEARS, _MAX_EINS = 256, 16, 5, 10
_MAX_FILE, _MAX_BYTES = 16 * 1024**2, 64 * 1024**2
_RETURN = """
    SELECT c.filing_id,r.source_file FROM canonical_by_ein_year c
    CROSS JOIN returns r ON r.filing_id=c.filing_id AND r.ein=c.ein AND r.tax_year=c.tax_year
    WHERE c.ein=? AND c.tax_year=?
"""
_PAYMENT = "SELECT filing_id FROM grants WHERE id=?"
_PAID = {"RecipientTable", "GrantOrContributionPdDurYrGrp", "GrantsAndSimilarAmountsPaidGrp"}
_FIELDS = {
    "IRS990": ("CYTotalRevenueAmt", "CYContributionsGrantsAmt"),
    "IRS990EZ": ("TotalRevenueAmt", "ContributionsGiftsGrantsEtcAmt"),
    "IRS990PF": ("AnalysisOfRevenueAndExpenses/TotalRevAndExpnssAmt",
                 "AnalysisOfRevenueAndExpenses/ContriRcvdRevAndExpnssAmt"),
}
_ERRORS = (ValueError, OSError, ET.ParseError, LookupError)


class _Reader:
    def __init__(self, main, root):
        self.main = main
        self.root = Path(root).resolve(strict=True)
        self.remaining = _MAX_BYTES

    def read(self, ein, year, excluded=(), expected=None):
        row = self.main.execute(_RETURN, (ein, year)).fetchone()
        if not row or not row[1] or row[0] in excluded:
            raise ValueError("No eligible filing")
        filing, filename = row
        path = (self.root / filename).resolve(strict=True)
        if (not path.is_relative_to(self.root) or path.suffix.lower() != ".xml"
                or path.stem != filing or expected and filing != expected["filing"]):
            raise ValueError("Unexpected source")
        limit = min(_MAX_FILE, self.remaining)
        if path.stat().st_size > limit:
            raise ValueError("Reading limit")
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        self.remaining -= len(raw)
        if len(raw) > limit or b"<!DOCTYPE" in raw.upper() or b"\0" in raw:
            raise ValueError("Unsupported XML")
        if expected and hashlib.sha256(raw).hexdigest() != expected["xml_sha256"]:
            raise ValueError("Stale payment audit")
        doc = ET.fromstring(raw)
        for node in doc.iter():
            node.tag = node.tag.rsplit("}", 1)[-1]
        header = doc.find("ReturnHeader")
        if (header is None or header.findtext("Filer/EIN") != ein
                or header.findtext("TaxYr") != str(year) or doc.find("ReturnData") is None):
            raise ValueError("Mismatched year or filer")
        return doc


def _money(raw):
    if raw is None:
        return None
    text = str(raw).strip()
    if not re.fullmatch(r"-?[0-9]{1,20}(?:\.[0-9]{1,2})?", text):
        raise ValueError("Bad amount")
    return Decimal(text)


def _field(node, path):
    values = node.findall(path)
    return _money(values[0].text) if len(values) == 1 else None


def _managed_office(data, label):
    # Require both the manager's initials and the full office name to bind
    # a grant narrative to this payee. A mention of an office is insufficient.
    for node in data.findall("IRS990ScheduleI/SupplementalInformationDetail/ExplanationTxt"):
        text = " ".join((node.text or "").upper().replace("'", "").split())
        for match in re.finditer(r"\bMANAGED BY (?:AN? |THE )?([A-Z ]{4,60}) ENTITY "
                                 r"\(([A-Z ]{6,64}) OFFICE\)", text):
            manager, office = match.groups()
            initials = "".join(word[0] for word in manager.split())
            if (len(initials) >= 2 and label in (initials + " " + office, manager + " " + office)
                    and re.search(r"\bPROVIDED GRANTS? TO COVER (?:A PORTION OF )?(?:THE )?"
                                  r"OPERATING EXPENSES OF (?:THE )?" + office + r" OFFICE\b", text)):
                return office
    return ""


def _annual(reader, item, original):
    rows = original["grants"]
    if (not original["verified"] or not rows or len(rows) > _MAX_GRANTS
            or Counter(item["ids"]) != Counter(r["id"] for r in rows)
            or len(set(item["ids"])) != len(rows)
            or len({(r["filing"], r["ordinal"]) for r in rows}) != len(rows)):
        return {}
    groups, amounts = defaultdict(list), Counter()
    for r in rows:
        if (not r["verified"] or r["filing"] != r["canonical"] or r["filing"] not in item["filings"]
                or r["donor"] not in item["target_donors"] or r["year"] not in item["years"]
                or not valid_ein(r["donor"]) or valid_ein(r.get("reported")) or type(r["ordinal"]) is not int
                or r["ordinal"] < 1 or r["group"] not in _PAID):
            return {}
        cash, other = _money(r["cash"]), _money(r["noncash"])
        if (cash is None and other is None) or min(cash or 0, other or 0) < 0:
            return {}
        amounts[r["year"]] += (cash or 0) + (other or 0)
        groups[r["year"], r["filing"]].append(r)
    if sum(amounts.values()) != _money(original["xml_amount"]) or original["amount"] != original["xml_amount"]:
        return {}
    # Never add a partial year. Recheck canonical donor IDs, source hashes,
    # paid-row ordinals and amounts before comparing any selected annual sum.
    result, remaining = {}, _MAX_FILINGS
    for year, total in amounts.most_common(_MAX_YEARS):
        files = [group for (yr, _), group in groups.items() if yr == year]
        if total <= 0 or len(files) > remaining:
            continue
        remaining -= len(files)
        roles = set()
        try:
            for group in files:
                first = group[0]
                data = reader.read(first["donor"], year, expected=first).find("ReturnData")
                paid = [node for node in data.iter() if node.tag in _PAID]
                for r in group:
                    linked = reader.main.execute(_PAYMENT, (r["id"],)).fetchone()
                    node = paid[r["ordinal"] - 1]
                    if (not linked or linked[0] != r["filing"] or first["donor"] != r["donor"]
                            or first["xml_sha256"] != r["xml_sha256"] or node.tag != r["group"]
                            or node.findtext("RecipientEIN")
                            or name_key(_name(node.find("RecipientBusinessName"))) != item["label"]
                            or _address(node.find("USAddress" if node.tag == "RecipientTable"
                                                 else "RecipientUSAddress")) != item["place"]
                            or _field(node, "CashGrantAmt" if node.tag == "RecipientTable" else "Amt")
                            != _money(r["cash"])
                            or _field(node, "NonCashAssistanceAmt") != _money(r["noncash"])):
                        raise ValueError("Inconsistent original")
                    if name_key(node.findtext("PurposeOfGrantTxt")) == "OPERATING SUPPORT":
                        roles.add(_managed_office(data, item["label"]))
        except _ERRORS:
            continue
        result[year] = total, roles - {""}
    return result


def _warnings(doc, item, ein, amount, offices):
    data = doc.find("ReturnData")
    forms = [form for form in data if form.tag in _FIELDS]
    if len(forms) != 1:
        return set()
    form, = forms
    warnings = set()
    for field, warning in zip(_FIELDS[form.tag], (REVENUE, CONTRIBUTIONS)):
        value = _field(form, field)
        if value is not None and amount > value:
            warnings.add(warning)
    for related in data.findall("IRS990ScheduleR/IdRelatedTaxExemptOrgGrp"):
        # This Schedule R group uses DisregardedEntityName even for a distinct
        # tax-exempt affiliate. Do not use the actual disregarded-entity list.
        owner = valid_ein(related.findtext("EIN"))
        if (owner and owner != ein and owner not in item["donors"]
                and name_key(_name(related.find("DisregardedEntityName"))) == item["label"]
                and _address(related.find("USAddress")) == item["place"]):
            warnings.add(AFFILIATE)
    if offices:
        legal = name_key(_name(doc.find("ReturnHeader/Filer/BusinessName")))
        mission = name_key(form.findtext("ActivityOrMissionDesc"))
        if (any(legal.startswith(office + " NETWORK ") for office in offices)
                and mission.startswith(legal + " IS A FORUM ")
                and " SIGNATORY " in mission and " BASED " in mission):
            warnings.add(OFFICE)
    return warnings


def context(main, xml_root, record, original):
    """Only public, fixed warnings keyed by candidate EIN. Never change the queue."""
    item = record["input"]
    if (not item.get("label") or not item.get("place") or item.get("mismatch")
            or item.get("noncanonical") or not item.get("target_donors")):
        return {}
    try:
        reader = _Reader(main, xml_root)
        annual = _annual(reader, item, original)
    except _ERRORS:
        return {}
    if not annual:
        return {}
    skip = set(item["donors"]) | set(item["target_donors"])
    candidates = record["facts"]["candidates"]
    eligible = [e for e in dict.fromkeys(item["eids"])
                if e and valid_ein(e) == e and e not in skip and e in candidates]
    eligible.sort(key=lambda e: _priority(item, candidates[e]), reverse=True)
    result = {}
    for ein in eligible[:_MAX_EINS]:
        found = set()
        for year, (amount, offices) in annual.items():
            try:
                doc = reader.read(ein, year, excluded=item["filings"])
                found.update(_warnings(doc, item, ein, amount, offices))
            except _ERRORS:
                continue
        if found:
            result[ein] = sorted(found)
    return result
