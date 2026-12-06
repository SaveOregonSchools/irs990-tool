from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest

import check_source_updates as discovery


def settings(directory):
    paths = ("--state-dir", "--db-dir", "--screening-cache", "--bmf-dir", "--olms-zips")
    options = [item for flag in paths for item in (flag, str(directory))]
    return discovery.arguments([*options, "--db", str(directory / "published.db"), "--min-free-gib", "0"])


def test_history_keeps_partial_results_and_marks_interrupted_checks(tmp_path, monkeypatch):
    args = settings(tmp_path)
    current = datetime.now(timezone.utc).year
    years = []

    def check(db, index, ledger, year, **kwargs):
        assert kwargs["remote"] and index is None
        years.append(year)
        if year == current - 1:
            raise OSError("previous annual index unavailable")
        return {"change": None, "supported_objects": {"loaded": 3, "extracted_on_disk": 11}}

    refs = [dict(family=family, asset="first", status="unchanged") for family in discovery.FAMILIES]
    refs.extend([dict(family="fac", asset="second", status="unavailable"), dict(family="olms", asset="second", status="inconclusive")])
    monkeypatch.setattr(discovery.filings, "check", check)
    monkeypatch.setattr(discovery.references, "scan", lambda *a, **kw: dict(checked_at="time", assets=refs))
    first = discovery.discover(args)
    assert first["status"] == "partial"
    assert first["sources"] == {f"irs_xml_{current - 1}": "unavailable", f"irs_xml_{current}": "pending",
        "eo_bmf": "checked", "screening": "checked", "fac": "partial", "olms": "needs_review"}
    assert years == [current - 1, current]
    with closing(sqlite3.connect(first["history"])) as c:
        packet, = c.execute("SELECT details_json FROM observations WHERE run_id=? AND source='fac'", (first["run_id"],)).fetchone()
        assert json.loads(packet)["counts"] == {"unchanged": 1, "unavailable": 1}
        interrupted = c.execute("INSERT INTO runs(started_at,status) VALUES ('old','running')").lastrowid
        c.commit()
    args.since_year = current
    refs.pop(-2)
    second = discovery.discover(args)
    assert second["status"] == "complete" and second["run_id"] > first["run_id"]
    with closing(sqlite3.connect(first["history"])) as c:
        assert [r[0] for r in c.execute("SELECT status FROM runs ORDER BY id")] == ["partial", "interrupted", "complete"]
        assert c.execute("SELECT count(*) FROM observations WHERE run_id=?", (interrupted,)).fetchone() == (0,)
    assert not args.db.exists()


def test_busy_discovery_and_output_aliases_preserve_existing_files(tmp_path):
    args = settings(tmp_path)
    lock = tmp_path / ".source-check.lock"
    with closing(sqlite3.connect(lock)) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            discovery.discover(args)
    assert not (tmp_path / "source-checks.sqlite").exists()
    args.irs_ledger = tmp_path / "source-checks.sqlite"
    with pytest.raises(RuntimeError, match="Refusing"):
        discovery.discover(args)
    args.irs_ledger = None
    target = tmp_path / "source-checks.sqlite"
    with closing(sqlite3.connect(target)) as original:
        original.execute("CREATE TABLE preserve(id integer)")
    before = target.read_bytes()
    with pytest.raises(ValueError, match="automatic update history"):
        discovery.discover(args)
    assert target.read_bytes() == before


def test_detailed_fac_and_screening_families_survive_scheduled_discovery(tmp_path, monkeypatch):
    args = settings(tmp_path)
    args.since_year = datetime.now(timezone.utc).year
    refs = discovery.references
    monkeypatch.setattr(discovery.filings, "check", lambda *a, **kw: {"change": None, "supported_objects": {"loaded": 7}})
    monkeypatch.setattr(refs, "check_bmf", lambda *a: [dict(family="eo_bmf", asset="eo1.csv", status="unchanged")])
    monkeypatch.setattr(refs, "check_olms", lambda *a: [dict(family="olms", asset="2026", status="unchanged")])
    monkeypatch.setattr(refs, "probe", lambda *a, **kw: dict(status="unchanged"))
    def fac(root, inspect, opener, database, revision):
        inspect("fac_current", "general.csv", "local", None, 100)
        return [dict(family="fac_historic", asset="historic.zip", status="changed")]
    def screening(root, cache, inspect, database):
        inspect("irs_pub78", "pub78.zip", "local", None, 100)
        inspect("ofac_sdn", "sdn.csv", "local", None, 100)
        return [dict(family="screening", asset="leie.zip", status="not_in_release")]
    monkeypatch.setattr(refs, "check_fac", fac)
    monkeypatch.setattr(refs, "check_screening", screening)
    result = discovery.discover(args)
    assert result["status"] == "complete" and result["sources"]["fac"] == result["sources"]["screening"] == "pending"
    with closing(sqlite3.connect(result["history"])) as conn:
        rows = {k: json.loads(raw)["assets"] for k, raw in conn.execute(
            "SELECT source,details_json FROM observations WHERE source IN ('fac','screening')")}
    assert {x["family"] for x in rows["fac"]} == {"fac_current", "fac_historic"}
    assert {x["family"] for x in rows["screening"]} == {"irs_pub78", "ofac_sdn", "screening"}
    assert all(x["source_group"] == key for key, items in rows.items() for x in items)
