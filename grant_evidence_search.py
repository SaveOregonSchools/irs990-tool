"""Extend a weak candidate list in a separate review packet, preserving historical ranks."""

import re

import grant_ai_assist_v1 as grants
from grant_evidence_keys import name_key, relationship


def trigger(rows):
    if not rows:
        return "empty"
    legal = [r for r in rows if r["source"] in ("returns_org_name", "bmf_name")]
    if not legal:
        return "aliases"
    supported = {
        r["ein"]
        for r in legal
        if r["zip_match"] and r["exact_address"] and (r["name_score"] or 0) >= 0.9
    }
    if len(supported) > 1:
        return "competing"
    if (
        not supported
        or rows[0]["ein"] not in supported
        or rows[0]["source"] not in ("returns_org_name", "bmf_name")
    ):
        return "weak"
    return ""


def institutional_leads(conn, sig):
    """Look up chartered owners across postcodes. Keep campus qualifiers intact."""
    label, state = sig["recipient_name_norm"], sig["state"]
    if not label or not state or not {"UNIVERSITY", "COLLEGE"}.intersection(label.split()):
        return []
    names = {label}
    words = label.split()
    if "AT" not in words:
        # Some systems name a campus as "University of X at Y". Only insert
        # the preposition. Do not drop campus names or substitute another city.
        for cut in range(max(2, len(words) - 3), len(words)):
            if words[cut - 1] not in {"OF", "THE", "AND"} and words[cut] not in {"OF", "THE", "AND"}:
                names.add(" ".join(words[:cut] + ["AT"] + words[cut:]))
    found = set()
    for name in sorted(names):
        for prefix in (
            "TRUSTEES OF ",
            "TRUSTEES OF THE ",
            "BOARD OF TRUSTEES OF ",
            "BOARD OF TRUSTEES OF THE ",
            "REGENTS OF ",
            "REGENTS OF THE ",
        ):
            key = prefix + name
            for ein, official in conn.execute(
                """
                SELECT ein,name_norm FROM org_identity
                WHERE name_norm>=? AND name_norm<? AND state=?
                  AND source IN ('returns_org_name','bmf_name')
                ORDER BY name_norm,identity_key LIMIT 80""",
                (key, key + "~", state),
            ):
                if official == key or re.fullmatch(r" IN THE CITY OF [A-Z ]+", official[len(key) :]):
                    found.add(ein)
    return sorted(found)[:20]


def extend(conn, sig, rows, additional=()):
    """Use the ZIP/token fallback even when an alias filled the fast list.

    This is a lookup against a read-only grant workspace. Independent donor
    leads can enter the list, but cannot bypass an evidence check. There is no
    rank-based auto-approval or mutation of an archived model input.
    """
    why = trigger(rows)
    existing = [r["ein"] for r in rows]
    extra = {}
    if why and sig["zip5"] and sig["recipient_name_norm"]:
        pool = grants.get_candidate_identity_rows(
            conn,
            sig,
            candidate_mode="balanced",
            use_fts=False,
            stable_order=True,
            token_limit=50,
            enough_candidates=1000,
        )
        for candidate in grants.best_candidates_by_ein(sig, pool, 20, 45.0):
            if candidate.ein not in existing:
                extra[candidate.ein] = candidate.source
    if why:
        for ein in institutional_leads(conn, sig):
            if ein not in existing:
                extra.setdefault(ein, "chartered_name")
    # The regular top-20 ranking can fill entirely with same-name affiliates.
    # Expose overflow for inspection, never break that tie with an arbitrary rank.
    if len(existing) >= 20 and sig["zip5"] and sig["recipient_name_norm"]:
        for (ein,) in conn.execute(
            """SELECT DISTINCT ein FROM org_identity
                WHERE name_norm=? AND zip5=? AND state=? AND source IN ('returns_org_name','bmf_name')
                ORDER BY ein LIMIT 64""",
            (sig["recipient_name_norm"], sig["zip5"], sig["state"]),
        ):
            if ein not in existing:
                extra.setdefault(ein, "shared_name_overflow")
    for ein in additional:
        if ein and ein not in existing:
            extra.setdefault(ein, "other_filing_or_postcode")
    return {"trigger": why, "original": existing, "added": extra}


def name_first(details, added):
    """Optional reading order. Preserve every initial-page candidate and the overflow.

    This is deliberately separate from the original ranking and the approval rules.
    A legal name can be shared by several organizations or have changed since filing.
    """

    def priority(row):
        relation = row["relationship"]
        if relation == "exact":
            return 0
        if relation == "spacing":
            return 1
        if added.get(row["ein"]) == "chartered_name":
            return 2
        if relation in ("abbreviation", "truncated"):
            return 3
        return 5 if relation == "different_role" else 4

    # Keep equal-strength names in their original order. Overflow is always available.
    return [row["ein"] for row in sorted(details[:20], key=priority) + details[20:]]


def review_packet(conn, signature, additional=()):
    sig = conn.execute(
        "SELECT * FROM grant_recipient_signature WHERE signature_hash=?", (signature,)
    ).fetchone()
    if sig is None:
        raise ValueError("Unknown grant recipient signature")
    rows = conn.execute(
        """SELECT * FROM grant_recipient_ai_candidate
             WHERE signature_hash=? ORDER BY candidate_rank LIMIT 20""",
        (signature,),
    ).fetchall()
    result = extend(conn, sig, rows, additional)
    label = name_key(sig["recipient_name"])
    details = []
    for ein in dict.fromkeys([*result["original"], *result["added"]]):
        # Sort names and DBAs should be displayed beside the actual legal
        # owner, especially when the alternate name is that of an institution.
        legal = conn.execute(
            """SELECT legal_name,source,filing_id,tax_year FROM org_identity
            WHERE ein=? AND source IN ('bmf_name','returns_org_name') AND legal_name<>''
            ORDER BY (source='bmf_name') DESC,tax_year DESC,identity_key LIMIT 1""",
            (ein,),
        ).fetchone()
        details.append(
            dict(
                ein=ein,
                legal=legal[0] if legal else "",
                source=legal[1] if legal else "",
                filing=legal[2] if legal else "",
                year=legal[3] if legal else None,
                relationship=relationship(label, name_key(legal[0])) if legal else "missing",
            )
        )
    return {
        **result,
        "signature_hash": signature,
        "details": details,
        "legal_name_order": name_first(details, result["added"]),
    }
