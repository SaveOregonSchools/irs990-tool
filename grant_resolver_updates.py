"""Certify first-pass matches and selectively refresh them in a staged main database."""

from contextlib import closing
import hashlib
import json

from grant_candidate_reuse import LookupChanges, add_identity, add_to_digest
import grant_ai_assist_v1 as enhanced
import grant_review_evidence as evidence
import grant_filed_payees
import resolve_grant_recipients as resolver


TABLE = "grant_resolver_checkpoint"
GRANTS = resolver.grant_sql(False, None, None)[0]
OUTPUT = f"SELECT {','.join(resolver.FIELDNAMES)} FROM {resolver.RESOLVED_TABLE} ORDER BY grant_id"


def policy(args, legacy_names=False):
    # Bump when changing first-pass normalization, ranking, or source semantics.
    fields = ("bad_ein_name_threshold", "accepted_ein_name_threshold", "address_unique_min_name_score",
              "address_name_threshold", "address_name_margin")
    version = "nonfuzzy_v1" if legacy_names else "nonfuzzy_v2_filed_names"
    return json.dumps([version, [getattr(args, field) for field in fields]])


def identities_sql(conn, legacy_names=False):
    return resolver.org_input_sql(conn, legacy=legacy_names) + " ORDER BY r.filing_id"


def digest_rows(conn, sql, digest):
    for row in conn.execute(sql):
        add_to_digest(digest, tuple(row))
        yield row


def fingerprint(conn, sql):
    digest = hashlib.sha256()
    for _ in digest_rows(conn, sql, digest):
        pass
    return digest.hexdigest()


def ensure_checkpoint_schema(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        id INTEGER PRIMARY KEY CHECK(id=1), policy TEXT NOT NULL, identities TEXT NOT NULL,
        grants TEXT NOT NULL, resolved TEXT NOT NULL, exclusions TEXT)""")
    if "exclusions" not in {r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})")}:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN exclusions TEXT")


def exclusion_fingerprint(conn):
    pairs = sorted(excluded_pairs(conn))
    _, payee_evidence = grant_filed_payees.snapshot(conn)
    # Keep existing certificates usable when no grant has new filed evidence.
    return evidence.digest([pairs, payee_evidence] if payee_evidence else pairs)


def certified_exclusions(row):
    # Older checkpoints predate filed recipient holds.
    return (row["exclusions"] if "exclusions" in row.keys() else None) or evidence.digest([])


def save_checkpoint(conn, args, identity_hash, grant_hash):
    ensure_checkpoint_schema(conn)
    conn.execute(f"INSERT OR REPLACE INTO {TABLE} (id,policy,identities,grants,resolved,exclusions) VALUES (1,?,?,?,?,?)",
                 (policy(args), identity_hash, grant_hash, fingerprint(conn, OUTPUT), exclusion_fingerprint(conn)))
    conn.commit()


def certify_full_run(conn, args):
    conn.execute("BEGIN IMMEDIATE")
    save_checkpoint(conn, args, fingerprint(conn, identities_sql(conn)), fingerprint(conn, GRANTS))


def paired_rows(old_conn, new_conn, sql, key, old_digest, new_digest, *, new_sql=None):
    old_rows = digest_rows(old_conn, sql, old_digest)
    new_rows = digest_rows(new_conn, new_sql or sql, new_digest)
    old, new = next(old_rows, None), next(new_rows, None)
    while old is not None or new is not None:
        if new is None or (old is not None and old[key] < new[key]):
            yield old, None
            old = next(old_rows, None)
        elif old is None or new[key] < old[key]:
            yield None, new
            new = next(new_rows, None)
        else:
            yield old, new
            old, new = next(old_rows, None), next(new_rows, None)


def grant_hits(changes, row):
    return changes.exact_hit(
        resolver.digits9(row["recipient_ein"]),
        resolver.normalize_name(resolver.join_name(row["business_name_line1_txt"], row["business_name_line2_txt"])),
        resolver.normalize_address(row["recipient_address1"]),
        resolver.clean_text(row["recipient_city"]).upper(), resolver.clean_text(row["recipient_state"]).upper(),
        resolver.zip5(row["recipient_zip"]),
    )


def excluded_pairs(conn):
    if not evidence.exists(conn, evidence.EXCLUSIONS):
        return set()
    return {tuple(r) for r in conn.execute(f"SELECT signature_hash,ein FROM {evidence.EXCLUSIONS}")}


def enforce_first_pass_exclusions(conn):
    """Archive and withdraw an excluded EIN wherever the first pass supplied it."""
    by_ein = {}
    for key, ein in excluded_pairs(conn):
        by_ein.setdefault(ein, set()).add(key)
    held = {}
    for ein, keys in by_ein.items():
        # Read the indexed EIN range before updating it. Only the typically small
        # subset that actually matches an excluded recipient needs to be retained.
        for row in conn.execute(f"""SELECT r.*, coalesce(g.us_address_line1_txt,g.foreign_address_line1_txt) AS street,
                CASE WHEN trim(coalesce(g.us_state_abbreviation_cd,''))<>'' THEN 'US' ELSE coalesce(g.foreign_country_cd,'') END AS country
                FROM {resolver.RESOLVED_TABLE} r CROSS JOIN grants g ON g.id=r.grant_id WHERE r.resolved_ein=?""", (ein,)):
            key = enhanced.signature_from_parts(enhanced.digits9(row["recipient_reported_ein"]),
                enhanced.normalize_name(row["recipient_reported_name"]), enhanced.normalize_address(row["street"]),
                enhanced.norm_upper(row["recipient_city"]), enhanced.norm_upper(row["recipient_state"]),
                enhanced.zip5(row["recipient_zip"]), enhanced.norm_upper(row["country"]))
            if key in keys:
                original = {k: row[k] for k in resolver.FIELDNAMES}
                held[row["grant_id"]] = (key, original)
    if held:
        evidence.create_table(conn, evidence.FIRST_PASS_HISTORY)
    for grant_id, (key, original) in held.items():
        conn.execute(f"INSERT INTO {evidence.FIRST_PASS_HISTORY} VALUES (?,?,?,?,?) "
                     "ON CONFLICT(signature_hash,ein,grant_id,resolution_sha256) DO NOTHING",
                     (key, original["resolved_ein"], grant_id, evidence.digest(original),
                      json.dumps(original, ensure_ascii=False, sort_keys=True)))
        warnings = list(filter(None, (original["warning_flags"] or "").split(";")))
        warnings.append("filed_recipient_ein_hold")
        conn.execute(f"""UPDATE {resolver.RESOLVED_TABLE} SET resolved_ein='',resolved_org_name='',resolved_city='',
            resolved_state='',resolved_zip='',resolved_filing_id='',match_status='unresolved',match_method='filed_recipient_hold',
            confidence=0,name_score=0,address_score=0,warning_flags=?,processed_at=? WHERE grant_id=?""",
            (";".join(dict.fromkeys(warnings)), resolver.now_stamp(), grant_id))
    return {grant_id: key for grant_id, (key, _) in held.items()}


def update_from(conn, args):
    with closing(resolver.connect(args.update_from, readonly=True)) as prior:
        prior.execute("PRAGMA query_only=ON")
        prior.execute("BEGIN")
        conn.execute("BEGIN IMMEDIATE")
        try:
            _update_locked(conn, prior, args)
        except BaseException:
            conn.rollback()
            raise


def _update_locked(conn, prior, args):
    if not prior.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (TABLE,)).fetchone():
        raise ValueError("Prior release needs a completed --full-refresh --track-updates baseline.")
    checkpoint = prior.execute(f"SELECT * FROM {TABLE} WHERE id=1").fetchone()
    if checkpoint is None or checkpoint["policy"] not in (policy(args), policy(args, legacy_names=True)):
        raise ValueError("Prior resolution policy or checkpoint differs from this run.")
    if certified_exclusions(checkpoint) != exclusion_fingerprint(prior):
        raise ValueError("Prior recipient EIN exclusions have changed since certification.")
    old_sql = identities_sql(prior, legacy_names=checkpoint["policy"] == policy(args, legacy_names=True))
    current_sql = identities_sql(conn)
    output_hash = fingerprint(conn, OUTPUT)
    if output_hash != checkpoint["resolved"]:
        # A crash can follow the database commit but precede the runner's
        # progress marker. Only accept an independently certified current stage.
        current = conn.execute(f"SELECT * FROM {TABLE} WHERE id=1").fetchone()
        if (current is not None and current["policy"] == policy(args) and current["resolved"] == output_hash
                and certified_exclusions(current) == exclusion_fingerprint(conn)
                and fingerprint(conn, current_sql) == current["identities"] and fingerprint(conn, GRANTS) == current["grants"]):
            conn.rollback()
            print("Staged first-pass resolution already matches its current inputs.", flush=True)
            return
        raise ValueError("Staged resolved grants differ from the prior certified output.")

    old_identity, new_identity = hashlib.sha256(), hashlib.sha256()
    changes = LookupChanges()
    for old, new in paired_rows(prior, conn, old_sql, "filing_id", old_identity, new_identity, new_sql=current_sql):
        if old != new:
            for row in (old, new):
                if row is not None:
                    add_identity(changes, resolver, row["ein"], (row["org_name"], row["dba_name"]),
                                 row["us_address_line1"], row["city"], row["state"], row["zip"])
    if old_identity.hexdigest() != checkpoint["identities"]:
        raise ValueError("Prior return identities have changed since certification.")

    old_grants, new_grants = hashlib.sha256(), hashlib.sha256()
    prior_payees, _ = grant_filed_payees.snapshot(prior)
    current_payees, _ = grant_filed_payees.snapshot(conn)
    reopened = {gid for gid in prior_payees.keys() | current_payees.keys() if prior_payees.get(gid) != current_payees.get(gid)}
    if evidence.exists(prior, evidence.FIRST_PASS_HISTORY):
        for pair in excluded_pairs(prior) - excluded_pairs(conn):
            reopened.update(r[0] for r in prior.execute(f"SELECT grant_id FROM {evidence.FIRST_PASS_HISTORY} "
                                                       "WHERE signature_hash=? AND ein=?", pair))
    index = None
    empty_index = resolver.OrgIndex(enable_fuzzy=False)
    batch = []
    kept = rescored = removed = 0
    for old, new in paired_rows(prior, conn, GRANTS, "grant_id", old_grants, new_grants):
        if new is None:
            conn.execute(f"DELETE FROM {resolver.RESOLVED_TABLE} WHERE grant_id=?", (old["grant_id"],))
            removed += 1
        elif new != old or new["grant_id"] in reopened or (changes.eins and grant_hits(changes, new)):
            filed_reason = current_payees.get(new["grant_id"])
            if filed_reason:
                result = resolver.resolve_with_options(new, empty_index, args, filed_reason=filed_reason)
            else:
                if index is None:
                    index = resolver.build_org_index(conn, enable_fuzzy=False)
                result = resolver.resolve_with_options(new, index, args)
            batch.append(result)
            rescored += 1
            if len(batch) >= args.batch_size:
                resolver.insert_batch(conn, batch, upsert=True, commit=False)
                batch.clear()
        else:
            kept += 1
    if old_grants.hexdigest() != checkpoint["grants"]:
        raise ValueError("Prior grants have changed since certification.")
    if batch:
        resolver.insert_batch(conn, batch, upsert=True, commit=False)
    held = enforce_first_pass_exclusions(conn)
    if removed or rescored or held:
        resolver.rotate_risk_source_revision(conn)
    save_checkpoint(conn, args, new_identity.hexdigest(), new_grants.hexdigest())
    print(f"First-pass grants: retained={kept:,}, resolved={rescored:,}, removed={removed:,}", flush=True)
