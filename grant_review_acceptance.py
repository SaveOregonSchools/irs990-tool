"""Staging-only acceptance for selectively challenged EIN suggestions.

All results, including passes, are review artifacts. No database writes or
decision imports. Practical review uses recipient identity evidence across sources.
The dated policy reproduces the earlier grant-year checks for archive comparisons.
"""
from pathlib import Path

from grant_evidence_keys import name_key, relationship
from grant_pilot_headers import _verify
from grant_review_name_variants import competing, match
from grant_review_corroboration import verify
from grant_review_stage import check_choice
from grant_review_years import eligible, repeated_payment
from grant_pilot_packets import present
from grant_final_review import check_proposal
from grant_final_rules import filing_conflict, site_issue
from grant_review_challenge import selective_reasons
from grant_review_metrics import selected
from release_bundle import require

_DIRECT = {"exact", "spacing"}
_POLICY = "dated-selective-review-4"
SITE_NOTES = frozenset({"shared_site_no_same_year_return", "shared_site_first_filing"})
# Practical review examines the individual co-located entities before deciding.
PRACTICAL_SITE_NOTES = SITE_NOTES | {"shared_site_related_identity", "crowded_address"}
_SQL = """SELECT c.filing_id, r.source_file FROM canonical_by_ein_year c
 JOIN returns r ON r.filing_id=c.filing_id AND r.ein=c.ein AND r.tax_year=c.tax_year
 WHERE c.ein=? AND c.tax_year=?"""


def period_summary(years, reports, legal_years):
    """Require dated legal names. Report optional donor evidence for audit only."""
    evidence = {}
    issues = set()
    if not years:
        issues.add("missing_years")
    for y in sorted(set(years)):
        nearby = {v["donor"] for v in reports if abs(y-v["year"]) <= 1}
        prior = {v["donor"] for v in reports if v["year"] in (y-1,y)}
        names = sorted({y-1,y}.intersection(legal_years))
        if not names:
            issues.add("missing_filed_name_by_year")
        evidence[str(y)] = dict(donors=sorted(nearby),by_year=sorted(prior),legal_years=names)
    return evidence, issues


def review_selection(main, work, evidence, root, record, original, case, vote, *, second=None,
                     holds=(), rank=None, dated_main=None, dated_evidence=None, policy="practical"):
    """Check sources before spending on Sol. None means unasked, '' a real abstention.

    Use the original adjudication databases for protections. A separate, paired
    historical rebuild may supply the more complete year-by-year evidence.
    """
    require((dated_main is None) == (dated_evidence is None), "Incomplete dated sources")
    item = record["input"]
    require(case == present(case["case_id"], item, record["facts"]), "Changed primary packet")
    require(original["verified"] and original["amount"] == original["xml_amount"]
            and sorted(item["ids"]) == sorted(g["id"] for g in original["grants"])
            and set(item["target_donors"]) == {g["donor"] for g in original["grants"]},
            "Unverified targets")
    owner = selected(case, vote)
    require(owner, "No primary selection")
    stops = set(holds)
    if owner in set(item["target_donors"]) | set(item["donors"]):
        stops.add("grantmaker")
    db, proof = (main, evidence) if dated_main is None else (dated_main, dated_evidence)
    require(policy in {"practical", "dated"}, "Unknown acceptance policy")
    site_notes = PRACTICAL_SITE_NOTES if policy == "practical" else SITE_NOTES
    if not stops - site_notes:
        current = check_proposal(main, work, evidence, root, record, original, case, owner,
                                 dict(route="terra", protection="", lead=""))
        stops.update(current["holds"])
        if dated_main is not None:
            stops.update(filter(None, (site_issue(db, proof, item, owner),
                                       filing_conflict(db, original, owner))))
    return assess(db, proof, root, record, owner, second, stops, case=case, vote=vote, rank=rank, policy=policy)


def _practical_assessment(main, evidence, root, record, primary, second, holds, case, vote):
    from grant_review_identity import evaluate

    item = record["input"]
    issues = set(holds) - PRACTICAL_SITE_NOTES
    result = dict(policy="practical-identity-1", owner=primary, passed=False, needs_second=False,
                  issues=[], grounds=[], filings=[], reports=[], rivals=[], challenge_reasons=[])
    require((case is None) == (vote is None), "Incomplete primary ballot")
    if case is not None:
        require(selected(case, vote) == primary
                and case == present(case["case_id"], item, record["facts"]), "Mismatched primary ballot")
    elif second != primary:
        issues.add("unverified_primary")
    if (not primary or primary not in item["eids"] or
            primary in set(item["target_donors"]) | set(item["donors"])):
        issues.add("invalid_choice")
    if (not item["ids"] or not item["target_donors"] or not item["filings"]
            or item.get("mismatch") or item.get("noncanonical") or item.get("quarantined_count")
            or record.get("prior_veto") or record["intake"]["holds"]):
        issues.add("incomplete_or_protected")
    if not issues and check_choice(record, primary) != "source_review":
        issues.add("choice_hold")
    if second and second != primary:
        issues.add("conflicting_votes")
    if not issues:
        finding = evaluate(main, evidence, root, item, primary, record)
        for key in ("grounds", "filings", "reports", "rivals", "challenge_reasons"):
            result[key] = finding.get(key, [])
        issues.update(finding["issues"])
        if not finding["passed"] and not issues:
            issues.add("insufficient_identity_evidence")
        if not issues and result["challenge_reasons"] and second != primary:
            result["needs_second"] = second is None
            issues.add("awaiting_second" if second is None else "second_abstained")
    result.update(issues=sorted(issues), passed=not issues)
    return result


def assess(main, evidence, root, record, primary, second, holds, *, case=None, vote=None, rank=None, policy="practical"):
    """Run on a source-screened, original-payment-verified group, never on model text."""
    root = Path(root).resolve()
    if policy == "practical":
        return _practical_assessment(main, evidence, root, record, primary, second, holds, case, vote)
    require(policy == "dated", "Unknown acceptance policy")
    item = record["input"]
    result = dict(policy=_POLICY, passed=False, needs_second=False, owner=primary,
                  issues=[], periods={}, filings=[], reports=[])
    # Archived site warnings may be waived only here, behind all of the
    # original-payment, conflict, date and outside-list identity checks below.
    issues = set(holds) - SITE_NOTES
    result["site_notes"] = sorted(set(holds) & SITE_NOTES)
    require((vote is None) == (case is None), "Incomplete primary ballot")
    reasons = ["unverified_primary"]
    if case is not None:
        require(selected(case, vote) == primary and case == present(case["case_id"], item, record["facts"]),
                "Mismatched primary ballot")
        reasons = selective_reasons(case, vote, record, rank=rank)
    result["challenge_reasons"] = reasons
    if not primary or (second is not None and primary != second) or (case is None and not second):
        issues.add("no_agreement")
    if (not item.get("years") or not item.get("place") or not item.get("label")
            or not item.get("filings") or not item.get("target_donors") or not item.get("ids")
            or item.get("mismatch") or item.get("noncanonical") or item.get("quarantined_count")
            or record.get("prior_veto") or record["intake"]["holds"]):
        issues.add("incomplete_or_protected")
    if primary not in item["eids"] or primary in set(item["donors"]) | set(item["target_donors"]):
        issues.add("invalid_choice")
    if issues:
        result["issues"] = sorted(issues)
        return result
    if check_choice(record, primary) != "source_review":
        issues.add("choice_hold")
    context = record["facts"]["corroboration"]
    reports = context["reports"]
    if (reports["competing"] or reports["crowded"] or reports["unverified"]
            or set(reports["verified"]) - {primary}):
        issues.add("donor_conflict")
    matched = []
    unique = set()
    for row in reports["verified"].get(primary, ()):
        if (row["ein"] != primary or not eligible(item,row)
                or relationship(item["label"],row["label"]) not in _DIRECT):
            continue
        confirmed = (repeated_payment(main,root,row) if row.get("repeated")
                     else verify(main,root,row))
        if (not isinstance(confirmed,dict) or confirmed["sha256"] != row["sha256"]
                or confirmed["ordinal"] != row["ordinal"]):
            issues.add("unverified_witness")
            continue
        if (row["filing"],row["ordinal"]) in unique:
            issues.add("duplicate_witness")
            continue
        unique.add((row["filing"],row["ordinal"]))
        matched.append(row)
        result["reports"].append(row["id"])

    def header(owner, year):
        rows = main.execute(_SQL,(owner,year)).fetchall()
        if not rows:
            return None
        # A co-located grantmaker can be a neighbor whose title we must
        # check for conflicts. Its filing cannot support a recipient identity.
        if len(rows) != 1 or (rows[0][0] in item["filings"] and
                              (owner == primary or owner not in item["target_donors"])):
            issues.add("ambiguous_filing")
            return None
        fid, src = rows[0]
        _, h = _verify((root,fid,src,owner,year,{(owner,year)}))
        if h["issue"]:
            issues.add("unverified_header")
            return None
        return dict(h,filing=fid)

    legal, checked = set(), {}
    dates = {d for y in item["years"] for d in (y-1,y)}
    for y in sorted(dates):
        h = checked[y] = header(primary,y)
        if h and relationship(item["label"],name_key(h["name"])) in _DIRECT:
            legal.add(y)
            result["filings"].append(h["filing"])
    # Only missing windows need an alternative. Keep original legal matches
    # and never let a new spelling rule overrule a direct or competing source.
    missing_dates = {d for y in item["years"] if not {y-1, y} & legal for d in (y-1, y)}
    variants = {}
    for y in sorted(missing_dates):
        proof = match(root, item, checked[y])
        if proof:
            variants[str(y)] = proof
    supported = legal | {int(y) for y in variants}
    result["periods"], missing = period_summary(item["years"], matched, supported)
    if variants:
        result["name_variants"] = variants
        for period in result["periods"].values():
            period["variant_years"] = [y for y in period["legal_years"] if y not in legal]
        result["filings"].extend(v["filing"] for v in variants.values())
        if not missing:
            rival = competing(evidence, root, item, primary, variants, dates, header)
            if rival:
                issues.add(rival)
            # Even a high-confidence Terra choice needs independent review
            # when the direct legal name did not cover every year.
            reasons = result["challenge_reasons"] = sorted(set(reasons) | {"dated_name_variant"})
    issues.update(missing)
    # Look outside the offered list. Re-read full legal names to avoid
    # confusing a truncated first line with a university's foundation.
    area = item["place"].split("|")[0]
    if len(area) != 7:
        issues.add("incomplete_locality")
    nearby = evidence.execute("""SELECT ein,kind,yr,ref,label FROM profile INDEXED BY profile_area
         WHERE place<>'' AND substr(place,1,7)=? AND ein<>?
         AND (kind='return' OR (kind='bmf_name' AND active=1))
         AND replace(label,' ','')=? LIMIT 257""",
         (area,primary,item["label"].replace(" ",""))).fetchall()
    if len(nearby)>256:
        issues.add("crowded_local_names")
    for owner,kind,y,ref,label in nearby:
        if kind == "bmf_name":
            issues.add("local_registry_namesake")
        elif y in dates:
            other = header(owner,y)
            if other and other["filing"] == ref and relationship(
                    item["label"],name_key(other["name"])) in _DIRECT:
                issues.add("local_filing_namesake")
    if not issues and reasons and second is None:
        result["needs_second"] = True
        issues.add("awaiting_second")
    result["issues"] = sorted(issues)
    result["passed"] = not issues
    return result
