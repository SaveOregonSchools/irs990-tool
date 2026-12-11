"""Staging admission checks on each original grant and the exact outgoing evidence."""
import re

from grant_nonspecific_recipients import reason
from grant_pilot_packets import present
from grant_recipient_triage import hold as recipient_hold
from grant_recipient_class import classify
from release_bundle import require


_PRIVATE = re.compile(
    r"\b(?:ACCT|ACCOUNT|ROUTING|IBAN|SSN|CUSTOMER|MEMBER|CLIENT|POLICY)"
    r"\s*(?:NO|NUMBER|ID)?[ .:#-]*[A-Z-]*\d"
    r"|#\s*\d{3,}|\b\d{3}[- ]\d{2}[- ]\d{4}\b|\b\d{10,}\b"
    r"|\b[\w.+-]+@[\w.-]+\.[A-Z]{2,}\b|(?:\(\d{3}\)|\b\d{3})[ .-]*\d{3}[- .]\d{4}\b", re.I)
_AGGREGATE = re.compile(
    r"^(?:ATTACH(?:MENT|ED)?|STATEMENT(?: ATTAC[H]?MENT)?|ADDENDUM|EXHIBIT)"
    r"(?: [A-Z]?\d+| [A-Z])?$|^(?:VARIOUS|MULTIPLE) SCHOLARSHIPS?$"
    r"|\bMATCHING GIFTS? TO (?:COLLEGES|UNIVERSITIES|ORGANIZATIONS|CHARITIES)", re.I)
_HOLD = (
    "pooled_or_statement_payee", "same_first_line_as_grantor", "missing_amount",
    "untyped_identifier", "payee_name_varies", "delivery_site_varies",
    "acting_for_another", "fiscal_or_pass_through", "intermediary",
)


def private_text(value):
    if isinstance(value, dict):
        return any(map(private_text, value.values()))
    if isinstance(value, (list, tuple)):
        return any(map(private_text, value))
    return isinstance(value, str) and bool(_PRIVATE.search(value))


def review_hold(original, packet):
    """Hold the whole group, even when the flagged line is not its display label."""
    if "foreign" in classify(original)["signals"]:
        return "foreign_recipient"
    role = recipient_hold(original)
    if role:
        return role
    flags = set(original["flags"])
    for grant in original["grants"]:
        flags.update(grant["flags"])
        name = (grant["name1"] or "").strip()
        if (reason(name, grant["donor_name"]) or _AGGREGATE.search(" ".join(name.split()))):
            return "nonspecific_payee"
        if private_text([name, grant["name2"]]) or re.search(r"\d{5,}", name + " " + (grant["name2"] or "")):
            return "number_review"
    for candidate in packet["candidates"]:
        if any(re.search(r"\d{7,}", str(candidate.get(f) or ""))
               for f in ("site", "legal", "alias")):
            return "number_review"
    if private_text(packet):
        return "number_review"
    return next((flag for flag in _HOLD if flag in flags), "")


def screen(records, originals, checks):
    """Retain all existing holds and require verified, complete membership before review."""
    require(records.keys() == originals.keys() == checks.keys(), "Incomplete staging population")
    result = {}
    for key, record in records.items():
        row = result[key] = dict(checks[key])
        if row["route"] != "terra":
            continue
        item, original = record["input"], originals[key]
        require(original["verified"] and original["amount"] == original["xml_amount"]
                and original["grants"] and all(g["verified"] for g in original["grants"])
                and sorted(item["ids"]) == sorted(g["id"] for g in original["grants"])
                and not (row["lead"] or row["protection"] or record["intake"]["holds"]
                         or record.get("prior_veto")), "Unexpected admission")
        hold = review_hold(original, present(key, item, record["facts"]))
        context = record["facts"]["corroboration"]
        for witnesses in context["reports"]["verified"].values():
            for witness in witnesses:
                if witness["kind"] == "expanded" and re.search(
                        r"\b(?:FOUNDATION|TRUST|FRIENDS|CHURCH|PARISH|CHAPTER|FUND|AUXILIARY|"
                        r"ASSOCIATION|AFFILIATE|ALUMNI|SOCIETY|AT)\b",
                        witness["label"][len(item["label"]):]):
                    hold = hold or "expanded_role"
        if not hold:
            from grant_review_stage import check_choice
            if not any(check_choice(record, e) == "source_review"
                       for e in item["eids"] if e not in item["donors"]):
                hold = "no_clear_period_or_role"
        if hold:
            row["route"] = hold
    return result
