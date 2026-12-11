"""Hold ambiguous filed payees for a different evidence search in supervised staging.

A name is a triage clue. It never confers tax status, supplies an EIN or replaces
an original disclosure. Keep the grant in the population even if no EIN exists.
"""
import re

from grant_reported_ein import valid_ein

_LLC = re.compile(r"\b(?:P?L[. ]*L[. ]*[CP]|LIMITED LIABILITY (?:COMPANY|PARTNERSHIP))\b")
_PERSON = re.compile(r"^(?:I(?: -)? )?(?:INDIVIDUALS?|PERSONS?|INDIVIDUAL RECIPIENT)$|^(?:I|IND)\.?$")
_PUBLIC = re.compile(r"^(?:GOV(?:T|[’']T|ERNMENT(?:AL)?)?|PUBLIC AGENCY|"
                     r"(?:STATE|LOCAL|FEDERAL) GOVERNMENT)\b|^170 *\(C\) *\(1\)")
_AGENCY = re.compile(r"^(?:CITY|COUNTY|TOWN|STATE|VILLAGE|BOROUGH) OF \S|"
                     r"\b(?:PUBLIC SCHOOLS|SCHOOL DISTRICT|BOARD OF EDUCATION)\b")
_ATTACHMENT = re.compile(r"^(?:(?:PLEASE )?SEE (?:THE )?)?(?:GRANTS? |RECIPIENTS? )?"
                         r"(?:ATTACHMENTS?|ATTACMENT|ADDENDUM|EXHIBIT)"
                         r"(?: [A-Z]?\d+| [A-Z])?$")
_INSTITUTION = re.compile(r"\b(?:FOUNDATION|FDN|FRIENDS|PTA|PTO|BOOSTERS|ALUMNI|FUND|ASSOCIATION)\b")


def _clean(text):
    return " ".join((text or "").upper().split())


def cues(original):
    """Keep overlapping signals for audit. Do not classify people from name shape."""
    found = set()
    for grant in original["grants"]:
        first = _clean(grant.get("name1"))
        second = _clean(grant.get("name2"))
        name = " ".join(filter(None, [first, second]))
        extra = grant.get("other_fields", {})
        statuses = [_clean(grant.get("irc"))]
        for key in ("RecipientFoundationStatusTxt", "RecipientFoundationStatusCd"):
            values = extra.get(key) or []
            statuses.extend(_clean(v) for v in ([values] if isinstance(values, str) else values))
        if valid_ein(grant.get("reported")):
            found.add("preserve_source")
        if any(_PERSON.search(v) for v in statuses) or grant.get("person"):
            found.add("individual_status_review")
        if _LLC.search(name):
            found.add("legal_form_review")
        if any(_PUBLIC.search(v) for v in statuses):
            found.add("government_status")
        if _AGENCY.search(name) and not _INSTITUTION.search(name):
            found.add("agency_wording")
        if _ATTACHMENT.fullmatch(first) or _ATTACHMENT.fullmatch(name) or name.endswith("-VARIOUS"):
            found.add("statement_review")
        if re.search(r"\bVIA\b", name):
            found.add("intermediary_review")
    return sorted(found)


def hold(original):
    """Cautious routing for a nonprofit-only search. An agency name alone is ambiguous."""
    signals = cues(original)
    return next((s for s in ("preserve_source", "individual_status_review", "statement_review",
                             "legal_form_review", "intermediary_review", "government_status")
                 if s in signals), "")


def check_recipient(original, legal):
    """A related fundraising entity cannot substitute for a named public recipient."""
    flags = cues(original)
    if "agency_wording" in flags and _INSTITUTION.search(_clean(legal)):
        return "different_public_role"
    return hold(original)
