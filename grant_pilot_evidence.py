"""Factual, read-only inputs for a blinded grant review.

The caller supplies every candidate and all holdouts. Neither the pilot label nor
a past decision is an input. Even witness.canonical is off limits: it depends on
prior resolution. A report is a donor's assertion, not an audited recipient.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import islice

from grant_evidence_keys import TYPE_WORDS, name_key, relationship, site, valid_ein
from grant_evidence_match import SUPPORT
from grant_evidence_verify import related_label


@dataclass(frozen=True)
class EvidenceRequest:
    """Use grant_evidence_keys.name_key and site for label and place.

    Include *every* donor of the target group in exclude_donors. Supply all
    held-out filings and grant IDs too so the report pool is independent.
    """

    label: str
    place: str
    year: int
    candidate_eins: tuple
    exclude_donors: frozenset = field(kw_only=True)
    exclude_filings: frozenset = field(kw_only=True)
    exclude_grant_ids: frozenset = field(kw_only=True)

    def __post_init__(self):
        if not isinstance(self.year, int) or not 1900 <= self.year <= 2200:
            raise ValueError("A filing year is required")
        for key in ("candidate_eins", "exclude_donors"):
            values = getattr(self, key)
            if isinstance(values, str):
                raise ValueError(f"{key} must be a collection")
            normalized = tuple(dict.fromkeys(valid_ein(s) for s in values))
            if "" in normalized:
                raise ValueError(f"Invalid EIN in {key}")
            object.__setattr__(self, key, normalized if key == "candidate_eins" else frozenset(normalized))
        if not self.exclude_donors:
            raise ValueError("Exclude the donor(s) of the target group")
        if isinstance(self.exclude_filings, str) or isinstance(self.exclude_grant_ids, str):
            raise ValueError("Holdouts must be collections")
        object.__setattr__(self, "exclude_filings", frozenset(self.exclude_filings))
        object.__setattr__(self, "exclude_grant_ids", frozenset(map(int, self.exclude_grant_ids)))


# All three SELECTs have an indexed first lookup. No inferred identities,
# adjudications, scores, resolution flags or control labels are projected.
IDENTITIES = """
SELECT ein,source,display_name,street,city,state,zip5,filing_id,tax_year,status,subsection
FROM org_identity WHERE ein IN ({})
AND source IN ('returns_org_name','returns_dba_name','bmf_name','bmf_sort_name')
"""
REPORTS = """
SELECT p.id,p.filing,p.donor,p.yr,p.reported,p.name1,p.name2
FROM witness w CROSS JOIN payment p ON p.id=w.id
WHERE w.place<>'' AND w.place=? LIMIT ?
"""
NEARBY = """
SELECT ein,label,place,yr,kind,ref FROM profile
WHERE place<>'' AND place=? LIMIT ?
"""
AREA = """
SELECT ein,label,place,yr,kind,ref FROM profile
WHERE place<>'' AND substr(place,1,7)=? AND label=? AND place<>? LIMIT ?
"""
MAX_SITE = 1024
YEARS = 3


def _address(street, city, state, zip5):
    address = site(street, "", city, state, zip5)
    if address:
        return address
    # Keep known geography even when the street is absent or not deliverable.
    parts = [f"{state or ''}{zip5 or ''}", city or "", street or ""]
    return "|".join(parts).upper() if any(parts) else ""


def _candidate(rows, req):
    returns, bmf = [], []
    for kind, name, street, city, state, zip5, filing, year, status, subsection in rows:
        if not name or (filing and filing in req.exclude_filings):
            continue
        fact = dict(name=name, place=_address(street, city, state, zip5), kind=kind)
        if kind.startswith("bmf_"):
            bmf.append(dict(**fact, status=status, subsection=subsection))
        elif year and filing:
            returns.append(dict(**fact, year=year, filing=filing))

    def rank(row):
        return (
            abs(row["year"] - req.year),
            row["place"] != req.place,
            row["kind"] != "returns_org_name",
            row["filing"],
            row["name"],
        )

    returns.sort(key=rank)
    bmf.sort(key=lambda r: (r["kind"], r["name"], r["place"]))
    return dict(
        returns=returns[:3], bmf=bmf[:2], donors=0, reports=[],
        omitted=dict(returns=max(0, len(returns) - 3), bmf=max(0, len(bmf) - 2), reports=0),
    )


def _reports(req, rows, candidates):
    # Per-EIN independent donors. A repeated filing is not a second donor.
    chosen = defaultdict(dict)
    for gid, filing, raw_donor, year, raw_ein, first, second in rows:
        if gid in req.exclude_grant_ids or filing in req.exclude_filings or not filing:
            continue
        donor, ein = valid_ein(raw_donor), valid_ein(raw_ein)
        if not donor or not ein or donor == ein or donor in req.exclude_donors:
            continue
        if not year or abs(year - req.year) > YEARS:
            continue
        name = " ".join(s.strip() for s in (first, second) if s and s.strip())
        relation = relationship(req.label, name_key(name))
        if relation not in SUPPORT:
            continue
        rank = (relation != "exact", abs(year - req.year), gid)
        if donor not in chosen[ein] or rank < chosen[ein][donor][0]:
            row = dict(id=gid, ein=ein, donor=donor, filing=filing, year=year, name=name, place=req.place)
            chosen[ein][donor] = rank, row

    others = []
    for ein, donors in chosen.items():
        reports = sorted(donors.values())
        if ein in candidates:
            c = candidates[ein]
            c["donors"] = len(reports)
            c["reports"] = [r for _, r in reports[:3]]
            c["omitted"]["reports"] = max(0, len(reports) - 3)
        else:
            # Prefer showing each opposing EIN once before repeating an EIN.
            others.extend((n, rank, row) for n, (rank, row) in enumerate(reports))
    return [row for _, _, row in sorted(others)]


def _shared_institution(left, right):
    # Separate chapters or campuses sometimes differ only in a local suffix.
    # This is a caution, never evidence of a shared legal identity.
    a, b = set(left.split()), set(right.split())
    common = a & b
    descriptive = common - TYPE_WORDS - {"THE", "AND", "OF", "FOR", "TO", "IN", "AT"}
    return bool(common & TYPE_WORDS and descriptive and len(common) >= 3)


def _nearby(req, rows):
    distinct = {}
    for raw_ein, name, place, year, kind, ref in rows:
        ein = valid_ein(raw_ein)
        if not ein or ein in req.candidate_eins or not name or ref in req.exclude_filings:
            continue
        if year and abs(year - req.year) > YEARS:
            continue
        relation = relationship(req.label, name)
        if not (relation in SUPPORT or related_label(req.label, name)
                or _shared_institution(req.label, name)):
            continue
        rank = (place != req.place, relation not in SUPPORT, abs(year - req.year) if year else YEARS + 1,
                kind != "return", name, ref, ein)
        if ein not in distinct or rank < distinct[ein][0]:
            row = dict(ein=ein, name=name, place=place, year=year, kind=kind, ref=ref)
            distinct[ein] = rank, row
    return [row for _, row in sorted(distinct.values())]


class PilotEvidence:
    """Use one reader per pair of read-only staging connections.

    Prime in bounded batches. Cache only source rows, never a request's
    filtered results. Different holdouts may therefore share the same site.
    """

    def __init__(self, evidence_conn, work_conn):
        self.evidence = evidence_conn
        self.work = work_conn
        self._identities = {}
        self._sites = {}
        self._areas = {}

    def prime(self, requests):
        requests = list(requests)
        missing = sorted({e for r in requests for e in r.candidate_eins} - self._identities.keys())
        for start in range(0, len(missing), 400):
            batch = missing[start:start + 400]
            sql = IDENTITIES.format(",".join("?" for _ in batch))
            by_ein = {ein: [] for ein in batch}
            for ein, *row in self.work.execute(sql, batch):
                by_ein[ein].append(row)
            self._identities.update(by_ein)
        for r in requests:
            if not r.place or not r.label:
                continue
            if r.place not in self._sites:
                args = (r.place, MAX_SITE + 1)
                self._sites[r.place] = (
                    self.evidence.execute(REPORTS, args).fetchall(),
                    self.evidence.execute(NEARBY, args).fetchall(),
                )
            key = (r.place, r.label)
            if key not in self._areas:
                args = (r.place[:7], r.label, r.place, MAX_SITE + 1)
                self._areas[key] = self.evidence.execute(AREA, args).fetchall()

    def enrich(self, request):
        self.prime([request])
        candidates = {e: _candidate(self._identities[e], request) for e in request.candidate_eins}
        reports, profiles = self._sites.get(request.place, ([], [])) if request.label else ([], [])
        area = self._areas.get((request.place, request.label), [])
        # Fail closed on oversized result sets: a partial query must never
        # make one side of a dispute look unopposed or supply selective votes.
        incomplete = [k for k, rows in (("reports", reports), ("nearby", profiles), ("area", area))
                      if len(rows) > MAX_SITE]
        if not request.label or not request.place:
            incomplete.append("missing_name_or_site")
        other = _reports(request, reports if "reports" not in incomplete else (), candidates)
        near = _nearby(request, ([] if "nearby" in incomplete else profiles)
                       + ([] if "area" in incomplete else area))
        return dict(
            candidates=candidates, other_reports=other[:4], nearby=near[:4],
            omitted=dict(other_reports=max(0, len(other) - 4), nearby=max(0, len(near) - 4),
                         incomplete=incomplete),
        )

    def enrich_many(self, requests):
        """Keep input order and bound temporary memory across large batches."""
        stream = iter(requests)
        results = []
        while batch := list(islice(stream, 64)):
            self.prime(batch)
            results.extend(self.enrich(r) for r in batch)
            self._identities.clear()
            self._sites.clear()
            self._areas.clear()
        return results
