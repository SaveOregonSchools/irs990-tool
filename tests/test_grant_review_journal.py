import sqlite3

import pytest

from grant_final_rules import decision
from grant_review_journal import binding, journal, record_result, revisit


def stamp(sig="A", evidence="first", policy=2000, version="v1", xml="orig"):
    g = dict(id=1, xml_sha256=xml, verified=True, filing="t", canonical="t")
    return binding(sig, dict(verified=True, grants=[g], amount=23456),
                   dict(input=dict(ids=[1]), reports=evidence), {},
                   policy={"minimum": policy}, version=version)


def test_persistent_skip_targeted_recheck_and_append_only(tmp_path):
    held = decision("E", "no_credible_candidate")
    with journal(tmp_path) as db:
        assert revisit(db, stamp()) == ["new_group"]
        assert record_result(db, "first", stamp(), held)
        assert not record_result(db, "first", stamp(), held)
    with journal(tmp_path) as db:
        assert revisit(db, stamp()) == []
        assert not record_result(db, "new-month", stamp(), held)
        assert revisit(db, stamp("B")) == ["new_group"]
        assert revisit(db, stamp(xml="new")) == ["payment_changed"]
        assert revisit(db, stamp(version="v2")) == ["logic_changed"]
        assert revisit(db, stamp(policy=1000)) == ["policy_changed"]
        changed = stamp(evidence="new BMF")
        assert revisit(db, changed) == ["evidence_changed"]
        assert record_result(db, "second", changed, decision("B", "verified", ein="261234569"))
        assert len(db.execute("SELECT * FROM review").fetchall()) == 2
        for statement in ("DELETE FROM review", "UPDATE review SET run='overwrite'"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
        with pytest.raises(ValueError):
            record_result(db, "second", changed, held)


def test_rollback_and_no_unknown_votes(tmp_path):
    with pytest.raises(ValueError), journal(tmp_path) as db:
        record_result(db, "r", stamp(), decision("E", "protected"))
        record_result(db, "r", stamp("B"), decision("D", "needs_adjudication"))
    with journal(tmp_path) as db:
        assert revisit(db, stamp()) == ["new_group"]


def test_reject_unrelated_database(tmp_path):
    p = tmp_path / "grant-review-journal.sqlite"
    p.write_bytes(b"")
    with pytest.raises(ValueError), journal(tmp_path):
        pass
    assert p.read_bytes() == b""
