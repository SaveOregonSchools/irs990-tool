"""The reviewed grant projection may move only as a certified, complete release."""
from contextlib import closing
import hashlib
import json
import shutil
import sqlite3

import pytest

import grant_app_review
import migrate_reviewed_release as migration
import release_bundle as bundle
import risk_review_network
from grant_field_stage import FIELDS
from queries import _risk_network as reader
from risk_review_reader import REVIEW_VERSION
from risk_source_identity import ensure_risk_source_identity, portable_source_stamp
from test_risk_review_network import sample


def _source(root):
    main, parent, review, overlay = sample(root)
    with closing(sqlite3.connect(main)) as db, db:
        existing = {col[1] for col in db.execute("PRAGMA table_info(grants)")}
        extra = ("filed_payee_source", "us_state_abbreviation_cd", "us_zip_cd", "foreign_country_cd",
                 "foreign_postal_cd", "foreign_province_or_state_nm")
        for name in sorted(set(FIELDS + extra) - existing):
            db.execute(f"ALTER TABLE grants ADD COLUMN {name}")
        db.executescript("""
          CREATE TABLE returns(filing_id);
          INSERT INTO returns VALUES('F');
          CREATE TABLE app_data_stats(section,metric,bucket,count,signatures,grants_represented,
                                     total_amount,pct_of_grants,pct_of_section,notes,updated_at);
          INSERT INTO app_data_stats(section,metric,count) VALUES('filings','total_filings',1);
        """)
        identity = ensure_risk_source_identity(db)
    with closing(sqlite3.connect(parent)) as db, db:
        db.executemany("INSERT OR REPLACE INTO risk_network_build_meta VALUES(?,?)",
                       portable_source_stamp(main, identity).metadata().items())
    with closing(sqlite3.connect(review)) as db, db:
        db.execute("UPDATE metadata SET main_stamp=?", (json.dumps(bundle.stamp(main)),))
        db.execute("ALTER TABLE summary ADD COLUMN created")
        for name in (*FIELDS, "input_ein", "hold"):
            db.execute(f"ALTER TABLE effective ADD COLUMN {name}")
        db.execute("INSERT INTO effective(id,reason,hold) VALUES(3,'awaiting review',1)")
    graph = risk_review_network.build_review_network(main, parent, review, overlay, min_free_gib=0.01)
    payment = dict(verified=True, version=REVIEW_VERSION, path=str(review), source=bundle.stamp(main),
                   stamp=bundle.stamp(review), ai_enabled=False, totals=[6, 4, 2100, 1300])
    receipts = dict(projection=root / "payments.json", network=root / "network.json")
    bundle.write(receipts["projection"], payment)
    bundle.write(receipts["network"], graph)
    paths = dict(main=main, base_graph=parent, grant_review=review, graph=overlay)
    for key in ("grants", "olms", "screening", "fac"):
        path = root / ("other-" + key + ".db")
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE archived(id)")
        paths[key] = path
    return paths, receipts


def _transfer(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    originals, reports = _source(source)
    manifest = bundle.seal(originals, reports, {"origin": "windows"})
    destination = tmp_path / "landing"
    shutil.copytree(source, destination)
    source.rename(tmp_path / "offline")
    paths = {k: str(destination / p.name) for k, p in originals.items()}
    receipts = {k: str(destination / p.name) for k, p in reports.items()}
    return dict(source=manifest, mapping=paths, receipt_mapping=receipts, output=tmp_path / "local",
                manifest_sha256=manifest["manifest_sha256"], min_free_gib=0.01)


def test_exact_move_retains_certified_payments_and_rejects_cross_pairing(tmp_path):
    transfer = _transfer(tmp_path)
    source, landing = transfer["source"], transfer["mapping"]
    result = migration.migrate(**transfer)
    assert bundle.load(transfer["output"] / "candidate.json") == result
    assert result["parent"] == source["release_id"] != result["release_id"]
    assert result["notes"]["verified"] == dict(filings=1, grants=6, linked=4, dollars=2100,
                                             linked_dollars=1300, verified_grants=5,
                                             scored=2, scored_without_numeric_confidence=1)
    # All received files, including the *original* overlay and review, are intact.
    bundle.verify(source, mapping=landing, receipt_mapping=transfer["receipt_mapping"], full=True)
    files = bundle.verify(result, full=True)
    assert {k for k, v in files.items() if v["sha256"] != source["files"][k]["sha256"]} == {
        "graph", "grant_review"}
    env = {name: files[k]["path"] for k, name in (bundle.ENV | bundle.FIELD_ENV).items()}
    assert reader.available(environ=env)
    assert not reader.available(environ=dict(env, IRS_GRANT_REVIEW_DB_PATH=landing["grant_review"]))
    assert not reader.available(environ=dict(env, IRS_RISK_NETWORK_DB_PATH=landing["graph"]))
    with closing(bundle.ro(landing["main"])) as db:
        grant_app_review.attach_review(db, tmp_path / "landing" / "main.db",
                                       transfer["output"] / "grant-review.sqlite")
        assert db.execute("PRAGMA query_only").fetchone() == (1,)
        assert db.execute("""SELECT final_resolved_ein,review_hold FROM grant_recipient_resolved_plus_ai_v1
                             WHERE grant_id=3""").fetchone() == ("", 1)
    with pytest.raises(ValueError, match="new absolute"):
        migration.migrate(**transfer)
    bundle.verify(result, full=True)


@pytest.mark.parametrize("problem,reason", [
    ("pin", "Unexpected source manifest"), ("missing", "eight reviewed"),
    ("receipt", "receipt changed"), ("tamper", "digests differ"),
    ("journal", "Uncheckpointed"), ("stale", "original graph binding"),
    ("wrong totals", "edge totals"), ("changed page", "outside the binding"),
    ("receipt drift", "Inputs changed"), ("missing receipt", "every receipt"),
    ("rollback journal", "Uncheckpointed"), ("overlap", "overlap"),
])
def test_rejects_inconsistent_or_incomplete_sources(tmp_path, monkeypatch, problem, reason):
    transfer = _transfer(tmp_path)
    paths, receipts = transfer["mapping"], transfer["receipt_mapping"]
    source = transfer["source"]
    if problem == "pin":
        transfer["manifest_sha256"] = "bad"
    if problem == "missing":
        paths.pop("grants")
    if problem == "overlap":
        paths["olms"] = paths["screening"]
    if problem == "missing receipt":
        receipts.pop("network")
    if problem == "receipt":
        with open(receipts["network"], "a") as f:
            f.write(" ")
    if problem == "tamper":
        with open(paths["fac"], "r+b") as f:
            f.seek(-1, 2)
            f.write(b"x")
    if problem in ("journal", "rollback journal"):
        suffix = "-wal" if problem == "journal" else "-journal"
        with open(paths["main"] + suffix, "wb") as f:
            f.write(b"unfinished")
    if problem == "stale":
        # Recompute the file hashes, receipt and manifest, leaving a logical
        # mismatch that only the original graph binding check can detect.
        with closing(sqlite3.connect(paths["graph"])) as db, db:
            [old] = db.execute("SELECT inputs FROM risk_graph_review").fetchone()
            db.execute("UPDATE risk_graph_review SET inputs=?", (json.dumps(dict(json.loads(old), source="X")),))
        graph = bundle.load(receipts["network"])
        entry = source["files"]["graph"]
        entry.update(sha256=bundle.digest(paths["graph"]), stamp=bundle.stamp(paths["graph"]))
        graph["stage"] = entry["stamp"]
        bundle.write(receipts["network"], graph)
        source["receipts"]["network"]["sha256"] = bundle.digest(receipts["network"])
        source["release_id"] = hashlib.sha256(json.dumps(
            {k: v["sha256"] for k, v in source["files"].items()}, sort_keys=True).encode()).hexdigest()
        transfer["manifest_sha256"] = source["manifest_sha256"] = bundle.content_hash(source)
    if problem == "wrong totals":
        monkeypatch.setattr(risk_review_network, "verify_review_network", lambda *args: {"scored": 0})
    if problem == "receipt drift":
        reconcile = migration._reconcile

        def changed(*args):
            result = reconcile(*args)
            with open(receipts["projection"], "a") as f:
                f.write(" ")
            return result

        monkeypatch.setattr(migration, "_reconcile", changed)
    if problem == "changed page":
        compare = migration._check_pages

        def damage(original, copied, *args):
            with closing(sqlite3.connect(copied)) as db, db:
                db.execute("UPDATE payment SET pending=0 WHERE id=6")
            compare(original, copied, *args)

        monkeypatch.setattr(migration, "_check_pages", damage)
    with pytest.raises(ValueError, match=reason):
        migration.migrate(**transfer)
    assert not transfer["output"].exists()
