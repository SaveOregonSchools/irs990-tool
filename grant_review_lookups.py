"""Bounded, read-only searches for a supervised reviewer, never match decisions.

All keys come from the sealed payment input. A caller chooses an action, never
SQL, a search term, or a file. Reports are independent grantmakers' assertions.
Their canonical flags and previous match results are deliberately not read.
"""
from collections import defaultdict
import re

from grant_evidence_keys import label_risk, name_key, retrieval_name, valid_ein
from grant_evidence_verify import related_label
from grant_review_intake import group_label, identifier
from grant_review_retrieval import _relation, _UNIT


ACTIONS = ("name", "address", "reports", "variant", "history")
_SITE = re.compile(r"[A-Z]{2}[0-9]{5}\|[A-Z0-9 ]{1,96}\|[A-Z0-9 -]{1,144}")
_NAME = re.compile(r"[A-Z0-9 ]{1,192}")
_FILING = re.compile(r"[A-Za-z0-9_-]{1,80}")
_BUCKET = 256
_MAX_IDS = 384
_MAX_FACTS = 8
_LOCAL = """
    SELECT ein,label,place,yr,kind,ref,active FROM profile INDEXED BY profile_area
    WHERE place<>'' AND substr(place,1,7)=? AND label>=? AND label<? LIMIT ?
"""
_BUILDING = """
    SELECT ein,label,place,yr,kind,ref,active FROM profile INDEXED BY profile_site
    WHERE place<>'' AND place>=? AND place<? LIMIT ?
"""
_BY_NAME = "SELECT id FROM lookup WHERE name=? LIMIT ?"
_BY_SITE = """
    SELECT id FROM witness INDEXED BY witness_site
    WHERE place<>'' AND place=? AND label=? LIMIT ?
"""
# The payment ID is a local join key, never a returned fact. Reconstruct the
# actual name from both filed lines before trusting a pointer in either index.
_PAYMENT = """
    SELECT w.ein,w.label,w.place,w.yr,w.donor,p.filing,p.reported,p.name1,p.name2
    FROM witness w CROSS JOIN payment p ON p.id=w.id
    WHERE w.id=? AND w.donor=p.donor AND w.yr=p.yr
"""
_EXPANSIONS = (
    ("YMCA", "YOUNG MENS CHRISTIAN ASSOCIATION"),
    ("YWCA", "YOUNG WOMENS CHRISTIAN ASSOCIATION"),
    ("BGC", "BOYS AND GIRLS CLUB"), ("HS", "HIGH SCHOOL"),
    ("FNDN", "FOUNDATION"), ("FDT", "FOUNDATION"), ("ISD", "INDEPENDENT SCHOOL DISTRICT"),
    ("ST", "SAINT"), ("MT", "MOUNT"), ("INTL", "INTERNATIONAL"),
    ("USA", "UNITED STATES OF AMERICA"), ("NYC", "NEW YORK CITY"),
)


def _variants(label):
    # Expand or compress one complete phrase at a time. Never trim a campus,
    # program, numbered chapter or legal role to get a more popular result.
    found = {label, retrieval_name(label)}
    text = " " + label + " "
    for a, b in _EXPANSIONS:
        for source, target in ((a, b), (b, a)):
            if f" {source} " in text:
                found.add(text.replace(f" {source} ", f" {target} ", 1).strip())
    if len(found) > 8:
        raise OverflowError
    return sorted(found)


def _bucket(db, sql, *args):
    rows = db.execute(sql, (*args, _BUCKET + 1)).fetchall()
    if len(rows) > _BUCKET:
        raise OverflowError
    return rows


def _public(label, place):
    return (isinstance(label, str) and bool(_NAME.fullmatch(label))
            and isinstance(place, str) and bool(_SITE.fullmatch(place))
            and not group_label(label) and not identifier(label)[0]
            and not identifier(place.split("|")[-1])[0])


def _safe_date(year):
    return type(year) is int and 1900 <= year <= 2200


def _distance(year, years):
    return min(abs(year - y) for y in years) if year is not None else 999


def _reports(evidence, index, words, place, years, donors, filings, excluded):
    ids = set()
    for word in words:
        ids.update(g for g, in _bucket(evidence, _BY_SITE, place, word))
        if index is not None:
            ids.update(g for g, in _bucket(index, _BY_NAME, word.replace(" ", "")))
    if len(ids) > _MAX_IDS:
        raise OverflowError
    keys = {word.replace(" ", "") for word in words}
    region, city, _ = place.split("|")
    # One observation per independent source and recipient. Select the closest
    # applicable year, avoiding a false consensus from one repeat grantmaker.
    found = {}
    for gid in sorted(ids - excluded):
        row = evidence.execute(_PAYMENT, (gid,)).fetchone()
        if not row:
            continue
        ein, label, site, year, donor, filing, reported, first, second = row
        if (not filing or not _FILING.fullmatch(filing) or filing in filings
                or not donor or valid_ein(donor) != donor
                or donor in donors or donor == ein or not ein or valid_ein(ein) != ein
                or ein in donors or valid_ein(reported) != ein or not _safe_date(year)
                or _distance(year, years) > 4 or not _public(label, site)
                or label.replace(" ", "") not in keys
                or name_key(" ".join((first or "", second or ""))) != label):
            continue
        area, town, _ = site.split("|")
        if area[:2] != region[:2] or (area != region and town != city):
            continue
        rank = (site != place, _distance(year, years), -year, gid)
        if (ein, donor) not in found or rank < found[ein, donor][0]:
            fact = dict(ein=ein, name=label, site=site, source="report", year=year, filing=filing)
            found[ein, donor] = rank, fact
    return [fact for _, fact in found.values()]


def _profiles(evidence, action, item, words, donors, filings, reports):
    place = item["place"]
    streets = {place}
    owners = set(item.get("eids", ())) - donors
    rows = []
    if action in ("name", "variant"):
        # A same-city donor report can lead to a different postcode. Search
        # for independent identities there, without treating it as a site match.
        areas = {place[:7]} | {r["site"][:7] for r in reports}
        if len(areas) > 6:
            raise OverflowError
        for area in sorted(areas):
            for word in words:
                rows.extend(_bucket(evidence, _LOCAL, area, word, word + "~"))
    if action == "history":
        streets.update(r["site"] for r in reports)
        owners.update(r["ein"] for r in reports)
        if len(streets) > 6:
            raise OverflowError
    if action != "name":
        for street in sorted(streets):
            base = _UNIT.sub("", street)
            for row in _bucket(evidence, _BUILDING, base, base + "~"):
                site = row[2]
                if site in (street, base) or (street == base and _UNIT.sub("", site) == base):
                    rows.append(row)
    # A legacy header may split the official name across two columns. Prefer
    # the complete continuation and do not present the prefix as a legal alias.
    extended = {(e, ref) for e, _, _, _, kind, ref, _ in rows if kind == "continuation"}
    label = item["label"]
    for ein, other, site, year, kind, ref, active in rows:
        if (not active or not ein or valid_ein(ein) != ein or ein in donors or ref in filings
                or not _public(other, site)):
            continue
        if kind in ("return", "continuation"):
            if (not _safe_date(year) or not ref or not _FILING.fullmatch(ref)
                    or (kind == "return" and (ein, ref) in extended)):
                continue
        elif kind not in ("bmf_name", "bmf_sort_name") or year is not None:
            continue
        if other not in words:
            if action == "name":
                continue
            if action == "history":
                if ein not in owners or kind == "bmf_sort_name":
                    continue
            elif (not _relation(label, other, place[:2])
                  and not (action == "address" and related_label(label, other)
                           and re.findall(r"\d+", label) == re.findall(r"\d+", other))):
                continue
        fact = dict(ein=ein, name=other, site=site, source=kind, year=year)
        if year is not None:
            fact["filing"] = ref
        yield fact


def _select(facts, item, years, history):
    def rank(row):
        return (row["site"] != item["place"], row["name"] != item["label"],
                row["source"] in ("report", "bmf_sort_name"), _distance(row["year"], years),
                -(row["year"] or 0), row["ein"], row["name"], row["site"],
                row["source"], row.get("filing", ""))

    groups = defaultdict(list)
    seen = set()
    for row in sorted(facts, key=rank):
        key = (row["ein"], row["source"], row["name"], row["site"],
               row.get("filing") if row["source"] == "report" else None)
        if key in seen:
            continue
        seen.add(key)
        groups[row["ein"]].append(row)
    if len(groups) > _MAX_FACTS:
        return []
    # Show rivals before repeating an owner. History uses remaining slots
    # for dated observations, even if a return reused an earlier name.
    chosen = [rows[i] for i in range(_MAX_FACTS) for rows in groups.values()
              if i < len(rows)][:_MAX_FACTS]
    if history and len(chosen) < _MAX_FACTS:
        for row in sorted(facts, key=rank):
            if row not in chosen:
                chosen.append(row)
                if len(chosen) == _MAX_FACTS:
                    break
    return chosen


def lookup(evidence, item, action, names):
    """Return at most eight public leads. Missing exclusions and broad searches fail closed."""
    if action not in ACTIONS:
        raise ValueError("Unsupported evidence lookup")
    if names is not None and names.evidence is not evidence:
        raise ValueError("Unpaired evidence and name index")
    label, place = item.get("label"), item.get("place")
    if (not _public(label, place) or label_risk(label) or item.get("mismatch")
            or item.get("noncanonical") or item.get("quarantined_count")):
        return []
    for field in ("donors", "target_donors", "filings", "excluded_ids", "ids", "years"):
        if not isinstance(item.get(field), (list, set, tuple, frozenset)) or not item[field]:
            return []
    donors = {valid_ein(d) for d in (*item["donors"], *item["target_donors"])}
    filings, years = set(item["filings"]), set(item["years"])
    if "" in donors or not all(filings) or not all(map(_safe_date, years)):
        return []
    try:
        excluded = {int(i) for i in (*item["excluded_ids"], *item["ids"])}
        words = _variants(label) if action == "variant" else [label]
        reports = []
        if action != "address":
            reports = _reports(evidence, names.index if names else None, words, place, years,
                               donors, filings, excluded)
        facts = list(reports) if action in ("reports", "variant") else []
        if action != "reports":
            facts.extend(_profiles(evidence, action, item, words, donors, filings, reports))
    except (OverflowError, TypeError, ValueError):
        return []
    return _select(facts, item, years, action == "history")
