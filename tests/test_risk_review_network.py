"""Small complete replacement of an obsolete grant layer, without copying the graph."""
from contextlib import closing
import json
import sqlite3

import pytest

import build_risk_network as builder
from queries import _risk_network as reader
from release_bundle import stamp
from risk_review_network import build_review_network
from risk_review_reader import REVIEW_VERSION


def sample(root):
    main, parent, grants, target = [root / (key+".db") for key in ("main","parent","grants","target")]
    with closing(sqlite3.connect(main)) as d, d:
        d.execute("""CREATE TABLE grants(id INTEGER PRIMARY KEY,filing_id TEXT,filer_name TEXT,
            recipient_ein TEXT,business_name_line1_txt TEXT,business_name_line2_txt TEXT,
            cash_grant_amt NUMERIC,non_cash_assistance_amt NUMERIC,purpose_of_grant_txt TEXT)""")
        d.executemany("INSERT INTO grants VALUES(?,'F','Donor','990000001','Arts','ATTN Finance',?,0,'Programs')",
                      [(i,i*100) for i in range(1,7)])
    with closing(sqlite3.connect(parent)) as d, d:
        builder.initialize_sidecar(d)
        meta = dict(build_status="complete",schema_version="1",canonical_filings_only="1",
                    full_source_preflight="complete",min_grant_confidence="0.85",build_scope="full",
                    source_file_size=str(main.stat().st_size),edge_count_written="2",
                    source_lineage_id=reader._source_lineage_id(main),
                    source_file_mtime_ns=str(main.stat().st_mtime_ns))
        d.executemany("INSERT INTO risk_network_build_meta VALUES(?,?)",meta.items())
        d.execute("INSERT INTO risk_network_source_status VALUES('grants','grants',1,1,'','old')")
        d.execute("INSERT INTO risk_network_filing_state VALUES('F','120000001',2024,NULL,NULL,'old')")
        d.executemany("""INSERT INTO risk_network_edge(edge_id,source_ein,target_key,target_type,
                target_ein,edge_type,direction,filing_id,tax_year,provenance_table,provenance_row_id,
                confidence,confidence_basis,is_scored,built_at)
                VALUES(?,?,?,'organization',?,?,'outgoing','F',2024,'old','1',1,'old',1,'old')""",
                      [("old","120000001","ein:990000001","990000001","grant_paid"),
                       ("r","120000002","ein:120000003","120000003","schedule_r_related_tax_exempt")])
    with closing(sqlite3.connect(grants)) as d, d:
        d.executescript("""CREATE TABLE metadata(version,main_stamp,complete);
            CREATE TABLE payment(id INTEGER PRIMARY KEY,filing_id TEXT,grantor_ein TEXT,yr INTEGER,
                 amount NUMERIC,recipient_ein TEXT,recipient_name TEXT,method TEXT,confidence REAL,pending INTEGER);
            CREATE INDEX payment_in ON payment(recipient_ein,yr,id);
            CREATE INDEX payment_out ON payment(grantor_ein,yr,id);
            CREATE TABLE effective(id INTEGER PRIMARY KEY,reason TEXT,applied INTEGER);
            INSERT INTO effective VALUES(1,'verified_site',16);
            CREATE TABLE summary(grants,linked,dollars,linked_dollars);
            INSERT INTO summary VALUES(6,4,2100,1300);
            INSERT INTO payment VALUES
                (1,'F','120000001',2024,100,'120000003','Arts','filed',NULL,0),
                (2,'F','120000001',2024,200,'120000004','Music','inferred',0.95,0),
                (3,'F','120000001',2024,300,'','Dance','held',NULL,0),
                (4,'F','120000001',2024,400,'120000005','School','prior',0.6,0),
                (5,'F','120000001',2024,500,'','Student','individual_status',NULL,0),
                (6,'F','120000001',2024,600,'120000006','Library','prior',1,1);""")
        d.execute("INSERT INTO metadata VALUES(?,?,1)",(REVIEW_VERSION,json.dumps(stamp(main))))
    return main, parent, grants, target


def test_monthly_review_pair_preserves_payments_without_spurious_name_nodes(tmp_path):
    from monthly_update import check_review_pair
    main,parent,grants,target = sample(tmp_path)
    with closing(sqlite3.connect(grants)) as d, d:
        d.executemany("""INSERT INTO payment VALUES
            (?,'F','120000001',2024,100,'','Scholarship office',?,NULL,0)""",
            [(7,'individual_or_beneficiary'),(8,'aggregate_or_unnamed'),(9,'person_field_unconfirmed')])
        d.execute("UPDATE summary SET grants=9,dollars=2400")
    graph = build_review_network(main,parent,grants,target,min_free_gib=0.01)
    assert (graph["payments"],graph["grants"],graph["unrepresented_dollars"]) == (9,5,800)
    paths = dict(main=main,base_graph=parent,graph=target,grant_review=grants)
    payment = dict(verified=True,version=REVIEW_VERSION,ai_enabled=False,source=stamp(main),
                   stamp=stamp(grants),totals=[9,4,2400,1300])
    check_review_pair(paths, payment, graph)
    with pytest.raises(ValueError,match="totals"):
        check_review_pair(paths, payment, dict(graph,linked_dollars=1400))
    with pytest.raises(ValueError,match="Mismatched"):
        check_review_pair(dict(paths,base_graph=target), payment, graph)


@pytest.mark.parametrize("method", ["reported_ein_from_filing_unverified", "rule:reported_ein_from_filing_unverified", "unknown", ""])
def test_unverified_ein_visible_but_excluded_from_scored_totals(tmp_path, method):
    main, parent, grants, target = sample(tmp_path)
    with closing(sqlite3.connect(grants)) as db, db:
        db.execute("UPDATE payment SET confidence=.935,method=? WHERE id=2", (method,))
    result = build_review_network(main, parent, grants, target, min_free_gib=0.01)
    assert result["scored"] == result["scored_without_numeric_confidence"] == 1
    assert (result["linked"], result["linked_dollars"]) == (4, 1300)
    with closing(reader.connect_readonly(target, environ={"IRS_GRANT_REVIEW_DB_PATH": str(grants)})) as db:
        assert tuple(db.execute("""SELECT target_ein,amount,is_scored FROM review_payment_edges
            WHERE provenance_row_id='2'""").fetchone()) == ("120000004", 200, 0)


def test_replaces_grant_layer_and_refreshes_shared_degrees(tmp_path):
    main,parent,grants,target = sample(tmp_path)
    before = [stamp(p) for p in (main,parent,grants)]
    result = build_review_network(main,parent,grants,target,min_free_gib=0.01)
    assert (result["payments"],result["grants"],result["scored"]) == (6,5,2)
    assert (result["unrepresented"],result["unrepresented_dollars"]) == (1,500)
    env = {"IRS_DB_PATH":str(main),"IRS_RISK_NETWORK_DB_PATH":str(target),
           "IRS_GRANT_REVIEW_DB_PATH":str(grants)}
    assert reader.available(environ=env)
    graph = reader.network_for_ein(target,"120000003",environ=env)
    assert len(graph["incoming"]) == 2
    assert {edge["hub_degree"] for edge in graph["incoming"]} == {2}
    assert not reader.network_for_ein(target,"990000001",environ=env)["incoming"]
    org = reader.network_for_ein(target,"120000001",environ=env)
    assert {r["target_ein"] for r in org["outgoing"]} == {"120000003","120000004"}
    assert {r["target_name"] for r in org["outgoing"]} == {"Arts","Music"}
    assert len(reader.network_for_ein(target,"120000001",environ=env,include_unscored=True)["outgoing"])==5
    with closing(reader.connect_readonly(target,environ=env)) as d:
        assert d.execute("PRAGMA query_only").fetchone()[0] == 1
        for key,ix in (("target_ein","payment_in"),("source_ein","payment_out")):
            plan = d.execute(f"EXPLAIN QUERY PLAN SELECT * FROM risk_network_edge WHERE {key}=?",("120000001",))
            assert any(ix in z[3] for z in plan)
        with pytest.raises(sqlite3.OperationalError):
            d.execute("UPDATE grant_review.payment SET amount=0")
    assert before == [stamp(p) for p in (main,parent,grants)]
    assert not reader.available(environ={**env,"IRS_GRANT_REVIEW_DB_PATH":""})
    assert not reader.available(environ={**env,"IRS_BASE_GRAPH_DB_PATH":str(main)})
    assert not reader.available(environ={**env,"IRS_RISK_NETWORK_DB_PATH":str(parent)})
    with closing(sqlite3.connect(grants)) as d, d:
        d.execute("UPDATE payment SET amount=1")
    assert not reader.available(environ=env)


def test_rejects_stale_totals_before_publication(tmp_path):
    main, parent, grants, target = sample(tmp_path)
    with closing(sqlite3.connect(grants)) as db, db:
        db.execute("UPDATE payment SET amount=99 WHERE id=2")
    with pytest.raises(RuntimeError, match="totals"):
        build_review_network(main,parent,grants,target,min_free_gib=0.01)
    assert not target.exists()


def test_same_filing_review_refresh_does_not_retain_a_revoked_recipient(tmp_path):
    main, parent, grants, first = sample(tmp_path)
    build_review_network(main, parent, grants, first, min_free_gib=0.01)
    next_grants, second = tmp_path / "next-payments.db", tmp_path / "next-network.db"
    # Only the tiny disposable fixture is copied. Leave the first release readable.
    next_grants.write_bytes(grants.read_bytes())
    with closing(sqlite3.connect(next_grants)) as db, db:
        db.execute("UPDATE payment SET recipient_ein='',method='reopened' WHERE id=1")
        db.execute("UPDATE payment SET recipient_ein='000029215',method='corroborated' WHERE id=3")
        db.execute("UPDATE summary SET linked_dollars=1500")
    build_review_network(main, parent, next_grants, second, min_free_gib=0.01)
    env = {"IRS_GRANT_REVIEW_DB_PATH": str(next_grants), "IRS_DB_PATH": str(main)}
    refreshed = reader.network_for_ein(second, "120000003", environ=env)
    assert [(e["edge_type"],e["hub_degree"]) for e in refreshed["incoming"]] == [
        ("schedule_r_related_tax_exempt",1)]
    leading = reader.network_for_ein(second, "000029215", environ=env)
    assert [r["amount"] for r in leading["incoming"]] == [300]
    with pytest.raises(RuntimeError,match="Stale grant_review"):
        reader.connect_readonly(first, environ=env)
