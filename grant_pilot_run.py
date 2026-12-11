"""Resumable, explicitly invoked blind trials. There is no import or promotion operation."""

import hashlib
import json
import math
import shutil
import sqlite3
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from pathlib import Path

import grant_pilot_transport as transport
from grant_pilot_packets import PROMPT, present
from grant_review_guide import instructions
from release_bundle import digest, load, require, utc, write


def checked_cases(folder):
    folder = Path(folder)
    seal = load(folder / "manifest.json")
    for key in ("cases", "audit"):
        require(digest(folder / (key + ".json")) == seal[key], "Changed pilot evidence")
    prompt = instructions(seal.get("policy", "original"), PROMPT)
    require(hashlib.sha256(prompt.encode()).hexdigest() == seal["prompt"], "Changed decision policy")
    audit = load(folder / "audit.json")
    cases = load(folder / "cases.json")
    require(
        len(audit) == len(cases) == seal["count"] and set(audit) == {c["case_id"] for c in cases},
        "Duplicate or missing groups",
    )
    for case in cases:
        local = audit[case["case_id"]]
        require(case == present(case["case_id"], local["input"], local["facts"]), "Unverified case")
    return cases


def requests(cases, model, width=5, num_ctx=16384, *, policy="original"):
    """Never crop a candidate array. Avoid batching cases with overlapping choices."""
    require(type(width) is int and 1 <= width <= 20, "Invalid request width")
    original = [c for c in cases if c["candidates"]]
    local = model == transport.NEMOTRON
    batches = []
    for case in original:
        ids = {z["ein"] for z in case["candidates"]}
        for group, seen in batches:
            if len(group) < (1 if local else width) and not seen.intersection(ids):
                group.append(case)
                seen.update(ids)
                break
        else:
            batches.append(([case], set(ids)))
    queue = [b for b, _ in batches]
    while queue:
        batch = queue.pop(0)
        try:
            req = transport.prepare(model, batch, instructions(policy, PROMPT), num_ctx=num_ctx if local else None)
        except ValueError:
            if len(batch) == 1:
                raise
            half = len(batch) // 2
            queue[:0] = [batch[:half], batch[half:]]
            continue
        serialized = req.prompt.split("\n<case-data>\n", 1)[1].rsplit("\n</case-data>", 1)[0]
        require(json.loads(serialized) == batch, "Evidence changed in transport")
        yield req


def confirm_screen(folder, cases, model):
    """Require a separate review of every outgoing name, alias and evidence field."""
    from grant_dispatch_screen import private_text
    from grant_review_journal import fingerprint

    path = folder / "reviewed-packets.json"
    require(path.is_file() and not path.is_symlink(), "Missing publication review")
    approved = load(path)
    expected = {case["case_id"]: fingerprint(case) for case in cases}
    require(cases and len(expected) == len(cases) and not private_text(cases)
            and approved == dict(model=model, manifest=digest(folder / "manifest.json"),
                                 reviewed=expected), "Changed or incomplete publication review")


def trial(
    folder,
    dest,
    model,
    *,
    workers,
    budget,
    ollama_url=None,
    width=5,
    num_ctx=16384,
    max_attempts=2,
    stop_after=None,
    timeout=190,
    reserve_gib=200,
    stop_on_unknown=False,
):
    local = model == transport.NEMOTRON
    require(model in {transport.TERRA, transport.SOL, transport.NEMOTRON}, "Unknown trial model")
    require(math.isfinite(budget) and (budget == 0 if local else budget > 0), "Invalid credit cap")
    require(
        bool(ollama_url) == local and 1 <= workers <= 8 and 1 <= max_attempts <= 3,
        "Invalid trial limits",
    )
    require(math.isfinite(reserve_gib) and reserve_gib >= 200, "Disk reserve too small")
    folder, dest = Path(folder), Path(dest)
    dest.mkdir(exist_ok=True, parents=True)
    require(shutil.disk_usage(dest).free > (reserve_gib + 1) * 2**30, "Disk reserve")
    cases = checked_cases(folder)
    policy = load(folder / "manifest.json").get("policy", "original")
    if not local and policy in {"review-v3", "challenge-v1"}:
        from grant_packet_privacy import inspect_packet

        confirm_screen(folder, cases, model)
        require(all(not inspect_packet(case)["holds"] for case in cases),
                "Outgoing evidence requires a local privacy hold")
    jobs = list(requests(cases, model, width, num_ctx, policy=policy))
    require(jobs, "No candidates for any case")
    plan = dict(
        model=model,
        rates=transport.RATES.get(model),
        budget=budget,
        seal=digest(folder / "manifest.json"),
        context=jobs[0].num_ctx,
        transport=digest(transport.__file__),
        prompts=[q.prompt_sha256 for q in jobs],
        empty=[c["case_id"] for c in cases if not c["candidates"]],
    )
    require(len(set(plan["prompts"])) == len(jobs), "Duplicate prompts")
    auth = None if local else transport.codex_client()
    with (
        closing(sqlite3.connect(dest / "run.lock", timeout=0)) as lock,
        closing(sqlite3.connect(dest / "usage.sqlite")) as db,
    ):
        lock.execute("BEGIN EXCLUSIVE")
        if (dest / "plan.json").exists():
            require(load(dest / "plan.json") == plan, "Cannot mix runs or changed settings")
        else:
            write(dest / "plan.json", plan)
        db.execute("""CREATE TABLE IF NOT EXISTS attempts(
          id INTEGER PRIMARY KEY, prompt TEXT, started TEXT, state TEXT, reserved REAL, charged REAL,
          elapsed REAL, usage TEXT, results TEXT, error TEXT)""")
        db.commit()

        def total():
            return db.execute(
                "SELECT coalesce(sum(coalesce(charged,reserved)),0) FROM attempts"
            ).fetchone()[0]

        def summary():
            valid = {}
            for key, raw in db.execute("SELECT prompt,results FROM attempts WHERE state='saved'"):
                require(key not in valid, "Duplicate successful response")
                valid[key] = json.loads(raw)
            elapsed = (
                sum(x["seconds"] for x in load(dest / "timing.json"))
                if (dest / "timing.json").exists()
                else 0
            )
            billed, unknown, attempts = db.execute(
                "SELECT coalesce(sum(charged),0),count(*)-count(charged),count(*) FROM attempts"
            ).fetchone()
            for job in jobs:
                if job.prompt_sha256 in valid:
                    transport.validate_results(job, {"results": valid[job.prompt_sha256]})
            return dict(
                at=utc(),
                saved=len(valid),
                requests=len(jobs),
                groups=sum(len(v) for v in valid.values()),
                credits=billed,
                charged_or_reserved=total(),
                unknown=unknown,
                attempts=attempts,
                seconds=elapsed,
            )

        prior = summary()
        require(not stop_on_unknown or not prior["unknown"], "Missing prior usage receipt")
        done = {r[0] for r in db.execute("SELECT prompt FROM attempts WHERE state='saved'")}
        require(done <= set(plan["prompts"]), "Foreign results")
        queue = [q for q in jobs if q.prompt_sha256 not in done]
        if stop_after is not None:
            require(stop_after > 0, "Invalid trial limit")
            queue = queue[:stop_after]

        def count(q):
            return db.execute(
                "SELECT count(*) FROM attempts WHERE prompt=?", (q.prompt_sha256,)
            ).fetchone()[0]

        queue = [q for q in queue if count(q) < max_attempts]
        if not queue:
            return prior
        start = time.monotonic()
        initial = utc()
        pending = {}
        problem = None
        failures = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while queue or pending:
                while queue and not problem and len(pending) < workers:
                    # Stop accepting work while letting pending requests return their usage.
                    if (dest / "pause.requested").exists():
                        problem = "Pilot paused before next request"
                        break
                    job = queue[0]
                    cost = transport.estimate_credits(job)
                    if total() + cost > budget:
                        if pending:
                            break
                        problem = "Estimated credit cap reached"
                        break
                    if shutil.disk_usage(dest).free <= (reserve_gib + 1) * 2**30:
                        problem = "Disk reserve"
                        break
                    queue.pop(0)
                    row = db.execute(
                        "INSERT INTO attempts(prompt,started,state,reserved) VALUES(?,?,'reserved',?)",
                        (job.prompt_sha256, utc(), cost),
                    ).lastrowid
                    db.commit()
                    fut = pool.submit(
                        transport.invoke, job, auth=auth, ollama_url=ollama_url, timeout=timeout
                    )
                    pending[fut] = (row, job)
                if not pending:
                    break
                for future in wait(pending, return_when=FIRST_COMPLETED)[0]:
                    ident, job = pending.pop(future)
                    try:
                        value = future.result()
                        usage = value["usage"]
                        duration = value["elapsed_seconds"]
                        results = transport.validate_results(job, {"results": value["results"]})
                        state, error = "saved", ""
                        done.add(job.prompt_sha256)
                    except transport.TransportError as exc:
                        duration, usage, results = exc.elapsed_seconds, exc.usage, None
                        state, error = "failed", str(exc)[:200]
                        failures += 1
                        if count(job) < max_attempts:
                            queue.append(job)
                        if failures >= max(4, workers) and failures * 5 > len(done) - prior["saved"]:
                            problem = "Repeated provider or validation errors"
                        print(utc(), "failed", job.case_ids, error, flush=True)
                    charged = transport.credits(model, usage) if usage else None
                    db.execute(
                        "UPDATE attempts SET state=?,charged=?,elapsed=?,usage=?,results=?,error=? WHERE id=?",
                        (
                            state,
                            charged,
                            duration,
                            json.dumps(usage),
                            json.dumps(results),
                            error,
                            ident,
                        ),
                    )
                    db.commit()
                    if stop_on_unknown and charged is None:
                        problem = "Missing usage receipt"
                    if charged is not None and charged > transport.estimate_credits(job):
                        problem = "Usage exceeded conservative reservation"
                    if len(done) % 20 == 0:
                        print(utc(), model, len(done), "/", len(jobs), round(total(), 3), flush=True)
        timing = load(dest / "timing.json") if (dest / "timing.json").exists() else []
        timing.append(dict(start=initial, seconds=time.monotonic() - start, workers=workers))
        write(dest / "timing.json", timing)
        final = summary()
        write(dest / "progress.json", final)
        require(problem is None, problem)
        return final
