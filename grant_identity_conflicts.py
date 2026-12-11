"""Resolve a disagreement between two known recipient EINs using dated primary filing evidence."""

import re
from itertools import chain
from functools import lru_cache

COMPARISONS = "grant_filed_identity_comparison"
HOLD = "filed_identity_conflict"
REPORTED = "filed_identity_reported"
CORRECTED = "filed_identity_corrected"
SCHEDULE_REPORTED = "filed_schedule_reported"
SCHEDULE_CORRECTED = "filed_schedule_corrected"
DOCUMENTED_REPORTED = "reported_ein_corroborated_filing"
CHECK_DONOR = "check_filed_donor_identity"
DONOR_PENDING = "reported_ein_needs_filed_donor"
SCHOOL_PARENT = "filed_school_parent_confirmed"
UNIVERSITY_SUPPORT = "filed_university_foundation_support"
NAMED_PAYEE = "filed_payee_schedule_and_address"
OTHER_NAMED = "filed_counterparty_identified"
FILED_METHODS_SQL = """('filed_identity_reported','filed_identity_corrected','filed_schedule_reported',
    'filed_schedule_corrected','reported_ein_filed_name_and_address','reported_ein_corroborated_filing',
    'reported_ein_needs_filed_donor','filed_school_parent_confirmed','filed_university_foundation_support',
    'filed_payee_schedule_and_address','filed_counterparty_identified')"""


def grant_subsection(value):
    text = str(value or "").strip().upper()
    matches = {int(n) for n in re.findall(r"(?:\b501[\s(.-]*C|^\(\s*C)[() .-]*([1-9]\d?)\b", text)}
    if text == "3":
        matches.add(3)
    return matches.pop() if len(matches) == 1 else None


@lru_cache(maxsize=65536)
def evidence_name(name):
    for prefix in ("BOARD OF TRUSTEES OF THE ", "BOARD OF TRUSTEES OF ", "TRUSTEES OF THE ", "TRUSTEES OF "):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def filed_short_name(profile, label):
    name = evidence_name(profile.name_norm)
    if name == label:
        return True
    if name != profile.name_norm and profile.city and name == label + " IN THE CITY OF " + profile.city:
        return True
    # A foundation may use its short name and restate the distinctive name of its parent.
    if label.endswith(" FOUNDATION") and name.startswith(label + " OF "):
        parent = set(name[len(label + " OF "):].split())
        distinguishing = set(label.split()[:-1]) - {"THE", "COMMUNITY", "NATIONAL", "GENERAL", "UNITED"}
        return bool(parent & distinguishing)
    return False


@lru_cache(maxsize=65536)
def payment_street(address):
    # A trailing attention line describes delivery. Suite numbers still distinguish affiliates.
    address = re.split(r"\s+(?:C O|CARE OF|ATTN|TAX DEPT)\s+|\s+TAX DEPT$", address, maxsplit=1)[0]
    equivalents = {"FIRST":"1ST", "SECOND":"2ND", "THIRD":"3RD", "FOURTH":"4TH", "FIFTH":"5TH",
                   "NORTH":"N", "SOUTH":"S", "EAST":"E", "WEST":"W"}
    return " ".join(equivalents.get(word, word) for word in address.split())


def statutory_address(profile, label, address):
    """A statute-named trustee can file from a mail stop inside the grant's street address."""
    if evidence_name(profile.name_norm) == profile.name_norm or not filed_short_name(profile, evidence_name(label)):
        return False
    street = payment_street(address)
    official = payment_street(profile.address_norm)
    # Keep the premises and any stated unit. A following internal mailbox can expand an otherwise complete street.
    return bool(street and re.search(r"\b(?:ST|AVE|BLVD|RD|DR|LN|WAY|PL|CT)$", street)
                and official.startswith(street + " ") and re.search(r"\b(?:MC\s*\d+|MAIL CODE|HAB)\b", official[len(street):]))


def dated_evidence(profiles, year, name, address, city, state, zipcode):
    recent = [p for p in profiles if p.tax_year is not None and 0 <= year-p.tax_year <= 5]
    legal = evidence_name(name)
    same_address = [p for p in recent if address and zipcode and p.zip5 == zipcode
                    and (payment_street(p.address_norm) == payment_street(address) or statutory_address(p,name,address))
                    and (not state or not p.state or state == p.state) and (not city or not p.city or city == p.city)]
    exact = [p for p in same_address if legal and evidence_name(p.name_norm) == legal]
    related = []
    for p in same_address:
        filed = evidence_name(p.name_norm)
        if not filed or not legal:
            continue
        if (legal.startswith(filed + " SCHOOL OF ") or legal.startswith(filed + " DEPARTMENT OF ")
                or filed == legal + " FOUNDATION"):
            related.append(p)
    dates = [p.tax_year for p in recent if p.subsection is not None]
    latest = max(dates) if dates else None
    classes = {p.subsection for p in recent if p.tax_year == latest and p.subsection is not None}
    def pick(pool):
        return max(pool, key=lambda p: (p.tax_year, p.filing_id, p.name_norm), default=None)
    return pick(exact), pick(related), (classes.pop() if len(classes)==1 else None)


def university_support(profiles, rivals, row, name, address, city, state, zipcode):
    from resolve_grant_recipients import normalize_name
    if "UNIVERSITY" not in name.split() or "grantor_name" not in row.keys():
        return None
    if normalize_name(row["grantor_name"]) != name + " FOUNDATION":
        return None
    if normalize_name(row["purpose_of_grant_txt"]) not in ("SUPPORT FOR " + name, "SUPPORT FOR THE " + name):
        return None
    # Keep the civic street and house number. Only the office within a university building may differ.
    road = re.match(r"^(\d+ [A-Z0-9 ]+?\b(?:ST|AVE|BLVD|RD|DR|LN|WAY|PL|CT)) \d+\b", payment_street(address))
    if not road or not rivals or any(evidence_name(p.name_norm) == name or
            (p.zip5 == zipcode and (payment_street(p.address_norm) == road[1] or
                                    payment_street(p.address_norm).startswith(road[1] + " "))) for p in rivals):
        return None
    matches = [p for p in profiles if evidence_name(p.name_norm) == name and p.name_norm != name
               and (p.city, p.state, p.zip5) == (city, state, zipcode)
               and payment_street(p.address_norm).startswith(road[1] + " ")
               and re.search(r"\b(?:MC\s*\d+|MAIL CODE|HAB)\b", payment_street(p.address_norm))]
    return max(matches, key=lambda p:(p.tax_year,p.filing_id), default=None)


def choose(index, reported, alternate, row, name, address, city, state, zipcode):
    year = row["filed_tax_year"] if "filed_tax_year" in row.keys() else row["tax_year"]
    purpose = str(row["purpose_of_grant_txt"] or "").upper()
    if not year or not name or re.search(r"\bFISCAL(?:LY)? (?:SPONSOR\w*|AGENT|INTERMEDIARY)\b",purpose):
        return None, HOLD
    given = grant_subsection(row["ircsection_desc"]) if "ircsection_desc" in row.keys() else None
    old, related, old_class = dated_evidence(index.filed_by_ein.get(reported,()),year,name,address,city,state,zipcode)
    proposed, _, new_class = dated_evidence(index.filed_by_ein.get(alternate,()),year,name,address,city,state,zipcode)
    donor = str(row["grantor_ein"] or "")
    if donor in (reported, alternate):
        return None, HOLD
    for other in index.by_name.get(name, ()):
        if (other.ein not in (reported, alternate) and other.tax_year is not None and 0 <= year-other.tax_year <= 5
                and address and zipcode and other.zip5 == zipcode and payment_street(other.address_norm) == payment_street(address)
                and (not given or not other.subsection or other.subsection == given)):
            return None, HOLD
    actual = {ein: [p for p in index.filed_by_ein.get(ein, ()) if p.tax_year is not None and 0 <= year-p.tax_year <= 5]
              for ein in (reported,alternate)}
    if "filing_id" in row.keys():
        declared = index.disclosure_names(row["filing_id"])
        named = {ein for ein, names in declared.items() if name in names}
        for target, rival, tax, method in ((reported, alternate, old_class, SCHEDULE_REPORTED),
                                           (alternate, reported, new_class, SCHEDULE_CORRECTED)):
            if named != {target} or not declared.get(rival) or (given and tax and given != tax):
                continue
            own = [p for p in index.filed_by_ein.get(target,()) if p.tax_year is not None
                   and 0 <= year-p.tax_year <= 5 and evidence_name(p.name_norm) == evidence_name(name)]
            other_names = {p.name_norm for p in index.filed_by_ein.get(rival,()) if p.tax_year is not None and 0 <= year-p.tax_year <= 5}
            if own and other_names.intersection(declared[rival]):
                return max(own,key=lambda p:(p.tax_year,p.filing_id)), method
        if given and old_class == given and new_class and new_class != given:
            parents = [p for p in actual[reported] if (p.city,p.state,p.zip5)==(city,state,zipcode) and zipcode
                       and {ein for ein, labels in declared.items() if p.name_norm in labels} == {reported}
                       and name.startswith(p.name_norm + " SCHOOL OF ")]
            if parents and not any(p.name_norm == name for p in actual[alternate]):
                return max(parents, key=lambda p:(p.tax_year,p.filing_id)), SCHOOL_PARENT
        for choice, target, rival, tax in ((old, reported, alternate, old_class), (proposed, alternate, reported, new_class)):
            if not choice or not actual[rival] or (given and tax and given != tax):
                continue
            competing_names = {evidence_name(p.name_norm) for p in actual[rival]}
            if evidence_name(name) in competing_names:
                continue
            # A schedule naming only the proposed replacement cannot override a different EIN on the payment.
            if target == reported and named == {reported}:
                return choice, NAMED_PAYEE
            # The donor identifies the competing EIN elsewhere under its own different name.
            other_labels = declared.get(rival, set())
            if (not named and any(p.name_norm in other_labels for p in actual[rival])
                    and not any(p.zip5 == zipcode and payment_street(p.address_norm) == payment_street(address) for p in actual[rival])):
                return choice, OTHER_NAMED
    if (old or related) and given and old_class == given and new_class and new_class != given:
        return old or related, REPORTED
    if proposed and given and new_class == given and old_class and old_class != given:
        return proposed, CORRECTED
    # A shared office or the same registered name under a second EIN needs independent proof.
    competing_profiles = actual[alternate]
    overlapping = any(evidence_name(p.name_norm) == evidence_name(name)
                      or (zipcode and p.zip5 == zipcode and address and payment_street(p.address_norm) == payment_street(address))
                      for p in competing_profiles)
    if old and competing_profiles and not proposed and not overlapping and (not given or not old_class or old_class == given):
        return old, REPORTED
    if (not given or not old_class or old_class == given) and city and state and zipcode:
        university = university_support(actual[reported], competing_profiles, row, name, address, city, state, zipcode)
        if university and not any(p.ein not in (reported,alternate) and p.tax_year is not None and 0 <= year-p.tax_year <= 5
                                  for p in index.by_name_zip.get((name,zipcode), ())):
            return university, UNIVERSITY_SUPPORT
    return None, HOLD


def read_comparisons(conn):
    known = {}
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name=?", (COMPARISONS,)).fetchone():
        for row in conn.execute(f"SELECT reported,name,street,city,state,zip5,alternate FROM main.{COMPARISONS}"):
            known.setdefault(tuple(row[:6]), set()).add(row[6])
    return known


def choose_competing(index, reported, candidate, row, name, address, city, state, zipcode):
    previous = index.comparisons.get((reported, name, address, city, state, zipcode), ())
    if reported not in index.by_ein and not previous:
        return None
    if not previous and (not candidate or candidate.ein == reported):
        return None
    rivals = set(previous)
    if candidate and candidate.ein != reported:
        # A nationwide name fallback can surface an institution at another address years after this grant.
        # A competing local identity or a previously documented dispute merits review.
        new_ein = candidate.ein
        year = row["filed_tax_year"] if "filed_tax_year" in row.keys() else row["tax_year"]
        local = chain(index.by_name_zip.get((name, zipcode), ()), index.by_name_city_state.get((name, city, state), ()),
                      index.by_addr_zip.get((address, zipcode), ()), index.by_addr_city_state.get((address, city, state), ()))
        named_without_location = not (address or zipcode or city or state) and candidate.name_norm == name
        if named_without_location or any(p.ein == new_ein and (not p.tax_year or not year or p.tax_year <= year)
                                         for p in local):
            rivals.add(new_ein)
    if not rivals:
        return None
    if reported not in index.by_ein or any(ein not in index.by_ein for ein in rivals):
        # A removed filing can eliminate a lookup hit without settling the documented disagreement.
        return None, HOLD, rivals
    choices = [choose(index, reported, alternate, row, name, address, city, state, zipcode) for alternate in sorted(rivals)]
    first, method = choices[0]
    if not first or any(not item or item.ein != first.ein for item, _ in choices):
        return None, HOLD, rivals
    return first, method, rivals


def known_filed_recipient(index, reported, row, name, address, city, state, zipcode):
    """Recheck an unresolved reported EIN against its own contemporary return at the payment address."""
    if not (name and address and city and state and zipcode) or str(row["grantor_ein"] or "") == reported:
        return None
    if re.search(r"\bFISCAL(?:LY)? (?:SPONSOR\w*|AGENT|INTERMEDIARY)\b", str(row["purpose_of_grant_txt"] or "").upper()):
        return None
    year = row["filed_tax_year"] if "filed_tax_year" in row.keys() else row["tax_year"]
    if not year:
        return None
    given = grant_subsection(row["ircsection_desc"]) if "ircsection_desc" in row.keys() else None
    def supports(p):
        return (p.tax_year is not None and 0 <= year-p.tax_year <= 5 and p.city==city and p.state==state and p.zip5==zipcode
                and filed_short_name(p, name) and (payment_street(p.address_norm)==payment_street(address) or statutory_address(p,name,address)))
    own = [p for p in index.filed_by_ein.get(reported,()) if supports(p)]
    if not own or (given and any(p.subsection and p.subsection!=given for p in own)):
        return None
    others = chain(index.by_name_zip.get((name,zipcode),()),index.by_addr_zip.get((address,zipcode),()))
    if any(p.ein!=reported and supports(p) for p in others):
        return None
    return max(own,key=lambda p:(p.tax_year,p.filing_id,p.name_norm))


@lru_cache(maxsize=32768)
def annotated_legal_name(official, dba):
    """Read the principal's name from an explicit annotation on its own return."""
    from resolve_grant_recipients import normalize_name
    former = re.fullmatch(r"(.+?)\s+\(\s*(?:FKA|F/K/A|FORMERLY KNOWN AS)\s+[^()]+\)\s*", official, re.I)
    if former:
        return normalize_name(former[1])
    alias = re.fullmatch(r"(.+?)\s+(?:DBA|D/B/A|DOING BUSINESS AS)\s+(.+)", official, re.I)
    if alias and dba and normalize_name(alias[2]) == normalize_name(dba):
        return normalize_name(alias[1])
    return ""


def corroborating_street(filed, paid):
    filed, paid = payment_street(filed), payment_street(paid)
    def without_unit_marker(street):
        return re.sub(r"\s+(?:STE|SUITE|NO|UNIT)\s+([A-Z0-9-]+)$", r" \1", street)
    if filed == paid or without_unit_marker(filed) == without_unit_marker(paid):
        return True
    if re.fullmatch(r"\d+\s+.+", paid) and filed.startswith(paid + " "):
        return filed[len(paid)+1:] in {"ST", "DR", "RD", "AVE", "BLVD", "LN", "CT", "WAY", "PL"}
    # Historical address fields sometimes truncate HALL to HAL at the very end.
    building = re.fullmatch(r"([A-Z]{5,}) HALL", paid)
    return bool(building and re.search(r"\b" + building[1] + r" HAL(?:L)?$", filed))


def corroborated_reported_recipient(index, reported, row, name, address, city, state, zipcode, *, rivals=None):
    """A separately named payee or an explicit DBA annotation can substantiate a shorter grant label."""
    year = row["filed_tax_year"] if "filed_tax_year" in row.keys() else row["tax_year"]
    if not all((year, name, address, city, state, zipcode)) or len(name.split()) < 2 or row["grantor_ein"] == reported:
        return None, False
    if re.search(r"\bFISCAL(?:LY)? (?:SPONSOR\w*|AGENT|INTERMEDIARY)\b", str(row["purpose_of_grant_txt"] or "").upper()):
        return None, False
    given = grant_subsection(row["ircsection_desc"]) if "ircsection_desc" in row.keys() else None
    def plausible(p):
        return (p.tax_year is not None and 0 <= year-p.tax_year <= 5 and
                (p.city, p.state, p.zip5) == (city, state, zipcode) and corroborating_street(p.address_norm, address) and
                (annotated_legal_name(p.org_name, p.dba_name) == name or p.name_norm == name or p.name_norm.startswith(name + " OF ")))
    own = [p for p in index.filed_by_ein.get(reported, ()) if plausible(p)]
    if not own or (given and any(p.subsection and p.subsection != given for p in own)):
        return None, False
    accepted_labels = {name, name + " OF " + city}
    if len(city.split()) > 1 and any(p.name_norm.startswith(name + " OF " + city) for p in own):
        accepted_labels.add(name + " OF " + "".join(word[0] for word in city.split()))
    declared = index.disclosure_names(row["filing_id"]) if "filing_id" in row.keys() else {}
    payees = {ein for ein, labels in declared.items() if labels & accepted_labels}
    if payees and payees != {reported}:
        if rivals is not None:
            rivals.update(payees - {reported})
        return None, False
    supported = []
    for p in own:
        nearby = chain(index.by_addr_zip.get((p.address_norm, zipcode), ()), index.by_addr_zip.get((address, zipcode), ()))
        occupants = [q for q in nearby if q.ein != reported
                     and q.tax_year is not None and 0 <= year-q.tax_year <= 5]
        others = {q.ein for q in chain(occupants, index.by_name_zip.get((name, zipcode), ()))
                  if q.ein != reported and plausible(q)}
        if others:
            if rivals is not None:
                rivals.update(others)
            return None, False
        if payees == {reported} or (not occupants and given and p.subsection == given
                                   and annotated_legal_name(p.org_name, p.dba_name) == name):
            supported.append(p)
    choice = max(supported, key=lambda p:(p.tax_year, p.filing_id, p.name_norm), default=None)
    return choice, choice is None and not payees
