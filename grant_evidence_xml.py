"""Verify payment ordinals, dated legal names and register rows for the evidence overlay."""

import hashlib
import json
import sqlite3
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from xml.etree import ElementTree as ET

import grant_ai_assist_v1 as grants
import grant_evidence_keys as keys
import rebuild_irs990_slim_clean as loader
from grant_campus_sources import original_path
from grant_evidence_match import SUPPORT, legal_relation
from grant_review_evidence import raw_digest
from release_bundle import digest, load, require, ro, utc

GROUPS = {x.lower() for x in loader.GROUP_TAGS["grants"]}


class HashReader:
    def __init__(self, source):
        self.source = source
        self.sha = hashlib.sha256()

    def read(self, size=-1):
        data = self.source.read(size)
        self.sha.update(data)
        return data


def verified_ordinals(db_path, filing, wanted, occurrences, first_names=()):
    """Resolve repeated payments by occurrence, including unrequested siblings."""
    mapping = {}
    # Even a single requested grant can have indistinguishable siblings in
    # the database. Bind an ordinal only when the full multiplicities agree.
    duplicate = {key: [] for key in wanted if occurrences[key]}
    if duplicate:
        with closing(ro(db_path)) as db:
            db.row_factory = sqlite3.Row
            args = [filing]
            sql = "SELECT * FROM grants WHERE filing_id=?"
            if first_names and None not in first_names and len(first_names) < 500:
                sql += " AND business_name_line1_txt IN (" + ",".join("?" for _ in first_names) + ")"
                args.extend(first_names)
            for p in db.execute(sql + " ORDER BY id", args):
                key = raw_digest(p)
                if key in duplicate:
                    duplicate[key].append(p["id"])
    for key, ids in wanted.items():
        siblings = duplicate.get(key, ids)
        if len(siblings) != len(occurrences[key]):
            continue
        for gid, ordinal in zip(siblings, occurrences[key]):
            if gid in ids:
                mapping[str(gid)] = [ordinal, key]
    return mapping


def read_filing(job):
    """Process one original once, with bounded XML memory even for large donor returns."""
    db_path, root, source, filing, ein, wanted, first_names = job
    path = original_path(source, root) if source else None
    if not path or not path.is_file():
        return filing, dict(error="missing_xml")
    path = path.resolve(strict=True)
    if root not in path.parents or path.stem != filing or path.suffix.lower() != ".xml":
        return filing, dict(error="unexpected_xml_path")
    occurrences = defaultdict(list)
    header = None
    ordinal = 0
    try:
        with path.open("rb") as fh:
            reader = HashReader(fh)
            for _, node in ET.iterparse(reader, events=("end",)):
                tag = loader.local(node.tag)
                if tag == "ReturnHeader":
                    if header:
                        return filing, dict(error="multiple_headers")
                    stub = ET.Element("Return")
                    stub.append(node)
                    header = loader.header_extract(stub, path)
                    if not header or header["ein"] != ein:
                        return filing, dict(error="header_mismatch")
                elif tag.lower() in GROUPS:
                    ordinal += 1
                    if not header:
                        return filing, dict(error="missing_header")
                    # Filter with the same tag aliases as the importer's paid-row parser.
                    # Full raw-field equality remains mandatory after this cheap rejection.
                    if wanted and (
                        None in first_names
                        or any(
                            loader._PAID_GRANT_FIELD.get(loader.local(e.tag).lower())
                            == "business_name_line1_txt"
                            and loader.norm_text(e.text) in first_names
                            for e in node.iter()
                        )
                    ):
                        raw = loader.extract_paid_grants([node], header)
                        if (
                            raw
                            and loader.should_keep_grant_row(node, raw[0])
                            and not raw[0].get("recipient_person_nm")
                        ):
                            key = raw_digest(raw[0])
                            if key in wanted:
                                occurrences[key].append(ordinal)
                    node.clear()
    except (ET.ParseError, OSError, ValueError):
        return filing, dict(error="unreadable_xml")
    if not header:
        return filing, dict(error="missing_header")
    fields = ["us_address_line1", "us_address_line2", "city", "state", "zip"]
    legal = header["grant_matching_names"][0]
    return filing, dict(
        sha256=reader.sha.hexdigest(),
        path=path.relative_to(root).as_posix(),
        ein=ein,
        year=header["tax_year"],
        legal=legal,
        place=keys.site(*(header[k] for k in fields)),
        payments=verified_ordinals(db_path, filing, wanted, occurrences, first_names),
    )


def filing_jobs(db_path, xml, grant_ids, filings):
    wanted = defaultdict(lambda: defaultdict(list))
    names = defaultdict(set)
    with closing(ro(db_path)) as db:
        db.row_factory = sqlite3.Row
        for gid in sorted(grant_ids):
            row = db.execute("SELECT * FROM grants WHERE id=?", (gid,)).fetchone()
            require(row is not None, f"Missing grant {gid}")
            fid = row["filing_id"]
            wanted[fid][raw_digest(row)].append(gid)
            names[fid].add(row["business_name_line1_txt"])
        for fid in sorted(set(filings) | set(wanted)):
            entry = db.execute(
                "SELECT source_file,ein FROM returns WHERE filing_id=?", (fid,)
            ).fetchone()
            require(entry is not None, f"Missing filing {fid}")
            yield (db_path, xml, entry[0], fid, entry[1], dict(wanted[fid]), names[fid])


def originals(db, db_path, xml, grant_ids, filings, workers, guard):
    # Recheck the bytes against the cache on every subsequent verification.
    # Changed files and newly requested ordinals must be re-extracted.
    def cacheable(job):
        fid = job[3]
        found = db.execute("SELECT facts FROM xml_checks WHERE filing=?", (fid,)).fetchone()
        if not found:
            return False
        fact = json.loads(found[0])
        if not fact.get("sha256") or fact["ein"] != job[4]:
            return False
        path = original_path(job[2], xml)
        if (
            not path
            or not path.is_file()
            or path.resolve().relative_to(xml).as_posix() != fact.get("path")
        ):
            return False
        payments = fact.get("payments", {})
        return (
            all(
                payments.get(str(gid), [None, None])[1] == key
                for key, ids in job[5].items()
                for gid in ids
            )
            and digest(path) == fact["sha256"]
        )

    jobs = filing_jobs(db_path, xml, grant_ids, filings)
    total = 0
    from itertools import islice

    with ProcessPoolExecutor(max_workers=workers) as pool:
        while batch := list(islice(jobs, 128)):
            guard()
            needed = [j for j in batch if not cacheable(j)]
            for fid, facts in pool.map(read_filing, needed, chunksize=1):
                db.execute(
                    "INSERT OR REPLACE INTO xml_checks VALUES (?,?)",
                    (fid, json.dumps(facts, sort_keys=True, separators=(",", ":"))),
                )
            db.commit()
            total += len(batch)
            if total % 1024 == 0:
                print(utc(), "original filings checked", total, flush=True)
    print(utc(), "verified sources processed", total, flush=True)
    return total


def register_records(path, eins, guard):
    if not eins:
        return {}
    manifest = load(path / "manifest.json")
    names = {f"eo{i}.csv" for i in range(1, 5)}
    files = {x["name"]: x["sha256"] for x in manifest["files"]}
    require(set(files) == names, "Incomplete BMF manifest")
    records = defaultdict(list)
    for name in sorted(names):
        guard()
        source = path / name
        require(digest(source) == files[name], "BMF checksum changed")
        for n, row in enumerate(grants.iter_bmf_dicts(source), 2):
            ein = row.get("EIN", "").strip()
            if ein in eins:
                place = keys.site(
                    row.get("STREET"), None, row.get("CITY"), row.get("STATE"), row.get("ZIP")
                )
                records[ein].append(
                    dict(
                        name=keys.name_key(row.get("NAME")),
                        place=place,
                        file=name,
                        record=n,
                        sha256=files[name],
                        active=row.get("STATUS", "").strip() == "01",
                    )
                )
        require(digest(source) == files[name], "BMF changed during verification")
    return dict(records)


def confirm(row, outcome, recipient, payments, register):
    """Return a reason for withholding a proposed link. An empty result is a pass."""
    label, place, year = row["key_name"], row["place"], row["yr"]
    if not outcome.ein or outcome.ein == keys.valid_ein(row["donor"]):
        return "self_or_blank"
    for payment, fact in payments:
        if (
            not fact
            or fact.get("error")
            or str(payment["id"]) not in fact.get("payments", {})
            or fact["ein"] != payment["donor"]
            or fact["year"] != payment["yr"]
        ):
            return "payment_xml_missing_or_changed"
        if (
            keys.site(*(payment[t] for t in ("street", "line2", "city", "state", "zip"))) != place
            or keys.name_key(payment["label"]) != label
        ):
            return "payment_identity_changed"
        if payment["id"] != row["id"]:
            if (
                keys.valid_ein(payment["reported"]) != outcome.ein
                or payment["donor"] in (outcome.ein, row["donor"])
                or abs(payment["yr"] - year) > 1
            ):
                return "witness_mismatch"
    if not payments or [p["id"] for p, f in payments] != [row["id"], *outcome.donors]:
        return "payment_proof_missing"
    if len({p["donor"] for p, f in payments}) != len(payments):
        return "dependent_donors"
    if len(recipient) != len(outcome.returns):
        return "missing_recipient_return"
    for fact in recipient:
        if not fact or fact.get("error") or fact["ein"] != outcome.ein or abs(fact["year"] - year) > 1:
            return "legal_return_mismatch"
        relation = legal_relation(label, keys.name_key(fact["legal"]))
        if outcome.reason == "second_office":
            from grant_evidence_followup import separate_offices

            if relation != "exact" or not separate_offices(place, fact["place"]):
                return "second_office_unconfirmed"
        elif outcome.reason == "dated_delivery":
            from grant_evidence_followup import address_change

            if (
                year != fact["year"]
                or relation != "exact"
                or not outcome.relation
                or address_change(place, fact["place"]) != outcome.relation
            ):
                return "alternate_address_unconfirmed"
        elif fact["place"] != place or relation not in SUPPORT or relation != outcome.relation:
            return "legal_name_mismatch"
    if outcome.reason == "two_dated_returns":
        years = {f["year"] for f in recipient}
        if len(years) != 2 or year not in years or outcome.relation != "exact":
            return "missing_second_year"
    elif outcome.reason == "donor_and_return":
        if len(recipient) != 1 or len(outcome.donors) != (
            2 if outcome.relation == "abbreviation" else 1
        ):
            return "missing_donor_or_return"
    elif outcome.reason == "second_office":
        years = {f["year"] for f in recipient}
        if (
            len(outcome.donors) != 3
            or len(recipient) != 2
            or len(years) != 2
            or year not in years
            or years != {payment["yr"] for payment, _ in payments[1:]}
            or len({f["place"] for f in recipient}) != 1
        ):
            return "second_office_unconfirmed"
    elif outcome.reason == "dated_delivery":
        if (
            len(recipient) != 1
            or len(outcome.donors) < (3 if outcome.relation == "mailbox" else 2)
            or not any(payment["yr"] == year for payment, _ in payments[1:])
        ):
            return "missing_dated_corroboration"
    elif outcome.reason == "two_donors_and_register":
        if len(outcome.donors) != 2 or len(register) != 1:
            return "missing_donors_or_register"
        if not register[0]["active"] or register[0]["name"] != label or register[0]["place"] != place:
            return "register_mismatch"
    else:
        return "unsupported_rule"
    return ""
