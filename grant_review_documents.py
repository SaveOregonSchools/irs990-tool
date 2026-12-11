"""Read-only, bounded recipient-document checks for the blinded grant pilot.

No decision inputs. Only document_warning() is suitable for a model. Keep the
proofs and source pointers in the local audit. An omitted document is not a vote.
"""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from grant_evidence_keys import name_key, site, valid_ein

MAX_EINS = 8
MAX_YEARS = 3
MAX_GRANTS = 24
MAX_XML = 16 * 1024 * 1024
_FIELDS = ("receipts", "facilities", "programs", "aliases", "former_names", "historical_sites")
_FORMS = {"IRS990", "IRS990EZ", "IRS990PF"}
_FORMER = {"FormerName", "FormerNameTxt", "FormerBusinessName", "FormerBusinessNameTxt",
           "PreviousBusinessName", "PreviousName", "FormerOrganizationName"}
_GENERIC = set("AND THE OF FOR AT IN TO INC USA CENTER SERVICES FOUNDATION TRUST SCHOOL COLLEGE UNIVERSITY "
               "COMMUNITY HOSPITAL ASSOCIATION INSTITUTE ORGANIZATION FUND HEALTH INTERNATIONAL NATIONAL".split())
_YEAR_SQL = """SELECT c.filing_id,r.source_file,c.tax_year FROM canonical_by_ein_year c
 CROSS JOIN returns r ON r.filing_id=c.filing_id AND r.ein=c.ein AND r.tax_year=c.tax_year
 WHERE c.ein=? AND c.tax_year BETWEEN ? AND ? ORDER BY c.tax_year LIMIT 32"""
_GRANT_SQL = """SELECT g.filing_id,r.source_file,r.ein,r.tax_year,g.business_name_line1_txt,
 g.business_name_line2_txt,g.us_address_line1_txt,g.us_address_line2_txt,g.us_city_nm,
 g.us_state_abbreviation_cd,g.us_zip_cd,g.cash_grant_amt,g.non_cash_assistance_amt,g.recipient_ein
 FROM grants g CROSS JOIN returns r ON r.filing_id=g.filing_id
 CROSS JOIN canonical_by_ein_year c ON c.ein=r.ein AND c.tax_year=r.tax_year AND c.filing_id=r.filing_id
 WHERE g.id=?"""


def _load(root, filename, ein, year):
    path = Path(filename or "")
    path = (root / path).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Filing outside the XML root")
    with path.open("rb") as f:
        data = f.read(MAX_XML + 1)
    if len(data) > MAX_XML or b"<!DOCTYPE" in data.upper():
        raise ValueError("Unsupported filing size or DTD")
    doc = ET.fromstring(data)
    for node in doc.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    h = doc.find("ReturnHeader")
    if h is None or h.findtext("Filer/EIN") != ein or h.findtext("TaxYr") != str(year):
        raise ValueError("Unexpected filing identity")
    return doc


def _name(node):
    if node is None:
        return ""
    return " ".join(node.findtext(k, "") for k in ("BusinessNameLine1Txt", "BusinessNameLine2Txt")).strip() or (node.text or "").strip()


def _address(node):
    if node is None:
        return ""
    return site(*(node.findtext(k, "") for k in ("AddressLine1Txt", "AddressLine2Txt", "CityNm",
                                                "StateAbbreviationCd", "ZIPCd")))


def _match(target, other, *, near=False):
    if not target or not other:
        return ""
    if target == other:
        return "exact"
    if len(target) >= 8 and target.replace(" ", "") == other.replace(" ", ""):
        return "spacing"
    # Only the first word may gain/lose a single letter in an otherwise
    # identical long name. Reserved for dual-sided Schedule B checks.
    a, b = target.split(), other.split()
    if near and len(a) >= 4 and a[1:] == b[1:] and min(len(a[0]), len(b[0])) >= 4:
        short, long = sorted((a[0], b[0]), key=len)
        if len(short) + 1 == len(long) and any(long[:i] + long[i+1:] == short for i in range(len(long))):
            return "one_letter"
    return ""


def _facility_match(target, actual):
    if not target or not actual:
        return ""
    if target == actual:
        return "exact"
    # Only permit a missing terminal compass point on an otherwise identical
    # licensed hospital site. Never treat this as an exact address.
    if actual.rpartition(" ")[0] == target and actual.split()[-1] in {"N", "S", "E", "W", "NW", "NE", "SW", "SE"}:
        return "direction_omitted"
    return ""


def _units(label, legal):
    """Constrain academic unit searches to the matching parent, never an affiliate."""
    legal = re.sub(r"^TRUSTEES OF (?:THE )?", "", legal)
    if not {"UNIVERSITY", "COLLEGE", "INSTITUTE"}.intersection(legal.split()):
        return ()
    if set(legal.split()) & {"TRUST", "FOUNDATION", "FUND", "ALUMNI", "ASSOCIATION", "AUXILIARY"}:
        return ()
    roots = [legal]
    initials = "".join(w[0] for w in legal.split() if w not in {"OF", "THE", "AND", "FOR"})
    if len(initials) >= 3:
        roots.append(initials)
    if legal.endswith(" UNIVERSITY") and len(legal.split()) == 2:
        roots.append(legal.split()[0])
    for root in roots:
        if not label.startswith(root + " "):
            continue
        unit = label[len(root) + 1:]
        words = set(unit.split())
        if words & {"FOUNDATION", "FUND", "ALUMNI", "CHAPTER", "TRUST", "ASSOCIATION", "GUILD"}:
            return ()
        if not words & {"SCHOOL", "COLLEGE", "CENTER", "INSTITUTE", "DEPARTMENT", "DIVISION", "PROGRAM"}:
            return ()
        if not words - _GENERIC - {"DEPARTMENT", "DIVISION", "PROGRAM"}:
            return ()
        phrases = [unit]
        if unit.endswith(" SCHOOL"):
            phrases.append("SCHOOL OF " + unit.removesuffix(" SCHOOL"))
        return tuple(phrases)
    return ()


def _narrative(data):
    for form in data.findall("IRS990"):
        for group in form:
            if re.fullmatch(r"ProgSrvcAccomActy[0-9]*Grp", group.tag):
                yield group.findtext("Desc", "")
            elif group.tag in {"MissionDesc", "ActivityOrMissionDesc"}:
                yield group.text or ""
    for group in data.findall("IRS990ScheduleO/SupplementalInformationDetail"):
        if re.search(r"\bPART (?:III|3)\b", group.findtext("FormAndLineReferenceDesc", "").upper()):
            yield group.findtext("ExplanationTxt", "")


def _program(data, target, legal):
    phrases = _units(target, legal)
    if not phrases:
        return None
    for n, raw in enumerate(_narrative(data), 1):
        text = " " + name_key(raw) + " "
        if any(" " + phrase + " " in text for phrase in phrases):
            return n, "unit_named"
        # A discipline in a list of academic areas corroborates only the topic.
        # The model must not mistake this for a separately named legal unit.
        for phrase in phrases:
            subject = phrase.removeprefix("INSTITUTE FOR ")
            if (subject != phrase and len(subject) >= 8 and " " not in subject
                    and " " + subject + " " in text and " EDUCATION " in text):
                return n, "discipline_only"
    return None


def _amount(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and number > 0 else None
    except InvalidOperation:
        return None


def _donor_key(name):
    # Do not drop legal suffixes, expand acronyms or match people as businesses.
    return " ".join(re.findall(r"[A-Z0-9]+", name.upper().replace("&", " AND ")))


def _grant(main, root, gid, item, year, possible):
    row = main.execute(_GRANT_SQL, (gid,)).fetchone()
    if row is None:
        return None
    filing, file, donor, yr, first, second = row[:6]
    amount = _amount(row[11])
    target = item["label"]
    if (not amount or amount not in possible or yr != year or row[12] not in (None, 0, "")
            or row[13] or donor not in item["target_donors"] or filing not in item["filings"]
            or name_key(" ".join(filter(None, (first, second)))) != target
            or site(*row[6:11]) != item["place"]):
        return None
    doc = _load(root, file, donor, year)
    donor_name = _donor_key(_name(doc.find("ReturnHeader/Filer/BusinessName")))
    if not donor_name:
        return None
    matches = []
    for path, field, addr in (("IRS990PF/.//GrantOrContributionPdDurYrGrp", "Amt", "RecipientUSAddress"),
                              ("IRS990ScheduleI/RecipientTable", "CashGrantAmt", "USAddress")):
        for n, grant in enumerate(doc.findall("ReturnData/" + path), 1):
            if (_amount(grant.findtext(field)) == amount and not grant.findtext("RecipientEIN")
                    and not _amount(grant.findtext("NonCashAssistanceAmt"))
                    and name_key(_name(grant.find("RecipientBusinessName"))) == target
                    and _address(grant.find(addr)) == item["place"]):
                matches.append(n)
    if len(matches) == 1:
        return amount, donor_name, dict(grant_id=gid, grant_filing=filing, grant_ordinal=matches[0])
    return None


def _receipts(main, root, data, item, year, record, base, relation):
    if not relation or item.get("mismatch") or item.get("noncanonical"):
        return
    # Keep name and amount paired inside one contribution. No person names,
    # aggregate arithmetic or joining an amount from one row to another.
    pairs = defaultdict(list)
    for n, row in enumerate(data.findall("IRS990ScheduleB/ContributorInformationGrp"), 1):
        contributor = _donor_key(_name(row.find("ContributorBusinessName")))
        amount = _amount(row.findtext("TotalContributionsAmt"))
        if amount and contributor:
            pairs[(amount, contributor)].append(n)
    if not pairs:
        return
    if len(item["ids"]) > MAX_GRANTS:
        record["limited"] = True
    amounts = {a for a, _ in pairs}
    for gid in item["ids"][:MAX_GRANTS]:
        match = _grant(main, root, gid, item, year, amounts)
        if match:
            amount, contributor, refs = match
            hits = pairs.get((amount, contributor), ())
            if len(hits) == 1:
                record["receipts"].append(dict(**base, kind="schedule_b", ordinal=hits[0], **refs,
                    donor_name_exact=True, amount_exact=True, payee_match=relation, site_match=True))

def _inspect(main, root, doc, item, record, filing, year, *, include_receipts=True):
    data = doc.find("ReturnData")
    filer = doc.find("ReturnHeader/Filer")
    if data is None:
        raise ValueError("Missing return data")
    target, place = item["label"], item["place"]
    legal = name_key(_name(filer.find("BusinessName")))
    if not legal:
        raise ValueError("Missing filer business name")
    exact_site = bool(place and place == _address(filer.find("USAddress")))
    relation = _match(target, legal)
    base = dict(filing=filing, year=year)
    scopes = [filer] + [node for node in data if node.tag in _FORMS]
    # Some years put the DBA directly on the main form. Nested and schedule
    # names may belong to grantees or related organizations, never the filer.
    aliases = (x for scope in scopes for x in scope if x.tag in {"DoingBusinessAsNm", "DoingBusinessAsName"})
    for n, node in enumerate(aliases, 1):
        if _match(target, name_key(_name(node))):
            record["aliases"].append(dict(**base, kind="filed_dba", ordinal=n, site_match=exact_site))
            relation = relation or "filed_dba"
            break
    for n, node in enumerate((x for scope in scopes for x in scope if x.tag in _FORMER), 1):
        if _match(target, name_key(_name(node))):
            record["former_names"].append(dict(**base, kind="former_name", ordinal=n, site_match=exact_site))
            break
    if exact_site and relation:
        record["historical_sites"].append(dict(**base, kind="return_header", ordinal=1,
                                                payee_match=relation, site_match=True))
    if exact_site and include_receipts:
        _receipts(main, root, data, item, year, record, base, relation or _match(target, legal, near=True))
    for n, facility in enumerate(data.findall("IRS990ScheduleH/HospitalFacilitiesGrp"), 1):
        match = _match(target, name_key(_name(facility.find("BusinessName"))))
        location = _facility_match(place, _address(facility.find("USAddress")))
        if match and location and facility.findtext("LicensedHospitalInd") in ("X", "1", "true"):
            record["facilities"].append(dict(**base, kind="schedule_h", ordinal=n, payee_match=match,
                                              site_match=location == "exact", address_relation=location))
            break
    program = _program(data, target, legal)
    if program:
        n, kind = program
        record["programs"].append(dict(**base, kind=kind, ordinal=n, payee_match="parent_and_program",
                                        site_match=exact_site))
    record["checked"].append(filing)


def _priority(item, facts):
    """Prefer independent reports, matching roles, dated legal names and sites."""
    label = item["label"]
    names = [name_key(row.get("name")) for row in facts.get("returns", []) + facts.get("bmf", [])]
    exact = any(_match(label, name) for name in names)
    shared = max((len((set(label.split()) & set(name.split())) - _GENERIC) for name in names), default=0)
    unit = any(_units(label, name) for name in names)
    location = any(row.get("place") == item["place"] and item["place"]
                   for row in facts.get("returns", []) + facts.get("bmf", []))
    return (min(3, facts.get("donors", 0)), exact, unit, location, shared, bool(facts.get("returns")))


def _choose(rows, years):
    # Sample both ends of a multiyear group. A missing year is never replaced by a
    # return from an unrelated year. Prioritize the midpoint for a single slot.
    selected = {}
    by_year = {row[2]: row for row in rows if row[2] in years}
    if by_year:
        available = sorted(by_year)
        for yr in [available[0], available[-1], available[len(available)//2]]:
            selected[yr] = by_year[yr]
    return list(selected.values())[:MAX_YEARS], len(by_year) > MAX_YEARS


def build_documents(main, xml_root, audit, *, include_receipts=True):
    """Only indexed SELECTs; one parse per unique selected recipient filing.

    A bounded sample is intentionally incomplete. An absent proof is never
    negative evidence. The caller keeps these private records outside the prompt.
    """
    root = Path(xml_root).resolve(strict=True)
    result, jobs = {}, defaultdict(list)
    for key, packet in audit.items():
        item, facts = packet["input"], packet["facts"]["candidates"]
        years = sorted(set(item["years"]))
        group = result[key] = {}
        if not years or not item["label"]:
            continue
        donors = set(item["donors"])
        skip = set(item["filings"])
        ids = list(dict.fromkeys(e for e in item["eids"] if e not in donors and valid_ein(e) == e))
        ids.sort(key=lambda e: _priority(item, facts.get(e, {})), reverse=True)
        for ein in ids[:MAX_EINS]:
            record = group[ein] = dict(checked=[], limited=len(ids) > MAX_EINS, **{k: [] for k in _FIELDS})
            rows = list(main.execute(_YEAR_SQL, (ein, years[0], years[-1])))
            selected, limited = _choose([row for row in rows if row[0] not in skip], years)
            record["limited"] |= limited or len(rows) == 32
            for filing, filename, year in selected:
                jobs[(ein, year, filing, filename)].append((record, item))
    for (ein, year, filing, filename), tasks in jobs.items():
        try:
            doc = _load(root, filename, ein, year)
        except (OSError, ValueError, ET.ParseError):
            for record, _ in tasks:
                record["limited"] = True
            continue
        for record, item in tasks:
            try:
                _inspect(main, root, doc, item, record, filing, year, include_receipts=include_receipts)
            except (OSError, ValueError, ET.ParseError):
                record["limited"] = True
    return result


def document_warning(record, ein):
    """Fixed prose only. Do not serialize any proof, private contributor or XML field."""
    row = record.get(ein, {})
    messages = []
    if row.get("receipts"):
        messages.append("Both filings corroborate a payment and the payee name and site are consistent.")
    if row.get("facilities"):
        if any(v["site_match"] for v in row["facilities"]):
            messages.append("The filer lists a licensed hospital with this name and site.")
        else:
            messages.append("The licensed hospital name matches. Its address adds a compass direction.")
    if row.get("aliases"):
        messages.append("The filer reports this payee name as its DBA.")
    if row.get("former_names"):
        messages.append("The filer reports this payee name as a former name.")
    if row.get("historical_sites") and not row.get("receipts"):
        messages.append("A grant-year return pairs the payee name with this site.")
    if row.get("programs"):
        if any(v["kind"] == "unit_named" for v in row["programs"]):
            messages.append("The parent describes this academic unit. Its legal payee remains unproven.")
        else:
            messages.append("The parent describes the academic subject only. This does not identify a legal payee.")
    return " ".join(messages)
