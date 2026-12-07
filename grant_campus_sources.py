"""Check the original paid-grant entries used to distinguish a college from a campus organization."""

from collections import defaultdict
import hashlib
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

import grant_review_evidence as evidence
import rebuild_irs990_slim_clean as loader
from scan_xml_sources import portable_path_hint, resolve_relative_path


def tax_fields(group):
    tags = {"IRCSectionDesc", "IRCSectionCd", "RecipientFoundationStatusTxt", "RecipientFoundationStatusCd"}
    return sorted(
        {
            (node.text or "").strip().upper()
            for node in group.iter()
            if loader.local(node.tag) in tags and (node.text or "").strip()
        }
    )


def original_path(source_file, xml_root):
    recorded = Path(source_file)
    if recorded.suffix.lower() != ".xml":
        return None
    if recorded.is_file():
        return recorded
    hint = portable_path_hint(source_file)
    if hint and xml_root:
        parts = PurePosixPath(hint).parts
        for start in range(len(parts)):
            candidate = resolve_relative_path(Path(xml_root), PurePosixPath(*parts[start:]))
            if candidate.is_file():
                return candidate
    return None


def read_sources(conn, requests, check_space=lambda: None, prior_facts=None, *, xml_root=None):
    """Bind each database grant to a distinct paid ordinal, including repeated identical rows."""
    by_file = defaultdict(list)
    for grant_id, (filing_id, raw_sha) in requests.items():
        by_file[filing_id].append((grant_id, raw_sha))
    facts = {}
    for index, (filing_id, rows) in enumerate(sorted(by_file.items()), 1):
        if index % 100 == 1:
            check_space()
        source = conn.execute(
            "SELECT source_file,ein FROM main.returns WHERE filing_id=?", (filing_id,)
        ).fetchone()
        if not source or not source[0]:
            continue
        path = original_path(source[0], xml_root)
        if path is None:
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        cached = [(prior_facts or {}).get(gid) for gid, raw_sha in rows]
        if all(
            fact
            and fact.get("ordinal_version") == 1
            and fact["grant_id"] == gid
            and fact["filing_id"] == filing_id
            and fact.get("sha256") == digest
            and fact["raw_sha256"] == raw_sha
            and fact["donor_ein"] == source[1]
            for fact, (gid, raw_sha) in zip(cached, rows)
        ):
            facts.update((fact["grant_id"], fact) for fact in cached)
            continue
        root = ElementTree.fromstring(data)
        header = loader.header_extract(root, path)
        if not header or header["filing_id"] != filing_id or header["ein"] != source[1]:
            raise ValueError(f"Original filing identity differs for {filing_id}.")
        wanted = defaultdict(list)
        for gid, raw_sha in sorted(rows):
            wanted[raw_sha].append(gid)
        occurrences = defaultdict(list)
        groups = loader.find_groups(root, loader.GROUP_TAGS["grants"])
        for ordinal, group in enumerate(groups, 1):
            raw = loader.extract_paid_grants([group], header)
            if not raw or not loader.should_keep_grant_row(group, raw[0]):
                continue
            raw_sha = evidence.raw_digest(raw[0])
            if raw_sha in wanted:
                occurrences[raw_sha].append((ordinal, tax_fields(group)))
        missing = wanted.keys() - occurrences.keys()
        if missing:
            raise ValueError(
                f"Paid grant differs from retained original {filing_id}: {sorted(g for key in missing for g in wanted[key])[:5]}"
            )
        # The desired grant may be the second of several otherwise identical payments. Include
        # all sibling IDs, even when only the later payment was selected for review.
        duplicates = {key: [] for key in wanted if len(occurrences[key]) > 1 or len(wanted[key]) > 1}
        if duplicates:
            for sibling in conn.execute(
                "SELECT * FROM main.grants WHERE filing_id=? ORDER BY id", (filing_id,)
            ):
                sibling_key = evidence.raw_digest(sibling)
                if sibling_key in duplicates:
                    duplicates[sibling_key].append(sibling["id"])
        for raw_sha, requested in wanted.items():
            siblings = duplicates.get(raw_sha, requested)
            if len(siblings) != len(occurrences[raw_sha]):
                # Physical ordering cannot be established when the source and import have
                # different multiplicities. Keep these payments pending.
                continue
            for gid, (ordinal, classification) in zip(siblings, occurrences[raw_sha]):
                if gid in requested:
                    facts[gid] = {
                        "grant_id": gid,
                        "filing_id": filing_id,
                        "sha256": digest,
                        "ordinal": ordinal,
                        "ordinal_version": 1,
                        "raw_sha256": raw_sha,
                        "donor_ein": header["ein"],
                        "tax_fields": classification,
                    }
        if index % 1000 == 0:
            print(
                f"Verified campus payment evidence in {index:,} of {len(by_file):,} original filings.",
                flush=True,
            )
    return facts
