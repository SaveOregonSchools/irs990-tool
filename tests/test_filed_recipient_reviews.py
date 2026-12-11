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
        # A newly surfaced assertion can never defeat the previous source
        # review. Documentary checks and independent candidate decisions still apply.
        correction = dict(record, selected_ein="555124111")
        baseline = Mock(wraps=original)
        baseline.conn = original.conn
        baseline.measure.side_effect = lambda r, **kw: original.measure(record, **kw)
        assert reviews.can_rebind(correction, saved, ("new", (TARGET_EIN, "as_filed", "", "")), baseline, baseline)
        assert not reviews.can_rebind(correction, saved, ("new", (TARGET_EIN, "ein_exact", "", "")), baseline, baseline)
        assert not reviews.can_rebind(correction, saved, ("new", (TARGET_EIN, "as_filed", "123456781", "other")), baseline, baseline)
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

@pytest.fixture
def filed_releases(tmp_path):
    import hashlib
    from contextlib import ExitStack
    from xml.etree import ElementTree
    import grant_filer_names as names
    import grant_identity_conflicts as conflicts
    import rebuild_irs990_slim_clean as loader
    import resolve_grant_recipients as resolver

    donor, selected, rival, independent = "111111111", "222222222", "333333333", "444444444"
    sources, grants = {}, {}
    for fid, ein in (("Donor", donor), ("Recipient", selected), ("Witness", independent)):
        p = tmp_path / (fid + ".xml")
        payment = (f"<IRS990ScheduleI><RecipientTable><RecipientEIN>{selected}</RecipientEIN>"
                   "<RecipientBusinessName><BusinessNameLine1Txt>Filed Entity</BusinessNameLine1Txt></RecipientBusinessName>"
                   "<CashGrantAmt>50</CashGrantAmt></RecipientTable></IRS990ScheduleI>") if fid != "Recipient" else ""
        p.write_text(f"<Return><ReturnHeader><ReturnTypeCd>990</ReturnTypeCd><TaxYr>2020</TaxYr>"
                     f"<Filer><EIN>{ein}</EIN></Filer></ReturnHeader><ReturnData><IRS990><Organization501c3Ind>X</Organization501c3Ind>"
                     f"</IRS990>{payment}</ReturnData></Return>")
        xml = ElementTree.parse(p).getroot()
        header = loader.header_extract(xml, p)
        sources[fid] = dict(filing_id=fid, relative_path=p.name, sha256=hashlib.sha256(p.read_bytes()).hexdigest())
        grants[fid] = loader.extract_paid_grants(loader.find_groups(xml, loader.GROUP_TAGS["grants"]), header)
    with ExitStack() as stack:
        old_db = tmp_path / "previous.db"
        prior = stack.enter_context(closing(sqlite3.connect(old_db)))
        current = stack.enter_context(closing(sqlite3.connect(":memory:")))
        for conn in (prior, current):
            conn.row_factory = sqlite3.Row
            conn.execute("ATTACH ':memory:' AS grant_work")
            conn.execute("CREATE TABLE returns(filing_id TEXT PRIMARY KEY,ein,tax_year INTEGER,source_file,org_name,return_type,return_ts,amended_return_ind)")
            conn.execute("CREATE TABLE canonical_by_ein_year(ein,tax_year,filing_id)")
            for fid, ein in (("Donor", donor), ("Recipient", selected), ("Witness", independent)):
                conn.execute("INSERT INTO returns VALUES (?,?,2020,?,?,'990',NULL,NULL)", (fid, ein, fid+".xml", fid))
                conn.execute("INSERT INTO canonical_by_ein_year VALUES (?,2020,?)", (ein, fid))
            names.create_schema(conn)
            conn.execute(f"INSERT INTO {names.FACTS} VALUES ('Recipient',?,3,?)", (selected, sources["Recipient"]["sha256"]))
            conn.execute("CREATE TABLE grants(id INTEGER PRIMARY KEY," + ",".join(evidence.RAW_FIELDS) + ")")
            raw = grants["Donor"][0]
            conn.execute("INSERT INTO grants VALUES (1," + ",".join("?" for _ in evidence.RAW_FIELDS) + ")",
                         [raw[k] for k in evidence.RAW_FIELDS])
            sig = ai.reported_grant_signature(evidence.displayed_example(conn.execute(evidence.RAW_QUERY, (1,)).fetchone()))
            conn.execute(f"CREATE TABLE {resolver.RESOLVED_TABLE}(" + ",".join(resolver.FIELDNAMES) + ")")
            conn.execute(f"""INSERT INTO {resolver.RESOLVED_TABLE}(grant_id,filing_id,recipient_reported_ein,resolved_ein,
                resolved_filing_id,match_status,match_method,warning_flags) VALUES (1,'Donor',?,?,'Recipient','matched',?,?)""",
                         (selected, selected, conflicts.REPORTED, "compared_filed_ein="+rival))
            conn.execute("CREATE TABLE grant_recipient_ai_applied(grant_id,signature_hash,selected_ein,selected_name,ai_confidence,ai_decision,model)")
            conn.execute("CREATE TABLE grant_work.org_identity(ein," + ",".join(reviews.IDENTITY_FIELDS) + ")")
            conn.execute("CREATE TABLE grant_work.grant_recipient_ai_candidate(signature_hash," + ",".join(reviews.CANDIDATE_FIELDS) + ")")
            for rank, ein in enumerate((selected,rival,"555555555"),1):
                conn.execute("INSERT INTO grant_work.grant_recipient_ai_candidate(signature_hash,ein,candidate_id,candidate_rank) VALUES (?,?,?,?)",
                             (sig, ein, rank, rank))
            evidence.create_table(conn, evidence.QUARANTINED)
            packet = dict(signature_hash=sig, selected_ein=selected)
            conn.execute(f"INSERT INTO {evidence.QUARANTINED} VALUES (?,?,?)", (sig, evidence.digest(packet), json.dumps(packet)))
        record = dict(grant_id=1, filing_id="Donor", signature_hash=sig, reported_ein=selected, selected_ein=selected,
                      selected_name="Filed Entity", compared_eins=[selected,rival], raw_sha256=evidence.raw_digest(raw),
                      grant_source=dict(sources["Donor"], ordinal=1), disposition="confirmed", basis="Independent donor and recipient agree.",
                      original_decision_sha256=evidence.digest(packet), witnesses=[dict(sources["Witness"], kind="other_grant",
                      raw=evidence.raw_digest(grants["Witness"][0]), donor=independent, ein=selected, locator="1")])
        assert reviews.install(prior, [record], tmp_path) == 1
        prior.commit()
        current.execute("ATTACH ? AS prior", (str(old_db),))
        current.execute("INSERT INTO grant_work.org_identity(ein,tax_year,legal_name) VALUES (?,2025,'Later filing')", (selected,))
        current.commit()
        yield current, prior, record


def test_filing_reconfirmation_uses_independent_sources_and_survives_replay(filed_releases,tmp_path):
    import grant_review_reconfirmation as proof
    current, prior, record = filed_releases
    old = reviews.ReviewContext(prior, tmp_path)
    activity = {}
    with current:
        assert reviews.carry_and_refresh(current, tmp_path, old, activity=activity) == (True, 0)
    assert activity == {"rebound": 1, "reconfirmed": 1}
    row = current.execute(f"SELECT * FROM {reviews.TABLE}").fetchone()
    assert row["state"] == "current" and json.loads(row["record_json"]) == record
    saved = current.execute(f"SELECT * FROM {proof.TABLE}").fetchone()
    contents = json.loads(saved["proof_json"])
    assert saved["context_sha256"] == row["context_sha256"] and saved["proof_sha256"] == evidence.digest(contents)
    assert contents["resolved_filing"]["filing_id"] == "Recipient" and contents["independent_paid_filings"] == ["Witness"]
    assert contents["previous_context_sha256"] == prior.execute(f"SELECT context_sha256 FROM {reviews.TABLE}").fetchone()[0]
    assert reviews.carry_and_refresh(current, tmp_path, old, activity=activity) == (False,0)
    assert activity == {"rebound": 0, "reconfirmed": 0}
    with pytest.raises(ValueError, match="differs from its proof"), current:
        current.execute(f"UPDATE {proof.TABLE} SET proof_json='{{\"grant_id\":1}}'")
        reviews.verify_materialized(current)
    assert current.execute(f"SELECT proof_sha256 FROM {proof.TABLE}").fetchone()[0] == saved["proof_sha256"]


@pytest.mark.parametrize("change", [
    "new_candidate", "different_leader", "historic_competitor", "changed_bmf", "replaced_witness", "superseded_own",
    "weak_method", "contradictory_selection", "other_exclusion", "uncertified_own", "wrong_own_ein", "same_donor",
])
def test_filing_reconfirmation_withholds_after_conflicting_evidence(filed_releases,tmp_path,change):
    import grant_filer_names as names
    import grant_review_reconfirmation as proof
    current, prior, rec = filed_releases
    selected, rival = rec["compared_eins"]
    if change == "new_candidate":
        current.execute("INSERT INTO grant_work.grant_recipient_ai_candidate(signature_hash,ein,candidate_id,candidate_rank) VALUES (?,'777777777',4,4)", (rec["signature_hash"],))
    elif change == "different_leader":
        current.execute("UPDATE grant_work.grant_recipient_ai_candidate SET candidate_rank=0 WHERE ein=?", (rival,))
    elif change in ("historic_competitor","changed_bmf"):
        source, year = ("return_legal",2020) if change == "historic_competitor" else ("bmf_ico",2025)
        current.execute("INSERT INTO grant_work.org_identity(ein,source,tax_year) VALUES ('555555555',?,?)", (source,year))
    elif change == "replaced_witness":
        current.execute("UPDATE canonical_by_ein_year SET filing_id='Amendment' WHERE filing_id='Witness'")
    elif change == "superseded_own":
        current.execute("UPDATE canonical_by_ein_year SET filing_id='Amendment' WHERE filing_id='Recipient'")
    elif change == "weak_method":
        current.execute("UPDATE grant_recipient_resolved SET match_method='name_only'")
    elif change == "contradictory_selection":
        current.execute("UPDATE grant_recipient_resolved SET resolved_ein=?", (rival,))
    elif change == "other_exclusion":
        evidence.create_table(current, evidence.EXCLUSIONS)
        current.execute(f"INSERT INTO {evidence.EXCLUSIONS} VALUES (?,?,'New evidence','{{}}')", (rec["signature_hash"], rival))
    elif change == "uncertified_own":
        current.execute(f"UPDATE {names.FACTS} SET subsection=4")
    elif change == "wrong_own_ein":
        import hashlib
        path = tmp_path/"Recipient.xml"
        path.write_text(path.read_text().replace(selected,rival))
        current.execute(f"UPDATE {names.FACTS} SET xml_sha256=?", (hashlib.sha256(path.read_bytes()).hexdigest(),))
    elif change == "same_donor":
        # A duplicate or internally inconsistent independent witness cannot qualify.
        rec = dict(rec,witnesses=[dict(rec["witnesses"][0],donor="111111111")])
        assert proof.current_proof(rec,reviews.ReviewContext(current,tmp_path),reviews.ReviewContext(prior,tmp_path)) is None
        with pytest.raises(ValueError, match="Independent donor"):
            reviews.verify_grant_examples([rec],tmp_path)
        return
    assert reviews.carry_and_refresh(current,tmp_path,reviews.ReviewContext(prior,tmp_path)) == (True,1)
    assert current.execute(f"SELECT state FROM {reviews.TABLE}").fetchone()[0] == "needs_review"
    assert not evidence.exists(current, proof.TABLE)


def test_990t_witness_follows_amendments_in_its_own_series(filed_releases,tmp_path):
    import hashlib
    import grant_filer_names as names
    import grant_review_reconfirmation as proof
    current, prior, rec = filed_releases
    path = tmp_path / "Recipient.xml"
    path.write_text(path.read_text().replace("<ReturnTypeCd>990<", "<ReturnTypeCd>990T<"))
    current.execute("UPDATE returns SET return_type='990T' WHERE filing_id='Recipient'")
    current.execute("DELETE FROM canonical_by_ein_year WHERE filing_id='Recipient'")
    current.execute(f"UPDATE {names.FACTS} SET xml_sha256=?", (hashlib.sha256(path.read_bytes()).hexdigest(),))
    new, old = reviews.ReviewContext(current,tmp_path), reviews.ReviewContext(prior,tmp_path)
    assert proof.current_proof(rec,new,old)["resolved_filing"]["return_type"] == "990T"
    current.execute("INSERT INTO returns(filing_id,ein,tax_year,return_type,return_ts,amended_return_ind) VALUES ('Replacement',?,2020,'990T','2022-01-01','X')", (rec["selected_ein"],))
    assert proof.current_proof(rec,new,old) is None


def test_exclusion_requires_this_updates_exact_withdrawn_grant(filed_releases,tmp_path):
    import grant_review_reconfirmation as proof
    import resolve_grant_recipients as resolver
    current, prior, rec = filed_releases
    exception = dict(ein=rec["selected_ein"],reason="Shared alias",evidence_json='{"kind":"conflicting_filing_alias"}')
    rec = dict(rec,superseded_exclusion=exception,exclusion_resolution="Independent donor identifies this payment.")
    archived = dict(current.execute(f"SELECT * FROM {resolver.RESOLVED_TABLE}").fetchone())
    fields = (rec["signature_hash"], rec["selected_ein"], 1, evidence.digest(archived), json.dumps(archived))
    for conn in (prior,current):
        evidence.create_table(conn, evidence.EXCLUSIONS)
        conn.execute(f"INSERT INTO {evidence.EXCLUSIONS} VALUES (?,?,?,?)", (rec["signature_hash"],*exception.values()))
        evidence.create_table(conn, evidence.FIRST_PASS_HISTORY)
    assert reviews.install(prior,[rec],tmp_path) == 1
    prior.commit()
    current.execute(f"INSERT INTO {evidence.FIRST_PASS_HISTORY} VALUES (?,?,?,?,?)", fields)
    current.execute(f"""UPDATE {resolver.RESOLVED_TABLE} SET resolved_ein='',resolved_filing_id='',match_method='filed_recipient_hold',
        warning_flags=warning_flags||';filed_recipient_ein_hold'""")
    old = reviews.ReviewContext(prior,tmp_path)
    new = reviews.ReviewContext(current,tmp_path)
    assert proof.current_proof(rec,new,old)["selected_ein"] == rec["selected_ein"]
    current.execute(f"UPDATE {resolver.RESOLVED_TABLE} SET purpose='Different purpose'")
    assert proof.current_proof(rec,new,old) is None
    current.execute(f"UPDATE {resolver.RESOLVED_TABLE} SET purpose=NULL")
    prior.execute(f"INSERT INTO {evidence.FIRST_PASS_HISTORY} VALUES (?,?,?,?,?)", fields)
    assert proof.current_proof(rec,new,old) is None
