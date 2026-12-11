"""Additional hold-only checks after independent votes. No writes, alternate picks or approvals."""
from grant_review_stage import check_choice
from grant_sponsor_review import review as sponsor
from grant_subsection_review import review as subsection


def screen(main, root, record, original, selected, *, previous_hold=""):
    """Do not let a clear current check lift a historical protection or conflicting source."""
    reason = previous_hold or record.get("prior_veto") or next(iter(record["intake"]["holds"]), "")
    if not reason:
        reason = check_choice(record, selected)
    if reason != "source_review":
        return dict(status=reason, holds=[], sponsor_evidence=[])
    section = subsection(record, original, selected)
    disclosure = sponsor(main, root, record, original, selected)
    holds = [s for s in (section, disclosure["hold"]) if s]
    return dict(status="hold" if holds else "source_review", holds=holds,
                sponsor_evidence=disclosure["evidence"])
