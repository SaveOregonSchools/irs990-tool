import json
import sqlite3
from contextlib import closing

import pytest

import grant_ai_assist_v1 as ai
import grant_recipient_source_reviews as reviews
import grant_review_evidence as evidence
from queries import fraud_risk_dashboard, ngo_grants_in, ngo_grants_io, ngo_grants_out
from test_enhanced_grant_queries import build_fixture_db, FILER_EIN, TARGET_EIN


def materialize(conn, gid, selected):
    row = conn.execute("SELECT * FROM grant_recipient_resolved WHERE grant_id=?", (gid,)).fetchone()
    applied = conn.execute("SELECT * FROM grant_recipient_ai_applied WHERE grant_id=?", (gid,)).fetchone()
    record = dict(grant_id=gid, filing_id=row["filing_id"], signature_hash="sig-"+str(gid),
        reported_ein=row["recipient_reported_ein"], compared_eins=[row["recipient_reported_ein"],selected or "123456789"],
        disposition="confirmed" if selected else "unresolved", selected_ein=selected, selected_name="Filed recipient" if selected else "",
        raw_sha256="a"*64, original_decision_sha256="b"*64, basis="Checked the paid grant and original legal return.",
        grant_source=dict(filing_id="F1",relative_path="F1.xml",sha256="c"*64,ordinal=gid),
        witnesses=[dict(filing_id="F2",relative_path="F2.xml",sha256="d"*64,kind="self_filing",ein=selected or "123456789")])
    columns = [record[k] for k in reviews.FIELDS[:7]]
    conn.execute(f"INSERT INTO {reviews.TABLE} VALUES ({','.join('?' for _ in reviews.FIELDS)})",
                 (*columns,row["resolved_ein"] or "",row["match_status"],applied["selected_ein"] if applied else "",
                  applied["model"] if applied else "", "current","e"*64,evidence.digest(record),json.dumps(record)))
    return record


def test_effective_identity_in_grant_reports_exports_and_incoming_risk(monkeypatch):
    with closing(build_fixture_db()) as conn:
        conn.row_factory = sqlite3.Row
        reviews.create_schema(conn)
        candidate = "123456789"
        materialize(conn,1,candidate)
        materialize(conn,2,"")
        conn.execute("DROP VIEW "+ai.FINAL_VIEW)
        ai._create_final_view(conn)
        reviews.verify_materialized(conn)
        for plugin in (ngo_grants_out,ngo_grants_in,ngo_grants_io):
            monkeypatch.setattr(plugin,"connect_ro",lambda: conn)
        for plugin, mode in ((ngo_grants_out,"paid"),(ngo_grants_io,"paid"),(ngo_grants_in,"received"),(ngo_grants_io,"received")):
            form = dict(ein_list=FILER_EIN if mode=="paid" else candidate,mode=mode,use_resolved_grants="on",dedupe="false")
            headers, rows = plugin.run(form)
            assert plugin.export_headers(form)==headers
            assert list(map(tuple,plugin.export_rows(form)))==list(map(tuple,rows))
            assert all(len(row)==len(headers) for row in rows)
            effective = {r[headers.index("grant_id")]:r[headers.index("final_match_source")] for r in rows}
            assert effective==({1:reviews.CONFIRMED,2:reviews.UNRESOLVED} if mode=="paid" else {1:reviews.CONFIRMED})
            if mode=="received":
                assert not plugin.run(dict(form,ein_list=TARGET_EIN))[1]
        def incoming(ein):
            sql, params=fraud_risk_dashboard._indexed_incoming_grant_rows_sql(conn,ein)
            return list(map(tuple,conn.execute(sql,params)))
        assert incoming(candidate)==[(FILER_EIN,"Grantmaker Foundation",2023,1000)]
        assert incoming(TARGET_EIN)==[]
        conn.execute("UPDATE grant_recipient_resolved SET resolved_ein='987654321' WHERE grant_id=1")
        assert tuple(conn.execute(f"SELECT final_resolved_ein,final_match_source FROM {ai.FINAL_VIEW} WHERE grant_id=1").fetchone())==("",reviews.PENDING)
        assert incoming(candidate)==[]


def test_exception_covers_only_the_documented_grant_and_unchanged_alias():
    with closing(build_fixture_db()) as conn:
        conn.row_factory=sqlite3.Row
        reviews.create_schema(conn)
        record=materialize(conn,1,"123456789")
        conn.execute("DROP VIEW "+ai.FINAL_VIEW)
        ai._create_final_view(conn)
        conn.execute("ATTACH ':memory:' AS grant_work")
        conn.execute("CREATE TABLE grant_work.grant_recipient_signature_grant(signature_hash,grant_id)")
        conn.execute("INSERT INTO grant_work.grant_recipient_signature_grant VALUES ('sig-1',1)")
        evidence.create_table(conn,evidence.EXCLUSIONS)
        exception=dict(ein="123456789",reason="Prior candidate showed an isolated second line",
                       evidence_json=json.dumps({"kind":"conflicting_filing_alias"}))
        conn.execute(f"INSERT INTO {evidence.EXCLUSIONS} VALUES ('sig-1',?,?,?)",tuple(exception.values()))
        with pytest.raises(ValueError,match="excludes EIN"):
            evidence.check_visible_exclusions(conn,ai.FINAL_VIEW,lambda _: "")
        record.update(superseded_exclusion=exception,exclusion_resolution="Two independent filings identify the complete legal name.")
        reviews.validate_record(record)
        conn.execute(f"UPDATE {reviews.TABLE} SET record_json=?,review_sha256=? WHERE grant_id=1",(json.dumps(record),evidence.digest(record)))
        evidence.check_visible_exclusions(conn,ai.FINAL_VIEW,lambda _: "")
        conn.execute(f"UPDATE {evidence.EXCLUSIONS} SET reason='New evidence'")
        with pytest.raises(ValueError,match="excludes EIN"):
            evidence.check_visible_exclusions(conn,ai.FINAL_VIEW,lambda _: "")


def test_original_witness_hash_and_grant_signature_cannot_be_reassigned(tmp_path):
    import hashlib
    from xml.etree import ElementTree
    import rebuild_irs990_slim_clean as loader

    def xml(fid,ein,inner):
        p=tmp_path/(fid+".xml")
        p.write_text(f"<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>2020</TaxYr><Filer><EIN>{ein}</EIN></Filer></ReturnHeader>"
                     f"<ReturnData><IRS990/>{inner}</ReturnData></Return>")
        return dict(filing_id=fid,relative_path=p.name,sha256=hashlib.sha256(p.read_bytes()).hexdigest())
    grant=xml("F1","111111111","<IRS990ScheduleI><RecipientTable><RecipientEIN>222222222</RecipientEIN>"
              "<RecipientBusinessName><BusinessNameLine1Txt>Example Org</BusinessNameLine1Txt></RecipientBusinessName>"
              "<CashGrantAmt>50</CashGrantAmt></RecipientTable></IRS990ScheduleI>")
    witness=xml("F2","222222222","")
    root=ElementTree.parse(tmp_path/"F1.xml").getroot()
    header=loader.header_extract(root,tmp_path/"F1.xml")
    raw=loader.extract_paid_grants(loader.find_groups(root,loader.GROUP_TAGS["grants"]),header)[0]
    r=dict(grant_id=1,filing_id="F1",signature_hash="old",reported_ein="222222222",compared_eins=["222222222","333333333"],
           disposition="confirmed",selected_ein="222222222",selected_name="Example Org",basis="Verified legal identity.",
           raw_sha256=evidence.raw_digest(raw),original_decision_sha256="b"*64,grant_source=dict(grant,ordinal=1),
           witnesses=[dict(witness,kind="self_filing",ein="222222222")])
    reviews.verify_grant_examples([r],tmp_path)
    r["witnesses"][0]["ein"]="333333333"
    with pytest.raises(ValueError,match="filer EIN"):
        reviews.verify_grant_examples([r],tmp_path)
    r["witnesses"][0]["ein"]="222222222"
    r["grant_source"]["ordinal"]=2
    with pytest.raises(ValueError,match="Original grant filing"):
        reviews.verify_grant_examples([r],tmp_path)


def test_review_survives_replay_and_withdraws_when_identity_changes(tmp_path):
    import hashlib
    from xml.etree import ElementTree
    import rebuild_irs990_slim_clean as loader

    with closing(build_fixture_db()) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("ATTACH ':memory:' AS prior")
        conn.execute("ATTACH ':memory:' AS grant_work")
        conn.execute("CREATE TABLE grant_work.org_identity(ein,"+",".join(reviews.IDENTITY_FIELDS)+")")
        conn.execute("CREATE TABLE grant_work.grant_recipient_ai_candidate(signature_hash,"+",".join(reviews.CANDIDATE_FIELDS)+")")
        conn.execute("ALTER TABLE returns ADD COLUMN tax_year INTEGER")
        conn.execute("UPDATE returns SET tax_year=2023")
        for fid,ein in (("F1",FILER_EIN),("F2",TARGET_EIN)):
            paid=("<IRS990ScheduleI><RecipientTable><RecipientEIN>"+TARGET_EIN+"</RecipientEIN>"
                  "<RecipientBusinessName><BusinessNameLine1Txt>Filed Entity</BusinessNameLine1Txt></RecipientBusinessName>"
                  "<CashGrantAmt>1000</CashGrantAmt></RecipientTable></IRS990ScheduleI>") if fid=="F1" else ""
            (tmp_path/(fid+".xml")).write_text(f"<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>2023</TaxYr>"
                f"<Filer><EIN>{ein}</EIN></Filer></ReturnHeader><ReturnData><IRS990/>{paid}</ReturnData></Return>")
        conn.execute("INSERT INTO returns(filing_id,ein,tax_year) VALUES ('F2',?,2023)",(TARGET_EIN,))
        def ref(fid):
            p=tmp_path/(fid+".xml")
            return dict(filing_id=fid,relative_path=p.name,sha256=hashlib.sha256(p.read_bytes()).hexdigest())
        root=ElementTree.parse(tmp_path/"F1.xml").getroot()
        header=loader.header_extract(root,tmp_path/"F1.xml")
        g=loader.extract_paid_grants(loader.find_groups(root,loader.GROUP_TAGS["grants"]),header)[0]
        for field in set(evidence.RAW_FIELDS)-{r["name"] for r in conn.execute("PRAGMA table_info(grants)")}:
            conn.execute("ALTER TABLE grants ADD COLUMN "+field)
        conn.execute("UPDATE grants SET "+",".join(c+"=?" for c in evidence.RAW_FIELDS)+" WHERE id=1",
                     [g.get(c) for c in evidence.RAW_FIELDS])
        raw=conn.execute(evidence.RAW_QUERY,(1,)).fetchone()
        signature=ai.reported_grant_signature(evidence.displayed_example(raw))
        archived=dict(signature_hash=signature,selected_ein=TARGET_EIN)
        evidence.create_table(conn,evidence.QUARANTINED)
        conn.execute(f"INSERT INTO {evidence.QUARANTINED} VALUES (?,?,?)",(signature,evidence.digest(archived),json.dumps(archived)))
        record=dict(grant_id=1,filing_id="F1",reported_ein=TARGET_EIN,signature_hash=signature,
            compared_eins=[TARGET_EIN,"123456789"],raw_sha256=evidence.raw_digest(raw),
            original_decision_sha256=evidence.digest(archived),disposition="confirmed",selected_ein=TARGET_EIN,
            selected_name="Filed Entity",basis="The grant and the recipient filing agree.",
            grant_source=dict(ref("F1"),ordinal=1),witnesses=[dict(ref("F2"),kind="self_filing",ein=TARGET_EIN)])
        record["third_ein_leads"]={"444444444":1}
        assert reviews.install(conn,[record],tmp_path)==1
        assert reviews.install(conn,[record],tmp_path)==0
        assert reviews.carry_and_refresh(conn,tmp_path)==(False,0)
        # Only a change to the resolver implementation can reuse the unchanged documentary inputs.
        from unittest.mock import Mock
        saved=conn.execute(f"SELECT * FROM {reviews.TABLE} WHERE grant_id=1").fetchone()
        original=reviews.ReviewContext(conn,tmp_path)
        current=original.measure(record)
        assert reviews.can_rebind(record,saved,current,original,original)
        assert not reviews.can_rebind(record,saved,("new",("999999999","ein_exact","","")),original,original)
        altered=Mock()
        altered.measure.return_value=("different organization filings",current[1])
        assert not reviews.can_rebind(record,saved,current,altered,original)
        conn.execute("INSERT INTO grant_work.org_identity(ein,legal_name) VALUES ('444444444','Separately disclosed claimant')")
        assert reviews.carry_and_refresh(conn,tmp_path)==(True,1)
        conn.execute("DELETE FROM grant_work.org_identity WHERE ein='444444444'")
        assert reviews.carry_and_refresh(conn,tmp_path)==(True,0)
        conn.execute("INSERT INTO grant_work.org_identity(ein,legal_name) VALUES (?,?)",(TARGET_EIN,"Changed entity name"))
        assert reviews.carry_and_refresh(conn,tmp_path)==(True,1)
        assert reviews.install(conn,[record],tmp_path)==0
        assert conn.execute(f"SELECT state FROM {reviews.TABLE}").fetchone()[0]=="needs_review"
        assert reviews.install(conn,[dict(record,basis="A subsequent documentary review confirms the changed name.")],tmp_path)==1
        assert conn.execute(f"SELECT count(*) FROM {reviews.HISTORY}").fetchone()[0]==1
        assert not reviews.ReviewContext(conn,tmp_path).measure(dict(record,signature_hash="some-other-grant"))
