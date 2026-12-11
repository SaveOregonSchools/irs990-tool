"""Source-preserving staging corrections for paid grants.

The evidence flags describe a single payment. Rebuild them when the donor filing
changes. Never use this representation for the original-filing display.
"""
import re

from grant_reported_ein import valid_ein

VERSION = "grant-fields-1"
FOREIGN, ROUTE_ADDRESS, ROUTE_NAME, ORGANIZATION, SHIFT = 1, 2, 16, 32, 128
CORRECTABLE = FOREIGN | ROUTE_ADDRESS | ROUTE_NAME | ORGANIZATION
FIELDS = (
    "business_name_line1_txt", "business_name_line2_txt", "recipient_person_nm",
    "us_address_line1_txt", "us_address_line2_txt", "us_city_nm",
    "foreign_address_line1_txt", "foreign_address_line2_txt", "foreign_city_nm",
    "name_routing", "address_routing",
)

_ROUTE_NAME = re.compile(r"^(?:C\s*/\s*O\b|ATTN\b|IN CARE OF\b|CARE OF\s+|ATTENTION\s*[:.-])", re.I)
_ROUTE = re.compile(r"^(?:ATTN\b|ATTENTION\b|C\s*/\s*O|CARE OF\b|IN CARE OF\b|℅)", re.I)
_STREET = re.compile(
    r"^(?:\d{1,7}(?:[-/]\d{1,7})?[A-Z]?\s+[^,\s]+\s+[^,\s]+|P\.?\s*O\.?\s*BOX\s+\w+"
    r"|POST OFFICE BOX\s+\w+|(?:RURAL ROUTE|RR|HC)\s+\d+\s+BOX\s+\w+)", re.I)
_EMBEDDED = re.compile(
    r"\b(?:\d{1,7}[A-Z]?\s+[^,]+?\s+(?:ST|AVE|AVENUE|RD|ROAD|DR|DRIVE|BLVD|CIR|CT|WAY|TRL|LANE|LN)\b"
    r"|P\.?\s*O\.?\s*BOX\s+\w+)", re.I)
_FOREIGN = {
    "us_address_line1_txt": "foreign_address_line1_txt",
    "us_address_line2_txt": "foreign_address_line2_txt",
    "us_city_nm": "foreign_city_nm",
}


def verified_foreign_fields(row, verified):
    """Recover older imports only for fields verified inside the XML foreign container."""
    result = dict(row)
    if verified & ~7:
        raise ValueError("Unknown address correction")
    for i, (source, target) in enumerate(_FOREIGN.items()):
        if verified & (1 << i):
            if not result.get(source) or result.get(target) or not result.get("foreign_country_cd"):
                raise ValueError("Stale or conflicting address evidence")
            result[target] = result[source]
            result[source] = None
    return result


def separate_street(first, second):
    """Keep the complete address when a house number may straddle the two lines."""
    first = (first or "").strip()
    second = (second or "").strip()
    if re.search(r"\d$", first) and re.match(r"\d", second):
        return False
    # Some filings omit the space in C/O. Require the separate street below,
    # and avoid treating a word such as C/Office as a delivery instruction.
    if re.match(r"^C\s*/\s*O\w", first, re.I) and not re.match(r"^C/O(?:\d|[A-Z])", first):
        return False
    return bool(_ROUTE.match(first) and _STREET.match(second) and not _EMBEDDED.search(first))


def prepare_payee(raw, *, verified_foreign=0, organization=False, route_name=False, route_address=False):
    """Return a new payee description with both original mailing instructions preserved."""
    row = verified_foreign_fields(raw, verified_foreign)
    row["name_routing"] = row["address_routing"] = None
    first, second = row.get("business_name_line1_txt"), row.get("business_name_line2_txt")
    if organization:
        if first or second or not row.get("recipient_person_nm"):
            raise ValueError("Organization evidence does not describe a person-only row")
        row["business_name_line1_txt"] = row["recipient_person_nm"]
        row["recipient_person_nm"] = None
    if route_name and first and second and _ROUTE_NAME.match(second.strip()):
        if first.strip().casefold() != second.strip().casefold():
            row["name_routing"] = second
            row["business_name_line2_txt"] = None
    if route_address:
        prefix = "foreign" if row.get("foreign_country_cd") else "us"
        a, b = prefix + "_address_line1_txt", prefix + "_address_line2_txt"
        if separate_street(row.get(a), row.get(b)):
            row["address_routing"] = row[a]
            row[a], row[b] = row[b], None
    return row


def foreign_choice(donor, reported, *, owners_at_site, confirmed_filed=False, conflict=False):
    """Return a single corroborated foreign choice or abstain. Input owners are exact legal/DBA and site matches."""
    if conflict:
        return ""
    owners = set(owners_at_site)
    if len(owners) > 1:
        return ""
    filed = valid_ein(reported)
    if confirmed_filed and filed and filed != donor:
        return filed if not owners or owners == {filed} else ""
    if filed and filed != donor and owners != {filed}:
        return ""
    candidate = next(iter(owners), "")
    return candidate if candidate != donor and valid_ein(candidate) == candidate else ""


def effective_signature(row):
    """Same domestic key as the historical matcher. Keep international groups separate."""
    from grant_ai_assist_v1 import reported_grant_signature, stable_hash
    from grant_review_evidence import displayed_example

    if row.get("foreign_country_cd"):
        # Foreign postal codes are not US ZIPs. Preserve both street lines and
        # Unicode. This key is for local reporting, never a match by itself.
        parts = [row.get(k) for k in (
            "recipient_ein", "recipient_person_nm", "business_name_line1_txt",
            "business_name_line2_txt", "foreign_address_line1_txt",
            "foreign_address_line2_txt", "foreign_city_nm",
            "foreign_province_or_state_nm", "foreign_postal_cd", "foreign_country_cd",
        )]
        sig = stable_hash(["foreign-v1", *(" ".join((x or "").upper().split()) for x in parts)], "SIG_")
    else:
        example = displayed_example(dict(row, donor_ein=row["filer_ein"], donor_name=row["filer_name"]))
        sig = reported_grant_signature(example)
    return bytes.fromhex(sig[4:])
