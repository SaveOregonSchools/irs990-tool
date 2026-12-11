"""Opt-in, read-only comparison of a legacy inference with current staging evidence.

Run the independent B/C assessment first. Nothing here creates a decision,
changes an existing record, or supplies a legacy EIN to candidate discovery.
"""
from dataclasses import replace

from grant_evidence_keys import location, name_key, relationship, site, valid_ein
from grant_pilot_evidence import MAX_SITE
from grant_recipient_class import classify
from resolve_grant_recipients import MatchResult, resolve_with_options


def site_eins_for_year(evidence, original):
    """Bound the indexed delivery-site lookup. Return None for incomplete evidence."""
    place, year = original.get("place"), original.get("year")
    if not place or not year:
        return None
    rows = evidence.execute(
        """SELECT ein FROM profile WHERE place<>'' AND place=? AND
           ((kind='return' AND yr BETWEEN ? AND ?) OR (kind='bmf_name' AND active=1))
           LIMIT ?""", (place, year - 1, year + 1, MAX_SITE + 1)
    ).fetchall()
    owners = {valid_ein(row[0]) for row in rows}
    return None if len(rows) > MAX_SITE or "" in owners else owners


def legacy_hold(row, original, *, decision=None, site_eins=None):
    """Return a reason to withhold a first-pass inference, or '' if corroborated.

    row is a MatchResult or a mapping from the effective resolved view. original
    is one verified XML payment, decision is the fresh result covering that
    payment, and site_eins is the full set from site_eins_for_year. An empty
    reason only permits comparison in staging. It cannot authorize an import.
    """
    r = vars(row) if isinstance(row, MatchResult) else dict(row)
    if (original.get("reported") or r.get("recipient_reported_ein") or r.get("ai_resolved_ein")
            or r.get("final_match_source", "deterministic") != "deterministic"
            or r.get("match_status") == "filed_payee_review"):
        return "preserve_source"
    ein = valid_ein(r.get("final_resolved_ein", r.get("resolved_ein")))
    if not ein or ein != valid_ein(r.get("resolved_ein")):
        return "no_current_inference"
    donor = valid_ein(original.get("donor"))
    if not donor or not original.get("verified") or not original.get("filing") or not original.get("year"):
        return "unverified_payment"
    if (r.get("grant_id") != original.get("id") or valid_ein(r.get("grantor_ein")) != donor
            or r.get("filing_id") != original.get("filing") or original["filing"] != original.get("canonical")
            or r.get("tax_year") != original["year"]):
        return "source_identity_changed"
    if donor == ein:
        return "self_link"
    kind = classify(dict(grants=[original], flags=original.get("flags", ())))
    if kind["hold"]:
        return kind["hold"]
    label = name_key(" ".join(filter(None, (original.get("name1"), original.get("name2")))))
    if not label or label != name_key(r.get("recipient_reported_name")):
        return "source_identity_changed"
    if relationship(label, name_key(r.get("resolved_org_name"))) not in {"exact", "spacing"}:
        return "name_or_role_conflict"
    address = original.get("address") or ()
    if len(address) != 5 or not original.get("place") or site(*address) != original["place"]:
        return "incomplete_or_changed_site"
    reported = location(r.get("recipient_city"), r.get("recipient_state"), r.get("recipient_zip"))
    resolved = location(r.get("resolved_city"), r.get("resolved_state"), r.get("resolved_zip"))
    if not reported or reported != location(*address[2:]):
        return "source_identity_changed"
    if resolved != reported or r.get("address_score") != 1:
        return "location_conflict"
    if ("multiple_eins_at_address" in (r.get("warning_flags") or "")
            or (site_eins and set(site_eins) - {ein})):
        return "shared_site"
    if not site_eins or ein not in site_eins:
        return "site_not_verified"
    if (not decision or decision.get("level") not in ("B", "C")
            or decision.get("ein") != ein or decision.get("holds")):
        return "dated_corroboration_required"
    proof = decision.get("proof", {}).get(str(original["year"]), {})
    filings, donors = set(proof.get("filings", ())), set(proof.get("donors", ()))
    if (proof.get("level") not in ("B", "C") or original["filing"] in filings or original["id"] in donors
            or (proof["level"] == "B" and not (filings and (len(filings) >= 2 or donors)))
            or (proof["level"] == "C" and not ((filings and donors) or
                (proof.get("active_registry") and (filings or len(donors) >= 2))))):
        return "independent_year_proof_required"
    return ""


def resolve_staged(row, idx, args, *, original, decision, evidence, protection, filed_reason=""):
    """Resolve a new grant_sql row in memory. None means skip and preserve the prior record.

    The caller supplies the current protection check ('' for a clear new row)
    and the independently computed decision for this payment. Existing filed,
    corrected and adjudicated rows must stay outside the new-inference path.
    """
    raw = dict(row)
    if (protection != "" or filed_reason or original.get("reported") or raw.get("recipient_ein")
            or raw.get("recipient_reported_ein") or raw.get("resolved_ein") or raw.get("ai_resolved_ein")
            or raw.get("final_resolved_ein") or raw.get("final_match_source", "deterministic") != "deterministic"):
        return None
    result = resolve_with_options(row, idx, args)
    if not result.resolved_ein:
        return result
    address = original.get("address") or ()
    if len(address) != 5 or site(raw["recipient_address1"], *address[1:]) != original.get("place"):
        why = "source_identity_changed"
    else:
        why = legacy_hold(result, original, decision=decision, site_eins=site_eins_for_year(evidence, original))
    if not why:
        return result
    return replace(result, resolved_ein="", resolved_org_name="", resolved_city="", resolved_state="",
                   resolved_zip="", resolved_filing_id="", match_status="unresolved", match_method="none",
                   confidence=0.0, name_score=0.0, address_score=0.0,
                   warning_flags=";".join(filter(None, (result.warning_flags, "legacy_hold=" + why))))
