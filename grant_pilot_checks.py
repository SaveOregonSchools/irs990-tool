"""Independent adjudication checks. Return review findings only, never modify a release."""

from collections import defaultdict
from dataclasses import dataclass

from grant_evidence_cases import rival
from grant_evidence_keys import name_key, relationship, valid_ein
from grant_evidence_match import label_hold
from grant_evidence_verify import related_label
from grant_nonspecific_recipients import reason
from grant_pilot_evidence import MAX_SITE, _shared_institution

EXACT = {"exact", "spacing"}
POSSIBLE = EXACT | {"abbreviation", "truncated"}


@dataclass(frozen=True)
class Finding:
    category: str
    reason: str
    ein: str = ""
    proof: tuple = ()


def hold(why):
    return Finding("hold", why)


def _one_year(item, year, profiles, witnesses):
    """Check a complete address block, including candidates absent from the display."""
    label = item["label"]
    aliases = set()
    names = set()
    sources = defaultdict(list)
    for ein, other, yr, kind, ref, active in profiles:
        if not valid_ein(ein) or not other or ref in item["filings"] or (yr and abs(yr - year) > 3):
            continue
        rel = relationship(label, other)
        if rel in POSSIBLE:
            names.add(ein)
            if rel in EXACT and (
                (kind == "return" and yr and abs(yr - year) <= 1) or (kind == "bmf_name" and active)
            ):
                sources[ein].append((kind, yr, ref))
        elif related_label(label, other) or _shared_institution(label, other):
            aliases.add(ein)

    # Witness flags depend on earlier matching. Use original fields and a
    # separate canonical filing check, never a previous inferred recipient.
    reports = defaultdict(dict)
    for gid, donor, filing, yr, ein, other in witnesses:
        if (
            gid in item["excluded_ids"]
            or donor in item["donors"]
            or filing in item["filings"]
            or not yr
            or abs(yr - year) > 3
            or not valid_ein(ein)
            or not valid_ein(donor)
        ):
            continue
        rel = relationship(label, other)
        if rel not in POSSIBLE:
            continue
        names.add(ein)
        if donor != ein and rel in EXACT and abs(yr - year) <= 1:
            reports[ein].setdefault(donor, gid)

    if len(names) > 1:
        return hold("competing_eins")
    if not sources:
        return hold("no_exact_legal_site")
    ein, legal = next(iter(sources.items()))
    if ein in item["target_donors"]:
        return hold("self_link")
    if ein not in item["eids"]:
        return hold("unlisted_legal_owner")
    if aliases - {ein}:
        return hold("possible_affiliate")
    years = {year for kind, year, _ in legal if kind == "return"}
    bmf = any(kind == "bmf_name" for kind, _, _ in legal)
    donors = len(reports[ein])
    proof = tuple(sorted(str(r[2]) for r in legal) + sorted(str(g) for g in reports[ein].values()))
    if year in years and len(years) >= 2:
        return Finding("direct", "two_dated_returns", ein, proof)
    if years and donors:
        return Finding("direct", "dated_return_and_external_donor", ein, proof)
    if bmf and donors >= 2:
        return Finding("direct", "registry_and_two_donors", ein, proof)
    # A registry entry and a dated record provide corroboration, but the
    # current registry alone cannot establish a historical payment.
    if bmf and years:
        return Finding("corroborated", "registered_and_filed", ein, proof)
    if bmf and donors:
        return Finding("corroborated", "registered_and_reported", ein, proof)
    if years or bmf:
        return Finding("review", "one_legal_source", ein, proof)
    return hold("no_corroboration")


def support(evidence, main, record, headers):
    """Evaluate all years before consulting a model. No answer-key fields are read."""
    item, facts = record["input"], record["facts"]
    if not item["eids"]:
        return hold("empty_list")
    if item["noncanonical"]:
        return hold("noncanonical")
    if item["mismatch"]:
        return hold("mixed_group")
    if not item["place"] or not item["years"] or not item["target_donors"]:
        return hold("incomplete_target")
    if item["crowded"] or any(facts["omitted"].values()):
        return hold("incomplete_search")
    if any(v["omitted"].get("unverified_headers") for v in facts["candidates"].values()):
        return hold("unverified_header")
    if label_hold(item["label"]) or reason(item["name"]):
        return hold("unnamed_recipient")
    for gid in item["ids"]:
        row = main.execute(
            "SELECT filer_name,filing_id,filer_ein FROM grants WHERE id=?", (gid,)
        ).fetchone()
        if not row or row[1] not in item["filings"] or row[2] not in item["target_donors"]:
            return hold("source_changed")
        if reason(item["name"], row[0]):
            return hold("filing_reference")
    if facts["other_reports"]:
        return hold("opposing_report")
    if facts["nearby"]:
        return hold("nearby_rival")
    profiles = evidence.execute(
        """SELECT ein,label,yr,kind,ref,active FROM profile
                         WHERE place<>'' AND place=? LIMIT ?""",
        (item["place"], MAX_SITE + 1),
    ).fetchall()
    rows = evidence.execute(
        """SELECT p.id,p.donor,p.filing,p.yr,p.reported,p.name1,p.name2
                         FROM witness w CROSS JOIN payment p ON p.id=w.id
                         WHERE w.place<>'' AND w.place=? LIMIT ?""",
        (item["place"], MAX_SITE + 1),
    ).fetchall()
    if max(len(profiles), len(rows)) > MAX_SITE:
        return hold("crowded_address")
    # A legacy importer sometimes treated the second legal line as a DBA.
    # Keep the original row as a possible rival even if its full XML name differs.
    # Headers are cached across the batch. A different item's request must
    # never supply a filing omitted from this candidate's refreshed legal facts.
    local_returns = {
        (owner, r["filing"], r["year"], r["place"], r["name"])
        for owner, entry in facts["candidates"].items()
        for r in entry["returns"] if r["kind"] == "returns_org_name"
    }
    for owner, label, yr, kind, ref, _ in profiles:
        if (
            kind != "return"
            or ref in item["filings"]
            or not yr
            or not any(abs(year - yr) <= 1 for year in item["years"])
            or relationship(item["label"], label) not in EXACT
        ):
            continue
        h = headers.get(ref)
        if (
            not h
            or h["issue"]
            or h["ein"] != owner
            or h["place"] != item["place"]
            or h["year"] != yr
            or (owner, ref, yr, h["place"], h["name"]) not in local_returns
            or relationship(item["label"], name_key(h["name"])) not in EXACT
        ):
            return hold("incomplete_or_conflicting_header")
        # A verified XML header can still belong to a superseded return.
        if not main.execute(
            "SELECT 1 FROM canonical_by_ein_year WHERE ein=? AND tax_year=? AND filing_id=?",
            (owner, yr, ref),
        ).fetchone():
            return hold("noncanonical_return")
    for owner, entry in facts["candidates"].items():
        for h in entry["returns"]:
            if h["kind"] != "returns_org_name" or h["place"] != item["place"]:
                continue
            if relationship(item["label"], name_key(h["name"])) in POSSIBLE:
                # A previously split name might only become visible after XML recovery.
                profiles.append((owner, name_key(h["name"]), h["year"], "xml_rival", h["filing"], 1))
    witnesses = []
    for gid, donor, filing, yr, reported, n1, n2 in rows:
        if gid in item["excluded_ids"] or donor in item["donors"] or filing in item["filings"]:
            continue
        label = name_key(" ".join(filter(None, (n1, n2))))
        if relationship(item["label"], label) not in POSSIBLE:
            continue
        if not main.execute(
            "SELECT 1 FROM canonical_by_ein_year WHERE filing_id=? AND ein=? AND tax_year=?",
            (filing, donor, yr),
        ).fetchone():
            return hold("uncertain_witness")
        witnesses.append((gid, donor, filing, yr, valid_ein(reported), label))
    return _across_years(evidence, item, profiles, witnesses)


def _across_years(evidence, item, profiles, witnesses):
    """Only a group with no exact legal site in *every* year may use that route."""
    findings = []
    for year in item["years"]:
        current = _one_year(item, year, profiles, witnesses)
        if current.category == "hold":
            # This is the only missing-evidence result eligible for model
            # triage. Never let it hide a veto in a different filing year.
            if current.reason == "no_exact_legal_site":
                continue
            return current
        if rival(evidence, item["place"], item["label"], year, current.ein):
            return hold("nearby_rival")
        findings.append(current)
    if len({f.ein for f in findings}) > 1:
        return hold("owner_changed")
    if not findings:
        # Distant years can have incompatible donor reports even when
        # neither year's local window contains both of the reported EINs.
        claims = {
            ein for gid, donor, filing, yr, ein, label in witnesses
            if yr and any(abs(year - yr) <= 3 for year in item["years"])
            and gid not in item["excluded_ids"] and donor not in item["donors"]
            and filing not in item["filings"] and donor != ein
            and valid_ein(donor) and valid_ein(ein)
            and relationship(item["label"], label) in POSSIBLE
        }
        return hold("competing_eins" if len(claims) > 1 else "no_exact_legal_site")
    if len(findings) != len(item["years"]):
        return hold("partial_year_support")
    weakest = max(findings, key=lambda f: {"direct": 0, "corroborated": 1, "review": 2}[f.category])
    return Finding(
        weakest.category,
        weakest.reason,
        weakest.ein,
        tuple(sorted({s for f in findings for s in f.proof})),
    )


def protected(evidence, main, work, item):
    """Keep operational protections separate from scoring a counterfactual blind test."""
    signatures = set()
    for gid in item["ids"]:
        row = main.execute(
            """SELECT b.resolved_ein,b.recipient_reported_ein,b.match_status,b.match_method,
                    v.final_resolved_ein,v.final_match_source,a.grant_id,g.recipient_ein
                    FROM grant_recipient_resolved b JOIN grants g ON g.id=b.grant_id
                    JOIN grant_recipient_resolved_plus_ai_v1 v ON v.grant_id=b.grant_id
                    LEFT JOIN grant_recipient_ai_applied a ON a.grant_id=b.grant_id
                    WHERE b.grant_id=?""",
            (gid,),
        ).fetchone()
        if (
            not row
            or any(row[n] for n in (0, 4, 6))
            or valid_ein(row[1]) or valid_ein(row[7])
            or (row[2], row[3], row[5]) != ("unresolved", "none", "deterministic")
        ):
            return "preserve_source"
        for table in ("grant_recipient_filed_review_history", "grant_recipient_filed_review"):
            if main.execute(f"SELECT 1 FROM {table} WHERE grant_id=? LIMIT 1", (gid,)).fetchone():
                return "prior_review"
        links = work.execute(
            "SELECT signature_hash FROM grant_recipient_signature_grant WHERE grant_id=? LIMIT 2",
            (gid,),
        ).fetchall()
        if len(links) != 1:
            return "uncertain_signature"
        signatures.add(links[0][0])
    if len(signatures) != 1:
        return "mixed_signatures"
    sig = next(iter(signatures))
    if evidence.execute("SELECT 1 FROM prior_hold WHERE sig=?", (sig,)).fetchone():
        return "prior_review"
    if main.execute(
        "SELECT 1 FROM grant_recipient_ai_decision WHERE signature_hash=?", (sig,)
    ).fetchone():
        return "prior_decision"
    members = {
        r[0]
        for r in work.execute(
            "SELECT grant_id FROM grant_recipient_signature_grant WHERE signature_hash=?", (sig,)
        )
    }
    if members != set(item["ids"]):
        return "partial_signature"
    return ""


def screen(case, result, finding, protection):
    """Never use the model to override a contrary source. No calls write a decision."""
    if protection:
        return hold(protection)
    if finding.category not in ("direct", "corroborated"):
        return hold(finding.reason)
    if not result or result.get("case_id") != case["case_id"]:
        return hold("missing_result")
    if not result.get("choice"):
        return hold("abstained")
    chosen = [z for z in case["candidates"] if z["id"] == result["choice"]]
    if len(chosen) != 1 or not chosen[0]["legal"] or chosen[0]["ein"] != finding.ein:
        return hold("disagreement")
    if result.get("confidence") != "high" or result.get("reason") != "identity":
        return hold("uncertain_model")
    return Finding("verify_originals", finding.reason, finding.ein, finding.proof)
