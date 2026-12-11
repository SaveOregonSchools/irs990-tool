"""Optional, fail-closed public donor wording for supervised grant review.

No recipient database or prior decisions are consulted. An omitted snippet
is not negative evidence, and a program beneficiary is not necessarily the payee.
"""

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import hashlib
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from grant_evidence_keys import TYPE_WORDS, name_key, valid_ein
from grant_review_intake import inspect_payments
from scan_xml_sources import resolve_relative_path


_MAX_GRANTS = 32
_MAX_FILINGS = 8
_MAX_XML = 8 * 1024 * 1024
_MAX_BYTES = 24 * 1024 * 1024
_MAX_SENTENCE = 200
_SECTIONS = {
    "RecipientTable": ("IRS990ScheduleI/RecipientTable", "PurposeOfGrantTxt", "CashGrantAmt", "USAddress"),
    "GrantOrContributionPdDurYrGrp": (
        "IRS990PF/SupplementaryInformationGrp/GrantOrContributionPdDurYrGrp",
        "GrantOrContributionPurposeTxt", "Amt", "RecipientUSAddress",
    ),
}
# Closed vocabulary rather than text redaction. Do not extend this with names
# from the case, donor, candidate list or filing. Unknown words drop a sentence.
_WORDS = TYPE_WORDS | set("""
A AN AND ARE AS AT BY FOR FROM IN INCLUDING INTO IS IT ITS OF ON OR OUR THAT THE
THEIR THIS THROUGH TO TOWARD UNDER WHICH WITH WAS WERE HAS HAVE BEEN BE NOT
ACTIVITIES ACTIVITY ADVANCEMENT ADMINISTRATION ADMINISTRATIVE ADMINISTERED ADVISORY
ADVISED AFFILIATED AGENCY AID AMERICAN AREA ARTS ASSIST ASSISTANCE BENEFIT
BENEFICIARY BENEFITS BOARD BRAIN BUILDING BUSINESS CAPITAL CARE CANCER CHARITABLE
CHARITY EDUCATIONAL EDUCATION ENGINEERING CLINICAL COLLABORATION COMMUNITY COMPACT
CONSERVATION CONSTRUCTION CONTRIBUTION CONTRIBUTIONS CORPORATE CORPORATION COSTS
COVER CULTURE DATA DEVELOPMENT DISCOVERY DONATION DONATIONS DONOR ENTITY
ENVIRONMENTAL ESTABLISHED EXEMPT EXPENSES FACILITY FAMILY FEDERAL FISCAL FORM
FUNCTIONS FUNDING FUNDS FUNDRAISING GENERAL GIFT GIFTS GLOBAL GOALS GOVERNMENT
GRANT GRANTS HEALTH HELP HIGHER HOUSING HUMAN HUMANITARIAN IMPACT IMPROVE INDEPENDENT
INITIATIVE INSTITUTION INSTITUTIONS INTERNATIONAL JOINT LABORATORY LEGAL LIBRARY
LOCAL MANAGED MANAGEMENT MEMBERS MEMBERSHIP MENTAL MISSION NATIONAL NATIONS
NON NONPROFIT OFFICE OPERATED OPERATING OPERATION OPERATIONAL OPERATIONS
ORGANIZATION ORGANIZATIONS OUTREACH PAID PART PARTNER PARTNERS PARTNERSHIP
PLANNING PORTION PRINCIPAL PRIVATE PROFIT PROGRAM PROGRAMS PROGRAMMATIC PROJECT
PROJECTS PROMOTE PROTECTION PROVIDE PROVIDED PROVIDES PROVIDING PUBLIC PURPOSE
PURPOSES RAISE RECEIVED RECIPIENT REGIONAL RELATED RENOVATION REPRESENTS
SCHOLARSHIP SCHOLARSHIPS SCIENCE SCIENCES SCIENTIFIC SERVICE SOCIAL SOLUTIONS SPONSOR
SPONSORED SPONSORSHIP STATE STUDENT STUDENTS SUPPORT SUPPORTED SUPPORTING SUPPORTS
TECHNOLOGY TOTAL TRAINING UN UNITED UNRESTRICTED USE WORK WORLD YOUTH
""".split())
_GENERIC = TYPE_WORDS | set("""
AND FOR THE WITH FROM INC LLC USA COMMUNITY NATIONAL INTERNATIONAL AMERICAN
PUBLIC STATE GENERAL PROGRAM ORGANIZATION PROJECT OFFICE LOCAL AREA
""".split())
_ROLE = re.compile(
    r"\b(?:GRANTS?|SUPPORT(?:S|ING|ED)?|BENEFICIAR(?:Y|IES)|FUNDING|MANAGED|"
    r"ADMINISTERED|SPONSOR(?:ED)?|OPERATED|PROVIDED|PAID|RECEIVED)\b", re.I)
_PROGRAM_REFERENCE = re.compile(
    r"(?:PART IV[\s,-]*)?ADDITIONAL SUPPLEMENTAL INFORMATION|"
    r"(?:FORM 990[\s,-]*)?PART III[\s,-]+(?:LINE )?4[A-D]?", re.I)


def _plain(text):
    """Keep whole short statements only. No numbers, paths, markup or contact data."""
    text = " ".join((text or "").split())
    if not 3 <= len(text) <= _MAX_SENTENCE or not re.fullmatch(r"[A-Za-z ,()&'-]+[.]?", text):
        return ""
    if any(token not in _WORDS for token in re.findall(r"[A-Z]+", text.upper())):
        return ""
    return text if re.search("[A-Za-z]", text) else ""


def _public_fields(data):
    for path in ("IRS990/ActivityOrMissionDesc", "IRS990/MissionDesc", "IRS990/Desc",
                 "IRS990/ProgramSrvcAccomplishmentGrp/Desc",
                 "IRS990/OtherProgramServicesGrp/Desc"):
        for field in data.findall(path)[:8]:
            if not len(field):
                yield field.text or ""
    for schedule in ("IRS990ScheduleI", "IRS990ScheduleO"):
        for group in data.findall(schedule + "/SupplementalInformationDetail")[:20]:
            ref = group.findtext("FormAndLineReferenceDesc", "").strip()
            explanation = group.find("ExplanationTxt")
            if _PROGRAM_REFERENCE.fullmatch(ref) and explanation is not None and not len(explanation):
                yield explanation.text or ""


def _sentences(data, label):
    parts = [word for word in label.split() if len(word) >= 4 and word not in _GENERIC]
    if not parts:
        return
    required = min(2, len(set(parts)))
    for field in _public_fields(data):
        if len(field) > 8000:
            continue
        for sentence in re.split(r"(?<=\.)\s+", field)[:30]:
            clean = _plain(sentence)
            if not clean or not _ROLE.search(clean):
                continue
            words = set(name_key(clean).split())
            if len(words.intersection(parts)) >= required:
                yield clean


def _same_amount(value, stored):
    return (value is None and stored is None) or (
        value is not None and stored is not None and Decimal(value) == Decimal(str(stored)))


def _match(node, row, label):
    section, purpose, cash, address = _SECTIONS[row["group"]]
    if (row["section"] != section or node.tag != row["group"]
            or any(node.find(t) is not None for t in ("RecipientEIN", "RecipientEin", "EIN"))):
        return False
    names = [node.findtext("RecipientBusinessName/BusinessNameLine"+n+"Txt", "").strip()
             for n in ("1", "2")]
    filed_address = [node.findtext(address+"/"+t, "").strip() for t in
                     ("AddressLine1Txt", "AddressLine2Txt", "CityNm", "StateAbbreviationCd", "ZIPCd")]
    return (names == [row["name1"] or "", row["name2"] or ""]
            and name_key(" ".join(names)) == label
            and filed_address == [v or "" for v in row["address"]]
            and _same_amount(node.findtext(cash), row["cash"])
            and _same_amount(node.findtext("NonCashAssistanceAmt"), row["noncash"])
            and node.findtext(purpose, "").strip() == (row["purpose"] or ""))


def _extract(xml_root, record, original):
    item, rows = record["input"], original["grants"]
    if (not 0 < len(rows) <= _MAX_GRANTS or item.get("noncanonical")
            or not 0 < len(item["label"]) <= 192
            or record.get("intake", {}).get("holds") or inspect_payments(item, original)["holds"]
            or sorted(original["ids"]) != sorted(item["ids"])
            or len(set(item["ids"])) != len(rows)
            or sum(Decimal(str(row[k] or 0)) for row in rows for k in ("cash", "noncash"))
            != Decimal(str(original["xml_amount"]))):
        return []
    by_filing = defaultdict(list)
    for row in rows:
        if (row["year"] not in item["years"] or row["group"] not in _SECTIONS
                or not valid_ein(row["donor"]) or row["place"] != item["place"]):
            return []
        by_filing[row["filing"]].append(row)
    if len(by_filing) > _MAX_FILINGS:
        return []
    remaining = _MAX_BYTES
    purposes, snippets = {}, {}
    for fid, grants in sorted(by_filing.items()):
        first = grants[0]
        path = resolve_relative_path(Path(xml_root), first["path"])
        if (path.stem != fid or path.suffix.lower() != ".xml"
                or any(g[k] != first[k] for g in grants for k in ("path", "xml_sha256", "year", "donor"))):
            return []
        with path.open("rb") as stream:
            raw = stream.read(min(_MAX_XML, remaining)+1)
        if (len(raw) > min(_MAX_XML, remaining) or hashlib.sha256(raw).hexdigest() != first["xml_sha256"]
                or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper()):
            return []
        remaining -= len(raw)
        root = ET.fromstring(raw)
        for node in root.iter():
            node.tag = node.tag.rsplit("}", 1)[-1]
        data = root.find("ReturnData")
        if (data is None or root.findtext("ReturnHeader/Filer/EIN") != first["donor"]
                or root.findtext("ReturnHeader/TaxYr") != str(first["year"])):
            return []
        paid = [n for n in data.iter() if n.tag in _SECTIONS or n.tag == "GrantsAndSimilarAmountsPaidGrp"]
        supported = {node for path, *_ in _SECTIONS.values() for node in data.findall(path)}
        for row in grants:
            ordinal = row["ordinal"]
            if not 1 <= ordinal <= len(paid):
                return []
            node = paid[ordinal-1]
            if node not in supported or not _match(node, row, item["label"]):
                return []
            purpose = _plain(node.findtext(_SECTIONS[row["group"]][1]))
            if purpose:
                purposes.setdefault(purpose.upper(), purpose)
        for sentence in _sentences(data, item["label"]):
            snippets.setdefault(name_key(sentence), sentence)
    # Keep evidence of actual grants ahead of broad mission statements.
    ranked = sorted(snippets.values(), key=lambda s: (
        not bool(re.search(r"\bGRANTS?\b", s, re.I)), not bool(re.search(
            r"\b(?:ADMINISTERED|MANAGED|OPERATED|SPONSORED)\b", s, re.I)), len(s), s))
    return list(purposes.values())[:2] + ranked[:3]


def context(xml_root, record, original):
    """Return at most five short verified excerpts, or no excerpts on a failed check."""
    try:
        return _extract(xml_root, record, original)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, InvalidOperation, ET.ParseError):
        return []
