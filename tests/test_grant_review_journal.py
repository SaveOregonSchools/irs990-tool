import sqlite3

import pytest

from grant_final_review import model_result
from grant_final_rules import decision
from grant_review_journal import binding, journal, record_result, revisit, snapshot


def stamp(db, sig="A", evidence="first", policy=2000, version="v1", xml="orig", initial=None):
    g = dict(id=1, xml_sha256=xml, verified=True, filing="t", canonical="t")
    initial = initial or decision("E", "no_credible_candidate")
    candidates = {"261234569": {}, "465678912": {}}
    record = dict(input=dict(ids=[1], eids=list(candidates)), reports=evidence,
                  facts=dict(candidates=candidates))
    check = dict(route="terra" if initial["level"] == "D" else initial["reason"],
                 protection="", lead="")
    bound = binding(sig, dict(verified=True, grants=[g], amount=23456), record, [check, initial],
                    policy={"minimum": policy}, version=version)
    bound["prior_id"], _ = snapshot(db, bound)
    return bound


def test_persistent_skip_targeted_recheck_and_append_only(tmp_path):
    held = decision("E", "no_credible_candidate")
    with journal(tmp_path) as db:
        assert revisit(db, stamp(db)) == ["new_group"]
        assert record_result(db, "first", stamp(db), held)
        assert not record_result(db, "first", stamp(db), held)
    with journal(tmp_path) as db:
        assert revisit(db, stamp(db)) == []
        assert not record_result(db, "new-month", stamp(db), held)
        assert revisit(db, stamp(db, "B")) == ["new_group"]
        assert revisit(db, stamp(db, xml="new")) == ["payment_changed"]
        assert revisit(db, stamp(db, version="v2")) == ["logic_changed"]
        assert revisit(db, stamp(db, policy=1000)) == ["policy_changed"]
        verified = decision("B", "verified", ein="261234569")
        changed = stamp(db, evidence="new BMF", initial=verified)
        assert revisit(db, changed) == ["evidence_changed"]
        assert record_result(db, "second", changed, verified)
        assert len(db.execute("SELECT * FROM review").fetchall()) == 2
        for statement in ("DELETE FROM review", "UPDATE review SET run='overwrite'"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
        with pytest.raises(ValueError):
            record_result(db, "second", changed, held)
        with pytest.raises(ValueError, match="Changed sealed run"):
            record_result(db, "first", stamp(db), held)


def test_rollback_and_no_unknown_votes(tmp_path):
    with pytest.raises(ValueError), journal(tmp_path) as db:
        record_result(db, "r", stamp(db), decision("E", "no_credible_candidate"))
        waiting = decision("D", "needs_adjudication")
        record_result(db, "r", stamp(db, "B", initial=waiting), waiting)
    with journal(tmp_path) as db:
        assert revisit(db, stamp(db)) == ["new_group"]


def test_cannot_override_bound_decision_or_nested_proof(tmp_path):
    initial = decision("B", "verified", ein="261234569", proof={"years": [2020]})
    with journal(tmp_path) as db:
        bound = stamp(db, initial=initial)
        initial["proof"]["years"].append(2021)
        for result in (initial, decision("E", "protected"), dict(initial, ein="465678912")):
            with pytest.raises(ValueError, match="Changed staged disposition"):
                record_result(db, "r", bound, result)
        assert record_result(db, "r", bound, bound["initial"])
        bound["initial"]["proof"]["years"].append(2021)
        with pytest.raises(ValueError, match="Changed decision binding"):
            record_result(db, "s", bound, bound["initial"])


@pytest.mark.parametrize("vote", [
    {}, {"primary": "261234569"}, {"referral": "465678912"},
    {"primary": "261234569", "challenged": True},
    {"primary": "261234569", "challenged": True, "second": "465678912"},
    {"primary": "261234569", "challenged": True, "second": "261234569"},
    {"primary": "261234569", "holds": ["role_conflict"]},
])
def test_only_exact_completed_offered_model_dispositions(tmp_path, vote):
    initial = dict(decision("D", "needs_adjudication"), recipient={"category": "unknown"})
    result = model_result(initial, completed=True, **vote)
    with journal(tmp_path) as db:
        bound = stamp(db, initial=initial)
        for bad in (dict(result, completed=False), dict(result, completed=1),
                    dict(result, level="B", ein="261234569"), dict(result, unchecked=True),
                    dict(result, proposal="319821245"), dict(result, secondary="319821245"),
                    dict(result, recipient={}), dict(result, reason="approved"),
                    dict(result, ein="261234569"), {k: v for k, v in result.items() if k != "completed"}):
            with pytest.raises(ValueError):
                record_result(db, "r", bound, bad)
        assert record_result(db, "r", bound, result)


def test_reject_unrelated_database(tmp_path):
    p = tmp_path / "grant-review-journal.sqlite"
    p.write_bytes(b"")
    with pytest.raises(ValueError), journal(tmp_path):
        pass
    assert p.read_bytes() == b""
