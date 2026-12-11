import json
import sqlite3
from contextlib import closing

import pytest

import grant_final_stage as staging
from grant_final_rules import decision
from grant_final_stage import prepare_batch, pending, finish
from grant_review_journal import journal
from release_bundle import stamp


SCHEMA = """CREATE TABLE grants(id INTEGER PRIMARY KEY,filing_id,filer_ein,
    filed_payee_source,recipient_person_nm,foreign_country_cd,foreign_address_line1_txt,
    foreign_city_nm,ircsection_desc,foreign_province_or_state_nm,foreign_postal_cd);
    INSERT INTO grants VALUES(1,'F','A',NULL,NULL,NULL,NULL,NULL,'GOV',NULL,NULL);"""


def original(grant_id=1):
    return dict(verified=True, ids=[grant_id], signature="unchanged", amount=1, xml_amount=1,
                grants=[dict(id=grant_id, verified=True, reported="", donor="A", filing="F",
                             canonical="F", name1="West Creek School District", xml_sha256="input")])


def test_no_lookup_or_model_for_public_body_and_skip_when_unchanged(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        originals = {"G1": original()}
        stage = prepare_batch(db, None, None, None, originals, None, None)
        assert not stage["records"] and stage["decisions"]["G1"]["level"] == "F"
        stamps, reasons = pending(tmp_path, originals, stage, {"generation": 1})
        assert reasons == {"G1": ["new_group"]}
        with pytest.raises(ValueError):
            finish(tmp_path, "run", stamps, reasons, {})
        finish(tmp_path, "run", stamps, reasons, stage["decisions"])
        assert not pending(tmp_path, originals, stage, {"generation": 1})[1]
        with pytest.raises(ValueError):
            finish(tmp_path, "stale", stamps, reasons, stage["decisions"])
        with journal(tmp_path) as ledger:
            assert ledger.execute("SELECT count(*) FROM review").fetchone()[0] == 1
        with pytest.raises(ValueError):
            prepare_batch(db, None, None, None, {"A": original(), "B": original()}, None, None)


@pytest.mark.parametrize("extra,reason", [
    ({}, "as_filed"),
    ({"name2": "via Fiscal Agent"}, "intermediary_review"),
    ({"donor_name": "West Creek School District"}, "same_grantor_name"),
    ({"flags": ["fiscal_or_pass_through"]}, "as_filed"),
    ({"flags": ["delivery_site_varies"]}, "as_filed"),
    ({"cash": None}, "incomplete_amount"),
])
def test_filed_is_preserved_without_bypassing_source_holds(extra, reason):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        source = original()
        row = source["grants"][0]
        row.update(name2="", ordinal=1, cash=1, reported="261234569")
        row.update(extra)
        result = prepare_batch(db, None, None, None, {"G1": source}, None, None)
        outcome = result["decisions"]["G1"]
        assert outcome["reason"] == reason and not result["records"]
        assert outcome["level"] == ("A" if reason == "as_filed" else "E")
        assert row["reported"] == "261234569"


def test_queue_omits_unchanged_and_rejects_evidence_drift(tmp_path):
    from grant_final_stage import review_queue
    from grant_final_review import model_result

    key = "261234569"
    gate = dict(route="terra", protection="", lead="")
    row = dict(input=dict(ids=[1], eids=[key]), facts=dict(candidates={key: {}}))
    initial = decision("D", "needs_adjudication")
    stage = dict(records={"G1": row}, checks={"G1": gate}, decisions={"G1": initial})
    args = tmp_path, {"G1": original()}, stage, {"enabled": True}
    plan = pending(*args)
    assert review_queue(stage, *plan) == (stage["records"], stage["checks"])
    gate["extra"] = "modified"
    with pytest.raises(ValueError, match="Changed review plan"):
        review_queue(stage, *plan)
    gate.pop("extra")
    finish(tmp_path, "first", *plan, {"G1": model_result(initial, completed=True)})
    assert review_queue(stage, *pending(*args)) == ({}, {})


def test_overlapping_runs_with_identical_reasons_cannot_overwrite(tmp_path):
    sources = {"G1": original()}
    results = {"G1": decision("E", "manual_hold")}
    stage = dict(records={}, checks={"G1": {}}, decisions=results)

    def start(generation):
        return pending(tmp_path, sources, stage, {"generation": generation})

    finish(tmp_path, "baseline", *start(1), results)
    stale = start(2)
    current = start(3)
    assert stale[1] == current[1] == {"G1": ["policy_changed"]}
    with pytest.raises(ValueError, match="Missing or unexpected"):
        finish(tmp_path, "omit", stale[0], {}, {})
    finish(tmp_path, "current", *current, results)
    assert start(2)[1] == stale[1]
    with pytest.raises(ValueError, match="Stale review"):
        finish(tmp_path, "stale", *stale, results)
    assert not start(3)[1]


def test_eligible_overlay_checked_before_and_after(tmp_path, monkeypatch):
    paths = [tmp_path / name for name in ("main.sqlite", "work.sqlite")]
    with (closing(sqlite3.connect(paths[0])) as main, closing(sqlite3.connect(paths[1])) as work,
          closing(sqlite3.connect(":memory:")) as evidence):
        main.executescript(SCHEMA + "UPDATE grants SET ircsection_desc='PC';")
        work.executescript("CREATE TABLE tiny(id INTEGER);")
        evidence.executescript("""CREATE TABLE binding(payload);
            CREATE TABLE receipt(k,v); INSERT INTO receipt VALUES('completed',1),('logic','first');""")
        source = original()
        source["grants"][0]["name1"] = "Willow Center"
        args = (main, work, evidence, None, {"G1": source}, None, None)
        values = [(str(p), stamp(p)) for p in paths]
        evidence.execute("INSERT INTO binding VALUES(?)", (json.dumps({"sources": values[::-1]}),))
        with pytest.raises(ValueError, match="Stale evidence"):
            prepare_batch(*args)
        evidence.execute("UPDATE binding SET payload=?", (json.dumps({"sources": values}),))
        monkeypatch.setattr(staging, "build", lambda *a, **kw: {"G1": {}})
        monkeypatch.setattr(staging, "enrich", lambda *a, **kw: ({"G1": {"input": {}}}, {}))
        monkeypatch.setattr(staging, "verify_documents", lambda *a: None)
        monkeypatch.setattr(staging, "assess", lambda *a: {})
        monkeypatch.setattr(staging, "evaluate", lambda *a, **kw: dict(delta={}, headers={}, checks={}))
        monkeypatch.setattr(staging, "prepare", lambda *a: dict(
            records=a[4], ranks={}, headers={}, checks={"G1": {"protection": ""}}))
        monkeypatch.setattr(staging, "protected", lambda *a: "")

        def changed(*args, **kwargs):
            evidence.execute("UPDATE receipt SET v='second' WHERE k='logic'")
            return {}, {}

        monkeypatch.setattr(staging, "route_all", changed)
        with pytest.raises(ValueError, match="release changed"):
            prepare_batch(*args)
