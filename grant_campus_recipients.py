"""Check college recipients against the legal identity behind campus chapter names in the IRS BMF."""

from collections import defaultdict
from functools import lru_cache
import json
import re

import grant_campus_sources as sources
import grant_review_evidence as evidence
import resolve_grant_recipients as resolver

KIND = "campus_affiliate_comparison_v1"
AFFILIATE = re.compile(r"\b(?:FRATERNIT(?:Y|IES)|SORORIT(?:Y|IES)|HONOU?R SOCIET(?:Y|IES))\b")
CAMPUS = re.compile(r"\b(?:UNIVERSITY|UNIVERSIDAD|UNIVERSIT[EÉ]|UNIV|COLLEGE)\b")
SPECIFIC = re.compile(
    r"\b(?:FRATERNIT\w*|SORORIT\w*|CHAPTER|SOCIETY|ALUMNI|FOUNDATION|CLUB|ASSOCIATION|SISTERS?|BROTHERS?|PHI|DELTA|GAMMA|KAPPA|CHI|ALPHA|SIGMA|ZETA|THETA|BETA|PI|LAMBDA|OMEGA|EPSILON|TAU)\b"
)
GOVERNMENT = re.compile(
    r"\b(?:PUBLIC (?:RESEARCH )?(?:UNIVERSITY|COLLEGE)|(?:STATE|GOVERNMENT)(?:AL)? (?:AGENCY|ENTITY|INSTITUTION|UNIVERSITY)|GOV(?:T|ERNMENT)?|SECTION 115|SEC 115)\b"
)


def academic_name(name):
    value = resolver.normalize_name(name)
    return value if len(value.split()) >= 2 and CAMPUS.search(value) and not SPECIFIC.search(value) else ""


def is_record(record):
    return record.get("evidence_type") == KIND


def validate(record):
    gid = record.get("grant_id")
    if (
        not isinstance(gid, int)
        or gid < 1
        or record.get("reported_ein") != ""
        or not academic_name(record.get("filed_name"))
    ):
        raise ValueError("Invalid filed college recipient.")
    valid_sha = lambda s: isinstance(s, str) and bool(re.fullmatch("[a-f0-9]{64}", s))
    target = record.get("grant_source", {})
    missing = target.get("unavailable") is True
    if (
        target.get("grant_id") != gid
        or target.get("filing_id") != record.get("filing_id")
        or target.get("raw_sha256") != record.get("raw_sha256")
        or not valid_sha(target.get("raw_sha256"))
        or (
            missing
            and (record.get("disposition") != "unresolved" or target.get("sha256") or target.get("ordinal"))
        )
        or (
            not missing
            and (
                not valid_sha(target.get("sha256"))
                or not isinstance(target.get("ordinal"), int)
                or target["ordinal"] < 1
            )
        )
    ):
        raise ValueError("Incomplete original college payment.")
    if not record.get("rejected_names") or not all(
        AFFILIATE.search(name) for name in record["rejected_names"]
    ):
        raise ValueError("The BMF does not identify the rejected EIN as a campus organization.")
    rejected = record["rejected_ein"]
    selected = record["selected_ein"]
    if not re.fullmatch(r"[0-9]{9}", rejected) or rejected not in record["compared_eins"]:
        raise ValueError("A filed comparison needs the rejected campus EIN.")
    if record["disposition"] == "confirmed":
        seen = set()
        if (
            not re.fullmatch(r"[0-9]{9}", selected)
            or selected == rejected
            or selected not in record["compared_eins"]
            or not record["selected_name"]
            or not record.get("address_key")
        ):
            raise ValueError("Invalid selected university identity.")
        for w in record["witnesses"]:
            if (
                w["ein"] != selected
                or w["address_key"] != record["address_key"]
                or w["donor_ein"] == target["donor_ein"]
                or not valid_sha(w["sha256"])
                or not valid_sha(w["raw_sha256"])
                or w["ordinal"] < 1
            ):
                raise ValueError("Independent original grant does not identify the same campus and EIN.")
            seen.add(w["donor_ein"])
        if len(seen) < 2:
            raise ValueError("Two independent donors must identify the university.")
    elif record["disposition"] != "unresolved" or selected or record["selected_name"]:
        raise ValueError("Invalid campus review disposition.")


def address_key(raw):
    example = evidence.displayed_example(raw)
    parts = (
        academic_name(example["name"]),
        resolver.normalize_address(example["street"]),
        example["city"],
        example["state"],
        example["zip5"],
    )
    return parts if all(parts) and len(parts[-2]) == 2 else ()


def fraternal_eins(conn):
    hits = defaultdict(set)
    for ein, legal in conn.execute("""SELECT DISTINCT ein,upper(legal_name) FROM grant_work.org_identity
        WHERE source='bmf_name' AND (instr(upper(legal_name),'FRATERNIT') OR instr(upper(legal_name),'SORORIT')
        OR instr(upper(legal_name),'HONOR SOCIET') OR instr(upper(legal_name),'HONOUR SOCIET'))"""):
        if legal and AFFILIATE.search(legal):
            hits[ein].add(legal)
    for ein in list(hits):
        official = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT upper(legal_name) FROM grant_work.org_identity WHERE ein=? AND source='bmf_name'",
                (ein,),
            )
        }
        if official != hits[ein]:
            del hits[ein]
    return hits


def supported_schema(conn):
    columns = {r[1] for r in conn.execute("PRAGMA grant_work.table_info(org_identity)")}
    return {"ein", "source", "legal_name", "subsection"}.issubset(columns) and all(
        conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name=?", (n,)).fetchone()
        for n in (
            "grant_recipient_resolved",
            "grant_recipient_ai_applied",
            "grants",
            "canonical_by_ein_year",
            "returns",
        )
    )


def discover(conn, check_space=lambda: None):
    import grant_ai_assist_v1 as ai
    import grant_recipient_source_reviews as filed

    previous = {}
    protected = set()
    if filed.exists(conn):
        for r in conn.execute(f"SELECT grant_id,record_json FROM {filed.TABLE}"):
            obj = json.loads(r[1])
            if is_record(obj):
                previous[r[0]] = obj
            else:
                protected.add(r[0])
    if not supported_schema(conn):
        if previous:
            raise ValueError("The campus review requires the staged BMF and paid grant sources.")
        return {}, {}, previous
    legal = fraternal_eins(conn)
    ids = set(previous)
    for index, ein in enumerate(legal):
        if index % 3000 == 0:
            check_space()
        for table, column in ((ai.APPLIED_TABLE, "selected_ein"), (ai.RESOLVED_TABLE, "resolved_ein")):
            ids.update(r[0] for r in conn.execute(f"SELECT grant_id FROM {table} WHERE {column}=?", (ein,)))
    cases = {}
    for gid in sorted(ids - protected):
        row = conn.execute(
            f"""SELECT r.filing_id,r.recipient_reported_ein,r.recipient_reported_name,r.resolved_ein,r.match_status,
                   a.selected_ein,a.model FROM {ai.RESOLVED_TABLE} r LEFT JOIN {ai.APPLIED_TABLE} a ON a.grant_id=r.grant_id
                   WHERE r.grant_id=?""",
            (gid,),
        ).fetchone()
        if not row:
            continue
        fid, reported, name, base, status, applied, model = row
        ordinary = applied or base or ""
        rejected = ordinary if ordinary in legal else (previous.get(gid) or {}).get("rejected_ein", "")
        if not rejected or rejected not in legal or reported or not academic_name(name):
            continue
        raw = conn.execute(evidence.RAW_QUERY, (gid,)).fetchone()
        if not raw or raw["filing_id"] != fid:
            raise ValueError(f"Missing raw payment {gid}.")
        purpose = (raw["purpose_of_grant_txt"] or "").upper()
        if AFFILIATE.search(purpose) or re.search(r"\bCHAPTER\b", purpose):
            continue
        signature = ai.reported_grant_signature(evidence.displayed_example(raw))
        cases[gid] = dict(
            fid=fid,
            label=name,
            raw=evidence.raw_digest(raw),
            donor=raw["donor_ein"],
            key=address_key(raw),
            rejected=rejected,
            legal=sorted(legal[rejected]),
            guards=(base or "", status or "", applied or "", model or ""),
            ordinary=ordinary,
            signature=signature,
        )
    return cases, legal, previous


def qualifying_witnesses(conn, cases, affiliate_eins, check_space=lambda: None):
    # Enumerate the covering name index once for spelling/case variants. Only then visit raw payments at the relevant campus addresses.
    group_keys = {c["key"] for c in cases.values() if c["key"]}
    names = {key[0] for key in group_keys}
    seen = defaultdict(lambda: defaultdict(dict))
    variants = [
        label
        for (label,) in conn.execute(
            "SELECT DISTINCT recipient_reported_name FROM main.grant_recipient_resolved ORDER BY recipient_reported_name"
        )
        if label and resolver.normalize_name(label) in names
    ]
    from grant_ai_assist_v1 import usable_reported_ein

    for i, label in enumerate(variants):
        if i % 250 == 0:
            check_space()
        for row in conn.execute(
            """SELECT r.grant_id,r.recipient_reported_ein FROM main.grant_recipient_resolved r
            JOIN main.canonical_by_ein_year k ON k.filing_id=r.filing_id WHERE r.recipient_reported_name=?
            AND r.recipient_reported_ein<>'' ORDER BY r.grant_id""",
            (label,),
        ):
            gid, reported = row
            ein = usable_reported_ein(reported)
            if not ein or ein in affiliate_eins:
                continue
            raw = conn.execute(evidence.RAW_QUERY, (gid,)).fetchone()
            key = address_key(raw)
            if key not in group_keys or raw["donor_ein"] == ein:
                continue
            donors = seen[key][ein]
            # Four different donors allow the target donor to be excluded while keeping independent sources.
            if raw["donor_ein"] not in donors and len(donors) < 4:
                donors[raw["donor_ein"]] = (gid, raw["filing_id"], evidence.raw_digest(raw))
    return seen


def identity_check(conn, ein, label):
    rows = list(
        conn.execute(
            """SELECT DISTINCT legal_name,subsection FROM grant_work.org_identity
               WHERE ein=? AND source='bmf_name' ORDER BY 1,2""",
            (ein,),
        )
    )
    if not rows:
        rows = list(
            conn.execute(
                """SELECT DISTINCT legal_name,'' FROM grant_work.org_identity
                    WHERE ein=? AND source='returns_org_name' ORDER BY 1""",
                (ein,),
            )
        )
    names = sorted({str(r[0] or "").upper() for r in rows if r[0]})
    if not names:
        return "unknown", []
    if all(SPECIFIC.search(n) for n in names):
        return "affiliate", names
    normalized = resolver.normalize_name(label)
    tokens = set(normalized.split())
    if all(
        academic_name(n)
        and (
            resolver.normalize_name(n) == normalized
            or (len(tokens) >= 2 and tokens <= set(resolver.normalize_name(n).split()))
        )
        for n in names
    ):
        return "institution", names
    return "other", names


def compile_records(conn, check_space=lambda: None, *, prior_facts=None, xml_root=None):
    cases, affiliates, previous = discover(conn, check_space)
    if not cases:
        return {}, previous
    groups = qualifying_witnesses(conn, cases, affiliates, check_space)
    requests = {gid: (x["fid"], x["raw"]) for gid, x in cases.items()}
    for options in groups.values():
        for donors in options.values():
            requests.update((gid, (fid, digest)) for gid, fid, digest in donors.values())
    cached = dict(prior_facts or {})
    for old in previous.values():
        for fact in [old["grant_source"], *old["witnesses"]]:
            cached.setdefault(fact["grant_id"], fact)
    print(
        f"Checking {len(cases):,} campus payments and {len(requests) - len(cases):,} potential independent donor entries.",
        flush=True,
    )
    facts = sources.read_sources(conn, requests, check_space, cached, xml_root=xml_root)
    owner = lru_cache(maxsize=None)(lambda ein, label: identity_check(conn, ein, label))
    excluded = defaultdict(set)
    if evidence.exists(conn, evidence.EXCLUSIONS):
        for signature, ein in conn.execute(f"SELECT signature_hash,ein FROM {evidence.EXCLUSIONS}"):
            excluded[signature].add(ein)
    records = {}
    for gid, target in cases.items():
        original = facts.get(gid)
        if not original:
            original = dict(
                grant_id=gid,
                filing_id=target["fid"],
                donor_ein=target["donor"],
                raw_sha256=target["raw"],
                unavailable=True,
                tax_fields=[],
            )
        if any(
            AFFILIATE.search(value) or re.search(r"501\s*\(?C\)?\s*\(?(?:7|8|10)\)?(?:\D|$)", value)
            for value in original["tax_fields"]
        ):
            continue
        key = target["key"]
        options = groups.get(key, {})
        candidates = {}
        other_claimants = set()
        government_claimants = set()
        government_candidates = set()
        details = []
        gov = any(GOVERNMENT.search(v) for v in original["tax_fields"])
        for ein, donors in sorted(options.items()):
            role, names = owner(ein, target["label"])
            witnesses = [
                dict(facts[item[0]], ein=ein, address_key=list(key))
                for donor, item in sorted(donors.items())
                if donor != target["donor"] and item[0] in facts
            ]
            public_donors = {
                w["donor_ein"] for w in witnesses if any(GOVERNMENT.search(v) for v in w["tax_fields"])
            }
            public = gov and role in ("unknown", "institution") and len(public_donors) >= 2
            plausible = role == "institution" or public
            if role != "affiliate" or not gov:
                other_claimants.add(ein)
            if role != "affiliate" and (
                role != "unknown"
                or len(donors) > 1
                or public_donors
                or len(witnesses) < len(set(donors) - {target["donor"]})
            ):
                government_claimants.add(ein)
            details.append(
                [
                    ein,
                    role,
                    names,
                    sorted(donors),
                    [(w["grant_id"], w["raw_sha256"], w["sha256"], w["tax_fields"]) for w in witnesses],
                ]
            )
            if plausible and len(witnesses) >= 2 and ein not in excluded[target["signature"]]:
                candidates[ein] = witnesses
                if public:
                    government_candidates.add(ein)
        selected = ""
        if len(candidates) == 1 and set(candidates) == other_claimants:
            selected = next(iter(candidates))
        elif gov and len(government_candidates) == 1 and government_candidates == government_claimants:
            # Multiple independent returns explicitly identify the government recipient. An isolated,
            # unclassified payment to an otherwise unidentified EIN cannot identify the public institution.
            selected = next(iter(government_candidates))
        # A new, independently supported ordinary selection can remain visible only if it agrees.
        if original.get("unavailable") or target["ordinary"] not in ("", target["rejected"], selected):
            selected = ""
        witnesses = candidates.get(selected, [])
        compared = sorted(set(options) | {target["rejected"]})
        record = dict(
            evidence_type=KIND,
            grant_id=gid,
            filing_id=target["fid"],
            signature_hash=target["signature"],
            reported_ein="",
            filed_name=target["label"],
            raw_sha256=target["raw"],
            grant_source=original,
            address_key=list(key),
            rejected_ein=target["rejected"],
            rejected_names=target["legal"],
            compared_eins=compared,
            selection_evidence=details,
            selected_ein=selected,
            selected_name=target["label"] if selected else "",
            witnesses=witnesses,
            disposition="confirmed" if selected else "unresolved",
        )
        validate(record)
        context = evidence.digest([record, target["guards"], sorted(excluded[target["signature"]])])
        records[gid] = (record, context, target["guards"])
    return records, previous


def install_checked(conn, records, previous):
    """Install a computed comparison, retaining earlier records and every underlying model or rule decision."""
    import grant_recipient_source_reviews as filed

    if not records and not previous:
        return 0
    filed.create_schema(conn)
    changed = 0
    for gid in sorted(previous.keys() - records.keys()):
        changed += conn.execute(
            f"UPDATE {filed.TABLE} SET state='needs_review' WHERE grant_id=? AND state='current'", (gid,)
        ).rowcount
    for gid, (record, context, guards) in records.items():
        validate(record)
        digest = evidence.digest(record)
        old = conn.execute(
            f"SELECT review_sha256,context_sha256,state,record_json FROM {filed.TABLE} WHERE grant_id=?",
            (gid,),
        ).fetchone()
        if old and not is_record(json.loads(old[3])):
            raise ValueError(f"Campus evidence conflicts with an existing filed review for grant {gid}.")
        state = "needs_review" if record["grant_source"].get("unavailable") else "current"
        if old and tuple(old[:3]) == (digest, context, state):
            continue
        if old and old[0] != digest:
            conn.execute(f"INSERT OR IGNORE INTO {filed.HISTORY} VALUES (?,?,?)", (gid, old[0], old[3]))
        data = (
            gid,
            record["filing_id"],
            record["signature_hash"],
            "",
            record["disposition"],
            record["selected_ein"],
            record["selected_name"],
            *guards,
            state,
            context,
            digest,
            json.dumps(record, sort_keys=True, ensure_ascii=False),
        )
        conn.execute(
            f"INSERT OR REPLACE INTO {filed.TABLE} ({','.join(filed.FIELDS)}) VALUES ({','.join('?' for _ in data)})",
            data,
        )
        changed += 1
    return changed


def refresh(conn, check_space=lambda: None, *, xml_root=None):
    records, previous = compile_records(conn, check_space, xml_root=xml_root)
    return install_checked(conn, records, previous)
