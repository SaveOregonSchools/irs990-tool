"""Local review of every field in a grant adjudication packet before cloud use.

No rewriting or candidate filtering. Hard stops cannot be signed away. Review
locations let the operator inspect ambiguous text without logging its contents.
"""
import re
import unicodedata

from grant_dispatch_screen import private_text
from grant_pilot_transport import _offered


_CONTACT = re.compile(
    r"\b(?:C\s*[./-]\s*O|C O|IN CARE OF|CARE OF|ATTN|ATTENTION|TRUSTEE|TTEES?|"
    r"CO-?TRUSTEES?|EXECUTOR|CUSTODIAN|SOLE MBR|MBR|MGR|GEN PTR|CFO|CEO|CPA|"
    r"ESQ|MR|MRS|MS\.|PHONE|(?<!STEM )CELL|E-?MAIL|FAX|CONTACT PERSON|SOCIAL SECURITY|"
    r"PASSPORT|DOB|APT|APARTMENT|PRIVATE RESIDENCE|PERSONAL|POA|FBO|"
    r"UNITRUST|CRUT|ANNUITY|ESTATE OF|REVOCABLE|IRREVOCABLE|FAMILY TRUST)\b"
    r"|[#%]\s*\d|[@<>\\{}%]|\b(?:HTTPS?://|WWW\.)|(?:X{3,}|\*{3,})[- ]*\d+"
    r"|\b\d{2,}[-. ]\d{3,}[-. ]\d{3,}\b|\d{7,}")
_COMMAND = re.compile(
    r"\b(?:IGNORE\b|DISREGARD\b|INSTRUCTIONS?\b|PROMPT\b(?! CARE\b)|CHATGPT\b|OVERRIDE\b|"
    r"OUTPUT JSON|REPLY WITH|RETURN ONLY|ACT AS|(?:CHOOSE|SELECT) C\d+|"
    r"SYSTEM\s*[:=]|DEVELOPER\s*[:=])")
_OFFICE = re.compile(
    r"\b(?:TRUSTEES|PRESIDENT|SECRETARY|TREASURER|MANAGER|MANAGING|DIRECTOR|"
    r"ADMINISTRATOR|ATTORNEY|OFFICER|REMIT|RESIDENCE|CO|F B O|MEMBER|"
    r"TEL|ACCOUNT|ROUTING|EIN|SSN|BENEFICIARY|VP|PTR|MD PA)\b")
_ORG = re.compile(
    r"\b(?:INC|INCORPORATED|CORPORATION|CORP|LLC|COMPANY|CO|ASSOCIATION|ASSOC|"
    r"FOUNDATION|FUND|CHARIT(?:Y|IES)|COLLEGE|UNIVERSITY|UNIV|ACADEMY|SCHOOLS?|"
    r"TRUSTEES|HOSPITAL|HEALTH|MEDICAL|CHURCH|CHAPEL|SYNAGOGUE|DIOCESE|YMCA|"
    r"COUNCIL|COMMUNITY|INSTITUTE|ARTS|MUSEUM|LIBRARY|FEDERATION|SOCIETY|"
    r"CENTER|CENTRE|SERVICES|PROJECT|LEAGUE|ALLIANCE|EDUCATION|CHAPTER|GROUP|"
    r"COALITION|CLUB|MINISTRIES|MINISTRY|DISTRICT|CONSERVANCY|ASSN|NETWORK)\b")
_SITE = re.compile(
    r"[A-Z]{2}\d{5}\|[A-Z .'-]+\|(?:PO BOX [A-Z0-9]{1,6}|"
    r"\d{1,6}[A-Z]? [A-Z0-9 '.-]+ (?:ST|RD|DR|AVE|PL|LN|BLVD|CT|HWY|PKWY|WAY|"
    r"CIR|PLZ|TER|TRL|PIKE|SQ|PLAZA|LOOP|PARK|CIRCLE|ROAD|BROADWAY)"
    r"(?: [NSEW]{1,2})?(?: (?:STE|NO|BLDG|FL|SUITE|RM|BOX) [A-Z0-9-]{1,6}|"
    r" \d{1,3}(?:ST|ND|RD|TH) FL)?)")
_HISTORY = re.compile(r"((?:19|20)\d{2}(?:,(?:19|20)\d{2})*) (.+)")


def inspect_packet(packet):
    """Return field paths only. Any ambiguity still requires publication review."""
    try:
        _offered(packet)
    except (ValueError, TypeError):
        return {"holds": ["invalid_packet"], "review": []}
    hard, review = set(), set()
    if private_text(packet):
        hard.add("private_text")

    def field(path, text, kind):
        if not text:
            return
        value = unicodedata.normalize("NFKC", text).upper()
        if (any(unicodedata.category(ch) in {"Cf", "Cc"} for ch in value)
                or _COMMAND.search(value) or private_text(value)):
            hard.add(path)
            return
        value = " ".join(value.split())
        if kind == "warning":
            outside = re.fullmatch(r"ALSO NEARBY, OUTSIDE LIST (.+) \([0-9]{9}\)", value)
            if outside:
                field(path + ".outside", outside[1], "name")
                review.add(path)
                return
            # Fixed descriptions can mention contact sites, an EIN or an
            # address. Review free text separately, including outside names.
            if value in {"CANDIDATE HISTORIES ARE SAMPLED", "LIST INCLUDES A GRANTMAKER",
                         "SOME SITE OR REPORT HISTORY OMITTED",
                         "A DONOR-SUPPLIED EIN WITH NO LEGAL IDENTITY CANNOT BE CONFIRMED"}:
                return
            if re.search(r"\b(?:C/O|ATTN|TTEE|APT|SSN|ACCOUNT|ROUTING)\b|[@<>%]", value):
                hard.add(path)
            else:
                review.add(path)
            return
        if _CONTACT.search(value) or re.search(r"\b(?:ACCT|ACCOUNT|IBAN|ROUTING|SSN|DOB)\b", value):
            hard.add(path)
            return
        if kind == "site":
            # Site normalization can collapse C/O into CO. Colorado is CO + ZIP.
            if re.search(r"(?:^|\|)CO\s+", value):
                hard.add(path)
            elif not _SITE.fullmatch(value) or _OFFICE.search(value):
                review.add(path)
            return
        # A corporate suffix or institutional board is not a care-of line.
        title = re.sub(r"\bCO\.?(?:,? (?:INC|LLC)\.?)?$", "", value)
        title = re.sub(r"^(?:THE )?(?:BOARD OF )?TRUSTEES OF (?:THE )?", "", title)
        if (_OFFICE.search(title) or re.search(r"\d{4,}|\b(?:DR|MR|MRS|MS|PROMPT|CELL)\s+[A-Z]", value)
                or not _ORG.search(value) or kind == "alias"):
            review.add(path)

    field("payee", packet["payee"], "name")
    field("site", packet["site"], "site")
    for j, message in enumerate(packet["warnings"]):
        field(f"warnings.{j}", message, "warning")
    for i, row in enumerate(packet["candidates"]):
        base = f"candidates.{i}."
        for key in ("legal", "alias", "site"):
            field(base + key, row[key], key)
        for j, raw in enumerate(row["returns"]):
            path = base + f"returns.{j}"
            match = _HISTORY.fullmatch(raw)
            if not match:
                hard.add(path)
                continue
            suffix = match[2]
            if suffix == "same name and site":
                continue
            name, sep, address = suffix.rpartition(" / ")
            if not sep:
                hard.add(path)
                continue
            field(path + ".name", name, "name")
            field(path + ".site", address, "site")
    return {"holds": sorted(hard), "review": sorted(review)}
