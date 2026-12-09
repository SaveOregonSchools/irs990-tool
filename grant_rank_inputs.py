"""Prepare answer-blind, source-checked ranker inputs from selected grant IDs."""
from grant_history_candidates import refresh
from grant_pilot_headers import confirm_year_headers as confirm_headers
from release_bundle import require
from stage_grant_pilot import build


def masked(evidence, main, work, root, ids, names):
    require(ids and len(ids) == len(set(ids)), "Expected distinct grant IDs")
    audit = build(evidence, main, work, [{"ids": [gid]} for gid in ids], quarantine_invalid=True)
    audit.update(refresh(work, evidence, audit, dict.fromkeys(audit), names=names))
    headers = confirm_headers(main, root, audit)
    for gid, record in zip(ids, audit.values(), strict=True):
        item = record["input"]
        require(item["rebuilt"] and item["ids"] == [gid], "Target must be rebuilt without an EIN")
        for entry in record["facts"]["candidates"].values():
            for rep in entry["reports"]:
                require(rep["donor"] not in item["donors"] and rep["id"] not in item["excluded_ids"]
                        and rep["filing"] not in item["filings"], "Target leaked into evidence")
    return audit, headers
