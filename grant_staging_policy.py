"""Post-resolution gates for comparison and staged changes. Never mutate a live match.

Apply after both first-pass and candidate rules. Keep the original first-pass method
even when a later rule won. An uncorroborated inference is a lead, not permission
to add, remove or replace a previously reviewed link.
"""
from grant_evidence_keys import valid_ein


WEAK = frozenset({
    "address_zip_unique", "address_city_state_unique",
    "address_zip_name_within_address", "address_city_state_name_within_address",
    "name_unique_national_exact", "name_state_exact",
})


def inference_gate(method, proposed, *, reported, self_link, excluded, source_hold,
                   campus, dated, assisted=False):
    """Classify a staged proposal from sealed, independently verified evidence.

    campus is None outside the campus review, '' for an explicit abstention.
    dated is the strict multi-year assessment, never a raw candidate or alias.
    The caller must reconcile review history separately even for supported rows.
    """
    if self_link:
        return "self_link"
    if reported is True or valid_ein(reported):
        return "preserve_filed"
    if excluded:
        return "excluded_pair"
    if campus is not None:
        if not campus:
            return "campus_hold"
        if campus != proposed or (dated and dated != campus):
            return "campus_conflict"
        if valid_ein(campus) != campus:
            return "invalid_candidate"
        return "campus_supported"
    if source_hold:
        return "source_hold"
    if not proposed:
        return "no_selection"
    if valid_ein(proposed) != proposed:
        return "invalid_candidate"
    if dated:
        return "dated_supported" if proposed == dated else "dated_conflict"
    if method in WEAK:
        return "require_legal_name_and_site" if method.startswith("address_") else "require_dated_location"
    if assisted:
        return "require_candidate_corroboration"
    return "other_rule_review"


def staged_action(*, current, proposed, gate, protected, contradictory, checked, donor=""):
    """A positive change requires both a supported gate and a separate source audit."""
    if current and valid_ein(donor) and valid_ein(current) == valid_ein(donor):
        return "suppress"
    if gate == "self_link" or (proposed and valid_ein(donor) and valid_ein(proposed) == valid_ein(donor)):
        return "retain" if current else "open"
    if protected:
        return "protected_review" if contradictory else "preserve"
    if contradictory:
        return "review"
    if current == proposed:
        return "retain" if current else "open"
    if proposed and checked and gate in ("dated_supported", "campus_supported"):
        return "correct" if current else "add"
    return "review" if current and proposed else "retain" if current else "open"
