"""Original-payee routing for the staging pipeline. No inferred identity or model inputs."""
import re

from grant_evidence_disclosures import decisive_category
from grant_evidence_keys import valid_ein
from grant_filed_payees import NO_NAME, PERSON_TAGS
from grant_recipient_triage import cues
from grant_review_intake import group_label
from release_bundle import require


# Deliberately exclude recipient_ein. A masked validation cannot read an answer here.
_SOURCE = """SELECT filing_id, filer_ein, filed_payee_source,
    trim(coalesce(recipient_person_nm,'')) <> '',
    trim(coalesce(foreign_country_cd,'')), trim(coalesce(foreign_address_line1_txt,'')) <> '',
    trim(coalesce(foreign_city_nm,'')) <> '', ircsection_desc
    ,trim(coalesce(foreign_province_or_state_nm,'')) <> '', trim(coalesce(foreign_postal_cd,'')) <> ''
    FROM grants WHERE id=?"""
_CHARITY = re.compile(r"^(?:PC\b|PUBLIC CHARIT|PRIVATE (?:OPERATING )?FOUNDATION|PF\b|POF\b|"
                      r"(?:IRC ?|SEC(?:TION)? ?)?501 *\(?C\)? *\(?[0-9])")
_PERSON = re.compile(r"^(?:I|IND|INDIVIDUALS?|PERSONS?|SINGLE INDIVIDUAL|"
                     r"I[ \-:]+INDIVIDUALS?|INDIVIDUAL RECIPIENT)\.?$")
_GOV = re.compile(r"^(?:GOV(?:T|[’']T|ERNMENT(?:AL)?)?|MUNICIPAL(?:ITY)?|"
                  r"(?:STATE|LOCAL|FEDERAL) (?:GOVERNMENT|AGENCY)|PUBLIC (?:SCHOOL|AGENCY))\b")
_COMPANY = re.compile(r"\b(?:FOR[- ]PROFIT|COMMERCIAL BUSINESS|LIMITED LIABILITY PARTNERSHIP)\b")
_SCHOOL = re.compile(r"\b(?:PUBLIC SCHOOLS?|SCHOOL DIST(?:RICT)?|BOARD OF EDUCATION|"
                     r"EDUCATIONAL SERVICE DISTRICT)\b")
_PRIVATE_ROLE = re.compile(r"\b(?:FOUNDATION|FDN|FRIENDS|ALUMNI|PTA|PTO|BOOSTERS|FUND|ASSOCIATION|PARENTS)\b")
_STATUS = ("RecipientFoundationStatusTxt", "RecipientFoundationStatusCd",
    "RecipientFoundationStatus", "IRCSectionCd", "IRCSectionDesc", "IRCSection",
           "IRCSectionTxt", "FoundationStatusOfRecipient", "FoundationStatusOfRecipientTxt")
_PRECEDENCE = (
    ("person", "individual", "individual_status_review"),
    ("aggregate", "aggregate", "statement_review"),
    ("foreign", "foreign", "foreign_recipient"),
    ("company", "business", "legal_form_review"),
    ("school", "public_school", "public_school_review"),
    ("public", "government", "government_status"),
    ("noncharitable", "unknown", "noncharitable_status"),
    ("nonprofit", "domestic_nonprofit_candidate", ""),
)


def _clean(value):
    return " ".join(str(value or "").upper().split())


def _values(fields, names):
    for name in names:
        raw = fields.get(name)
        for value in raw if isinstance(raw, (tuple, list)) else [raw]:
            if _clean(value):
                yield _clean(value)


def status_values(grant):
    return set(_values(grant.get("other_fields") or {}, _STATUS)) | set(
        _values(grant, ("irc", "ircsection_desc", *_STATUS)))


def _flags(grant, main):
    fields = grant.get("other_fields") or {}
    statuses = status_values(grant)
    flags = set()
    source = grant.get("filed_payee_source")
    if main is not None:
        r = main.execute(_SOURCE, (grant["id"],)).fetchone()
        require(r and (r[0], r[1]) == (grant["filing"], grant["donor"]), "Changed payment source")
        if r[2] in PERSON_TAGS or r[3]:
            flags.add("person")
        if r[2] == NO_NAME:
            flags.add("aggregate")
        if r[4] or r[5] or r[6] or r[8] or r[9]:
            flags.add("foreign")
        statuses.add(_clean(r[7]))
    if (source in PERSON_TAGS or grant.get("person") or grant.get("recipient_person_nm")
            or "named_person" in grant.get("flags", ())
            or any(_values(fields, PERSON_TAGS)) or any(_values(grant, PERSON_TAGS))
            or any(_PERSON.fullmatch(s) for s in statuses)):
        flags.add("person")
    foreign_tags = ("ForeignAddress", "RecipientForeignAddress", "ForeignAddressGrp",
                    "RecipientForeignAddressGrp", "ForeignCountryCd", "ForeignCountry")
    if any(_values(grant, ("foreign_country_cd", "foreign_address_line1_txt", "foreign_address_line2_txt",
                           "foreign_city_nm", "foreign_province_or_state_nm", "foreign_postal_cd",
                           *foreign_tags))) or any(_values(fields, foreign_tags)):
        flags.add("foreign")
    countries = [*_values(grant, ("country", "CountryCd")), *_values(fields, ("CountryCd",))]
    if any(x not in {"US", "USA", "UNITED STATES"} for x in countries):
        flags.add("foreign")
    first, second = _clean(grant.get("name1")), _clean(grant.get("name2"))
    label = " ".join(filter(None, (first, second)))
    tags = cues({"grants": [grant]})
    if (source == NO_NAME or not label or decisive_category(label, grant.get("donor_name") or "")
            or group_label(label) or group_label(first) or
            "statement_review" in tags or "pooled_or_statement_payee" in grant.get("flags", ())):
        flags.add("aggregate")
    if "individual_status_review" in tags:
        flags.add("person")
    if ("legal_form_review" in tags or any(_COMPANY.search(s) and "NOT FOR" not in s
                                          and "NOT-FOR" not in s for s in [label, *statuses])):
        flags.add("company")
    if any(s in {"NC", "NONCHARITABLE", "NON-CHARITABLE", "NON EXEMPT", "NON-EXEMPT"} for s in statuses):
        flags.add("noncharitable")
    if "government_status" in tags or any(_GOV.match(s) or re.match(r"^170 *\(C\) *\(1\)", s)
                                           for s in statuses):
        flags.add("public")
    if not _PRIVATE_ROLE.search(label):
        if _SCHOOL.search(label):
            flags.add("school")
        elif "agency_wording" in tags and not any(_CHARITY.match(s) for s in statuses):
            flags.add("public")
    if any(_CHARITY.match(s) for s in statuses):
        flags.add("nonprofit")
    if "intermediary_review" in tags:
        flags.add("intermediary")
    return flags


def classify(original, main=None):
    """Categorize the whole group conservatively, retaining conflicting row cues locally."""
    require(original["grants"], "Empty payment group")
    flags = set()
    reported = []
    for row in original["grants"]:
        flags.update(_flags(row, main))
        if _clean(row.get("reported")):
            reported.append(valid_ein(row["reported"]))
    if "named_person" in original.get("flags", ()):
        flags.add("person")
    if "pooled_or_statement_payee" in original.get("flags", ()):
        flags.add("aggregate")
    category, hold = next(((cat, reason) for flag, cat, reason in _PRECEDENCE if flag in flags),
                          ("unknown", ""))
    if not hold and "intermediary" in flags:
        hold = "intermediary_review"
    if reported:
        flags.add("reported")
        if not all(reported):
            flags.add("invalid_identifier")
        if len(set(reported)) != 1 or len(reported) != len(original["grants"]):
            flags.add("mixed_identifier")
    return dict(category=category, signals=sorted(flags), hold=hold)
