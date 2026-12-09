"""Identify grant schedules and aggregate descriptions that resemble self-payments."""

import json
import re

from grant_evidence_keys import name_key

PRIVACY = re.compile(
    r"^(?:UNDER (?:THE )?HEALTH INSURANCE PORTABILITY|(?:HIPAA|HIPPA) "
    r"(?:REGULATIONS|PRIVACY|RESTRICTIONS|PREVENTS|PROHIBITS|RULES)\b)"
)
COLLECTIVE = re.compile(
    r"^(?:VARIOUS |MULTIPLE |\d+ )(?:(?:NON ?PROFIT|PARTNER|MEMBER|CHARITABLE|LOCAL) )*"
    r"(?:FOOD ?SHELVES|FOOD ?BANKS|AGENCIES|RECIPIENTS|BENEFICIARIES|"
    r"ORGANIZATIONS|INDIVIDUALS|CHARITIES|GRANTEES|SCHOOLS|CHURCHES)\b"
)
ATTACHMENT = re.compile(
    r"^(?:(?:PLEASE )?SEE (?:THE )?(?:ATTACHED|ATTACHMENT|EXHIBIT|STATEMENT|"
    r"SCHEDULE|GRANT LIST(?:ING)?|SUPPLEMENT|LIST OF|APPENDIX)\b|"
    r"(?:ATTACHED|OTHER) (?:GRANTS|DISTRIBUTIONS|DISBURSEMENTS|RECIPIENTS|SCHEDULE)\b|"
    r"PAID BY FISCAL AGENT$)"
)
TOTAL = re.compile(r"^(.+) (?:19|20)\d{2} (?:GRANTS|CONTRIBUTIONS|DISTRIBUTIONS)$")


def category(label, donor_name=""):
    text = name_key(label)
    if PRIVACY.match(text):
        return "privacy_notice"
    if COLLECTIVE.match(text):
        return "multiple_recipients"
    if ATTACHMENT.match(text):
        return "schedule_reference"
    annual = TOTAL.match(text)
    if annual and name_key(annual[1]) == name_key(donor_name):
        return "annual_grant_list"
    return ""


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
