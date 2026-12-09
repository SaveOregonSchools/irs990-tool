"""Append-only local staging journal. No production connection, importer or scheduler."""
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from grant_evidence_keys import valid_ein
from grant_final_review import model_result
from grant_final_rules import VERSION
from release_bundle import require, utc

_APP = 0x47524631
_NAME = "grant-review-journal.sqlite"


def fingerprint(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


def binding(signature, original, record, gate, *, policy, version=VERSION):
    """Call after local evidence discovery and before model requests. No global release timestamp."""
    require(signature and original["grants"] and version and policy, "Missing review identity")
    rows = sorted(original["grants"], key=lambda r: r["id"])
    ids = [r["id"] for r in rows]
    require(len(set(ids)) == len(ids) and original["verified"] and all(
        t["verified"] and t["xml_sha256"] and t["filing"] == t["canonical"] for t in rows),
        "Unverified journal membership")
    if record:
        require(sorted(record["input"]["ids"]) == ids, "Mismatched group membership")
    check, initial = gate
    offered = []
    if initial["level"] == "D":
        require(record and check["route"] == "terra" and not check["protection"]
                and not check["lead"] and initial["reason"] == "needs_adjudication"
                and not initial["ein"], "Invalid initial model disposition")
        offered = sorted(record["input"]["eids"])
        require(offered and len(offered) == len(set(offered))
                and all(e and valid_ein(e) == e for e in offered)
                and set(offered) == set(record["facts"]["candidates"]), "Invalid candidate binding")
    return dict(subject=fingerprint(signature), version=version, policy=fingerprint(policy),
                inputs=fingerprint([rows, original.get("flags", []), original["amount"]]),
                evidence=fingerprint([record, gate]), grants=ids, offered=offered,
                initial=json.loads(json.dumps(initial, allow_nan=False)),
                disposition=fingerprint([initial, offered]))


@contextmanager
def journal(directory):
    """Open only this program's database. Reject links and unrecognized existing files."""
    folder = Path(directory).resolve(strict=True)
    require(folder.is_dir(), "Missing staging directory")
    path = folder / _NAME
    require(not path.is_symlink() and path.resolve().parent == folder, "Unsafe journal path")
    fresh = not path.exists()
    if fresh:
        path.touch(exist_ok=False)
    require(path.is_file() and path.stat().st_nlink == 1, "Invalid journal file")
    db = sqlite3.connect(path, timeout=10)
    try:
        if fresh:
            db.executescript(f"""BEGIN IMMEDIATE;
                PRAGMA application_id={_APP};
                CREATE TABLE review (
                 id INTEGER PRIMARY KEY,subject TEXT NOT NULL,run TEXT NOT NULL,checked TEXT NOT NULL,
                 version TEXT NOT NULL,policy TEXT NOT NULL,inputs TEXT NOT NULL,evidence TEXT NOT NULL,
                 level TEXT NOT NULL,reason TEXT NOT NULL,grants TEXT NOT NULL,result TEXT NOT NULL,
                 UNIQUE(run,subject));
                CREATE INDEX review_subject ON review(subject,id DESC);
                CREATE TRIGGER keep_review BEFORE UPDATE ON review
                    BEGIN SELECT RAISE(ABORT,'Append only'); END;
                CREATE TRIGGER retain_review BEFORE DELETE ON review
                    BEGIN SELECT RAISE(ABORT,'Append only'); END;
                COMMIT;""")
        require(db.execute("PRAGMA application_id").fetchone()[0] == _APP, "Not a review journal")
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    finally:
        db.close()


def snapshot(db, stamp):
    """Capture the exact predecessor, not just the kinds of fields that changed."""
    prior = db.execute("""SELECT id,inputs,evidence,version,policy FROM review
                          WHERE subject=? ORDER BY id DESC LIMIT 1""", (stamp["subject"],)).fetchone()
    if prior is None:
        return None, ["new_group"]
    changes = [("inputs", "payment_changed"), ("evidence", "evidence_changed"),
               ("version", "logic_changed"), ("policy", "policy_changed")]
    return prior["id"], [label for key, label in changes if prior[key] != stamp[key]]


def revisit(db, stamp):
    """An empty list means reuse the prior disposition."""
    return snapshot(db, stamp)[1]


def _validate_result(stamp, result):
    expected = stamp["initial"]
    require(fingerprint([expected, stamp["offered"]]) == stamp["disposition"],
            "Changed decision binding")
    if expected["level"] == "D":
        proposal, secondary = result.get("proposal"), result.get("secondary")
        holds = result.get("holds")
        require(result.get("completed") is True and result["level"] in ("D", "E")
                and all(isinstance(e, str) and (not e or e in stamp["offered"])
                        for e in (proposal, secondary))
                and isinstance(holds, list) and all(isinstance(h, str) and h for h in holds),
                "Incomplete response or unoffered proposal")
        expected = model_result(expected, completed=True, primary=proposal, second=secondary,
                                challenged=bool(secondary or result["reason"] == "challenge_abstained"),
                                holds=holds)
    require(fingerprint(expected) == fingerprint(result), "Changed staged disposition")


def record_result(db, run, stamp, result):
    """Record a final disposition only. An interrupted request is not an abstention."""
    _validate_result(stamp, result)
    level, ein, why = result["level"], result["ein"], result["reason"]
    require(run and level in ("A", "B", "C", "D", "E", "F") and why
            and why != "needs_adjudication" and bool(ein) == (level in ("A", "B", "C"))
            and (not ein or valid_ein(ein) == ein)
            and (level != "D" or (result.get("proposal") and valid_ein(result["proposal"])
                                  and not result.get("holds"))), "Incomplete review")
    raw = json.dumps(result, sort_keys=True, allow_nan=False)
    prior_id, reasons = snapshot(db, stamp)
    existing = db.execute("SELECT * FROM review WHERE subject=? AND run=?", (stamp["subject"], run)).fetchone()
    if existing:
        require(existing["id"] == prior_id and existing["result"] == raw and all(existing[k] == stamp[k] for k in
                ("version", "policy", "inputs", "evidence")), "Changed sealed run")
        return False
    require("prior_id" in stamp and stamp["prior_id"] == prior_id, "Stale review")
    if not reasons:
        previous = db.execute("SELECT result FROM review WHERE subject=? ORDER BY id DESC LIMIT 1",
                              (stamp["subject"],)).fetchone()
        require(previous[0] == raw, "Changed outcome requires new evidence or policy")
        return False
    db.execute("""INSERT INTO review(subject,run,checked,version,policy,inputs,evidence,
                  level,reason,grants,result) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
               (stamp["subject"], run, utc(), stamp["version"], stamp["policy"], stamp["inputs"],
                stamp["evidence"], level, why, json.dumps(stamp["grants"]), raw))
    return True
