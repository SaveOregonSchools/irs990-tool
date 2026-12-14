import hashlib
import shutil
import sqlite3
from contextlib import closing

import pytest

import build_risk_network as graph
import risk_network_refresh as refresh
from queries import _risk_network as runtime
from risk_source_identity import rotate_risk_source_revision
from test_build_risk_network import _create_source, _prepare_full_source
from update_risk_network import update


def setup_release(tmp_path):
    prior, current, parent, target = (tmp_path / name for name in ("old.db", "new.db", "old-graph.db", "new-graph.db"))
    _create_source(prior)
    _prepare_full_source(prior)
    cfg = graph.BuildConfig(person_hub_threshold=1, contractor_hub_threshold=1)
    graph.rebuild_full_sidecar(prior, parent, cfg, page_size=2)
    shutil.copyfile(prior, current)
    return prior, current, parent, target, cfg


def digest(path):
    return hashlib.sha256(path.read_bytes()).digest()


def contents(path):
    with closing(graph.connect_source_readonly(path)) as c:
        result = []
        for name in ("edge","node_stats","filing_state","source_status"):
            table = "risk_network_" + name
            fields = [r[1] for r in c.execute(f"PRAGMA table_info({table})") if r[1] not in ("built_at","computed_at")]
            result.append([tuple(r) for r in c.execute(f"SELECT {','.join(fields)} FROM {table} ORDER BY 1")])
        return result


@pytest.mark.parametrize("policy", [None, "1"], ids=["unversioned", "v1"])
def test_cross_release_delta_rejects_old_edge_policy(tmp_path, policy):
    prior, current, parent, target, _ = setup_release(tmp_path)
    with closing(sqlite3.connect(parent)) as c:
        c.execute("DELETE FROM risk_network_build_meta WHERE key='edge_policy_version'")
        if policy is not None:
            c.execute("INSERT INTO risk_network_build_meta VALUES ('edge_policy_version', ?)", (policy,))
        c.commit()
    before = digest(parent)
    with pytest.raises(RuntimeError, match="compatible complete canonical parent graph"):
        update(prior, current, parent, target, min_free_gib=.001)
    assert not target.exists() and digest(parent) == before


def test_cross_release_delta_matches_full_build_and_resumes(tmp_path, monkeypatch):
    prior, current, parent, target, cfg = setup_release(tmp_path)
    with closing(graph.connect_source_readonly(parent)) as c:
        assert c.execute(
            "SELECT value FROM risk_network_build_meta WHERE key='edge_policy_version'"
        ).fetchone()[0] == "2"
    with closing(sqlite3.connect(current)) as c:
        c.executescript("""
            INSERT INTO returns(filing_id,ein,org_name,tax_year,period_end) VALUES('F4','222222222','New Org Two',2024,'2024-12-31');
            UPDATE canonical_by_ein_year SET filing_id='F4' WHERE filing_id='F2';
            INSERT INTO officers(id,filing_id,person_name,title_txt) VALUES(3,'F4','New Person','Director');
            UPDATE irs990_contractor_compensation_grp SET filing_id='F3' WHERE id=2;
            UPDATE grant_recipient_resolved SET resolved_ein='333456789',resolved_org_name='Org Three',purpose='Scholarship' WHERE grant_id=1;
            INSERT INTO grants VALUES (3,'F4');
            INSERT INTO grant_recipient_resolved(grant_id,filing_id,recipient_reported_name,resolved_ein,match_status,confidence)
               VALUES(3,'F4','Org One','111111111','resolved',1);
        """)
        rotate_risk_source_revision(c)
        c.commit()
    originals = [digest(p) for p in (prior, current, parent)]
    args = (prior, current, parent, target)
    scope = update(*args, min_free_gib=.001, prepare_only=True)
    assert scope == {"whole_current": 2, "whole_retired": 1, "grant_only_current": 1}
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise RuntimeError("interrupted before node statistics")
        patch.setattr(refresh, "update_hubs", interrupted)
        with pytest.raises(RuntimeError, match="interrupted before node"):
            update(*args, min_free_gib=.001)
    assert not target.exists()
    report = update(*args, min_free_gib=.001)
    assert report["verified"] and report["delta"]["edge_remove"] and report["delta"]["edge_add"]
    expected = tmp_path / "full.db"
    graph.rebuild_full_sidecar(current, expected, cfg, page_size=2)
    assert contents(target) == contents(expected)
    with closing(graph.connect_source_readonly(target)) as c:
        assert c.execute(
            "SELECT value FROM risk_network_build_meta WHERE key='edge_policy_version'"
        ).fetchone()[0] == "2"
    original_target = digest(target)
    assert update(*args, min_free_gib=.001) == report
    assert digest(target) == original_target
    assert not runtime.available(str(prior), {"IRS_RISK_NETWORK_DB_PATH": str(target)})
    assert [digest(p) for p in (prior, current, parent)] == originals


def test_revision_only_update_and_source_drift(tmp_path):
    prior, current, parent, target, _ = setup_release(tmp_path)
    with closing(sqlite3.connect(current)) as c:
        rotate_risk_source_revision(c)
        c.commit()
    report = update(prior,current,parent,target,min_free_gib=.001)
    assert report["delta"] == {"edge_add":0,"edge_remove":0,"targets":0}
    assert contents(target) == contents(parent)
    other = tmp_path / "other.db"
    assert graph.main(["update-release", "--prior-db", str(prior), "--db", str(current),
                       "--prior-sidecar", str(parent), "--sidecar", str(other),
                       "--min-free-gib", ".001", "--prepare-only"]) == 0
    before = digest(target)
    with closing(sqlite3.connect(current)) as c:
        rotate_risk_source_revision(c)
        c.commit()
    with pytest.raises(RuntimeError, match="Change ledger belongs"):
        update(prior,current,parent,other,min_free_gib=.001)
    assert not other.exists() and digest(target)==before


def test_refuses_alias_wrong_parent_and_insufficient_disk(tmp_path):
    prior, current, parent, target, _ = setup_release(tmp_path)
    with pytest.raises(RuntimeError, match="separate file"):
        update(prior,current,parent,parent,min_free_gib=.001)
    with pytest.raises(RuntimeError, match="Free-space guard"):
        update(prior,current,parent,target,min_free_gib=10**8)
    with closing(sqlite3.connect(current)) as c:
        rotate_risk_source_revision(c)
        c.commit()
    with pytest.raises(RuntimeError, match="different prior source"):
        update(current,prior,parent,target,min_free_gib=.001)
    assert not target.exists()


def test_failed_validation_never_publishes_the_private_graph(tmp_path, monkeypatch):
    prior, current, parent, target, _ = setup_release(tmp_path)
    original = digest(parent)
    with monkeypatch.context() as patch:
        def fail(*args):
            raise RuntimeError("national verification interrupted")
        patch.setattr(refresh, "validate_delta", fail)
        with pytest.raises(RuntimeError, match="verification interrupted"):
            update(prior,current,parent,target,min_free_gib=.001)
    assert not target.exists() and digest(parent) == original
    assert update(prior,current,parent,target,min_free_gib=.001)["verified"]
