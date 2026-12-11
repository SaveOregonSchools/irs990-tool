"""Versioned, staging-only identity decisions. These findings are never an import."""
from grant_dispatch_screen import review_hold
from grant_evidence_keys import name_key, relationship, site, valid_ein
from grant_evidence_verify import related_label
from grant_pilot_evidence import MAX_SITE, _shared_institution
from grant_pilot_packets import present
from grant_recipient_class import classify, status_values
from grant_review_corroboration import collect_dated
from grant_review_footprint import collect as verify_role
from grant_review_intake import inspect_payments
from grant_review_stage import check_choice
from grant_source_screen import screen
from release_bundle import require

VERSION = "grant-supervised-2.1"
EXACT = {"exact", "spacing"}


def decision(level, reason, *, ein="", proof=None):
    require(level in "ABCDEF" and len(level) == 1 and bool(ein) == (level in ("A", "B", "C"))
            and (not ein or valid_ein(ein) == ein) and reason, "Invalid staging decision")
    return dict(level=level, reason=reason, ein=ein, proof=proof or {})


def filed_dispute(main, grants, reported):
    """Return a local comparison for explicit first-pass conflicts, never an AI ballot.

    Only read first-pass evidence after a verified, unmasked original supplied
    the EIN. Never promote a previous inferred match to a source assertion.
    """
    if main is None or not main.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='grant_recipient_resolved'").fetchone():
        return None
    rivals, disputed = set(), []
    for g in grants:
        row = main.execute(
            """SELECT recipient_reported_ein, match_status, match_method, resolved_ein, warning_flags
               FROM grant_recipient_resolved WHERE grant_id=? AND filing_id=?""",
            (g["id"], g["filing"]),
        ).fetchone()
        if not row or valid_ein(row[0]) != reported:
            return decision("E", "inconsistent_filed_source")
        _, status, method, selected, flags = row
        if status not in {"conflicting_ein_match", "possible_bad_ein_corrected"} and not (
                selected and selected != reported and (status == "name_address_high_confidence"
                or method in {"name_address_zip_exact", "name_address_city_state_exact"})):
            continue
        disputed.append(g["id"])
        rivals.add(valid_ein(selected))
        for token in (flags or "").split(";"):
            key, _, value = token.strip().partition("=")
            if key in {"competing_ein", "compared_filed_ein"}:
                rivals.add(valid_ein(value))
    if disputed:
        options = [{"ein": reported, "source": "as_filed"}]
        options.extend({"ein": e, "source": "first_pass_lead"} for e in sorted(rivals - {"", reported}))
        return decision("E", "filed_identity_conflict",
                        proof={"grants": disputed, "review_candidates": options})
    return None


def intake(original, main=None):
    """Route unusable values as missing. Keep the original text for the audit."""
    kind = classify(original, main)
    grants = original["grants"]
    # Foreign payments are handled per payment by the source-backed field
    # review. They must not fall through to domestic inference or dispatch.
    if "foreign" in kind["signals"]:
        return kind, decision("F", "foreign_recipient")
    ids = [valid_ein(r.get("reported")) for r in grants]
    if any(ids):
        if not all(ids) or len(set(ids)) != 1:
            return kind, decision("E", "invalid_or_mixed_filed_ein")
        if ids[0] in {valid_ein(t["donor"]) for t in grants}:
            return kind, decision("E", "filed_self_link")
        if not original.get("verified") or any(not t.get("verified") or not t.get("filing")
                or t["filing"] != t.get("canonical") for t in grants):
            return kind, decision("E", "unverified_filed_source")
        # A means preserve exactly as filed, even for outside-scope payees. It is
        # not an independent confirmation of ownership or nonprofit eligibility.
        if kind["category"] in ("individual", "aggregate"):
            return kind, decision("E", "check_filed_payee_role")
        conflict = filed_dispute(main, grants, ids[0])
        return kind, conflict or decision("A", "as_filed", ein=ids[0])
    if kind["hold"]:
        outside = kind["category"] in ("aggregate", "individual", "foreign", "public_school",
                                       "business", "government")
        return kind, decision("F" if outside else "E", kind["hold"])
    return kind, None


def filing_conflict(main, original, ein):
    """Flag explicit private/public conflicts from the same grant year, not later status."""
    for row in original["grants"]:
        values = status_values(row)
        public = any(str(v).strip().upper() in {"PC", "PUBLIC CHARITY"} for v in values)
        private = any(str(v).strip().upper() in {"PF", "POF", "PRIVATE FOUNDATION",
                                                "PRIVATE OPERATING FOUNDATION"} for v in values)
        if public and private:
            return "contradictory_foundation_status"
        if not (public or private):
            continue
        forms = {str(r[0]).upper().replace("-", "") for r in main.execute(
            """SELECT r.return_type FROM canonical_by_ein_year y JOIN returns r
               ON r.filing_id=y.filing_id AND r.ein=y.ein AND r.tax_year=y.tax_year
               WHERE y.ein=? AND y.tax_year=?""", (ein, row["year"]))}
        if (public and "990PF" in forms) or (private and forms & {"990", "990EZ"}):
            return "foundation_status_conflict"
    return ""


def canonical(main, owner, year, filing):
    return bool(main.execute(
        "SELECT 1 FROM canonical_by_ein_year WHERE ein=? AND tax_year=? AND filing_id=?",
        (owner, year, filing)).fetchone())


def site_issue(main, evidence, item, owner):
    """Check all legal identities here, including rivals missing from a shortlist."""
    years = set(item["years"])
    if not item["place"] or not years:
        return "incomplete_target"
    rows = evidence.execute(
        """SELECT ein,label,yr,kind,ref FROM profile INDEXED BY profile_site
           WHERE place<>'' AND place=? AND (kind='return' OR (kind='bmf_name' AND active=1))
           LIMIT ?""", (item["place"], MAX_SITE + 1)).fetchall()
    if len(rows) > MAX_SITE:
        return "crowded_address"
    owners, shared, contemporaries = set(), set(), set()
    for eid, label, year, kind, ref in rows:
        if not valid_ein(eid):
            continue
        nearby = years if kind == "bmf_name" else {y for y in years if year and abs(y-year) <= 1}
        if not nearby or (kind == "return" and not canonical(main, eid, year, ref)):
            continue
        relation = relationship(item["label"], label)
        if eid == owner:
            if kind == "return" and relation in EXACT:
                owners.add(year)
            continue
        if relation in EXACT or related_label(item["label"], label) or _shared_institution(item["label"], label):
            return "shared_site_related_identity"
        shared.update(nearby)
        if kind == "return" and year in years:
            contemporaries.add(year)
    for year in sorted(shared):
        if year in contemporaries and not main.execute(
                "SELECT 1 FROM canonical_by_ein_year WHERE ein=? AND tax_year<? LIMIT 1",
                (owner, year)).fetchone():
            return "shared_site_first_filing"
        if year not in owners:
            return "shared_site_no_same_year_return"
    return ""


def dated_proof(main, item, owner, candidate, headers, reports):
    """Require affirmative, exact site and legal name evidence for every distinct grant year."""
    def same(r):
        return (r["place"] == item["place"] and bool(r["place"])
                and relationship(item["label"], name_key(r["name"])) in EXACT)

    active = any(x["kind"] == "bmf_name" and x.get("status") == "01" and same(x)
                 for x in candidate["bmf"])
    filings = {}
    for r in candidate["returns"]:
        if r["kind"] != "returns_org_name" or r["filing"] in item["filings"]:
            continue
        header = headers.get(r["filing"])
        if (header and not header["issue"] and header["ein"] == owner
                and header["year"] == r["year"] and same(header)
                and canonical(main, owner, r["year"], r["filing"])):
            filings[r["filing"]] = r["year"]
    excluded = set(item["donors"]) | set(item["target_donors"]) | {owner}
    witnesses = [r for r in reports if r["ein"] == owner and r["donor"] not in excluded
                 and r["filing"] not in item["filings"] and r["place"] == item["place"]
                 and r["id"] not in item["excluded_ids"] and r["id"] not in item["ids"]
                 and relationship(item["label"], r["label"]) in EXACT
                 and canonical(main, r["donor"], r["year"], r["filing"])]
    proofs = {}
    for year in sorted(set(item["years"])):
        returns = {fid: y for fid, y in filings.items() if abs(year-y) <= 1}
        years = set(returns.values())
        # Preserve a dated anchor even when one donor appears again in a later year.
        donors = {}
        for r in sorted(witnesses, key=lambda t: (t["year"] > year, abs(t["year"]-year), t["id"])):
            if abs(year-r["year"]) <= 1:
                donors.setdefault(r["donor"], r["id"])
        if not (any(y <= year for y in years) or any(
                r["year"] in (year - 1, year) for r in witnesses)):
            return None
        if year in years and (len(years) >= 2 or donors):
            tier = "B"
        elif ((years and donors) or (active and (years or len(donors) >= 2))):
            tier = "C"
        else:
            return None
        proofs[str(year)] = dict(level=tier, filings=sorted(returns), donors=sorted(donors.values()),
                                 active_registry=active)
    if not proofs:
        return None
    grade = max(p["level"] for p in proofs.values())
    return decision(grade, "dated_legal_identity" if grade == "B" else "independent_corroboration",
                    ein=owner, proof=proofs)


def resolve(main, evidence, root, record, original, gate, headers, *, manual_hold=""):
    """Consume the checked route, never elevate an excluded or previously protected group."""
    item = record["input"]
    capture = inspect_payments(item, original)
    require(set(item["years"]) == {r["year"] for r in original["grants"]}
            and len(item["ids"]) == len(set(item["ids"])), "Incorrect dates or duplicate payment")
    kind, early = intake(original, main)
    if manual_hold:
        return kind, decision("E", "manual_hold")
    if gate["protection"] or record.get("prior_veto"):
        return kind, decision("E", gate["protection"] or record["prior_veto"])
    if early:
        if early["level"] == "A":
            holds = set(capture["holds"] + record["intake"]["holds"]) - {"preserve_source"}
            if holds or "intermediary" in kind["signals"]:
                return kind, decision("E", min(holds) if holds else "intermediary_review")
        return kind, early
    if capture["holds"] or record["intake"]["holds"] or record.get("prior_veto"):
        return kind, decision("E", next(iter(capture["holds"] or record["intake"]["holds"]),
                                        record.get("prior_veto")))
    if gate["route"] not in ("rules_review", "terra"):
        return kind, decision("E", gate["route"])
    if item["noncanonical"] or item["mismatch"] or not item["place"]:
        return kind, decision("E", "inconsistent_sources")
    for row in original["grants"]:
        label = name_key(" ".join(filter(None, (row["name1"], row["name2"]))))
        if (label != item["label"] or row["place"] != item["place"]
                or site(*row["address"]) != item["place"]):
            return kind, decision("E", "source_identity_changed")
    stop = review_hold(original, present("G1", item, record["facts"]))
    if stop:
        return kind, decision("E", stop)
    if gate["route"] == "terra":
        return kind, decision("D", "needs_adjudication")
    owner = gate["lead"]
    finding = gate["finding"]
    require(finding["category"] in ("direct", "corroborated") and owner == finding["ein"]
            and owner and valid_ein(owner) == owner, "Unverified deterministic lead")
    if owner in item["donors"] or owner in item["target_donors"]:
        return kind, decision("E", "self_link")
    status = check_choice(record, owner)
    if status != "source_review":
        return kind, decision("E", status)
    check = screen(main, root, record, original, owner)
    if check["status"] != "source_review":
        return kind, decision("E", next(iter(check["holds"]), check["status"]))
    issue = filing_conflict(main, original, owner)
    if issue:
        return kind, decision("E", issue)
    role = verify_role(main, root, record, [owner])
    if any(x["kind"] == "formed_later" for x in role.get(owner, ())):
        return kind, decision("E", "formed_later")
    from grant_review_identity import evaluate
    finding = evaluate(main, evidence, root, item, owner, record)
    if finding["passed"] and not finding["challenge_reasons"]:
        return kind, decision("B", "supported_recipient_identity", ein=owner, proof=finding)
    if finding["passed"]:
        return kind, decision("D", "needs_adjudication", proof=finding)
    return kind, decision("E", next(iter(finding["issues"]), "insufficient_identity_evidence"),
                          proof=finding)
