"""Source evidence for an inferred recipient EIN in the supervised staging review."""
from functools import lru_cache
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from grant_evidence_keys import TYPE_WORDS, label_risk, name_key, relationship, valid_ein
from grant_evidence_verify import related_label
from grant_pilot_headers import _verify
from grant_review_corroboration import verify
from grant_review_name_variants import _titles, variation
from grant_review_retrieval import _relation, _UNIT
from grant_review_years import repeated_payment

_CANONICAL = """SELECT c.filing_id, r.source_file, c.tax_year
 FROM canonical_by_ein_year c JOIN returns r
 ON r.filing_id=c.filing_id AND r.ein=c.ein AND r.tax_year=c.tax_year
 WHERE c.ein=? ORDER BY c.tax_year DESC, c.filing_id"""
_SELECT = """SELECT ein,label,place,kind,ref,yr FROM profile
 WHERE place<>'' AND active=1 AND kind IN ('return','continuation','bmf_name') AND """
_MAX_NEIGHBORS = 1024
_PARENTS = re.compile(r"\b(?:PTA|PTO|PARENT TEACHER (?:ASSOCIATION|ORGANIZATION))\b")
_LOCAL = re.compile(r"^[A-Z]{2}\d{5}\|[^|]+\|[^|]+$")
_EXACT = {"exact", "spacing"}
_ROLE = {"FOUNDATION", "AUXILIARY", "ALUMNI", "ENDOWMENT", "TRUSTEES", "FRIENDS", "CHARITIES"}


@lru_cache(maxsize=65536)
def _names(payee, source, state):
    if not payee or not source:
        return ""
    relation = relationship(payee, source)
    if relation in _EXACT:
        return relation
    if label_risk(payee) or label_risk(source):
        return ""
    # A grant can call the school's parent organization a PTA or PTO. Keep
    # all school-identifying words; compare every competing parent organization.
    if _PARENTS.search(payee) and _PARENTS.search(source):
        a, b = (_PARENTS.sub("PARENT TEACHER", s) for s in (payee, source))
        if _relation(a, b, state) or variation(a, b):
            return "parent_teacher_name"
    if min(len(payee), len(source)) >= 10:
        a, b = payee.split(), source.split()
        longer, shorter = sorted((a, b), key=len, reverse=True)
        if (len(shorter) >= 2 and len(longer) == len(shorter) + 1 and any(
                word in {"THE", "OF"} and 0 < i < len(longer)-1 and longer[:i]+longer[i+1:] == shorter
                for i, word in enumerate(longer))):
            return "connecting_word"
    return variation(payee, source) or _relation(payee, source, state)


def _location(target, found):
    if not (_LOCAL.fullmatch(target or "") and _LOCAL.fullmatch(found or "")):
        return ""
    tz, town, street = target.split("|")
    fz, city, road = found.split("|")
    if tz[:2] != fz[:2]:
        return ""
    if tz != fz and town != city:
        return ""
    street, road = (re.sub(r" (?:STE|NO) (\d+[A-Z]?)$", r" STE \1", v) for v in (street, road))
    if street == road:
        return "street"
    if _UNIT.sub("", street) == _UNIT.sub("", road):
        return "unit_conflict" if _UNIT.search(street) and _UNIT.search(road) else "missing_unit"
    return "locality"


def _distinctive(label):
    words = set(label.split()) - TYPE_WORDS - {
        "THE", "FOR", "AND", "OF", "AT", "IN", "TO", "A", "AMERICAN", "NATIONAL",
        "FIRST", "UNITED", "COMMUNITY", "LOCAL", "PUBLIC", "INTERNATIONAL",
    }
    return len(words) >= 2 and len(label.replace(" ", "")) >= 14


def _strength(relation, location, label):
    if not relation or label_risk(label):
        return 0
    if location in {"street", "missing_unit"}:
        # Missing units are fine for whole-title matches. PTA/PTO conversion
        # and spelling changes need a specific building, too.
        return 4 if location == "street" else 3
    if location == "locality" and relation in _EXACT and _distinctive(label):
        return 1
    return 0


def _subsections(entry):
    return {row["subsection"] for row in entry.get("bmf", ())
            if row["kind"] == "bmf_name" and row.get("status") == "01" and row.get("subsection")}


def _charitable_affiliate(payee, other_name, primary, alternate):
    """A grant to an operating club can be administered by its related charity."""
    charity_words = {"CHARITIES", "CHARITABLE", "FOUNDATION", "ENDOWMENT"}
    target, rival = set(payee.split()), set(other_name.split())
    if target & charity_words or not rival & charity_words:
        return False
    operating = _subsections(primary)
    if len(operating) != 1 or "03" in operating or _subsections(alternate) != {"03"}:
        return False
    shared = (target & rival) - TYPE_WORDS - {"OF", "THE", "AND", "FOR", "CLUB", "CITY", "COUNTY"}
    return len(shared) >= 2


def _stored_register(evidence, candidate, owner):
    for entry in candidate.get("bmf", ()):
        if entry["kind"] != "bmf_name" or entry.get("status") != "01" or not entry["place"]:
            continue
        rows = evidence.execute(_SELECT + "place=? AND label=? AND kind='bmf_name' AND ein=?",
                                (entry["place"], name_key(entry["name"]), owner))
        yield from rows


def _neighbors(evidence, target, label):
    """Use the building index for all tenants, and the ZIP/name index for namesakes."""
    base = _UNIT.sub("", target)
    by_building = evidence.execute(_SELECT + "place>=? AND place<? LIMIT ?",
                                   (base, base + "~", _MAX_NEIGHBORS + 1)).fetchall()
    by_zip = evidence.execute(_SELECT + "substr(place,1,7)=? AND label=? LIMIT ?",
                              (target[:7], label, _MAX_NEIGHBORS + 1)).fetchall()
    return by_building + by_zip, max(len(by_building), len(by_zip)) > _MAX_NEIGHBORS


def _titles_for_header(root, header, read_dba):
    raw = name_key(header["name"])
    legal, sep, alias = raw.partition(" DBA ")
    names = {name_key(legal), name_key(alias), name_key(header.get("dba"))} - {""}
    if read_dba:
        try:
            legal, aliases, _ = _titles(root, header)
            names.update([legal, *aliases])
            names.update(f"{legal} DBA {dba}" for dba in aliases)
        except (OSError, ValueError, ET.ParseError):
            pass
    if sep:  # Some grantmakers reproduce the legal name followed by its DBA.
        names.add(raw)
    return names


def _neighbor_titles(main, root, rows, target):
    """Reconcile local return labels with canonical XML including explicit trade names.

    A first line can be a truncated university name. Its second line can,
    for example, distinguish a foundation from the university itself.
    """
    seen = {}
    for ein, title, address, kind, filing, year in rows:
        loc = _location(target, address)
        if kind not in {"return", "continuation", "returns_org_name", "returns_dba_name"} or loc not in {
                "street", "missing_unit", "unit_conflict"}:
            yield ein, title, address, kind, filing, year
            continue
        key = (ein, filing, year)
        if key not in seen:
            row = main.execute("""SELECT r.source_file FROM canonical_by_ein_year c JOIN returns r
                ON r.filing_id=c.filing_id AND r.ein=c.ein AND r.tax_year=c.tax_year
                WHERE c.ein=? AND c.tax_year=? AND c.filing_id=?""", (ein, year, filing)).fetchone()
            if not row:
                seen[key] = None
            else:
                _, header = _verify((root, filing, row[0], ein, year, {(ein, year)}))
                seen[key] = None if header["issue"] else (_titles_for_header(root, header, True), header["place"])
        verified = seen[key]
        if verified is None:
            yield ein, title, address, kind, filing, year
        else:
            for name in sorted(verified[0]):
                yield ein, name, verified[1], kind, filing, year


def _reports(main, root, item, owner, record):
    report_set = record["facts"].get("corroboration", {}).get("reports", {})
    blocked = set(item.get("target_donors", ())) | set(item.get("donors", ())) | {owner}
    excluded = set(item.get("ids", ())) | set(item.get("excluded_ids", ()))
    for row in report_set.get("verified", {}).get(owner, ()):
        if (row["id"] in excluded or row["filing"] in item["filings"] or row["donor"] in blocked
                or row["ein"] != owner or row["place"] != item["place"]
                or relationship(row["label"], item["label"]) not in _EXACT):
            continue
        try:
            checked = (repeated_payment if row.get("repeated") else verify)(main, root, row)
        except (ValueError, OSError, ET.ParseError):
            continue
        if isinstance(checked, dict) and (checked["sha256"], checked["ordinal"]) == (row["sha256"], row["ordinal"]):
            yield checked


def evaluate(main, evidence, root, item, owner, record, *, verified_reports=None):
    """Evaluate a selected EIN against the payee and local alternatives.

    The caller handles protected decisions, group membership, intake and model
    receipts. A passing result with challenge reasons requires a second vote.
    An existing signed assessment may supply independently reverified donor rows.
    """
    result = dict(passed=False, issues=[], challenge_reasons=[], grounds=[], rivals=[], reports=[], filings=[])
    candidate = record["facts"]["candidates"].get(owner, {})
    place, label = item["place"], item["label"]
    if (valid_ein(owner) != owner or not owner or owner not in item["eids"] or not label
            or owner in set(item["donors"]) | set(item["target_donors"])):
        result["issues"] = ["invalid_choice"]
        return result
    competing_reports = record["facts"].get("corroboration", {}).get("reports", {})
    if competing_reports.get("competing") or set(competing_reports.get("verified", {})) - {owner}:
        result["issues"] = ["different_reported_identity"]
        return result
    root = Path(root).resolve()
    reports = list(_reports(main, root, item, owner, record) if verified_reports is None else verified_reports)
    result["reports"] = sorted({r["id"] for r in reports})
    local_search = bool(_LOCAL.fullmatch(place or ""))
    neighbors, overflow = _neighbors(evidence, place, label) if local_search else ([], False)
    if overflow:
        result["issues"] = ["unreviewed_address_candidates"]
        return result
    ground = result["grounds"]
    names_seen, states = set(), set()
    canonical = {}
    for fid, path, year in main.execute(_CANONICAL, (owner,)):
        if fid in item["filings"]:
            continue
        _, header = _verify((root, fid, path, owner, year, {(owner, year)}))
        if header["issue"]:
            continue
        location = _location(place, header["place"])
        # Look up an alternate filed title at this building when the legal
        # title alone would leave the match unexplained.
        names = _titles_for_header(root, header, False)
        expand = location in {"street", "missing_unit"} and not any(_names(label, n, place[:2]) for n in names)
        if expand:
            names = _titles_for_header(root, header, True)
        canonical[fid] = (names, header["place"], year)
    sources = [(name, address, "return", fid, year)
               for fid,(names,address,year) in canonical.items() for name in sorted(names)]
    sources.extend((name, addr, kind, ref, year) for eid, name, addr, kind, ref, year
                   in _stored_register(evidence, candidate, owner))
    for name, addr, kind, ref, year in sources:
        relation = _names(label, name, place[:2])
        loc = _location(place, addr)
        names_seen.add(name)
        if addr:
            states.add(addr[:2])
        strength = _strength(relation, loc, label)
        if strength:
            ground.append(dict(kind=kind, ref=ref, year=year, name=name, relation=relation, location=loc,
                               strength=strength))
    # A source grant can distinguish a changed street or an old name, but it
    # cannot promote an unrelated legal entity or override contrary geography.
    if reports and not label_risk(label) and any(_names(label, n, place[:2]) for n in names_seen) and (
            not states or place[:2] in states):
        ground.append(dict(kind="reported_by_grantmaker", ref=str(reports[0]["id"]),
                           year=reports[0]["year"], name=reports[0]["label"],
                           relation="exact", location="street", strength=3))
    if not ground:
        result["issues"] = ["insufficient_recipient_identity"]
        return result
    best = max(g["strength"] for g in ground)
    result["filings"] = sorted({g["ref"] for g in ground if g["kind"] == "return"})
    rivals = {}
    # The frozen shortlist can include candidates elsewhere in the same city
    # or a DBA that is absent from the return-name and ZIP indexes.
    for ein, entry in record["facts"]["candidates"].items():
        if ein != owner:
            for src in (*entry.get("returns", ()), *entry.get("bmf", ())):
                if src["kind"] in ("returns_org_name", "returns_dba_name", "bmf_name"):
                    if src["kind"] == "bmf_name" and src.get("status") != "01":
                        continue
                    neighbors.append((ein, name_key(src["name"]), src["place"], src["kind"],
                                      src.get("filing", ""), src.get("year")))
    years = set(item.get("years", ()))
    affiliate_conflict = False
    others = (row for row in neighbors if row[0] != owner and valid_ein(row[0]))
    for ein, title, addr, kind, ref, year in _neighbor_titles(main, root, others, place):
        loc = _location(place, addr)
        if not loc:
            continue
        for name in {title, *title.split(" DBA ")}:
            relation = _names(label, name, place[:2])
            strength = _strength(relation, loc, label)
            # A related legal vehicle sharing the site is a specific alternative
            # for a parent or operating name. Preserve an explicit payee role.
            close_role = (loc in {"street", "missing_unit"} and not _PARENTS.search(label)
                          and not set(label.split()) & _ROLE and related_label(label, name))
            affiliate = (kind == "return" and year in years and loc in {"street", "missing_unit"}
                         and _charitable_affiliate(label, name, candidate,
                                                 record["facts"]["candidates"].get(ein, {})))
            affiliate_conflict |= affiliate
            if affiliate or strength >= best or close_role or (best <= 3 and loc == "unit_conflict" and relation in _EXACT):
                rivals.setdefault(ein, []).append(dict(name=name, location=loc, relation=relation or "related_role",
                                                       ref=ref, strength=strength))
    result["rivals"] = sorted(rivals)
    # Two organizations that both fit the whole payee at the same address
    # need documentary resolution. Agreements cannot distinguish the pair.
    if affiliate_conflict:
        result["issues"] = ["charitable_affiliate_same_site"]
    elif any(max(r["strength"] for r in matches) >= best for matches in rivals.values()):
        result["issues"] = ["competing_recipient_identity"]
    elif set(rivals) - set(item["eids"]):
        result["issues"] = ["competing_recipient_outside_packet"]
    elif rivals:
        result["challenge_reasons"] = ["competing_recipient_role"]
    result["passed"] = not result["issues"]
    return result
