"""Filed grant examples and recipient EIN exclusions retained across staged updates."""

from decimal import Decimal
import hashlib
import json
from pathlib import Path

import resolve_grant_recipients as resolver
from common import configured_xml_root
from scan_xml_sources import portable_relative_path, resolve_relative_path, sha256_file


PROOFS = "grant_review_source_proof"
EXCLUSIONS = "grant_recipient_ein_exclusion"
HISTORY = "grant_recipient_ein_exclusion_history"
FIRST_PASS_HISTORY = "grant_first_pass_ein_exclusion_history"
QUARANTINED = "grant_review_quarantined_original"
WAITING = "grant_review_waiting_for_original_candidates"
SAMPLE_FIELDS = ("sample_grantor_ein", "sample_grantor_name", "sample_purpose")
RAW_FIELDS = (
    "filing_id", "filer_ein", "filer_name", "recipient_ein", "business_name_line1_txt",
    "business_name_line2_txt", "us_address_line1_txt", "us_address_line2_txt", "us_city_nm",
    "us_state_abbreviation_cd", "us_zip_cd", "foreign_address_line1_txt", "foreign_city_nm",
    "foreign_province_or_state_nm", "foreign_postal_cd", "foreign_country_cd", "ircsection_desc",
    "cash_grant_amt", "non_cash_assistance_amt", "non_cash_assistance_desc", "valuation_method_used_desc",
    "purpose_of_grant_txt",
)
TABLES = {
    PROOFS: ("signature_hash,review_sha256", """signature_hash TEXT NOT NULL, review_sha256 TEXT NOT NULL,
        example_grant_id INTEGER NOT NULL, filing_id TEXT NOT NULL, raw_sha256 TEXT NOT NULL,
        xml_sha256 TEXT NOT NULL, xml_ordinal INTEGER NOT NULL CHECK(xml_ordinal>0),
        evidence_sha256 TEXT NOT NULL, verified_sample_donor TEXT NOT NULL, dependencies_json TEXT NOT NULL"""),
    EXCLUSIONS: ("signature_hash,ein", """signature_hash TEXT NOT NULL, ein TEXT NOT NULL,
        reason TEXT NOT NULL, evidence_json TEXT NOT NULL"""),
    HISTORY: ("signature_hash,ein,decision_sha256", """signature_hash TEXT NOT NULL, ein TEXT NOT NULL,
        decision_sha256 TEXT NOT NULL, decision_json TEXT NOT NULL"""),
    FIRST_PASS_HISTORY: ("signature_hash,ein,grant_id,resolution_sha256", """signature_hash TEXT NOT NULL, ein TEXT NOT NULL,
        grant_id INTEGER NOT NULL, resolution_sha256 TEXT NOT NULL, resolution_json TEXT NOT NULL"""),
    QUARANTINED: ("signature_hash,decision_sha256", """signature_hash TEXT NOT NULL, decision_sha256 TEXT NOT NULL,
        decision_json TEXT NOT NULL"""),
    WAITING: ("signature_hash,decision_sha256", """signature_hash TEXT NOT NULL, decision_sha256 TEXT NOT NULL,
        candidate_sha256 TEXT NOT NULL, evidence_sha256 TEXT NOT NULL"""),
}


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def exists(conn, table):
    return conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone() is not None


def create_table(conn, table):
    keys, columns = TABLES[table]
    conn.execute(f"CREATE TABLE IF NOT EXISTS main.{table} ({columns}, PRIMARY KEY({keys}))")


def archive_original(conn, decision):
    """Keep the complete reviewed record, including its original prompt, result and timestamps."""
    original = dict(decision)
    key = (original["signature_hash"], digest(original))
    payload = json.dumps(original, sort_keys=True, ensure_ascii=False)
    inserted = conn.execute(f"INSERT INTO main.{QUARANTINED} VALUES (?,?,?) "
                            "ON CONFLICT(signature_hash,decision_sha256) DO NOTHING", (*key, payload))
    if not inserted.rowcount:
        archived = conn.execute(f"SELECT decision_json FROM main.{QUARANTINED} WHERE signature_hash=? AND decision_sha256=?", key)
        if json.loads(archived.fetchone()[0]) != original:
            raise ValueError(f"Archived grant decision differs for {key[0]}.")


def remember_changed_candidates(conn, decision, reasons, evidence):
    """Only retry a prior review held for a change to its candidate set."""
    admissible = {"candidate_set_changed", "candidate_identity_changed", "review_evidence_changed_or_incomplete",
                  "select_candidate_ein_changed", "select_candidate_not_in_current_set", "select_candidate_id_changed"}
    if "candidate_set_changed" not in reasons or not set(reasons) <= admissible or not evidence:
        return
    # An ambiguous historical second name line needs independent filed support.
    if any(c.get("source") == "returns_dba_name" and c.get("candidate_id") == decision["selected_candidate_id"]
           for c in evidence.get("candidates", [])):
        return
    try:
        output = json.loads(decision["output_json"] or "null")
    except (ValueError, TypeError):
        return
    signature = decision["signature_hash"]
    if (not isinstance(output, dict) or output.get("decision") != decision["decision"]
            or evidence["grant_recipient_signature"].get("signature_hash") != signature):
        return
    values = (signature, digest(dict(decision)), decision["candidate_set_hash"], digest(evidence))
    conn.execute(f"INSERT INTO main.{WAITING} VALUES (?,?,?,?) ON CONFLICT(signature_hash,decision_sha256) DO NOTHING", values)


def waiting_reviews(conn, decisions_table):
    """A newer decision, an explicit hold, or competing originals supersedes automatic replay."""
    if not exists(conn, WAITING) or not exists(conn, QUARANTINED):
        return ()
    holds = "".join(f" AND NOT EXISTS (SELECT 1 FROM main.{table} h WHERE h.signature_hash=w.signature_hash)"
                    for table in (EXCLUSIONS, HISTORY, PROOFS) if exists(conn, table))
    return conn.execute(f"""SELECT w.* FROM main.{WAITING} w
        WHERE NOT EXISTS (SELECT 1 FROM main.{decisions_table} d WHERE d.signature_hash=w.signature_hash)
          AND EXISTS (SELECT 1 FROM main.{QUARANTINED} a
                      WHERE a.signature_hash=w.signature_hash AND a.decision_sha256=w.decision_sha256)
          AND NOT EXISTS (SELECT 1 FROM main.{QUARANTINED} a
                          WHERE a.signature_hash=w.signature_hash AND a.decision_sha256<>w.decision_sha256)
          {holds} ORDER BY w.signature_hash""")


def retain_evidence_tables(source, target):
    """Merge a previous release's receipts in the decision migration transaction."""
    for table, (keys, _) in TABLES.items():
        if not exists(source, table):
            continue
        create_table(target, table)
        columns = [r[1] for r in target.execute(f"PRAGMA main.table_info({table})")]
        names = ",".join(columns)
        marks = ",".join("?" for _ in columns)
        match = " AND ".join(f"{key}=?" for key in keys.split(","))
        for row in source.execute(f"SELECT {names} FROM main.{table}"):
            inserted = target.execute(f"INSERT INTO main.{table} ({names}) VALUES ({marks}) "
                                      f"ON CONFLICT({keys}) DO NOTHING", tuple(row))
            if not inserted.rowcount:
                existing = target.execute(f"SELECT {names} FROM main.{table} WHERE {match}",
                                          tuple(row[k] for k in keys.split(","))).fetchone()
                if tuple(existing) != tuple(row):
                    raise ValueError(f"Conflicting grant evidence in {table} for {row['signature_hash']}.")


def packet_digest(evidence):
    """Bind all previously verified evidence except the choice of representative grant."""
    if not evidence or not all(k in evidence["grant_recipient_signature"] for k in SAMPLE_FIELDS):
        return None
    fields = {k: v for k, v in evidence["grant_recipient_signature"].items() if k not in SAMPLE_FIELDS}
    return digest({**evidence, "grant_recipient_signature": fields})


def raw_digest(raw):
    values = []
    for field in RAW_FIELDS:
        value = raw[field]
        if field in ("cash_grant_amt", "non_cash_assistance_amt") and value not in (None, ""):
            value = format(Decimal(str(value)).normalize(), "f")
        values.append(resolver.clean_text(str(value or "")))
    return digest(values)


RAW_QUERY = """SELECT g.*, coalesce(g.filer_ein,r.ein) AS donor_ein,
    coalesce(g.filer_name,r.org_name) AS donor_name FROM main.grants g
    JOIN main.returns r ON r.filing_id=g.filing_id WHERE g.id=?"""


def displayed_example(raw):
    def location(domestic, foreign):
        return resolver.clean_text(raw[domestic] if raw[domestic] is not None else raw[foreign])

    example = {
        "name": resolver.join_name(raw["business_name_line1_txt"], raw["business_name_line2_txt"]),
        "reported_ein": resolver.digits9(raw["recipient_ein"]),
        "street": location("us_address_line1_txt", "foreign_address_line1_txt"),
        "city": location("us_city_nm", "foreign_city_nm").upper(),
        "state": location("us_state_abbreviation_cd", "foreign_province_or_state_nm").upper(),
        "zip5": resolver.zip5(raw["us_zip_cd"]),
        "country": "US" if resolver.clean_text(raw["us_state_abbreviation_cd"]) else resolver.clean_text(raw["foreign_country_cd"]).upper(),
        "sample_grantor_ein": resolver.digits9(raw["donor_ein"]),
        "sample_grantor_name": resolver.clean_text(raw["donor_name"]),
        "sample_purpose": resolver.clean_text(raw["purpose_of_grant_txt"]),
    }
    if "recipient_person_nm" in raw.keys() and raw["recipient_person_nm"]:
        from grant_person_groups import person_signature_from_grant
        group = person_signature_from_grant(raw)
        if group:
            # Bind evidence to the current payee without putting their name into a packet.
            example["person_group"] = group
    return example


def filed_xml_sha256(conn, filing, relative_path=None):
    row = conn.execute("SELECT source_file FROM main.returns WHERE filing_id=?", (filing,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        return sha256_file(Path(row[0]))
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        if relative_path and configured_xml_root():
            try:
                relative = portable_relative_path(relative_path)
                recorded = str(row[0]).replace("\\", "/")
                if recorded == relative or recorded.endswith("/" + relative):
                    return sha256_file(resolve_relative_path(configured_xml_root(), relative))
            except (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError):
                pass
    return None


def dependencies(conn, signature, *, eins=(), grants=(), members=False, xml_filings=(), peer_check=None, xml_paths=None):
    """Fingerprint the additional records used to resolve a conflicting or address-only example."""
    identities, witnesses, files = {}, {}, {}
    for ein in eins:
        rows = conn.execute("""SELECT source,legal_name,display_name,street,city,state,zip5,filing_id,bmf_region
            FROM grant_work.org_identity WHERE ein=? AND source IN ('returns_org_name','bmf_name')
            ORDER BY 1,2,3,4,5,6,7,8,9""", (ein,))
        identities[ein] = digest([tuple(row) for row in rows])
    for grant_id in grants:
        raw = conn.execute(RAW_QUERY, (grant_id,)).fetchone()
        witnesses[str(grant_id)] = digest([raw_digest(raw), raw["donor_ein"], raw["donor_name"]]) if raw else None
    membership = None
    if members:
        membership = digest([(row["id"], raw_digest(row)) for row in conn.execute("""
            SELECT g.* FROM grant_work.grant_recipient_signature_grant m
            CROSS JOIN main.grants g ON g.id=m.grant_id WHERE m.signature_hash=? ORDER BY m.grant_id""", (signature,))])
    for filing in xml_filings:
        files[filing] = filed_xml_sha256(conn, filing, (xml_paths or {}).get(filing))
    result = {"eins": identities, "grants": witnesses, "members": membership, "xml_filings": files}
    if xml_paths:
        result["xml_paths"] = dict(xml_paths)
    if peer_check:
        # A new filer reporting another EIN for the same named payee merits another review.
        names, state, normalized_name = peer_check
        h = hashlib.sha256()
        for name in sorted(names):
            for row in conn.execute("""SELECT r.grant_id,r.filing_id,r.grantor_ein,r.recipient_reported_ein,
                    r.recipient_city,r.recipient_zip,coalesce(g.us_address_line1_txt,g.foreign_address_line1_txt)
                    FROM main.grant_recipient_resolved r CROSS JOIN main.grants g ON g.id=r.grant_id
                    WHERE r.recipient_reported_name=? AND r.recipient_state=? AND r.recipient_reported_ein<>''
                    ORDER BY r.grant_id""", (name, state)):
                h.update(bytes.fromhex(digest(tuple(row))))
        for row in conn.execute("""SELECT ein,source,legal_name,display_name,street,city,zip5,filing_id,bmf_region
                FROM grant_work.org_identity WHERE name_norm=? AND state=? AND source IN ('returns_org_name','bmf_name')
                ORDER BY 1,2,3,4,5,6,7,8,9""", (normalized_name, state)):
            h.update(bytes.fromhex(digest(tuple(row))))
        result.update(peer_check=peer_check, peer_sha256=h.hexdigest())
    return result


def verify_example(conn, proof, original, current, selected_ein):
    """Recheck the exact grant in the current signature and its previously certified context."""
    if not original or not current or packet_digest(current) != proof["evidence_sha256"]:
        return False
    key = proof["signature_hash"]
    signature = original["grant_recipient_signature"]
    sample = current["grant_recipient_signature"]
    if signature.get("signature_hash") != key or sample.get("signature_hash") != key:
        return False
    if selected_ein and sample["sample_grantor_ein"] == selected_ein and selected_ein not in (
            signature.get("sample_grantor_ein"), proof["verified_sample_donor"]):
        return False
    grant_id = proof["example_grant_id"]
    if not conn.execute("""SELECT 1 FROM grant_work.grant_recipient_signature_grant
                           WHERE signature_hash=? AND grant_id=?""", (key, grant_id)).fetchone():
        return False
    raw = conn.execute(RAW_QUERY, (grant_id,)).fetchone()
    if raw is None or raw["filing_id"] != proof["filing_id"] or raw_digest(raw) != proof["raw_sha256"]:
        return False
    prior = json.loads(proof["dependencies_json"])
    xml_paths = prior.get("xml_paths") or {}
    if not proof["xml_sha256"] or filed_xml_sha256(conn, raw["filing_id"], xml_paths.get(raw["filing_id"])) != proof["xml_sha256"]:
        return False
    if any(signature.get(k) != v for k, v in displayed_example(raw).items()):
        return False
    if not all(prior["grants"].values()) or not all(prior["xml_filings"].values()):
        return False
    checked = dependencies(conn, key, eins=prior["eins"], grants=prior["grants"],
                           members=prior["members"] is not None, xml_filings=prior["xml_filings"],
                           peer_check=prior.get("peer_check"), xml_paths=xml_paths)
    return checked == prior


def check_visible_exclusions(conn, final_view, signature_for_example):
    if not exists(conn, EXCLUSIONS):
        return
    from grant_recipient_source_reviews import CONFIRMED, TABLE as review_table, exists as has_reviews
    reviewed = has_reviews(conn)
    # A new documentary decision can supersede one flawed filing alias for one grant.
    # Require the original exclusion and its evidence to agree byte for byte.
    exception = (f""" AND NOT EXISTS (SELECT 1 FROM main.{review_table} r
        WHERE r.grant_id=v.grant_id AND r.filing_id=v.filing_id AND r.state='current'
        AND r.signature_hash=x.signature_hash AND r.selected_ein=x.ein AND v.final_match_source='{CONFIRMED}'
        AND json_extract(r.record_json,'$.superseded_exclusion.ein')=x.ein
        AND json_extract(r.record_json,'$.superseded_exclusion.reason')=x.reason
        AND json_extract(r.record_json,'$.superseded_exclusion.evidence_json')=x.evidence_json
        AND json_extract(x.evidence_json,'$.kind')='conflicting_filing_alias')""" if reviewed else "")
    bad = conn.execute(f"""SELECT x.signature_hash,x.ein,m.grant_id FROM main.{EXCLUSIONS} x
        CROSS JOIN grant_work.grant_recipient_signature_grant m ON m.signature_hash=x.signature_hash
        CROSS JOIN main.{final_view} v ON v.grant_id=m.grant_id WHERE v.final_resolved_ein=x.ein {exception} LIMIT 1""").fetchone()
    if bad:
        raise ValueError(f"Filed evidence excludes EIN {bad[1]} for grant {bad[2]} in {bad[0]}.")
    # A first-pass match can remove a grant from the second-pass queue entirely.
    # Search by the indexed excluded EIN and reconstruct its recipient signature.
    excluded = {}
    for key, ein in conn.execute(f"SELECT signature_hash,ein FROM main.{EXCLUSIONS}"):
        excluded.setdefault(ein, set()).add(key)
    for ein, keys in excluded.items():
        for row in conn.execute(f"SELECT grant_id FROM main.{final_view} WHERE resolved_ein=? AND final_resolved_ein=?", (ein, ein)):
            raw = conn.execute(RAW_QUERY, (row[0],)).fetchone()
            if raw is None:
                raise ValueError(f"Missing source grant {row[0]} while checking excluded EIN {ein}.")
            signature = signature_for_example(displayed_example(raw))
            if signature in keys:
                if reviewed and not conn.execute(f"""SELECT 1 FROM main.{EXCLUSIONS} x
                    JOIN main.{final_view} v ON v.grant_id=? WHERE x.signature_hash=? AND x.ein=?
                    {exception}""", (row[0], signature, ein)).fetchone():
                    continue
                raise ValueError(f"Filed evidence excludes first-pass EIN {ein} for grant {row[0]}.")
