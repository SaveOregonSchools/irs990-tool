"""Candidate lookup dependencies and certified reuse across staged grant workspaces."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import itertools
import json
from pathlib import Path
import sqlite3

import grant_ai_assist_v1 as enhanced


@dataclass
class LookupChanges:
    eins: set = field(default_factory=set)
    names: set = field(default_factory=set)
    street_zips: set = field(default_factory=set)
    street_cities: set = field(default_factory=set)
    token_zips: set = field(default_factory=set)
    token_states: set = field(default_factory=set)

    def add(self, ein, name, street, city, state, zipcode, *, tokens=False):
        if ein:
            self.eins.add(ein)
        if name:
            self.names.add(name)
        if street and zipcode:
            self.street_zips.add((street, zipcode))
        if street and city and state:
            self.street_cities.add((street, city, state))
        if tokens and name:
            # The identity index stores all of its tokens. Only the signature
            # side limits token fallback to its first four distinctive tokens.
            for token in enhanced.name_tokens(name):
                if zipcode:
                    self.token_zips.add((token, zipcode))
                if state:
                    self.token_states.add((token, state))

    def exact_hit(self, ein, name, street, city, state, zipcode):
        return (ein in self.eins or name in self.names or
                (street, zipcode) in self.street_zips or
                (street, city, state) in self.street_cities)

    def affects_signature(self, row):
        if self.exact_signature_hit(row):
            return True
        if row["candidate_generation_phase"] == "fast" and row["candidate_count"] > 0:
            return False
        zipcode = enhanced.clean_text(row["zip5"])
        keys, geo = (self.token_zips, zipcode) if zipcode else (self.token_states, enhanced.clean_text(row["state"]))
        return bool(geo and any((token, geo) in keys for token in
                                enhanced.distinctive_name_tokens(enhanced.clean_text(row["recipient_name_norm"]), 4)))

    def exact_signature_hit(self, row):
        return self.exact_hit(enhanced.digits9(row["reported_ein"]), *(
            enhanced.clean_text(row[col]) for col in ("recipient_name_norm", "street_norm", "city", "state", "zip5")
        ))


def add_identity(changes, matcher, ein, names, street, city, state, zipcode):
    ein = matcher.digits9(ein)
    if not ein:
        return
    for name in names:
        normalized = matcher.normalize_name(name)
        if not normalized:
            continue
        changes.add(ein, normalized, matcher.normalize_address(street),
                    matcher.clean_text(city).upper(), matcher.clean_text(state).upper(), matcher.zip5(zipcode),
                    tokens=matcher is enhanced)


IDENTITY_COLUMNS = ("identity_key", "ein", "source", "source_rank", "legal_name", "display_name",
                    "name_norm", "street", "street_norm", "city", "state", "zip5", "tax_year")
CANDIDATE_COLUMNS = ("signature_hash", "candidate_id", "candidate_rank", "identity_id", "ein",
                     "candidate_name", "source", "source_rank", "street", "city", "state", "zip5",
                     "name_score", "address_score", "zip_match", "city_state_match", "state_match",
                     "exact_name", "exact_address", "reported_ein_match", "candidate_score", "candidate_reason")
RECEIPTS = "grant_work.grant_candidate_reuse_receipt"
_RECEIPT_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def add_to_digest(digest, values):
    digest.update(_RECEIPT_ENCODER.encode(values).encode("utf-8"))
    digest.update(b"\n")


def identity_profiles(conn, digest):
    """Stream actual identity and token inputs in a stable logical order."""
    # The matching runner permits SQLite to spill this sort to disk. Read in
    # physical ID order so millions of random identity and token lookups become
    # adjacent reads, then emit one record per identity in logical key order.
    file_sort = (conn.execute("PRAGMA temp_store").fetchone()[0] == 1
                 and all(row[0] != "TEMP_STORE=3" for row in conn.execute("PRAGMA compile_options")))
    if file_sort:
        sql = f"""
            SELECT {', '.join('i.' + col for col in IDENTITY_COLUMNS)}, i.identity_id,
                   (SELECT json_group_array(json_array(token,state,zip5)) FROM (
                        SELECT t.token,t.state,t.zip5 FROM grant_work.org_identity_token t
                        WHERE t.identity_id=i.identity_id AND t.token IS NOT NULL ORDER BY t.token
                   ))
            FROM grant_work.org_identity i NOT INDEXED ORDER BY i.identity_key
        """
        try:
            rows = conn.execute(sql)
        except sqlite3.OperationalError as exc:
            if "no such function: json_" not in str(exc).lower():
                raise
        else:
            for row in rows:
                identity = tuple(row[:-2])
                tokens = tuple(tuple(item) for item in json.loads(row[-1]))
                add_to_digest(digest, (row[-2], identity, tokens))
                yield identity[0], identity, tokens
            return

    # Preserve bounded streaming for memory-only connections and SQLite builds
    # without JSON functions. Both paths produce the original certificate bytes.
    sql = f"""
        SELECT {', '.join('i.' + col for col in IDENTITY_COLUMNS)}, i.identity_id,
               t.token, t.state, t.zip5
        FROM grant_work.org_identity i
        LEFT JOIN grant_work.org_identity_token t ON t.identity_id=i.identity_id
        ORDER BY i.identity_key, t.token
    """
    for key, group in itertools.groupby(conn.execute(sql), key=lambda r: r[0]):
        first = next(group)
        identity = tuple(first[:len(IDENTITY_COLUMNS)])
        tokens = tuple(tuple(r[-3:]) for r in itertools.chain((first,), group) if r[-3] is not None)
        # Bind physical IDs in the receipt because stored candidates reference
        # them. Compare logical profiles across generations and remap IDs on copy.
        add_to_digest(digest, (first[len(IDENTITY_COLUMNS)], identity, tokens))
        yield key, identity, tokens


def mark_profile(changes, profile):
    _, values, tokens = profile
    row = dict(zip(IDENTITY_COLUMNS, values))
    changes.add(row["ein"], row["name_norm"], row["street_norm"], row["city"], row["state"], row["zip5"])
    for token, state, zipcode in tokens:
        if zipcode:
            changes.token_zips.add((token, zipcode))
        if state:
            changes.token_states.add((token, state))


def compare_identities(target, previous=None):
    new_digest, old_digest = hashlib.sha256(), hashlib.sha256()
    new_profiles = identity_profiles(target, new_digest)
    changes = LookupChanges()
    if previous is None:
        for _ in new_profiles:
            pass
    else:
        old_profiles = identity_profiles(previous, old_digest)
        old, new = next(old_profiles, None), next(new_profiles, None)
        while old is not None or new is not None:
            if new is None or (old is not None and old[0] < new[0]):
                mark_profile(changes, old)
                old = next(old_profiles, None)
            elif old is None or new[0] < old[0]:
                mark_profile(changes, new)
                new = next(new_profiles, None)
            else:
                if old != new:
                    mark_profile(changes, old)
                    mark_profile(changes, new)
                old, new = next(old_profiles, None), next(new_profiles, None)
    return new_digest.hexdigest(), old_digest.hexdigest(), changes


def candidate_digest(conn):
    digest = hashlib.sha256()
    # A balanced positive result also certifies that fast found nothing.
    # Bind that fact per signature; totals alone cannot prove which rows had it.
    queries = (
        "SELECT signature_hash, candidate_generation_phase, candidate_count "
        "FROM grant_work.grant_recipient_signature ORDER BY signature_hash",
        f"SELECT {', '.join(CANDIDATE_COLUMNS)} FROM grant_work.grant_recipient_ai_candidate "
        "ORDER BY signature_hash, candidate_rank, candidate_id",
    )
    for sql in queries:
        cursor = conn.execute(sql)
        cursor.row_factory = None
        for row in cursor:
            add_to_digest(digest, row)
    return digest.hexdigest()


def record_receipt(conn, run_id, identity_hash):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {RECEIPTS} (
        run_id TEXT PRIMARY KEY, identity_sha256 TEXT NOT NULL, candidates_sha256 TEXT NOT NULL
    )""")
    conn.execute(f"INSERT INTO {RECEIPTS} VALUES (?,?,?)", (run_id, identity_hash, candidate_digest(conn)))


def open_baseline(path, target_paths):
    path = Path(path).resolve(strict=True)
    if any(path.samefile(Path(target)) for target in target_paths):
        raise ValueError("The prior workspace must be separate from both staging databases.")
    conn = sqlite3.connect(":memory:", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("ATTACH DATABASE ? AS grant_work", (path.as_uri() + "?mode=ro",))
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return conn
    except BaseException:
        conn.close()
        raise


def verify_baseline(conn, fast, balanced, current_config):
    if not conn.execute("SELECT 1 FROM grant_work.sqlite_schema WHERE type='table' AND name=?",
                        (RECEIPTS.split(".")[1],)).fetchone():
        raise ValueError("The prior workspace needs a completed --stable-order fast and balanced baseline.")
    receipt = conn.execute(f"SELECT * FROM {RECEIPTS} WHERE run_id=?", (balanced["run_id"],)).fetchone()
    if receipt is None:
        raise ValueError("The prior balanced run has no candidate reuse receipt.")
    for phase in (fast, balanced):
        config = json.loads(phase["config_json"])
        if config.get("stable_order") is not True or config.get("identity_sha256") != receipt["identity_sha256"]:
            raise ValueError("Prior candidate certification does not match the run's identity snapshot.")
    source = fast if current_config["candidate_mode"] == "fast" else balanced
    config = json.loads(source["config_json"])
    if any(config.get(key) != value for key, value in current_config.items() if key != "identity_sha256"):
        raise ValueError("Candidate ranking settings differ from the certified prior workspace.")
    if receipt["candidates_sha256"] != candidate_digest(conn):
        raise ValueError("Prior candidate rows have changed since certification.")
    return receipt["identity_sha256"]


def chunked(rows, size=300):
    rows = iter(rows)
    while batch := list(itertools.islice(rows, size)):
        yield batch


def filed_candidate_missing(previous, prior, limit):
    """Only a full ranked list can have displaced an identity at the cutoff."""
    reported = prior["reported_ein"]
    if not reported:
        return False
    if not enhanced.usable_reported_ein(reported):
        return True
    if prior["candidate_count"] < limit:
        return False
    return bool(previous.execute(
        """SELECT 1 WHERE NOT EXISTS (
               SELECT 1 FROM grant_work.grant_recipient_ai_candidate
               WHERE signature_hash=? AND ein=? AND reported_ein_match=1)
           AND EXISTS (SELECT 1 FROM grant_work.org_identity WHERE ein=?)""",
        (prior["signature_hash"], reported, reported),
    ).fetchone())


def reuse_candidates(target, previous, changes, signatures, mode, *, limit):
    """Yield (signature, count) for proven reuse, or (signature, None) to score."""
    for batch in chunked(signatures):
        hashes = [row["signature_hash"] for row in batch]
        ph = ",".join("?" for _ in hashes)
        old = {r["signature_hash"]: r for r in previous.execute(
            f"SELECT * FROM grant_work.grant_recipient_signature WHERE signature_hash IN ({ph})", hashes)}
        reuse = {}
        for sig in batch:
            key = sig["signature_hash"]
            prior = old.get(key)
            if prior is None or any(prior[k] != sig[k] for k in enhanced.CANDIDATE_SIGNATURE_FINGERPRINT_COLUMNS):
                continue
            if filed_candidate_missing(previous, prior, limit):
                continue
            if mode == "fast":
                if not changes.exact_signature_hit(sig):
                    reuse[key] = prior["candidate_count"] if prior["candidate_generation_phase"] == "fast" else 0
            elif prior["candidate_generation_phase"] == "balanced" and not changes.affects_signature(prior):
                reuse[key] = prior["candidate_count"]
        copy_keys = [key for key, count in reuse.items() if count]
        if copy_keys:
            copy_candidates(target, previous, copy_keys)
        for sig in batch:
            yield sig, reuse.get(sig["signature_hash"])


def copy_candidates(target, previous, hashes):
    marks = ",".join("?" for _ in hashes)
    columns = CANDIDATE_COLUMNS + ("created_at",)
    rows = previous.execute(f"""
        SELECT {', '.join('c.' + col for col in columns)}, i.identity_key
        FROM grant_work.grant_recipient_ai_candidate c
        LEFT JOIN grant_work.org_identity i ON i.identity_id=c.identity_id
        WHERE c.signature_hash IN ({marks})
    """, hashes)
    insert = f"INSERT INTO grant_work.grant_recipient_ai_candidate ({', '.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
    id_index = columns.index("identity_id")
    for batch in chunked(rows):
        keys = list({r["identity_key"] for r in batch})
        ph = ",".join("?" for _ in keys)
        current = dict(target.execute(f"SELECT identity_key,identity_id FROM grant_work.org_identity WHERE identity_key IN ({ph})", keys))
        if len(current) != len(keys):
            raise ValueError("A reused candidate has a missing source identity.")
        values = []
        for r in batch:
            record = list(r[:-1])
            record[id_index] = current[r["identity_key"]]
            values.append(record)
        target.executemany(insert, values)
