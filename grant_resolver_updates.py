"""Certify first-pass matches and selectively refresh them in a staged main database."""

from array import array
from contextlib import closing
import hashlib
import json
import re
import time

from grant_candidate_reuse import LookupChanges, add_identity, add_to_digest
import grant_ai_assist_v1 as enhanced
import grant_review_evidence as evidence
import grant_filed_payees
import grant_nonspecific_recipients as nonspecific
import grant_identity_conflicts as conflicts
import grant_filing_disclosures as disclosures
from grant_evidence_rechecks import DiscoveredGrantChecks, apply_evidence
import resolve_grant_recipients as resolver
import monthly_field_rules as fields


TABLE = "grant_resolver_checkpoint"
GRANTS = resolver.grant_sql(False, None, None)[0]
OUTPUT = f"SELECT {','.join(resolver.FIELDNAMES)} FROM {resolver.RESOLVED_TABLE} ORDER BY grant_id"


def policy(args, legacy_names=False, *, version=None):
    # Bump when changing first-pass normalization, ranking, or source semantics.
    fields = ("bad_ein_name_threshold", "accepted_ein_name_threshold", "address_unique_min_name_score",
              "address_name_threshold", "address_name_margin")
    version = version or ("nonfuzzy_v1" if legacy_names else nonspecific.POLICY)
    return json.dumps([version, [getattr(args, field) for field in fields]])


def identities_sql(conn, legacy_names=False, *, with_facts=True):
    return resolver.org_input_sql(conn, legacy=legacy_names, include_facts=with_facts and not legacy_names) + " ORDER BY r.filing_id"


def has_grant_facts(conn):
    return any(r[1] == "ircsection_desc" for r in conn.execute("PRAGMA table_info(grants)"))


def grant_inputs(conn, *, with_facts=True):
    present = with_facts and has_grant_facts(conn)
    return resolver.grant_sql(False,None,None,filed_context=present)[0]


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


def exclusion_fingerprint(conn, *, include_comparisons=True):
    pairs = sorted(excluded_pairs(conn))
    _, payee_evidence = grant_filed_payees.snapshot(conn)
    # Keep existing certificates usable when no grant has new filed evidence.
    inputs = [pairs, payee_evidence] if payee_evidence else pairs
    comparisons = conflicts.read_comparisons(conn) if include_comparisons else {}
    if comparisons:
        leads = sorted((*key, alternate) for key, rivals in comparisons.items() for alternate in rivals)
        inputs = [inputs, leads]
    source_filings = disclosures.snapshot(conn) if include_comparisons else {}
    if source_filings:
        inputs = [inputs, sorted(source_filings.items())]
    projected = fields.policy_digest(conn)
    if projected:
        inputs = [inputs, projected]
    return evidence.digest(inputs)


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
    save_checkpoint(conn, args, fingerprint(conn, identities_sql(conn)), fingerprint(conn, grant_inputs(conn)))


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


def policy_upgrades(prior_version):
    filed = prior_version not in (nonspecific.POLICY, nonspecific.PRESERVE_POLICY)
    self_links = filed and prior_version != nonspecific.SELF_LINK_POLICY
    invalid_eins = self_links and prior_version != nonspecific.FILED_EIN_POLICY
    names = invalid_eins and prior_version != nonspecific.ATTACHMENT_POLICY
    return filed, self_links, invalid_eins, names


def national_conflict(row, check):
    return check(row["filing_id"], resolver.normalize_name(row["recipient_reported_name"]),
                 row["recipient_state"], row["recipient_reported_ein"],
                 row["resolved_ein"], row["resolved_state"])


def national_policy_ids(conn):
    """Preview the same newly unsafe national matches as the incremental refresh."""
    check = resolver.national_check(conn)
    cols = "grant_id,filing_id,recipient_reported_name,recipient_state,recipient_reported_ein,resolved_ein,resolved_state"
    for row in conn.execute(f"SELECT {cols} FROM main.{resolver.RESOLVED_TABLE} WHERE match_method=?",
                            (resolver.national.NATIONAL,)):
        if national_conflict(row, check):
            yield row["grant_id"]


def recheck_filed_result(row, *, self_links):
    if self_links and row["grantor_ein"] and row["grantor_ein"] == row["resolved_ein"]:
        return True
    return (bool(row["recipient_reported_ein"]) and row["recipient_reported_ein"] != row["grantor_ein"]
            and row["match_status"] in {"unresolved", "reported_ein_not_found_name_matched",
                                        "conflicting_ein_match", "possible_bad_ein_corrected"})


def filed_policy_ids(conn, *, self_links):
    """Stream the same policy candidates used by the certified output-fingerprint pass."""
    cols = "grant_id,grantor_ein,resolved_ein,recipient_reported_ein,match_status"
    for row in conn.execute(f"SELECT {cols} FROM main.{resolver.RESOLVED_TABLE} ORDER BY grant_id"):
        if recheck_filed_result(row, self_links=self_links):
            yield row["grant_id"]


def filed_conflict_ids(conn):
    """Only revisit formerly unlisted EINs with an exact competing name and site."""
    for gid, in conn.execute(f"""SELECT grant_id FROM {resolver.RESOLVED_TABLE}
            WHERE match_status='reported_ein_not_found_name_matched'
              AND match_method IN ('name_address_zip_exact','name_address_city_state_exact')"""):
        yield gid


def filed_policy_changed(row):
    raw = row["recipient_ein"]
    if not raw:
        return False
    filed = resolver.valid_ein(raw)
    if not filed:
        return bool(resolver.digits9(raw))
    return filed == resolver.valid_ein(row["grantor_ein"])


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
    from grant_person_groups import person_signature_from_grant
    by_ein = {}
    for key, ein in excluded_pairs(conn):
        by_ein.setdefault(ein, set()).add(key)
    held = {}
    for ein, keys in by_ein.items():
        # Read the indexed EIN range before updating it. Only the typically small
        # subset that actually matches an excluded recipient needs to be retained.
        for row in conn.execute(f"""SELECT r.*, g.*, coalesce(g.us_address_line1_txt,g.foreign_address_line1_txt) AS street,
                CASE WHEN trim(coalesce(g.us_state_abbreviation_cd,''))<>'' THEN 'US' ELSE coalesce(g.foreign_country_cd,'') END AS country
                FROM {resolver.RESOLVED_TABLE} r CROSS JOIN grants g ON g.id=r.grant_id WHERE r.resolved_ein=?""", (ein,)):
            person_key = person_signature_from_grant(row) if "recipient_person_nm" in row.keys() else None
            key = person_key or enhanced.signature_from_parts(enhanced.digits9(row["recipient_reported_ein"]),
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


def update_from(conn, args, discoveries=None):
    with closing(resolver.connect(args.update_from, readonly=True)) as prior:
        prior.execute("PRAGMA query_only=ON")
        prior.execute("BEGIN")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if discoveries is not None and discoveries.root is None:
                from backfill_grant_filer_identities import capture_comparisons
                capture_comparisons(conn, source=prior)
            _update_locked(conn, prior, args, discoveries)
        except BaseException:
            conn.rollback()
            raise


def _update_locked(conn, prior, args, discoveries=None):
    if not prior.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (TABLE,)).fetchone():
        raise ValueError("Prior release needs a completed --full-refresh --track-updates baseline.")
    checkpoint = prior.execute(f"SELECT * FROM {TABLE} WHERE id=1").fetchone()
    old_policies = (policy(args, legacy_names=True), policy(args, version="nonfuzzy_v2_filed_names"))
    prior_labels = tuple(policy(args, version=v) for v in nonspecific.LABEL_POLICIES)
    if checkpoint is None or checkpoint["policy"] not in (*old_policies, policy(args, version="nonfuzzy_v3_filed_conflicts"), *prior_labels, policy(args)):
        raise ValueError("Prior resolution policy or checkpoint differs from this run.")
    transition = checkpoint["policy"] in old_policies
    prior_version = json.loads(checkpoint["policy"])[0]
    upgrade_filed, upgrade_self, upgrade_eins, upgrade_names = policy_upgrades(prior_version)
    if certified_exclusions(checkpoint) != exclusion_fingerprint(prior, include_comparisons=not transition):
        raise ValueError("Prior recipient EIN exclusions or competing identities have changed since certification.")
    old_sql = identities_sql(prior, legacy_names=checkpoint["policy"] == policy(args, legacy_names=True), with_facts=not transition)
    current_sql = identities_sql(conn)
    previous_grants, current_grants = grant_inputs(prior, with_facts=not transition), grant_inputs(conn)
    # Capture legacy deterministic self-links during the required output
    # fingerprint. No second pass over all grants or full re-resolution.
    reopened = set()
    # Millions of former first-pass holds can retain a grantor-supplied EIN.
    # Store ordered IDs compactly and merge them during the normal grant scan.
    filed_ids = array("Q")
    # Formation evidence, other names in the recipient's state history and a
    # donor's exact period end can change without changing any name lookup.
    # Revalidate these dependencies in the required output pass on every run,
    # including retries. Only newly conflicting selections need full scoring.
    check = resolver.national_check(conn)
    digest = hashlib.sha256()
    for row in digest_rows(conn, OUTPUT, digest):
        if row["match_method"] == resolver.national.NATIONAL and national_conflict(row, check):
            reopened.add(row["grant_id"])
        if upgrade_filed and recheck_filed_result(row, self_links=upgrade_self):
            filed_ids.append(row["grant_id"])
    del check
    output_hash = digest.hexdigest()
    if output_hash != checkpoint["resolved"]:
        # A crash can follow the database commit but precede the runner's
        # progress marker. Only accept an independently certified current stage.
        current = conn.execute(f"SELECT * FROM {TABLE} WHERE id=1").fetchone()
        if (not reopened and current is not None and current["policy"] == policy(args) and current["resolved"] == output_hash
                and certified_exclusions(current) == exclusion_fingerprint(conn)
                and fingerprint(conn, current_sql) == current["identities"] and fingerprint(conn, current_grants) == current["grants"]):
            conn.rollback()
            print("Staged first-pass resolution already matches its current inputs.", flush=True)
            return
        raise ValueError("Staged resolved grants differ from the prior certified output.")

    old_identity, new_identity = hashlib.sha256(), hashlib.sha256()
    changes = LookupChanges()
    fact_changes = LookupChanges()
    for old, new in paired_rows(prior, conn, old_sql, "filing_id", old_identity, new_identity, new_sql=current_sql):
        old_values = tuple(old) if old is not None else None
        new_values = tuple(new) if new is not None else None
        if transition and old_values is not None:
            old_values += (None, None)
        lost_alias = upgrade_names and old is not None and nonspecific.reason(old["dba_name"], old["org_name"], since=prior_version)
        if old_values == new_values and not lost_alias:
            continue
        # A tax-class or source-certification change is consulted only by the two-EIN conflict rule.
        affected = fact_changes if old and new and old_values[:-2] == new_values[:-2] and not lost_alias else changes
        for row in (old, new):
            if row is not None:
                add_identity(affected, resolver, row["ein"], (row["org_name"], row["dba_name"]),
                             row["us_address_line1"], row["city"], row["state"], row["zip"])
    if old_identity.hexdigest() != checkpoint["identities"]:
        raise ValueError("Prior return identities have changed since certification.")

    old_grants, new_grants = hashlib.sha256(), hashlib.sha256()
    prior_payees, _ = grant_filed_payees.snapshot(prior)
    current_payees, _ = grant_filed_payees.snapshot(conn)
    current_fields = {r[0] for r in fields.policy_rows(conn)}
    if fields.policy_digest(prior) != fields.policy_digest(conn):
        prior_fields = {r[0]: tuple(r[1:]) for r in fields.policy_rows(prior)}
        for r in fields.policy_rows(conn):
            if prior_fields.pop(r[0], None) != tuple(r[1:]):
                reopened.add(r[0])
        reopened.update(prior_fields)
    previous_comparisons = {} if transition else conflicts.read_comparisons(prior)
    current_comparisons = conflicts.read_comparisons(conn)
    altered_comparisons = {k for k in previous_comparisons.keys() | current_comparisons.keys()
                           if previous_comparisons.get(k) != current_comparisons.get(k)}
    comparison_eins = {k[0] for k in altered_comparisons}
    old_disclosures = {} if transition else disclosures.snapshot(prior)
    new_disclosures = disclosures.snapshot(conn)
    changed_donors = {fid for fid in old_disclosures.keys() | new_disclosures.keys()
                      if old_disclosures.get(fid) != new_disclosures.get(fid)}
    reopened.update(gid for gid in prior_payees.keys() | current_payees.keys()
                    if prior_payees.get(gid) != current_payees.get(gid))
    fact_sensitive = set()
    affected_eins = changes.eins | fact_changes.eins
    if fact_changes.eins:
        # Historical unresolved rows can now acquire dated evidence for their own reported EIN.
        for gid, ein in prior.execute(f"""SELECT grant_id,recipient_reported_ein FROM {resolver.RESOLVED_TABLE}
                WHERE match_status IN ('unresolved','as_filed') AND recipient_reported_ein<>''"""):
            if ein in fact_changes.eins:
                reopened.add(gid)
    if (affected_eins or changed_donors) and not transition:
        cols = "grant_id,filing_id,recipient_reported_ein,resolved_ein,warning_flags,match_method"
        disputed = prior.execute(f"""SELECT {cols} FROM {resolver.RESOLVED_TABLE}
            WHERE match_status IN ('conflicting_ein_match','possible_bad_ein_corrected')
            UNION ALL SELECT {cols} FROM {resolver.RESOLVED_TABLE}
            WHERE match_method IN {conflicts.FILED_METHODS_SQL}""")
        address_changes = {}
        for gid, filing, reported, selected, warnings, method in disputed:
            fact_sensitive.add(gid)
            rivals = re.findall(r"(?:competing_ein|compared_filed_ein)=([0-9]{9})\b", warnings or "")
            if filing in changed_donors or reported in affected_eins or selected in affected_eins or any(ein in affected_eins for ein in rivals):
                reopened.add(gid)
            elif affected_eins and method in (conflicts.DOCUMENTED_REPORTED, conflicts.DONOR_PENDING):
                if reported not in address_changes:
                    # A rival can appear at the full street in the recipient's own return,
                    # even when the grant used a short address or a campus building.
                    places = prior.execute("SELECT DISTINCT us_address_line1,city,state,zip FROM returns WHERE ein=?", (reported,))
                    address_changes[reported] = any(
                        lookup.exact_hit("", "", resolver.normalize_address(street), resolver.clean_text(city).upper(),
                                         resolver.clean_text(state).upper(), resolver.zip5(zipcode))
                        for street, city, state, zipcode in places for lookup in (changes, fact_changes))
                if address_changes[reported]:
                    reopened.add(gid)
    if upgrade_eins:
        reopened.update(filed_conflict_ids(prior))
    if upgrade_names:
        reopened.update(nonspecific.reviewed_ids(prior, since=prior_version))
    if transition:
        conn.execute(resolver.FILED_CONFLICT_INDEX)
        reopened.update(r[0] for r in prior.execute(f"SELECT grant_id FROM {resolver.RESOLVED_TABLE} WHERE match_status IN (?,?)",
                                                    ("conflicting_ein_match", "possible_bad_ein_corrected")))
        if evidence.exists(prior, evidence.FIRST_PASS_HISTORY):
            reopened.update(r[0] for r in prior.execute(f"SELECT DISTINCT grant_id FROM {evidence.FIRST_PASS_HISTORY}"))
    if evidence.exists(prior, evidence.FIRST_PASS_HISTORY):
        for pair in excluded_pairs(prior) - excluded_pairs(conn):
            reopened.update(r[0] for r in prior.execute(f"SELECT grant_id FROM {evidence.FIRST_PASS_HISTORY} "
                                                       "WHERE signature_hash=? AND ein=?", pair))
    index = None
    empty_index = resolver.OrgIndex(enable_fuzzy=False)
    # These sparse bitsets count each grant once across evidence rounds,
    # including older payments first affected by a newly verified alias.
    scored_blocks = {}
    def mark_scored(gid):
        block, offset = divmod(gid, 1024)
        mask = 1 << offset
        previous = scored_blocks.get(block, 0)
        scored_blocks[block] = previous | mask
        return not (previous & mask)

    def match(row):
        nonlocal index
        reason = current_payees.get(row["grant_id"])
        if row["grant_id"] in current_fields:
            corrected = conn.execute("SELECT * FROM grant_monthly_fields WHERE id=?", (row["grant_id"],)).fetchone()
            return fields.local_result(row, corrected, filed_reason=reason)
        if reason:
            return resolver.resolve_with_options(row, empty_index, args, filed_reason=reason)
        if index is None:
            index = resolver.build_org_index(conn, enable_fuzzy=False)
        result = resolver.resolve_with_options(row, index, args)
        if discoveries is not None:
            discoveries.observe(row, result, index)
        return result

    batch = []
    kept = rescored = removed = 0
    filed_iterator = iter(filed_ids)
    next_filed = next(filed_iterator, None)
    for old, new in paired_rows(prior, conn, previous_grants, "grant_id", old_grants, new_grants, new_sql=current_grants):
        gid = (new if new is not None else old)["grant_id"]
        recheck_filed = gid == next_filed
        if recheck_filed:
            next_filed = next(filed_iterator, None)
        if new is None:
            conn.execute(f"DELETE FROM {resolver.RESOLVED_TABLE} WHERE grant_id=?", (old["grant_id"],))
            removed += 1
        elif (old is None or (tuple(new)[:len(old)] if transition else tuple(new)) != tuple(old) or new["grant_id"] in reopened
              or recheck_filed or (upgrade_eins and filed_policy_changed(new))
              or (changes.eins and grant_hits(changes, new))
              or (comparison_eins and resolver.digits9(new["recipient_ein"]) in comparison_eins
                  and resolver.comparison_key(new) in altered_comparisons)
              or (new["grant_id"] in fact_sensitive and grant_hits(fact_changes, new))):
            batch.append(match(new))
            if discoveries is not None:
                mark_scored(new["grant_id"])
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
        batch.clear()
    # The writer lock holds every raw grant and the prior release fixed. Only
    # the original-return evidence below can change between discovery rounds.
    checks = DiscoveredGrantChecks(discoveries.check_space) if discoveries is not None else None
    changed_profiles = False
    additional_writes = 0
    while discoveries is not None and (discoveries.leads or discoveries.donors):
        started = time.monotonic()
        delta = apply_evidence(conn, discoveries)
        if delta.changed_profiles:
            changed_profiles = True
            index = None  # Release the old population before allocating its replacement.
            index = resolver.build_org_index(conn, enable_fuzzy=False)
        else:
            if not delta.comparisons and not delta.donors:
                continue
            if delta.comparisons:
                index.comparisons = conflicts.read_comparisons(conn)
            if delta.donors:
                index.disclosure_names = disclosures.reader(conn, resolver.normalize_name)
        count = 0
        before = conn.total_changes
        for row in checks.rows(conn, index, delta, filed_context=has_grant_facts(conn)):
            batch.append(match(row))
            if mark_scored(row["grant_id"]):
                kept -= 1
                rescored += 1
            count += 1
            if len(batch) >= args.batch_size:
                discoveries.check_space()
                resolver.insert_batch(conn, batch, upsert=True, commit=False, only_changed=True)
                batch.clear()
        if batch:
            resolver.insert_batch(conn, batch, upsert=True, commit=False, only_changed=True)
            batch.clear()
        written = conn.total_changes - before
        additional_writes += written
        print(f"Filed-evidence recheck: examined={count:,}, changed={written:,}, "
              f"seconds={time.monotonic()-started:.2f}", flush=True)
    held = enforce_first_pass_exclusions(conn)
    if removed or rescored or held or additional_writes:
        resolver.rotate_risk_source_revision(conn)
    identity_hash = fingerprint(conn, identities_sql(conn)) if changed_profiles else new_identity.hexdigest()
    save_checkpoint(conn, args, identity_hash, new_grants.hexdigest())
    print(f"First-pass grants: retained={kept:,}, resolved={rescored:,}, removed={removed:,}", flush=True)
