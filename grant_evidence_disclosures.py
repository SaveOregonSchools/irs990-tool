"""Identify grant schedules and aggregate descriptions that resemble self-payments."""

import json
import re

PRIVACY = re.compile(
    r"^(?:UNDER (?:THE )?HEALTH INSURANCE PORTABILITY|(?:HIPAA|HIPPA) "
    r"(?:REGULATIONS|PRIVACY|RESTRICTIONS|PREVENTS|PROHIBITS|RULES)\b)"
)
COLLECTIVE = re.compile(
    r"^(?:VARIOUS |MULTIPLE )(?:(?:NON ?PROFIT|PARTNER|MEMBER|CHARITABLE|LOCAL) )*"
    r"(?:FOOD ?SHELVES|FOOD ?BANKS|AGENCIES|RECIPIENTS|BENEFICIARIES|"
    r"ORGANIZATIONS|INDIVIDUALS|CHARITIES|GRANTEES|SCHOOLS|CHURCHES|VOLUNTEER FIRE DEPARTMENTS)\b"
)
# Some charities are legally named with a number, e.g. 40 Schools and
# 1000 Churches. Require an explicitly counted class of recipients or a
# corroborating description. Do not treat every numbered plural as a group.
COUNTED = re.compile(
    r"\d+ (?:INDIVIDUALS|RECIPIENTS|BENEFICIARIES|GRANTEES|"
    r"(?:(?:LOCAL|CHARITABLE|NON ?PROFIT) )*ORGANIZATIONS|NON ?PROFIT AGENCIES (?:THAT FEED HUNGRY PEOPLE|RECEIVING AID))"
)
ATTACHMENT = re.compile(
    r"^(?:(?:PLEASE )?SEE (?:THE )?(?:ATTACHED|ATTACHMENT|EXHIBIT|STATEMENT|"
    r"SCHEDULE|GRANT LIST(?:ING)?|SUPPLEMENT|LIST OF|APPENDIX)\b|"
    r"(?:ATTACHED|OTHER) (?:GRANTS|DISTRIBUTIONS|DISBURSEMENTS|RECIPIENTS|SCHEDULE)\b|"
    r"PAID BY FISCAL AGENT$)"
)
TOTAL = re.compile(r"^(.+) (?:19|20)\d{2} (?:GRANTS|CONTRIBUTIONS|DISTRIBUTIONS)$")
# These are program headings in this filer's attached grant lists. Other
# organizations can use the very same words as a name.
PROGRAMS = {"MATCHING EDUCATION GIFTS": "NATIONWIDE FOUNDATION",
            "LEADERSHIP AND VOLUNTEER GRANTS": "NATIONWIDE FOUNDATION"}
_PREFIXES = ("SEE ", "PLEASE ", "ATTACHED ", "OTHER ", "PAID ", "VARIOUS ", "MULTIPLE ",
             "UNDER ", "HIPAA ", "HIPPA ")
_GROUP_SUFFIX = re.compile(
    r"(?: APPROVED BY THE BOARD| C O THE ORGANIZATION| AND NEED| THAT FEED HUNGRY PEOPLE|"
    r" IN (?:THE )?[A-Z ]+ COUNTY(?: SCHOOL SYSTEM)?)?"
)
_DOCUMENT = re.compile(
    r"(?:(?:PLEASE )?SEE (?:THE )?(?:ATTACHED (?:DOCUMENTATION|FOOTNOTES?)|GRANT LIST(?:ING)? ATTACHED)|"
    r"(?:OTHER|ATTACHED) (?:GRANTS|DISTRIBUTIONS|DISBURSEMENTS|RECIPIENTS|SCHEDULE)"
    r"(?: UNDER [0-9 ]+ PER (?:DONATION|GRANT|RECIPIENT))?|PAID BY FISCAL AGENT)"
)
_NOTICE = re.compile(
    r"(?:UNDER (?:THE )?HEALTH INSURANCE PORTABILITY(?: AND (?:ACCOUNT|ACCOUNTABILITY)(?: ACT(?: OF \d{4})?)?)?|"
    r"(?:HIPAA|HIPPA) (?:PRIVACY(?: RULES?)?|REGULATIONS|RESTRICTIONS|RULES))"
)


def donor_heading(raw):
    return raw in PROGRAMS or (raw.endswith((" GRANTS", " CONTRIBUTIONS", " DISTRIBUTIONS"))
                               and TOTAL.fullmatch(raw) is not None)


def _heading_category(text, donor_name):
    from grant_evidence_keys import name_key

    if text in PROGRAMS and PROGRAMS[text] == name_key(donor_name):
        return "schedule_reference"
    annual = TOTAL.fullmatch(text)
    if annual and name_key(annual[1]) and name_key(annual[1]) == name_key(donor_name):
        return "annual_grant_list"
    return ""


def decisive_category(raw, donor_name=""):
    """Only suppress complete, anonymous descriptions. The audit below also flags partial phrases."""
    if donor_name and donor_heading(raw):
        return _heading_category(raw, donor_name)
    if not raw.startswith(_PREFIXES) and not raw[:1].isdecimal():
        return ""
    text = " ".join(re.findall(r"[A-Z0-9]+", raw))
    if _NOTICE.fullmatch(text):
        return "privacy_notice"
    group = COLLECTIVE.match(text)
    if COUNTED.fullmatch(text) or (group and _GROUP_SUFFIX.fullmatch(text[group.end():])):
        return "multiple_recipients"
    if _DOCUMENT.fullmatch(text):
        return "schedule_reference"
    return ""


def category(label, donor_name=""):
    from grant_evidence_keys import name_key

    text = name_key(label)
    if PRIVACY.match(text):
        return "privacy_notice"
    if COLLECTIVE.match(text) or COUNTED.fullmatch(text):
        return "multiple_recipients"
    if ATTACHMENT.match(text):
        return "schedule_reference"
    return _heading_category(text, donor_name)


def self_notices(db):
    flagged = {}
    for gid, filing, label, donor_name in db.execute(
        """SELECT p.id,p.filing,p.label,p.live_name FROM risk r JOIN payment p USING(id)
           WHERE r.reason='self_link' AND p.reported=''"""
    ):
        reason = category(label, donor_name)
        if reason:
            flagged[gid] = (filing, reason)
    return flagged


def proofs(cache, flagged):
    for gid, (filing, reason) in flagged.items():
        fact = cache.execute("SELECT facts FROM xml_checks WHERE filing=?", (filing,)).fetchone()
        record = json.loads(fact[0]) if fact else {}
        ordinal, raw = record.get("payments", {}).get(str(gid), [None, None])
        yield gid, reason, filing, ordinal, raw, record.get("sha256")
