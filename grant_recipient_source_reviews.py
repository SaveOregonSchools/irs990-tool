"""Keep grant-level decisions supported by original filings separate from model adjudications."""

import hashlib
import json
import re
from pathlib import Path

import grant_review_evidence as evidence
import grant_review_reconfirmation as reconfirmation
import grant_campus_recipients as campus
import grant_nonspecific_recipients as nonspecific
from scan_xml_sources import resolve_relative_path, sha256_file


TABLE = "grant_recipient_filed_review"
HISTORY = "grant_recipient_filed_review_history"
OTHER_CLAIMANTS = "grant_recipient_filed_review_claimants"
SELF_LINK = "self_link"
CONFIRMED = "filed_recipient_confirmed"
UNRESOLVED = "filed_recipient_unresolved"
PENDING = "filed_recipient_needs_review"
FIELDS = ("grant_id", "filing_id", "signature_hash", "reported_ein", "disposition", "selected_ein",
          "selected_name", "base_ein", "base_status", "applied_ein", "applied_model", "state",
          "context_sha256", "review_sha256", "record_json")
IDENTITY_FIELDS = ("source", "legal_name", "alias_name", "display_name", "street", "city", "state", "zip5",
                   "filing_id", "tax_year", "subsection", "foundation", "deductibility", "ntee_cd", "status")
CANDIDATE_FIELDS = ("candidate_id", "candidate_rank", "ein", "candidate_name", "source", "street", "city",
                    "state", "zip5", "name_score", "address_score", "reported_ein_match", "candidate_reason",
                    "candidate_score")


def exists(conn, schema="main"):
    if schema not in {"main", "prior"}:
        raise ValueError("Unexpected review database.")
    return conn.execute(f"SELECT 1 FROM {schema}.sqlite_schema WHERE type='table' AND name=?", (TABLE,)).fetchone() is not None


def create_schema(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {OTHER_CLAIMANTS}(
        grant_id INTEGER NOT NULL,review_sha256 TEXT NOT NULL,claimants_sha256 TEXT NOT NULL,
        PRIMARY KEY(grant_id,review_sha256)) WITHOUT ROWID""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}(
        grant_id INTEGER PRIMARY KEY, filing_id TEXT NOT NULL, signature_hash TEXT NOT NULL, reported_ein TEXT NOT NULL,
        disposition TEXT NOT NULL CHECK(disposition IN ('confirmed','unresolved')),
        selected_ein TEXT NOT NULL, selected_name TEXT NOT NULL, base_ein TEXT NOT NULL, base_status TEXT NOT NULL,
        applied_ein TEXT NOT NULL, applied_model TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('current','needs_review')), context_sha256 TEXT NOT NULL,
        review_sha256 TEXT NOT NULL, record_json TEXT NOT NULL,
        CHECK((disposition='confirmed' AND length(selected_ein)=9 AND selected_ein NOT GLOB '*[^0-9]*'
               AND trim(selected_name)<>'') OR (disposition='unresolved' AND selected_ein='' AND selected_name='')))""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {HISTORY}(
        grant_id INTEGER NOT NULL, review_sha256 TEXT NOT NULL, record_json TEXT NOT NULL,
        PRIMARY KEY(grant_id,review_sha256))""")
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_filed_review_ein ON {TABLE}(selected_ein)")


def review_join(base, alias="filed"):
    return f" LEFT JOIN {TABLE} AS {alias} ON {alias}.grant_id={base}.grant_id AND {alias}.filing_id={base}.filing_id "


def current_sql(base, applied, alias="filed"):
    return (f"({alias}.state='current' AND {alias}.reported_ein=coalesce({base}.recipient_reported_ein,'') "
            f"AND {alias}.base_ein=coalesce({base}.resolved_ein,'') AND {alias}.base_status=coalesce({base}.match_status,'') "
            f"AND {alias}.applied_ein=coalesce({applied}.selected_ein,'') AND {alias}.applied_model=coalesce({applied}.model,''))")


def effective_sql(ordinary, field, base, applied, alias="filed"):
    """Use ordinary grant logic unless a source review covers this filing and grant."""
    valid = current_sql(base, applied, alias)
    if field == "source":
        reviewed = (f"CASE WHEN NOT {valid} THEN '{PENDING}' WHEN {alias}.disposition='confirmed' "
                    f"THEN '{CONFIRMED}' ELSE '{UNRESOLVED}' END")
    else:
        selection, empty = {"ein": (f"{alias}.selected_ein", "''"), "name": (f"{alias}.selected_name", "''"),
                            "confidence": ("1.0", "0.0")}[field]
        reviewed = f"CASE WHEN {valid} AND {alias}.disposition='confirmed' THEN {selection} ELSE {empty} END"
    return f"CASE WHEN {alias}.grant_id IS NULL THEN ({ordinary}) ELSE {reviewed} END"


def final_values_sql(base, applied, reviewed, *, references=False, guard_self=False, has_status=False):
    use_applied = f"coalesce({applied}.selected_ein,'')<>''"
    source = f"""CASE WHEN NOT ({use_applied}) THEN 'deterministic'
        WHEN {applied}.model='rule:reported_ein_identity_lookup' THEN 'reported_ein_identity_lookup'
        WHEN {applied}.model='rule:reported_ein_address_location' THEN 'reported_ein_address_location'
        WHEN {applied}.model='rule:reported_ein_from_filing_unverified' THEN 'reported_ein_from_filing_unverified'
        WHEN {applied}.model LIKE 'rule:%' THEN 'reported_ein_rule' ELSE 'ai_assisted' END"""
    normal = {"source": source}
    for field, chosen, original in (("ein","selected_ein","resolved_ein"), ("name","selected_name","resolved_org_name"),
                                    ("confidence","ai_confidence","confidence")):
        normal[field] = f"CASE WHEN {use_applied} THEN {applied}.{chosen} ELSE {base}.{original} END"
    if has_status:
        # The first pass can surface an as-filed assertion. The enhanced
        # decision also checks the BMF, prior decisions and recipient exclusions.
        awaiting = f"{base}.match_status='as_filed' AND NOT ({use_applied})"
        empty = {"ein": "''", "name": "''", "confidence": "0.0", "source": "'reported_ein_review'"}
        # A stale applied decision must not revive a withdrawn national match.
        # Current documentary reviews below still take precedence.
        held = dict(empty, source=f"'{nonspecific.NATIONAL_HOLD}'")
        normal = {k: f"CASE WHEN {base}.match_status='{nonspecific.NATIONAL_HOLD}' THEN {held[k]} "
                     f"WHEN {awaiting} THEN {empty[k]} ELSE ({v}) END" for k, v in normal.items()}
    if references:
        normal = nonspecific.guard_sql(base, normal)
    if reviewed:
        normal = {k: effective_sql(v, k, base, applied) for k, v in normal.items()}
    if guard_self:
        # Check the effective recipient after documentary overrides. A valid
        # correction to another EIN must survive a self-EIN on the original.
        same = f"{base}.grantor_ein<>'' AND {base}.grantor_ein=({normal['ein']})"
        held = {"source": f"'{SELF_LINK}'", "ein": "''", "name": "''", "confidence": "0.0"}
        return {k: f"CASE WHEN {same} THEN {held[k]} ELSE ({v}) END" for k, v in normal.items()}
    return normal


def _valid_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def validate_record(record):
    if campus.is_record(record):
        campus.validate(record)
        return
    if not isinstance(record["grant_id"], int) or record["grant_id"] < 1 or not record["filing_id"]:
        raise ValueError("Invalid grant reference.")
    eins = record["compared_eins"]
    if (not isinstance(eins, list) or len(set(eins)) != len(eins) or len(eins) < 2
            or any(re.fullmatch(r"[0-9]{9}", ein) is None for ein in eins)
            or record["reported_ein"] not in eins or not str(record["basis"]).strip()):
        raise ValueError("A source review requires the competing EINs and its evidence.")
    confirmed = record["disposition"] == "confirmed"
    if (record["disposition"] not in ("confirmed", "unresolved")
            or (confirmed and (record["selected_ein"] not in eins or not record["selected_name"].strip()))
            or (not confirmed and (record["selected_ein"] or record["selected_name"]))):
        raise ValueError("The selected recipient does not agree with the review disposition.")
    for key in ("raw_sha256", "original_decision_sha256"):
        if not _valid_sha(record[key]):
            raise ValueError(f"Invalid {key}.")
    grant = record["grant_source"]
    if grant["filing_id"] != record["filing_id"] or not isinstance(grant["ordinal"], int) or grant["ordinal"] < 1:
        raise ValueError("The original grant needs a filing and paid-grant ordinal.")
    if not record["witnesses"]:
        raise ValueError("The review needs documentary witnesses for the identity comparison.")
    exception = record.get("superseded_exclusion")
    if exception is not None:
        if (not confirmed or exception.get("ein") != record["selected_ein"] or not exception.get("reason")
                or json.loads(exception["evidence_json"]).get("kind") != "conflicting_filing_alias"
                or not record.get("exclusion_resolution")
                or not any(s["filing_id"] != grant["filing_id"] for s in record["witnesses"])):
            raise ValueError("Overcoming a conflicting alias requires a documented grant-specific identity correction.")
    for source in [grant, *record["witnesses"]]:
        if not source["filing_id"] or not _valid_sha(source["sha256"]) or not source["relative_path"]:
            raise ValueError("Incomplete original source reference.")
        if Path(source["relative_path"].replace("\\", "/")).stem != source["filing_id"]:
            raise ValueError("The original XML filename and filing ID differ.")


def verify_materialized(conn):
    if not exists(conn):
        return
    reconfirmation.verify_receipts(conn)
    keys = ("grant_id", "filing_id", "signature_hash", "reported_ein", "disposition", "selected_ein", "selected_name")
    for row in conn.execute(f"SELECT * FROM {TABLE}"):
        record = json.loads(row["record_json"])
        validate_record(record)
        if evidence.digest(record) != row["review_sha256"] or any(record[k] != row[k] for k in keys):
            raise ValueError(f"Effective source review differs from its record for grant {row['grant_id']}.")


def verify_grant_examples(records, xml_root):
    from xml.etree import ElementTree
    import rebuild_irs990_slim_clean as loader

    by_file = {}
    witnesses = {}
    for record in records:
        validate_record(record)
        by_file.setdefault(record["grant_source"]["relative_path"], []).append(record)
        for witness in record["witnesses"]:
            witnesses.setdefault(witness["relative_path"], {})[evidence.digest(witness)] = witness
    for relative in by_file.keys() | witnesses.keys():
        path = resolve_relative_path(Path(xml_root), relative)
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        root = ElementTree.fromstring(data)
        header = loader.header_extract(root, path)
        grants = loader.find_groups(root, loader.GROUP_TAGS["grants"])
        for record in by_file.get(relative, ()):
            source = record["grant_source"]
            if (not header or header["filing_id"] != record["filing_id"] or digest != source["sha256"]
                    or source["ordinal"] > len(grants)):
                raise ValueError(f"Original grant filing differs for grant {record['grant_id']}.")
            element = grants[source["ordinal"] - 1]
            raw = loader.extract_paid_grants([element], header)
            if not raw or not loader.should_keep_grant_row(element, raw[0]) or evidence.raw_digest(raw[0]) != record["raw_sha256"]:
                raise ValueError(f"Original paid-grant example differs for grant {record['grant_id']}.")
        elements = {}
        for witness in witnesses.get(relative, {}).values():
            if header is None or header["filing_id"] != witness["filing_id"] or digest != witness["sha256"]:
                raise ValueError(f"Documentary witness differs from the retained filing {relative}.")
            kind = witness["kind"]
            if witness.get("raw") and kind in {"other_grant", "same_grantor_other_filing", "distinct_paid_grant_in_same_return",
                    "independent_grant_to_legal_name_at_filed_address", "independent_third_ein_grant"}:
                ordinal = int(witness["locator"])
                raw = loader.extract_paid_grants([grants[ordinal - 1]], header) if 0 < ordinal <= len(grants) else []
                if not raw or evidence.raw_digest(raw[0]) != witness["raw"]:
                    raise ValueError(f"Corroborating paid-grant ordinal or digest differs in {relative}.")
                if kind in ("other_grant", "independent_grant_to_legal_name_at_filed_address") and (
                        raw[0].get("recipient_ein") != witness["ein"] or header["ein"] != witness.get("donor", header["ein"])):
                    raise ValueError(f"Independent donor or recipient EIN differs in {relative}.")
            elif witness.get("raw"):
                tag = witness["tag"]
                if tag not in elements:
                    elements[tag] = {hashlib.sha256(ElementTree.tostring(n)).hexdigest()
                                     for n in root.iter() if loader.local(n.tag) == tag}
                if witness["raw"] not in elements[tag]:
                    raise ValueError(f"Corroborating disclosure differs in {relative}.")
            elif kind != "original_conflicting_recipient" and header["ein"] != witness["ein"]:
                raise ValueError(f"Documentary witness filer EIN differs in {relative}.")


class ReviewContext:
    """Cache source hashes, organization histories and rankings shared by grant reviews in a release."""

    def __init__(self, conn, xml_root):
        self.conn = conn
        self.xml_root = Path(xml_root).resolve() if xml_root else None
        self.files = {}
        self.own_filings = {}
        self.filings = {}
        self.organizations = {}
        self.rankings = {}
        self.archives = {}
        self.claimants = {}
        self.indexed_locations = {"name_norm","street_norm","zip5"}.issubset(
            r[1] for r in conn.execute("PRAGMA grant_work.table_info(org_identity)"))

    def file_hash(self, relative):
        if relative not in self.files:
            if self.xml_root is None:
                self.files[relative] = None
            else:
                path = resolve_relative_path(self.xml_root, relative)
                self.files[relative] = sha256_file(path) if path.is_file() else None
        return self.files[relative]

    def organization(self, ein, *, through_year=None):
        key = ein, through_year
        if key not in self.organizations:
            where = "ein=?"
            params = [ein]
            if through_year is not None:
                where += " AND (tax_year IS NULL OR tax_year<=? OR source IN ('bmf_name','bmf_sort_name','bmf_ico'))"
                params.append(through_year)
            values = [tuple(row) for row in self.conn.execute(
                f"SELECT {','.join(IDENTITY_FIELDS)} FROM grant_work.org_identity WHERE {where}", params)]
            # Canonical serialization sorts records without relying on volatile SQLite row IDs.
            self.organizations[key] = evidence.digest(sorted(json.dumps(row, ensure_ascii=False) for row in values))
        return self.organizations[key]

    def ranking(self, signature):
        if signature not in self.rankings:
            values = [tuple(row) for row in self.conn.execute(
                f"SELECT {','.join(CANDIDATE_FIELDS)} FROM grant_work.grant_recipient_ai_candidate "
                "WHERE signature_hash=? ORDER BY candidate_rank,candidate_id", (signature,))]
            self.rankings[signature] = evidence.digest(values)
        return self.rankings[signature]

    def other_claimants(self, record):
        """Watch third EINs cited by the reviewer and exact name/address claimants outside the ranked list."""
        import grant_ai_assist_v1 as matcher
        signature = record["signature_hash"]
        if signature not in self.claimants:
            found = set()
            raw = self.conn.execute(evidence.RAW_QUERY, (record["grant_id"],)).fetchone()
            if raw and self.indexed_locations:
                example = evidence.displayed_example(raw)
                key = matcher.normalize_name(example["name"]), matcher.normalize_address(example["street"]), example["zip5"]
                if all(key):
                    found.update(r[0] for r in self.conn.execute("""SELECT DISTINCT ein FROM grant_work.org_identity
                        WHERE name_norm=? AND street_norm=? AND zip5=?""", key))
            self.claimants[signature] = found
        others = (self.claimants[signature] | set(record.get("third_ein_leads", ()))) - set(record["compared_eins"])
        return evidence.digest([(ein,self.organization(ein)) for ein in sorted(others)])

    def original_filing(self, source):
        fid = source["filing_id"]
        if fid not in self.filings:
            row = self.conn.execute("""SELECT r.ein,r.tax_year,c.filing_id
                FROM main.returns r LEFT JOIN main.canonical_by_ein_year c ON c.ein=r.ein AND c.tax_year=r.tax_year
                WHERE r.filing_id=?""", (fid,)).fetchone()
            self.filings[fid] = tuple(row) if row else None
        return self.filings[fid], self.file_hash(source["relative_path"])

    def measure(self, record, *, documentary_only=False):
        from grant_ai_assist_v1 import reported_grant_signature
        import grant_filed_payees
        gid, signature = record["grant_id"], record["signature_hash"]
        raw = self.conn.execute(evidence.RAW_QUERY, (gid,)).fetchone()
        if not raw or raw["filing_id"] != record["filing_id"] or evidence.raw_digest(raw) != record["raw_sha256"]:
            return None
        if reported_grant_signature(evidence.displayed_example(raw)) != signature:
            return None
        original = (signature, record["original_decision_sha256"])
        if original not in self.archives:
            row = self.conn.execute(f"SELECT decision_json FROM main.{evidence.QUARANTINED} "
                                    "WHERE signature_hash=? AND decision_sha256=?", original).fetchone()
            self.archives[original] = bool(row and evidence.digest(json.loads(row[0])) == original[1])
        if not self.archives[original]:
            return None
        filings = []
        for source in [record["grant_source"], *record["witnesses"]]:
            metadata, actual = self.original_filing(source)
            if not metadata or actual != source["sha256"]:
                return None
            filings.append((source["filing_id"], metadata, actual))
        resolved = self.conn.execute("""SELECT filing_id,recipient_reported_ein,resolved_ein,resolved_org_name,
            resolved_filing_id,match_status,match_method,confidence,warning_flags,candidate_count
            FROM main.grant_recipient_resolved WHERE grant_id=?""", (gid,)).fetchone()
        if (not resolved or resolved["recipient_reported_ein"] != record["reported_ein"]
                or (record["selected_ein"] and resolved["match_status"] == grant_filed_payees.STATUS)):
            return None
        applied = self.conn.execute("""SELECT signature_hash,selected_ein,selected_name,ai_confidence,ai_decision,model
            FROM main.grant_recipient_ai_applied WHERE grant_id=?""", (gid,)).fetchone()
        exclusions = []
        if evidence.exists(self.conn, evidence.EXCLUSIONS):
            exclusions = [tuple(v) for v in self.conn.execute(
                f"SELECT ein,reason,evidence_json FROM main.{evidence.EXCLUSIONS} WHERE signature_hash=? ORDER BY ein", (signature,))]
        blocking = [dict(zip(("ein", "reason", "evidence_json"), row)) for row in exclusions
                    if row[0] == record["selected_ein"]]
        acknowledged = record.get("superseded_exclusion")
        if blocking != ([acknowledged] if acknowledged is not None else []):
            return None
        identities = [(ein, self.organization(ein)) for ein in sorted(record["compared_eins"])]
        inputs = [record["raw_sha256"], sorted(filings), identities, self.ranking(signature)]
        if not documentary_only:
            inputs.extend((tuple(resolved), tuple(applied) if applied else None))
        fingerprint = evidence.digest([*inputs, exclusions])
        guards = (resolved["resolved_ein"] or "", resolved["match_status"] or "",
                  (applied["selected_ein"] or "") if applied else "", (applied["model"] or "") if applied else "")
        return fingerprint, guards


def install(conn, records, xml_root):
    """Validate the supplied records inside the caller's transaction before publishing any results."""
    records = list(records)
    if any(campus.is_record(record) for record in records):
        raise ValueError("Generate campus comparisons from the staged original filings and BMF.")
    verify_grant_examples(records, xml_root)
    create_schema(conn)
    context = ReviewContext(conn, xml_root)
    seen = set()
    changed = 0
    for record in records:
        validate_record(record)
        gid = record["grant_id"]
        if gid in seen:
            raise ValueError(f"Duplicate grant {gid} in the source review.")
        seen.add(gid)
        digest = evidence.digest(record)
        old = conn.execute(f"SELECT review_sha256,record_json,context_sha256,state FROM {TABLE} WHERE grant_id=?", (gid,)).fetchone()
        if old and old[0] == digest:
            # Replaying the same review file cannot affirm it against changed evidence.
            continue
        measurement = context.measure(record)
        if measurement is None:
            raise ValueError(f"Grant {gid} does not match its source evidence or has a conflicting exclusion.")
        context_hash, guards = measurement
        if old:
            conn.execute(f"INSERT OR IGNORE INTO {HISTORY} VALUES (?,?,?)", (gid, old[0], old[1]))
        data = (gid, record["filing_id"], record["signature_hash"], record["reported_ein"], record["disposition"],
                record["selected_ein"], record["selected_name"], *guards, "current", context_hash, digest,
                json.dumps(record, ensure_ascii=False, sort_keys=True))
        conn.execute(f"INSERT OR REPLACE INTO {TABLE} ({','.join(FIELDS)}) VALUES ({','.join('?' for _ in FIELDS)})", data)
        conn.execute(f"INSERT OR REPLACE INTO {OTHER_CLAIMANTS} VALUES (?,?,?)", (gid,digest,context.other_claimants(record)))
        changed += 1
    return changed


def can_rebind(record, saved, current, context, prior_context, fresh_proofs=None):
    """A resolver transition can change its method without changing any documentary input."""
    if current is None or prior_context is None:
        return False
    base, status, applied, _ = current[1]
    # Surfacing the unchanged original EIN as reported adds no new claim
    # against a documented correction. Still verify its original proof below.
    source_only = status == "as_filed" and base == record["reported_ein"]
    if ((base and base != record["selected_ein"] and not source_only)
            or (applied and applied != record["selected_ein"])):
        return False
    prior = prior_context.conn.execute(f"SELECT state,review_sha256,context_sha256 FROM {TABLE} WHERE grant_id=?",
                                       (record["grant_id"],)).fetchone()
    if not prior or tuple(prior) != ("current", saved["review_sha256"], saved["context_sha256"]):
        return False
    old = prior_context.measure(record)
    if old is None or old[0] != saved["context_sha256"]:
        return False
    before = prior_context.measure(record, documentary_only=True)
    after = context.measure(record, documentary_only=True)
    if before is None or after is None:
        return False
    if before[0] == after[0]:
        return True
    if fresh_proofs is not None:
        proof = reconfirmation.current_proof(record, context, prior_context)
        if proof is not None:
            fresh_proofs.append((record, saved["context_sha256"], current[0], proof))
            return True
    return False


def carry_and_refresh(conn, xml_root, prior_context=None, *, activity=None):
    """Bring forward missing source reviews, then withdraw bindings affected by new release evidence."""
    if not exists(conn, "prior") and not exists(conn):
        return False, 0
    create_schema(conn)
    before = conn.total_changes
    if exists(conn, "prior"):
        reconfirmation.carry_receipts(conn)
        columns = ",".join(FIELDS)
        conn.execute(f"INSERT OR IGNORE INTO main.{TABLE} ({columns}) SELECT {columns} FROM prior.{TABLE}")
        conn.execute(f"INSERT OR IGNORE INTO main.{HISTORY} SELECT * FROM prior.{HISTORY}")
        if conn.execute("SELECT 1 FROM prior.sqlite_schema WHERE name=?", (OTHER_CLAIMANTS,)).fetchone():
            conn.execute(f"INSERT OR IGNORE INTO main.{OTHER_CLAIMANTS} SELECT * FROM prior.{OTHER_CLAIMANTS}")
        conflict = conn.execute(f"""SELECT p.grant_id FROM prior.{TABLE} p JOIN main.{TABLE} n USING(grant_id)
            WHERE p.review_sha256<>n.review_sha256 AND NOT EXISTS(
              SELECT 1 FROM main.{HISTORY} h WHERE h.grant_id=p.grant_id AND h.review_sha256=p.review_sha256)
            LIMIT 1""").fetchone()
        if conflict:
            raise ValueError(f"Independent source review differs for grant {conflict[0]}.")
    verify_materialized(conn)
    context = ReviewContext(conn, xml_root)
    pending = 0
    rebound = 0
    fresh_proofs = []
    for row in conn.execute(f"SELECT grant_id,record_json,review_sha256,context_sha256,state FROM {TABLE} ORDER BY grant_id"):
        record = json.loads(row["record_json"])
        if evidence.digest(record) != row["review_sha256"] or record["grant_id"] != row["grant_id"]:
            raise ValueError(f"Source review history differs for grant {row['grant_id']}.")
        if campus.is_record(record):
            # The caller rechecks these against the current BMF and all competing donor-reported EINs.
            continue
        current = context.measure(record)
        if current is not None:
            observed = context.other_claimants(record)
            expected = conn.execute(f"SELECT claimants_sha256 FROM {OTHER_CLAIMANTS} WHERE grant_id=? AND review_sha256=?",
                                    (row["grant_id"], row["review_sha256"])).fetchone()
            if expected is None:
                # An older release can provide its own read-only baseline for this new observation.
                baseline = prior_context.other_claimants(record) if prior_context is not None else observed
                conn.execute(f"INSERT INTO {OTHER_CLAIMANTS} VALUES (?,?,?)", (row["grant_id"], row["review_sha256"], baseline))
            else:
                baseline = expected[0]
            if observed != baseline:
                current = None
        if current is None or current[0] != row["context_sha256"]:
            if can_rebind(record, row, current, context, prior_context, fresh_proofs):
                conn.execute(f"""UPDATE {TABLE} SET base_ein=?,base_status=?,applied_ein=?,applied_model=?,
                    context_sha256=?,state='current' WHERE grant_id=?""", (*current[1], current[0], row["grant_id"]))
                rebound += 1
                continue
            if row["state"] == "current":
                conn.execute(f"UPDATE {TABLE} SET state='needs_review' WHERE grant_id=?", (row["grant_id"],))
            pending += 1
        elif row["state"] != "current":
            # Exact restoration of all documentary and resolver inputs supports the original binding again.
            conn.execute(f"UPDATE {TABLE} SET state='current' WHERE grant_id=?", (row["grant_id"],))
            rebound += 1
    if fresh_proofs:
        verify_grant_examples([item[0] for item in fresh_proofs], xml_root)
        reconfirmation.record_proofs(conn, fresh_proofs)
    if activity is not None:
        activity.update(rebound=rebound, reconfirmed=len(fresh_proofs))
    return conn.total_changes != before, pending
