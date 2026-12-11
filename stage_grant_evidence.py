"""Build a separately reviewable grant evidence overlay. All source databases stay read-only."""

import argparse
import hashlib
import json
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from grant_reported_ein import valid_ein
from release_bundle import require, stamp, utc, write

GIB = 2**30
CHUNK = 50000
FORMAT = 1

# Keep source and resolved identities separate. Raw text stays in source.grants.
# Neither prior model output nor the
# resolved EIN is allowed to become evidence for another payment.
PAYMENTS = """
INSERT INTO payment
SELECT v.grant_id,v.filing_id,v.grantor_ein,v.tax_year,v.total_amount,
       valid_ein(g.recipient_ein),coalesce(v.final_resolved_ein,''),
       v.final_match_source,v.match_status,v.match_method,v.warning_flags,
       v.recipient_reported_name,g.us_address_line1_txt,g.us_address_line2_txt,
       g.us_city_nm,g.us_state_abbreviation_cd,g.us_zip_cd,
       CASE WHEN v.final_resolved_ein<>'' THEN v.final_resolved_org_name END,
       g.business_name_line1_txt,g.business_name_line2_txt
  FROM source.grant_recipient_resolved_plus_ai_v1 v
  JOIN source.grants g ON g.id=v.grant_id AND g.filing_id=v.filing_id
 WHERE v.grant_id BETWEEN ? AND ?
   AND v.match_status IS NOT 'filed_payee_review'
   AND nullif(trim(g.filed_payee_source),'') IS NULL
   AND nullif(trim(g.recipient_person_nm),'') IS NULL
   AND (coalesce(g.us_state_abbreviation_cd,'')<>'' OR
        (v.grantor_ein<>'' AND v.grantor_ein=v.final_resolved_ein))
"""

SCHEMA = """
CREATE TABLE payment(id INTEGER PRIMARY KEY,filing TEXT,donor TEXT,yr INTEGER,amount NUMERIC,
  reported TEXT,live TEXT,source TEXT,status TEXT,method TEXT,flags TEXT,
  label TEXT,street TEXT,line2 TEXT,city TEXT,state TEXT,zip TEXT,live_name TEXT,name1 TEXT,name2 TEXT);
CREATE TABLE checkpoint(step TEXT PRIMARY KEY,last_id INTEGER,done INTEGER,seconds REAL);
CREATE TABLE binding(payload TEXT NOT NULL);
"""


def attach_readonly(db, schema, path):
    if schema not in ("source", "work"):
        raise ValueError("Invalid source schema")
    db.execute(
        f"ATTACH DATABASE ? AS {schema}", (Path(path).resolve(strict=True).as_uri() + "?mode=ro",)
    )


def space(root, reserve):
    free = shutil.disk_usage(root).free
    require(free >= (reserve + 2) * GIB, f"Pause before crossing the {reserve} GiB free-space reserve")
    return free


def bind(a, db, fresh):
    paths = [a.db.resolve(strict=True), a.work_db.resolve(strict=True)]
    snapshot = bind_check(a)
    payload = json.dumps(snapshot, sort_keys=True)
    if fresh:
        db.executescript(SCHEMA)
        db.execute("INSERT INTO binding VALUES (?)", (payload,))
        db.commit()
    require(
        db.execute("SELECT payload FROM binding").fetchone() == (payload,),
        "Input release changed. Start a new staging directory.",
    )
    attach_readonly(db, "source", paths[0])
    attach_readonly(db, "work", paths[1])
    return snapshot


def checkpoint(db, key):
    row = db.execute("SELECT last_id,done,seconds FROM checkpoint WHERE step=?", (key,)).fetchone()
    return row or (0, 0, 0.0)


def advance(db, key, n, done, elapsed):
    db.execute("INSERT OR REPLACE INTO checkpoint VALUES (?,?,?,?)", (key, n, int(done), elapsed))
    db.commit()


def collect(db, path, reserve):
    db.create_function("valid_ein", 1, valid_ein, deterministic=True)
    key = "payments"
    start, done, elapsed = checkpoint(db, key)
    if done:
        return
    end = db.execute("SELECT coalesce(max(id),0) FROM source.grants").fetchone()[0]
    for low in range(start + 1, end + 1, CHUNK):
        space(path, reserve)
        tick = time.monotonic()
        high = min(end, low + CHUNK - 1)
        db.execute(PAYMENTS, (low, high))
        elapsed += time.monotonic() - tick
        advance(db, key, high, high == end, elapsed)
        if high == end or high % 500000 == 0 or low == start + 1:
            print(utc(), key, high, "/", end, round(elapsed, 1), "seconds", flush=True)
    if not end:
        advance(db, key, 0, True, elapsed)


def protect_outputs(root, sources):
    outputs = []
    for name in (
        "run.lock",
        "evidence.sqlite",
        "originals.sqlite",
        "collection.json",
        "screening.json",
        "verification.json",
        "corroboration.json",
        "review.json",
        "candidates.sqlite",
    ):
        path = root / name
        require(not path.is_symlink(), "Unsafe staging output")
        if path.exists():
            require(path.is_file() and path.stat().st_nlink == 1, "Linked staging output")
            require(not any(path.samefile(s) for s in sources), "Staging output overlaps source")
            outputs.append(path)
    return outputs


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--work-db", required=True, type=Path)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--min-free-gib", type=int, default=200)
    parser.add_argument(
        "--step", choices=("collect", "index", "match", "verify", "corroborate"), default="collect"
    )
    parser.add_argument("--xml-root", type=Path)
    parser.add_argument("--bmf-dir", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    a = parser.parse_args(argv)
    require(a.min_free_gib >= 0, "Invalid reserve")
    root = a.run_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    free = space(root, a.min_free_gib)
    out = root / "evidence.sqlite"
    protect_outputs(root, (a.db, a.work_db))
    require(not a.db.samefile(a.work_db), "Main and grant work inputs must be different")
    with closing(sqlite3.connect(root / "run.lock", timeout=0)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        fresh = not out.exists()
        require(not fresh or a.step != "corroborate", "Verify the staging overlay before corroboration")
        if fresh:
            with out.open("xb"):
                pass
        require(fresh or out.stat().st_size > 0, "Invalid staging output")
        with closing(sqlite3.connect(out.as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
            run(a, db, root, free, fresh)


def run(a, db, root, free, fresh):
    db.execute("PRAGMA main.cache_size=-262144")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA main.synchronous=NORMAL")
    snapshot = bind(a, db, fresh)
    db.execute("PRAGMA source.cache_size=-262144")
    db.execute("PRAGMA work.cache_size=-196608")
    if a.step == "corroborate":
        import grant_evidence_corroboration

        db.execute("PRAGMA query_only=ON")
        grant_evidence_corroboration.run(a, db, root, snapshot)
        return
    collect(db, root, a.min_free_gib)
    if a.step in ("index", "match", "verify"):
        import grant_evidence_index

        grant_evidence_index.build(db, root, a.min_free_gib)
    if a.step in ("match", "verify"):
        import grant_evidence_cases

        grant_evidence_cases.run(db, root, a.min_free_gib)
    if a.step == "verify":
        import grant_evidence_followup as followup
        import grant_evidence_verify

        followup.run(db, root, a.min_free_gib)
        followup.disagreements(db, root, a.min_free_gib)
        grant_evidence_verify.verify(a, db, root, snapshot)
        import grant_evidence_corroboration

        grant_evidence_corroboration.run(a, db, root, snapshot)
    require(snapshot == bind_check(a), "Source state changed during staging")
    report = dict(
        inputs=snapshot,
        checked=utc(),
        free_start=free,
        free_finish=space(root, a.min_free_gib),
        ai=False,
        steps=list(db.execute("SELECT * FROM checkpoint ORDER BY step")),
    )
    write(root / "collection.json", report)


def bind_check(a):
    paths = [a.db.resolve(strict=True), a.work_db.resolve(strict=True)]
    return dict(
        format=FORMAT,
        projection=hashlib.sha256(PAYMENTS.encode()).hexdigest(),
        sources=[(str(p), stamp(p)) for p in paths],
    )


if __name__ == "__main__":
    main()
