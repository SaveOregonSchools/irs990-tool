"""Staging-only enrichment of supervised reviews. Never alter the candidate list or a prior decision."""
from collections import defaultdict
from hashlib import sha256
from decimal import InvalidOperation
from xml.etree import ElementTree as ET
from copy import deepcopy
from pathlib import Path
import re

from grant_evidence_keys import name_key, relationship, valid_ein
from grant_review_corroboration import _NO_AMOUNT, _verify_claim
from grant_review_lookups import _public
from grant_review_stage import check_choice
from grant_review_supervision import follow_up
from release_bundle import require


_NEAR = """SELECT w.id,w.ein,w.donor,w.label,w.yr,p.filing,p.name1,p.name2
 FROM witness w INDEXED BY witness_site CROSS JOIN payment p ON p.id=w.id
 WHERE w.place<>'' AND w.place=? AND w.yr BETWEEN ? AND ? AND w.canonical=1
 AND p.reported=w.ein AND p.donor=w.donor AND p.yr=w.yr
 ORDER BY w.label,w.yr,w.ein,w.id LIMIT 1025"""
_DIRECT = frozenset(("exact", "spacing"))
_SITE_KINDS = frozenset(("contact_site", "former_site", "historical_name_site"))


def eligible(item, row):
    blocked = set(item["donors"]) | set(item["target_donors"])
    return (row["id"] not in item["ids"] and row["id"] not in item["excluded_ids"]
            and row["filing"] and row["filing"] not in item["filings"]
            and row["donor"] not in blocked and row["ein"] not in blocked
            and row["donor"] != row["ein"] and row["donor"] and row["ein"]
            and valid_ein(row["donor"]) == row["donor"] and valid_ein(row["ein"]) == row["ein"]
            and row["place"] == item["place"] and row["place"]
            and any(abs(row["year"] - y) <= 1 for y in item["years"]))


def repeated_payment(main, root, row):
    """Disambiguate equal payments only with complete ordinal and purpose reconciliation."""
    from grant_review_corroboration import _amount, _PROOF
    from grant_review_large import _matching_row
    matches = main.execute(_PROOF, (row["id"], row["filing"], row["ein"],
                                    row["donor"], row["year"])).fetchall()
    if len(matches) != 1 or not matches[0][0]:
        return None
    try:
        filename, cash, noncash, first, second, *addr = matches[0]
        from grant_evidence_keys import site
        if (name_key(" ".join((first or "", second or ""))) != row["label"]
                or site(*addr) != row["place"]):
            return None
        path = (root / filename).resolve(strict=True)
        if root not in path.parents or path.stem != row["filing"] or path.suffix.lower() != ".xml":
            return None
        with path.open("rb") as f:
            raw = f.read(16 * 1024**2 + 1)
        if len(raw) > 16 * 1024**2 or b"\0" in raw or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
            return None
        doc = ET.fromstring(raw)
        for tag in doc.iter():
            tag.tag = tag.tag.rsplit("}", 1)[-1]
        if (doc.tag != "Return" or any(len(doc.findall(p)) != 1 for p in (
                "ReturnHeader", "ReturnHeader/Filer", "ReturnHeader/Filer/EIN", "ReturnHeader/TaxYr",
                "ReturnData", "ReturnData/IRS990ScheduleI"))
                or doc.findtext("ReturnHeader/Filer/EIN") != row["donor"]
                or doc.findtext("ReturnHeader/TaxYr") != str(row["year"])):
            return None
        amounts = _amount(cash), _amount(noncash)
        paid = doc.findall("ReturnData/IRS990ScheduleI/RecipientTable")
        hit = [i for i, node in enumerate(paid, 1) if _matching_row(node, row, amounts, _amount)]
        if not hit:
            return None
        source = main.execute("""SELECT id,recipient_ein,cash_grant_amt,non_cash_assistance_amt,
                  purpose_of_grant_txt,filed_payee_ordinal FROM grants WHERE filing_id=? ORDER BY id""",
                              (row["filing"],)).fetchall()
        if len(source) != len(paid):
            return None
        ordinal = None
        for i, (gid, owner, a, b, purpose, filed) in enumerate(source, 1):
            if gid == row["id"]:
                ordinal = i
            node = paid[i-1]
            if (filed is not None and filed != i) or len(node.findall("RecipientEIN")) > 1:
                return None
            if (owner or "").strip() != (node.findtext("RecipientEIN") or "").strip():
                return None
            if i in hit:
                why = node.findall("PurposeOfGrantTxt") + node.findall("GrantPurposeTxt")
                if (owner != row["ein"] or (_amount(a), _amount(b)) != amounts or len(why) > 1
                        or any(len(v) for v in why) or " ".join((purpose or "").split())
                        != " ".join(((why[0].text or "") if why else "").split())):
                    return None
        if ordinal not in hit:
            return None
        if not any(x is not None and x > 0 for x in amounts):
            return _NO_AMOUNT
        if len(hit) < 2 or any(x is not None and x < 0 for x in amounts):
            return None
        return dict(row, ordinal=ordinal, path=path.relative_to(root).as_posix(),
                    sha256=sha256(raw).hexdigest(), repeated=True)
    except (InvalidOperation, OSError, ET.ParseError, ValueError, OverflowError):
        return None


def refresh(evidence, main, root, record):
    """Extend a sealed review with XML-verified independent reports, retaining every old guard.

    Only canonical same-site claims near a grant year are added. Truncation is
    a lead, never an exact match or a way to lift a period hold. Rival or
    unverifiable evidence goes to local review, even for unlisted EINs.
    """
    item = record["input"]
    require(item["years"] and item["target_donors"] and item["filings"]
            and not item["noncanonical"] and not item["mismatch"]
            and not item.get("quarantined_count"), "Incomplete grant group")
    ctx = deepcopy(record["facts"]["corroboration"])
    reports = ctx["reports"]
    old = reports["verified"]
    audit = dict(added=[], failures=[], competing=[], closed_gaps={}, limit=False, neutral=[], repeated=[])
    if (reports["crowded"] or reports["competing"] or reports["unverified"]
            or not _public(item["label"], item["place"])):
        audit["skip"] = "existing_hold_or_unsupported_label"
        return ctx, audit
    years = item["years"]
    found = evidence.execute(_NEAR, (item["place"], min(years)-1, max(years)+1)).fetchall()
    if len(found) > 1024:
        reports["crowded"] = audit["limit"] = True
        return ctx, audit
    known = {v["id"] for rows in old.values() for v in rows}
    additions = defaultdict(list)
    seen = set(old)
    for gid, owner, donor, label, year, fid, first, second in found:
        if gid in known or not _public(label, item["place"]):
            continue
        rel = relationship(item["label"], label)
        if rel not in _DIRECT and rel != "truncated":
            continue
        if rel == "truncated" and re.findall(r"\d+", label) != re.findall(r"\d+", item["label"]):
            continue
        row = dict(id=gid, ein=owner, donor=donor, label=label, year=year, filing=fid,
                   place=item["place"], street_variant=False,
                   kind={"exact": "exact", "spacing": "variant", "truncated": "expanded"}[rel])
        if not eligible(item, row):
            continue
        reports["attempts"] += 1
        proof = None
        if name_key(" ".join((first or "", second or ""))) == label:
            proof = _verify_claim(main, Path(root).resolve(), row, check_empty=True)
            if proof is None and main is not None:
                proof = repeated_payment(main, Path(root).resolve(), row)
                if proof and proof is not _NO_AMOUNT:
                    audit["repeated"].append(gid)
        if proof is _NO_AMOUNT:
            audit["neutral"].append(gid)
            continue
        if not proof:
            audit["failures"].append(gid)
            reports["unverified"] = sorted(set(reports["unverified"]) | {owner})
            continue
        seen.add(owner)
        additions[owner].append(proof)
        audit["added"].append(gid)
    if len(seen) > 1 or seen - set(item["eids"]):
        reports["competing"] = True
        audit["competing"] = sorted(seen)
    for owner, rows in additions.items():
        old.setdefault(owner, []).extend(rows)
        if reports["competing"] or reports["unverified"]:
            continue
        # Recheck only pre-existing donor gaps. Never clear dates, conflicts,
        # exclusions, prior protections or any other gate.
        gaps = ctx.get("period_gaps", {}).get(owner, [])
        direct = [r for r in rows if relationship(item["label"], r["label"]) in _DIRECT]
        closed = [y for y in gaps if any(abs(y-r["year"]) <= 1 for r in direct)]
        if closed:
            audit["closed_gaps"][owner] = closed
            remain = sorted(set(gaps) - set(closed))
            if remain:
                ctx["period_gaps"][owner] = remain
            else:
                del ctx["period_gaps"][owner]
        if len(rows) == len(old[owner]) and not gaps:
            dates = {r["year"] for r in direct}
            dates.update(f["year"] for f in ctx["filings"].get(owner, []) if f["kind"] in _SITE_KINDS)
            missing = [y for y in years if not any(abs(y-d) <= 2 for d in dates)]
            if missing:
                ctx.setdefault("period_gaps", {})[owner] = sorted(set(gaps) | set(missing))
    return ctx, audit


def donor_windows(record, owner):
    """Count distinct independent donors separately in each year, never row counts."""
    item = record["input"]
    rows = record["facts"]["corroboration"]["reports"]["verified"].get(owner, ())
    direct = [r for r in rows if eligible(item, r)
              and relationship(item["label"], r["label"]) in _DIRECT]
    return {y: {r["donor"] for r in direct if abs(y-r["year"]) <= 1} for y in item["years"]}


def selective_referrals(records, votes):
    """Only refer abstentions with a unique, eligible identity and two positive sources."""
    result = []
    for key in follow_up(records, votes):
        row = records[key]
        ctx = row["facts"]["corroboration"]
        reports = ctx["reports"]
        if reports["unverified"] or len(reports["verified"]) > 1:
            continue
        if not reports["verified"]:
            item = row["input"]
            matches = []
            for owner, facts in ctx["filings"].items():
                if (owner not in item["eids"] or owner in item["donors"]
                        or check_choice(row, owner) != "source_review"):
                    continue
                years = {f["year"] for f in facts if f["kind"] in
                         ("contact_site", "historical_name_site") and f["year"] in item["years"]}
                candidate = row["facts"]["candidates"][owner]
                registry = any(p["kind"] == "bmf_name" and p.get("status") == "01"
                               and p["place"] == item["place"] for p in candidate["bmf"])
                legal = any(p["kind"] == "returns_org_name" and p["year"] in years
                            and p["place"] == item["place"] for p in candidate["returns"])
                if years and (legal or registry):
                    matches.append(owner)
            if len(matches) == 1:
                result.append(key)
            continue
        owner, = reports["verified"]
        if check_choice(row, owner) != "source_review":
            continue
        windows = donor_windows(row, owner)
        donors = set().union(*windows.values())
        if len(donors) >= 2 or (donors and any(
                f["kind"] in ("contact_site", "historical_name_site")
                and any(abs(f["year"]-y) <= 1 for y in windows)
                for f in ctx["filings"].get(owner, ()))):
            result.append(key)
    return result
