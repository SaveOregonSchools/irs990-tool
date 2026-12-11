"""Seal a read-only review set and a separate source-based assessment before trials."""

from dataclasses import asdict
from pathlib import Path

from grant_pilot_headers import confirm_year_headers

from grant_pilot_checks import protected, support
from grant_pilot_evidence import PilotEvidence
from grant_pilot_packets import check_release, collect, freeze, present, request_for
from grant_pilot_run import requests
from grant_pilot_transport import NEMOTRON, SOL, TERRA
from release_bundle import digest, load, require, write


def build(evidence, main, work, specs, *, quarantine_invalid=False):
    """Each spec has target grant IDs and optional signature or excluded example IDs."""
    cases = {}
    used = set()
    for n, spec in enumerate(specs, 1):
        require(set(spec) <= {"ids", "signature", "withhold"}, "Unexpected case inputs")
        require(not used.intersection(spec["ids"]), "Repeated target payment")
        used.update(spec["ids"])
        item = collect(evidence, work, main=main, quarantine_invalid=quarantine_invalid, **spec)
        cases[f"G{n}"] = {"input": item}
    reader = PilotEvidence(evidence, work)
    enriched = reader.enrich_many(request_for(row["input"]) for row in cases.values())
    for row, facts in zip(cases.values(), enriched, strict=True):
        row["facts"] = facts
    return cases


def _path(db):
    return next(path for _, name, path in db.execute("PRAGMA database_list") if name == "main")


def seal(folder, xml_root, evidence, main, work, audit):
    """Keep the evaluation key out of the provider packet and out of the policy."""
    folder = Path(folder)
    require(not folder.exists(), "Use a new directory for each cohort")
    receipt = check_release(evidence, _path(main), _path(work))
    headers = confirm_year_headers(main, xml_root, audit)
    checks = {}
    cases = []
    for tag, record in audit.items():
        item = record["input"]
        facts = record["facts"]
        for z in [
            *facts["other_reports"],
            *(r for v in facts["candidates"].values() for r in v["reports"]),
        ]:
            require(
                z["donor"] not in item["donors"]
                and z["id"] not in item["excluded_ids"]
                and z["filing"] not in item["filings"],
                "Excluded donor reached the trial",
            )
        cases.append(present(tag, item, facts))
        finding = support(evidence, main, record, headers)
        checks[tag] = dict(finding=asdict(finding), protection=protected(evidence, main, work, item))
    count = sum(bool(c["candidates"]) for c in cases)
    preflight = {}
    for model in (NEMOTRON, TERRA, SOL):
        jobs = list(requests(cases, model))
        require(len({i for job in jobs for i in job.case_ids}) == count, "Transport dropped a case")
        preflight[model] = dict(
            groups=count, requests=len(jobs), largest=max((j.prompt_bytes for j in jobs), default=0)
        )
    require(check_release(evidence, _path(main), _path(work)) == receipt, "Release changed")
    freeze(folder, cases, audit, receipt)
    write(folder / "headers.json", headers)
    write(folder / "checks.json", checks)
    state = dict(
        preflight=preflight,
        verified_headers=sum(not v["issue"] for v in headers.values()),
        files={key: digest(folder / key) for key in ("headers.json", "checks.json", "manifest.json")},
    )
    write(folder / "preflight.json", state)
    return state


def checked_findings(folder):
    folder = Path(folder)
    receipt = load(folder / "preflight.json")
    require(
        all(
            digest(folder / key) == receipt["files"][key]
            for key in ("headers.json", "checks.json", "manifest.json")
        ),
        "Changed source checks",
    )
    return load(folder / "checks.json")
