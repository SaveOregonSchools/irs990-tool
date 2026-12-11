"""Find the grants affected by original filings discovered during a locked update."""

from array import array
from collections import defaultdict
from dataclasses import dataclass, field

from grant_candidate_reuse import LookupChanges, add_identity
import grant_filer_names as filed
import grant_identity_conflicts as conflicts
import resolve_grant_recipients as resolver


@dataclass
class EvidenceChanges:
    comparisons: set
    donors: set
    identities: LookupChanges = field(default_factory=LookupChanges)
    facts: LookupChanges = field(default_factory=LookupChanges)
    changed_profiles: bool = False


def _profiles(conn, eins):
    # The backfill reads returns using this same EIN index. Read both sides so a
    # disappearing legacy DBA invalidates grants just as an added legal name does.
    if not eins:
        return {}
    sql = filed.org_input_sql(conn, include_facts=True) + " AND r.ein=?"
    return {row["filing_id"]: row for ein in sorted(eins) for row in conn.execute(sql, (ein,))}


def apply_evidence(conn, discoveries):
    keys = {lead[:-1] for lead in discoveries.leads}
    eins = {ein for lead in discoveries.leads for ein in (lead[0], lead[-1])} if discoveries.root else set()
    donors = set(discoveries.donors)
    before = _profiles(conn, eins)
    discoveries.apply()
    after = _profiles(conn, eins)
    # Missing donor XML changes no evidence. observe() already records the attempt.
    installed = {fid for fid in donors if conn.execute(
        f"SELECT 1 FROM {filed.disclosures.SOURCES} WHERE filing_id=?", (fid,)).fetchone()}
    delta = EvidenceChanges(keys, installed)
    for fid in before.keys() | after.keys():
        old, new = before.get(fid), after.get(fid)
        if old == new:
            continue
        delta.changed_profiles = True
        facts_only = old is not None and new is not None and tuple(old)[:-2] == tuple(new)[:-2]
        changes = delta.facts if facts_only else delta.identities
        for row in (old, new):
            if row is not None:
                add_identity(changes, resolver, row["ein"], (row["org_name"], row["dba_name"]),
                             row["us_address_line1"], row["city"], row["state"], row["zip"])
    return delta


_BLOCK = 128
_BUCKET_MASK = (1 << 19) - 1


class GrantLookupBlocks:
    """A disposable index of which grant-ID ranges might use a name or street.

    Store packed block numbers and no source strings. Hash collisions only read
    extra ranges. The full normalized key is checked before invoking the matcher.
    """

    def __init__(self, conn, check_space):
        lo = conn.execute("SELECT min(id) FROM grants").fetchone()[0]
        hi = conn.execute("SELECT max(id) FROM grants").fetchone()[0]
        fits_unsigned = lo is None or (lo >= 0 and hi // _BLOCK < (1 << (8 * array("I").itemsize)))
        code = "I" if fits_unsigned else "q"
        self.postings = defaultdict(lambda: array(code))
        current = None
        pending = set()
        source = conn.execute("""
            SELECT id,business_name_line1_txt,business_name_line2_txt,
                   coalesce(us_address_line1_txt,foreign_address_line1_txt) FROM grants ORDER BY id
        """)
        for count, (gid, first, second, street) in enumerate(source):
            if count % 65536 == 0:
                check_space()
            block = gid // _BLOCK
            if block != current:
                for key in pending:
                    self.postings[key].append(current)
                pending.clear()
                current = block
            name = resolver.normalize_name(resolver.join_name(first, second))
            address = resolver.normalize_address(street)
            if name:
                pending.add(hash(("name", name)) & _BUCKET_MASK)
            if address:
                pending.add(hash(("street", address)) & _BUCKET_MASK)
        for key in pending:
            self.postings[key].append(current)

    def blocks(self, *changes):
        keys = set()
        for change in changes:
            keys.update(hash(("name", n)) & _BUCKET_MASK for n in change.names)
            keys.update(hash(("street", p[0])) & _BUCKET_MASK for p in change.street_zips)
            keys.update(hash(("street", p[0])) & _BUCKET_MASK for p in change.street_cities)
        return {block for key in keys for block in self.postings.get(key, ())}


def _ranges(values):
    start = last = None
    for value in sorted(values):
        if last is not None and value != last + 1:
            yield start, last
            start = None
        if start is None:
            start = value
        last = value
    if start is not None:
        yield start, last


def _grant_ids(conn, sql, keys):
    keys = sorted(keys)
    for start in range(0, len(keys), 400):
        group = keys[start:start + 400]
        placeholders = ",".join("?" for _ in group)
        yield from (row[0] for row in conn.execute(sql + f" IN ({placeholders})", group))


class DiscoveredGrantChecks:
    def __init__(self, check_space=lambda: None):
        self.check_space = check_space
        self.lookups = None

    def rows(self, conn, index, delta, *, filed_context):
        changed_eins = delta.identities.eins | delta.facts.eins
        comparisons = set(delta.comparisons)
        neighbors = set()
        if changed_eins:
            # A documented competitor need not share the payment's name or street.
            comparisons.update(key for key, rivals in index.comparisons.items() if not changed_eins.isdisjoint(rivals))
            # A shortened payment address can be corroborated at the reported
            # recipient's own street. A newly documented co-occupant matters there.
            for change in (delta.identities, delta.facts):
                for place in change.street_zips:
                    neighbors.update(p.ein for p in index.by_addr_zip.get(place, ()))

        resolved = resolver.RESOLVED_TABLE
        by_report = f"SELECT grant_id FROM {resolved} WHERE recipient_reported_ein"
        direct = set(_grant_ids(conn, by_report, changed_eins))
        direct.update(_grant_ids(conn, f"SELECT grant_id FROM {resolved} WHERE resolved_ein", changed_eins))
        nearby = (f"SELECT grant_id FROM {resolved} WHERE (match_status IN ('unresolved','as_filed') OR match_method IN "
                  f"('{conflicts.DOCUMENTED_REPORTED}','{conflicts.DONOR_PENDING}')) AND recipient_reported_ein")
        direct.update(_grant_ids(conn, nearby, neighbors - changed_eins))
        paying = (f"SELECT g.id FROM grants g CROSS JOIN {resolved} r ON r.grant_id=g.id "
                  "WHERE r.recipient_reported_ein<>'' AND g.filing_id")
        direct.update(_grant_ids(conn, paying, delta.donors))
        comparison_eins = {key[0] for key in comparisons}
        possible_comparison = _grant_ids(conn, by_report, comparison_eins - changed_eins)
        if changed_eins:
            if self.lookups is None:
                self.lookups = GrantLookupBlocks(conn, self.check_space)
            blocks = self.lookups.blocks(delta.identities, delta.facts)
            blocks.update(gid // _BLOCK for gid in direct)
            blocks.update(gid // _BLOCK for gid in possible_comparison)
            # Clamp the last range to SQLite's signed 64-bit rowid domain.
            ranges = ((a * _BLOCK, min((b + 1) * _BLOCK - 1, 2**63 - 1)) for a, b in _ranges(blocks))
        else:
            ranges = _ranges(direct.union(possible_comparison))
        sql, _ = resolver.grant_sql(False, 0, 0, filed_context=filed_context)
        for lo, hi in ranges:
            for row in conn.execute(sql, (lo, hi)):
                if row["grant_id"] in direct:
                    yield row
                    continue
                key = resolver.comparison_key(row)
                if (key in comparisons or delta.identities.exact_hit(*key)
                        or (key[0] and delta.facts.exact_hit(*key))):
                    yield row
