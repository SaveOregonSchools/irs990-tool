"""Reaffirm a documented grant when fresh filed evidence independently identifies the same recipient."""

import hashlib
import json
from xml.etree import ElementTree

import grant_filer_names as names
import grant_identity_conflicts as conflicts
import grant_review_evidence as evidence
import resolve_grant_recipients as resolver
from backfill_grant_filer_identities import source_path


TABLE = "grant_recipient_filed_reconfirmation"
FILED_METHODS = {
    conflicts.REPORTED, conflicts.CORRECTED, conflicts.SCHEDULE_REPORTED, conflicts.SCHEDULE_CORRECTED,
    conflicts.SCHOOL_PARENT, conflicts.UNIVERSITY_SUPPORT, conflicts.NAMED_PAYEE, conflicts.OTHER_NAMED,
}
# The group exclusion deliberately clears these columns after archiving the exact resolution.
WITHDRAWN_FIELDS = {
    "resolved_ein", "resolved_org_name", "resolved_city", "resolved_state", "resolved_zip", "resolved_filing_id",
    "match_status", "match_method", "confidence", "name_score", "address_score", "warning_flags", "processed_at",
}


def _fresh_resolution(record, current, prior):
    gid = record["grant_id"]
    row = current.conn.execute(f"SELECT * FROM {resolver.RESOLVED_TABLE} WHERE grant_id=?", (gid,)).fetchone()
    if not row or row["filing_id"] != record["filing_id"]:
        return None
    if row["resolved_ein"]:
        return row
    if (row["match_method"] != "filed_recipient_hold" or not record.get("superseded_exclusion")
            or not evidence.exists(current.conn, evidence.FIRST_PASS_HISTORY)):
        return None

    # A grant-specific documented exception can use the result withdrawn during THIS update.
    # Old quarantined suggestions alone provide no evidence of the current resolver outcome.
    old = set()
    if evidence.exists(prior.conn, evidence.FIRST_PASS_HISTORY):
        old = {r[0] for r in prior.conn.execute(
            f"SELECT resolution_sha256 FROM {evidence.FIRST_PASS_HISTORY} WHERE grant_id=?", (gid,))}
    fresh = [r for r in current.conn.execute(
        f"SELECT * FROM {evidence.FIRST_PASS_HISTORY} WHERE grant_id=?", (gid,)) if r["resolution_sha256"] not in old]
    if len(fresh) != 1 or fresh[0]["signature_hash"] != record["signature_hash"] or fresh[0]["ein"] != record["selected_ein"]:
        return None
    archived = json.loads(fresh[0]["resolution_json"])
    if evidence.digest(archived) != fresh[0]["resolution_sha256"]:
        raise ValueError(f"Archived first-pass resolution differs for grant {gid}.")
    warnings = list(filter(None, (archived["warning_flags"] or "").split(";"))) + ["filed_recipient_ein_hold"]
    if (row["warning_flags"] != ";".join(dict.fromkeys(warnings))
            or any(row[k] != archived[k] for k in resolver.FIELDNAMES if k not in WITHDRAWN_FIELDS)):
        return None
    return archived


def _ranked_eins(context, signature):
    return [r[0] for r in context.conn.execute("""
        SELECT ein FROM grant_work.grant_recipient_ai_candidate
        WHERE signature_hash=? ORDER BY candidate_rank,candidate_id""", (signature,))]


def _own_return(context, filing, selected, year):
    if not context.xml_root or not evidence.exists(context.conn, names.FACTS):
        return None
    row = context.conn.execute(f"""SELECT r.source_file,r.tax_year,r.return_type,f.subsection,f.xml_sha256 FROM main.returns r
        JOIN main.{names.FACTS} f ON f.filing_id=r.filing_id AND f.ein=r.ein
        WHERE r.filing_id=? AND r.ein=? AND r.tax_year BETWEEN ? AND ?""", (filing, selected, year-5, year)).fetchone()
    if not row or not row["source_file"]:
        return None
    if row["return_type"] == "990T":
        # The app's canonical series excludes 990-T. Check amendments within that series separately.
        latest = context.conn.execute("""SELECT filing_id FROM main.returns
            WHERE ein=? AND tax_year=? AND return_type='990T'
            ORDER BY (return_ts IS NOT NULL) DESC,return_ts DESC,ifnull(amended_return_ind,'0') DESC,filing_id DESC LIMIT 1""",
                                      (selected, row["tax_year"])).fetchone()
    else:
        latest = context.conn.execute("SELECT filing_id FROM main.canonical_by_ein_year WHERE ein=? AND tax_year=?",
                                      (selected, row["tax_year"])).fetchone()
    if latest is None or latest[0] != filing:
        return None
    path = source_path(context.xml_root, row["source_file"], filing)
    if path is None or not path.is_file():
        return None
    relative = path.relative_to(context.xml_root).as_posix()
    if relative not in context.own_filings:
        import rebuild_irs990_slim_clean as loader
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        header = loader.header_extract(ElementTree.fromstring(data), path)
        context.files[relative] = digest
        context.own_filings[relative] = (digest, header)
    digest, header = context.own_filings[relative]
    if (digest != row["xml_sha256"] or not header or header["filing_id"] != filing or header["ein"] != selected
            or header["tax_year"] != row["tax_year"] or header["return_type"] != row["return_type"]
            or header["grant_filed_subsection"] != row["subsection"]):
        return None
    return dict(filing_id=filing, ein=selected, year=row["tax_year"], return_type=row["return_type"], subsection=row["subsection"],
                relative_path=relative, sha256=digest)


def _exclusions(context, signature):
    if not evidence.exists(context.conn, evidence.EXCLUSIONS):
        return []
    return [tuple(row) for row in context.conn.execute(f"""SELECT ein,reason,evidence_json FROM {evidence.EXCLUSIONS}
        WHERE signature_hash=? ORDER BY ein""", (signature,))]


def current_proof(record, current, prior):
    """The caller has validated the old binding, grant, archive, exclusions and third-party claimants."""
    if record["disposition"] != "confirmed":
        return None
    if _exclusions(current, record["signature_hash"]) != _exclusions(prior, record["signature_hash"]):
        return None
    selected = record["selected_ein"]
    result = _fresh_resolution(record, current, prior)
    if (result is None or result["resolved_ein"] != selected or result["match_method"] not in FILED_METHODS
            or result["recipient_reported_ein"] != record["reported_ein"]):
        return None
    compared = {flag.partition("=")[2] for flag in (result["warning_flags"] or "").split(";")
                if flag.startswith("compared_filed_ein=")}
    compared.add(record["reported_ein"])
    reviewed = set(record["compared_eins"])
    if len(compared) < 2 or selected not in compared or not compared <= reviewed:
        return None

    # An amendment to a witness or its canonical filing calls for a new documentary review.
    sources = [record["grant_source"], *record["witnesses"]]
    if any(prior.original_filing(s) != current.original_filing(s) for s in sources):
        return None
    grant_metadata, _ = current.original_filing(record["grant_source"])
    donor, year = grant_metadata[:2]
    if not isinstance(year, int):
        return None
    own = _own_return(current, result["resolved_filing_id"], selected, year)
    if own is None:
        return None
    # Also require an independent donor's actual paid-grant entry for the selected EIN.
    independent = []
    for w in record["witnesses"]:
        if (w.get("ein") == selected and w.get("raw") and w.get("donor")
                and w["kind"] in ("other_grant", "independent_grant_to_legal_name_at_filed_address")):
            filer, _, canonical = current.original_filing(w)[0]
            if filer == w["donor"] and filer not in reviewed | {donor} and canonical == w["filing_id"]:
                independent.append(w)
    if not independent:
        return None
    before = _ranked_eins(prior, record["signature_hash"])
    after = _ranked_eins(current, record["signature_hash"])
    if not after or after[0] != selected or set(after) - set(before) - reviewed:
        return None
    # For every other current candidate and every additional party the reviewer examined,
    # retain full dated identities through this grant year plus every undated and BMF identity.
    remaining = {}
    for ein in sorted((set(after) | reviewed) - compared):
        fingerprint = current.organization(ein, through_year=year)
        if fingerprint != prior.organization(ein, through_year=year):
            return None
        remaining[ein] = fingerprint
    return dict(grant_id=record["grant_id"], filing_id=record["filing_id"], selected_ein=selected,
                method=result["match_method"], resolved_filing=own, compared_eins=sorted(compared),
                ranked_eins_before=before, ranked_eins_after=after, other_identity_sha256=remaining,
                independent_paid_filings=sorted({w["filing_id"] for w in independent}),
                resolution_sha256=evidence.digest({k:result[k] for k in resolver.FIELDNAMES}))


def _create_table(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}(
        grant_id INTEGER NOT NULL, review_sha256 TEXT NOT NULL, context_sha256 TEXT NOT NULL,
        proof_sha256 TEXT NOT NULL, proof_json TEXT NOT NULL,
        PRIMARY KEY(grant_id,review_sha256,context_sha256)) WITHOUT ROWID""")


def carry_receipts(conn):
    if conn.execute("SELECT 1 FROM prior.sqlite_schema WHERE type='table' AND name=?", (TABLE,)).fetchone():
        _create_table(conn)
        conn.execute(f"INSERT OR IGNORE INTO main.{TABLE} SELECT * FROM prior.{TABLE}")
        mismatch = conn.execute(f"""SELECT 1 FROM main.{TABLE} n JOIN prior.{TABLE} p
            USING(grant_id,review_sha256,context_sha256)
            WHERE n.proof_sha256<>p.proof_sha256 OR n.proof_json<>p.proof_json LIMIT 1""").fetchone()
        if mismatch:
            raise ValueError("Documentary reconfirmation history differs from the prior release.")


def verify_receipts(conn):
    if evidence.exists(conn, TABLE):
        for gid, digest, payload in conn.execute(f"SELECT grant_id,proof_sha256,proof_json FROM {TABLE}"):
            proof = json.loads(payload)
            if proof["grant_id"] != gid or evidence.digest(proof) != digest:
                raise ValueError(f"Documentary reconfirmation differs from its proof for grant {gid}.")


def record_proofs(conn, items):
    _create_table(conn)
    for record, old_context, new_context, proof in items:
        bound = dict(proof, previous_context_sha256=old_context)
        keys = record["grant_id"], evidence.digest(record), new_context
        digest = evidence.digest(bound)
        conn.execute(f"INSERT OR IGNORE INTO {TABLE} VALUES (?,?,?,?,?)",
                     (*keys, digest, json.dumps(bound, ensure_ascii=False, sort_keys=True)))
        stored = conn.execute(f"SELECT proof_sha256,proof_json FROM {TABLE} WHERE grant_id=? AND review_sha256=? AND context_sha256=?",
                              keys).fetchone()
        if stored[0] != digest or evidence.digest(json.loads(stored[1])) != digest:
            raise ValueError(f"Conflicting documentary proof for grant {keys[0]}.")
