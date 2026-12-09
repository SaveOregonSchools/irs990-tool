"""Stage recipient links with positive, dated support and explicit vetoes.

Every decision is per payment. The group and the model candidate list are
search aids only. Neither a previous selection nor a name score is a vote.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import NamedTuple

import grant_evidence_keys as keys
import grant_nonspecific_recipients as generic
from grant_ai_assist_v1 import recipient_name_nonadjudicable_reason

MAX_BLOCK = 256
MAX_AREA = 96
MAX_LEADS = 20
SUPPORT = {"exact", "spacing", "abbreviation", "truncated"}
INSTITUTION = frozenset("UNIVERSITY COLLEGE HOSPITAL SCHOOL CAMPUS MEDICAL HEALTHCARE".split())


class Profile(NamedTuple):
    ein: str
    label: str
    year: int | None
    kind: str
    ref: str
    active: int = 1


class Witness(NamedTuple):
    ein: str
    year: int
    donor: str
    grant_id: int
    canonical: int


@dataclass(frozen=True)
class Outcome:
    reason: str
    ein: str = ""
    returns: tuple = ()
    donors: tuple = ()
    register: tuple = ()
    relation: str = ""
    leads: tuple = ()

    def evidence(self):
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)


@lru_cache(maxsize=65536)
def label_hold(label):
    if keys.label_risk(label) or generic.reason(label) or recipient_name_nonadjudicable_reason(label):
        return "generic_label"
    return ""


def _family(left, right):
    """Related entities at one address require more than a building match."""
    a, b = set(left.split()), set(right.split())
    core = (a & b) - keys.TYPE_WORDS - {"AND", "OF", "IN", "THE", "AT", "FOR", "TO", "A"}
    return bool(core and (a | b) & INSTITUTION and (a ^ b) & keys.TYPE_WORDS)


def legal_relation(label, official):
    # A filed name can explicitly state its former name. Never infer this
    # from arbitrary second lines or use the former name as the current one.
    current = re.split(r" (?:FKA|F K A|FORMERLY KNOWN AS) ", official, maxsplit=1)[0]
    return keys.relationship(label, current)


def assess(label, donor, year, profiles, witnesses, *, withheld=frozenset()):
    """Use all rivals and contrary claims. Positive votes must be independent."""
    if not label or not donor or not year or not isinstance(year, int):
        return Outcome("missing_identity_or_year")
    if len(profiles) > MAX_BLOCK or len(witnesses) > MAX_BLOCK:
        return Outcome("crowded_address")
    legal = defaultdict(list)
    aliases = set()
    relatives = set()
    votes = {}
    claims = set()
    for p in profiles:
        if not p.ein or not p.label:
            continue
        relation = legal_relation(label, p.label)
        if relation not in SUPPORT:
            if _family(label, p.label):
                relatives.add(p.ein)
            continue
        if p.kind == "bmf_sort_name":
            aliases.add(p.ein)
        elif p.kind in ("return", "continuation", "bmf_name"):
            legal[p.ein].append((p, relation))
    for w in witnesses:
        if w.donor in withheld or w.donor == donor or not w.ein or not w.year:
            continue
        if abs(w.year - year) > 2:
            continue
        # Even an unconfirmed opposing report prevents an automatic choice.
        claims.add(w.ein)
        if w.donor and w.donor != w.ein and w.canonical and abs(w.year - year) <= 1:
            rank = (abs(w.year - year), w.grant_id)
            if w.donor not in votes or rank < votes[w.donor]:
                votes[w.donor] = rank

    candidates = set(legal) | claims
    leads = tuple(sorted(candidates | aliases)[:MAX_LEADS])

    def hold(reason):
        return Outcome(reason, leads=leads)

    if donor in candidates or donor in aliases:
        return hold("self_candidate")
    if len(claims) > 1:
        return hold("conflicting_donors")
    if len(candidates) > 1:
        return hold("competing_eins")
    if not legal:
        if claims:
            return hold("donor_without_legal_support")
        if aliases:
            return hold("alias_only")
        return hold("related_organization" if relatives else "no_legal_candidate")
    eid, matches = next(iter(legal.items()))
    # A BMF alternate name for a different entity is not independent proof.
    # Make related institutions earn an external witness as well as a return.
    related = bool((relatives | aliases) - {eid})
    years = {}
    bmf = []
    for p, relation in matches:
        if p.kind == "bmf_name" and p.active:
            bmf.append((p, relation))
        elif p.kind in ("return", "continuation") and p.year and abs(p.year - year) <= 1:
            key = (relation != "exact", p.kind != "return", p.ref)
            if p.year not in years or key < years[p.year][0]:
                years[p.year] = (key, p, relation)
    ordered = [years[y] for y in sorted(years, key=lambda y: (abs(y - year), y))]
    voters = tuple(t[1] for t in sorted(votes.values()))
    if related and (not voters or not ordered):
        return hold("related_organization")
    if ordered:
        first = ordered[0]
        if voters and (first[2] != "abbreviation" or len(voters) >= 2):
            # An ambiguous abbreviation needs an additional outside donor.
            needed = 2 if first[2] == "abbreviation" else 1
            return Outcome(
                "donor_and_return", eid, (first[1].ref,), voters[:needed], (), first[2], leads
            )
        if (
            year in years
            and len(ordered) >= 2
            and not related
            and all(t[2] == "exact" for t in ordered[:2])
        ):
            return Outcome(
                "two_dated_returns", eid, tuple(t[1].ref for t in ordered[:2]), (), (), "exact", leads
            )
    # Current register entries do not establish historical identity alone.
    if bmf and len(voters) >= 2 and not related:
        exact = [p.ref for p, relation in bmf if relation == "exact"]
        if exact:
            return Outcome(
                "two_donors_and_register", eid, (), voters[:2], (min(exact),), "exact", leads
            )
    return hold("insufficient_dated_support")


def input_hold(p):
    """Apply only target evidence. Never peek at masked labels or old matches."""
    if not keys.valid_ein(p["donor"]) or not p["yr"]:
        return "missing_identity_or_year"
    raw = " ".join(str(p[k] or "") for k in ("name1", "name2")).strip()
    if not raw or keys.name_key(raw) != keys.name_key(p["label"]):
        return "inconsistent_payee"
    if keys.DELIVERY.search(raw.upper()) or re.search(
        r"\b(?:FISCAL SPONSOR|ON BEHALF OF)\b", raw.upper()
    ):
        return "intermediary"
    return label_hold(keys.name_key(raw))


class Lookup:
    """Read bounded blocks. An incomplete block can generate a hold, never a win."""

    def __init__(self, db):
        self.db = db
        self.profiles = lru_cache(maxsize=8192)(self._profiles)
        self.witnesses = lru_cache(maxsize=8192)(self._witnesses)
        self._area_cached = lru_cache(maxsize=65536)(self._area)

    def _profiles(self, place):
        return [
            Profile(*t)
            for t in self.db.execute(
                """
            SELECT ein,label,yr,kind,ref,active FROM profile
            WHERE place<>'' AND place=? ORDER BY label,ein,yr,k LIMIT ?""",
                (place, MAX_BLOCK + 1),
            )
        ]

    def _witnesses(self, place, label):
        return [
            Witness(*t)
            for t in self.db.execute(
                """
            SELECT ein,yr,donor,id,canonical FROM witness
            WHERE place<>'' AND place=? AND label=? ORDER BY yr,ein,id LIMIT ?""",
                (place, label, MAX_BLOCK + 1),
            )
        ]

    def area(self, place, label):
        return self._area_cached(place[:7], label)

    def _area(self, postcode, label):
        # Allow a different historical address in the same postcode to surface
        # for review. Never treat that alternate site as an exact match.
        leads = []
        for key in dict.fromkeys((label, keys.retrieval_name(label))):
            if len(key) < 7:
                continue
            for ein, other, kind in self.db.execute(
                """
                SELECT ein,label,kind FROM profile
                WHERE place<>'' AND substr(place,1,7)=? AND label>=? AND label<?
                ORDER BY label,ein,k LIMIT ?""",
                (postcode, key, key + "~", MAX_AREA),
            ):
                if (
                    ein
                    and kind != "bmf_sort_name"
                    and ein not in leads
                    and keys.relationship(label, other) in SUPPORT
                ):
                    leads.append(ein)
        return tuple(leads[:MAX_LEADS])

    def evaluate(self, p, place, label, *, withheld=frozenset(), expand=True):
        if not place or not label:
            return Outcome("missing_address_or_name")
        reason = input_hold(p)
        if reason:
            return Outcome(reason)
        decision = assess(
            label,
            keys.valid_ein(p["donor"]),
            p["yr"],
            self.profiles(place),
            self.witnesses(place, label),
            withheld=withheld,
        )
        if not decision.ein and expand and decision.reason not in ("self_candidate", "crowded_address"):
            more = self.area(place, label)
            if more:
                leads = tuple(dict.fromkeys(more + decision.leads))[:MAX_LEADS]
                return Outcome(decision.reason, leads=leads)
        return decision
