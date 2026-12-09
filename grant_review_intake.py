"""Inspect the filed payee before building a supervised model queue.

All findings are review-only. In particular a number within a name never
changes the original recipient_ein or supplies a training answer to a model.
"""
import re
from collections import Counter

from grant_evidence_keys import name_key, valid_ein
from grant_nonspecific_recipients import reason
from release_bundle import require

# Conservative: quarantine nine-digit sequences in names even when unusable.
# Only a designated EIN or an explicit hash reference can become a lead
# when the grouping is unconventional. Unmarked SSN-like strings never do.
_NUMBER = re.compile(r"(?<![A-Z0-9])\d{2,3}[- .]?\d{6,7}(?![A-Z0-9])", re.I | re.ASCII)
_SENSITIVE = re.compile(r"(?<!\d)(?:\d{3}[- ]\d{2}[- ]\d{4}|\d{3}[- .]\d{3}[- .]\d{4})(?!\d)")
_MARK = re.compile(r"(?:#|(?:F?EIN|TAX (?:ID|IDENTIFICATION)(?: NO| NUMBER)?)\s*[:#-]?)\s*$", re.I)
_ATTACHMENT = re.compile(
    r"^(?:NAME ?(?:SCHEDULE|LIST) ATTACHED|(?:ATTACHMENT|STATEMENT|EXHIBIT|SCHEDULE)"
    r"(?: NO)? [A-Z]?\d+[A-Z]?|SEE (?:\d+ [A-Z] )?(?:ELECTION |SUPPLEMENTAL )?STATEMENT"
    r"(?: \d+[A-Z]?)?|SEE ATTACHED(?: LIST| SCHEDULE| STATEMENT)?)$"
)
_POOL = re.compile(
    r"^(?:\d+ (?:FOOD |GRANT |COMMUNITY )?(?:DISTRIBUTION )?(?:AGENCIES|ORGANIZATIONS|RECIPIENTS|PROVIDERS)"
    r"|(?:VARIOUS|MULTIPLE|NUMEROUS) .+ (?:ON FILE|ON FILE WITH ORGANIZATION|LIST ATTACHED)"
    r"|OTHERS? (?:LESS THAN|UNDER|BELOW) \d+[KM]?|(?:.* )?SCHOLARSHIPS? TO (?:PROVIDERS|STUDENTS)"
    r"|(?:.* )?DISTRIBUTION FOOD DRIVE(?: ETC)?|GOOD AND WELFARE|SCHOLARSHIP PROGRAM)$"
)


def identifier(text):
    """Return (hold, credible leads). Never ship ambiguous numeric strings."""
    text = text or ""
    hits = list(_NUMBER.finditer(text))
    leads = set()
    for hit in hits:
        raw = hit.group()
        digits = re.sub(r"\D", "", raw)
        designated = bool(_MARK.search(text[:hit.start()]))
        if valid_ein(digits) and (designated or re.fullmatch(r"[0-9]{2}-[0-9]{7}", raw)):
            leads.add(digits)
    return bool(hits or _SENSITIVE.search(text)), sorted(leads)


def group_label(text):
    label = " ".join(re.findall(r"[A-Z0-9]+", (text or "").upper()))
    if _ATTACHMENT.fullmatch(label):
        return "attachment"
    if _POOL.fullmatch(label):
        return "aggregate_or_unnamed"
    return reason(text or "") or ""


def inspect_payments(item, original):
    """Reconcile the complete XML audit with this signature before dispatch."""
    rows = original["grants"]
    require(rows and original["verified"] and original["xml_amount"] == original["amount"],
            "Unverified payment or amount")
    require(Counter(t["id"] for t in rows) == Counter(item["ids"])
            and len({(t["filing"], t["ordinal"]) for t in rows}) == len(rows),
            "Missing or repeated payment")
    holds = set()
    leads = {}
    for t in rows:
        require(t["verified"] and t["ordinal"] and t["filing"] == t["canonical"]
                and t["filing"] in item["filings"] and t["donor"] in item["target_donors"],
                "Unverified or superseded filing")
        if t.get("reported"):
            holds.add("preserve_source")
        if t.get("cash") is None and t.get("noncash") is None:
            holds.add("incomplete_amount")
        label = " ".join(filter(None, [t["name1"], t["name2"]]))
        why = group_label(label)
        if why:
            holds.add(why)
        numeric, numbers = identifier(label)
        if numeric:
            holds.add("identifier_in_name")
            leads[str(t["id"])] = numbers
        if name_key(label) and name_key(label) == name_key(t.get("donor_name")):
            holds.add("same_grantor_name")
    if {"same_first_line_as_grantor", "same_name_as_grantor"} & set(original.get("flags", [])):
        holds.add("same_grantor_name")
    if item.get("mismatch"):
        holds.add("mixed_group")
    if item.get("quarantined_count"):
        holds.add("invalid_candidate")
    common = ""
    if len(leads) == len(rows) and len({tuple(v) for v in leads.values()}) == 1:
        nums = next(iter(leads.values()))
        if len(nums) == 1 and nums[0] not in item["target_donors"]:
            common = nums[0]
    return dict(holds=sorted(holds), numbers=leads, common_lead=common)
