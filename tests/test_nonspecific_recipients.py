import json
import sqlite3
from contextlib import closing

import pytest

import grant_ai_assist_v1 as ai
import grant_nonspecific_recipients as labels
import grant_resolver_updates as updates
import resolve_grant_recipients as resolver
from queries import fraud_risk_dashboard, ngo_grants_out
from test_enhanced_grant_queries import build_fixture_db, FILER_EIN, TARGET_EIN
from test_incremental_grant_matching import raw_main, clone_fixture


@pytest.mark.parametrize(("name","expected"), [
    ("See Attached", labels.ATTACHMENT), ("SEE STATEMENT 13 FOR A DETAIL LISTING", labels.ATTACHMENT),
    ("See attached list of charitable recipients", labels.ATTACHMENT), ("See schedule O", labels.ATTACHMENT),
    ("Various needy patients", labels.GROUP), ("Various 501(c)(3) organizations", labels.GROUP),
    ("ELIGIBLE PATIENTS", labels.GROUP), ("VARIOUS", labels.GROUP),
    ("See Statement A - Arts & Culture", labels.ATTACHMENT),
    ("National Multiple Sclerosis Society", ""), ("Various Small Fires Foundation", ""),
    ("University Foundation - see attached", ""), ("See Attached information for Feinstein Foundation", ""),
    ("See International", ""), ("Scholarship America", ""), ("", ""),
])
def test_complete_filed_label(name,expected):
    assert labels.reason(name) == expected


@pytest.mark.parametrize("name", [
    "NAMESCHEDULE ATTACHED", "SEE 642(c) ELECTION STATEMENT", "STATEMENT 30A",
    "STATEMENT 29A", "STATEMENT 28", "ATTACHMENT 21", "Name see attached schedule #1",
    "See 642(c) Statement", "See 642c Election Statement", "See 642(c) Supplemental Statement",
    "NAMES SCHEDULE ATTACHED", "Statement No. 1", "See E-File Attachment",
    "SEE EFILE ATTACHMENT", "SEE ELECTRONIC ATTACHMENT", "Electronically presented",
    "Attachment filed electronically", "See supplemental statement", "See Exhibit 3000",
    "See Addendum", "See addendum for add'l information", "ADDENDUM A", "Addendum attached",
])
def test_complete_document_label_in_both_core_and_review(name):
    from grant_review_intake import group_label
    assert labels.reason(name) == labels.ATTACHMENT
    assert labels.reason(name, since=labels.PREVIOUS_POLICY) == labels.ATTACHMENT
    assert group_label(name) == "attachment"


@pytest.mark.parametrize("name", [
    "EXHIBIT 3000", "Attached", "ATTACHED TRACK CLUB", "Attachment and Trauma Network",
    "Statement Arts Inc", "ELECTRONIC FRONTIER FOUNDATION", "ADDENDUM185 ORG",
    "BOISE STATE UNIVERSITY - SEE ADDENDUM FOR ADD'L INFORMATION",
    "Name Schedule Attached Foundation", "Statement 28 Boise State University",
    "See E-file Attachment - Hope Foundation", "ECO-ADDENDUM", "40 SCHOOLS", "1000 CHURCHES",
])
def test_real_payee_survives_document_detection(name):
    from grant_review_intake import group_label
    assert not labels.reason(name)
    assert not group_label(name)


def test_named_attachment_only_applies_to_the_donor_it_describes():
    name = "See attached information for Feinstein Foundation"
    assert labels.reason(name,"Feinstein Foundation Inc") == labels.ATTACHMENT
    assert labels.reason(name,"Other Donor Inc") == ""
    with closing(build_fixture_db()) as conn:
        conn.execute("UPDATE grant_recipient_resolved SET recipient_reported_name=?,recipient_reported_ein='',grantor_name=CASE grant_id WHEN 1 THEN 'FEINSTEIN FOUNDATION INC' ELSE 'Other Donor' END",(name,))
        conn.execute(f"DROP VIEW {ai.FINAL_VIEW}")
        ai._create_final_view(conn)
        assert list(map(tuple,conn.execute(f"SELECT label,donor_name,reason FROM {labels.TABLE}")))==[(name,"FEINSTEIN FOUNDATION INC",labels.ATTACHMENT)]
        assert list(labels.reviewed_ids(conn)) == [1]
        pairs = dict(conn.execute(f"SELECT grant_id, final_match_source FROM {ai.FINAL_VIEW}"))
        assert pairs[1] == labels.ATTACHMENT and pairs[2] != labels.ATTACHMENT


@pytest.mark.parametrize("label", ["See Attached", "Statement 30A"])
def test_existing_applied_and_first_pass_rows_display_only_source_supported_eins(monkeypatch, label):
    from grant_recipient_source_reviews import TABLE
    other = "362167757"
    with closing(build_fixture_db()) as c:
        c.row_factory = sqlite3.Row
        c.execute("UPDATE grant_recipient_resolved SET recipient_reported_name=?, recipient_reported_ein='',resolved_ein=? WHERE grant_id=1",(label,other))
        c.execute("UPDATE grant_recipient_resolved SET recipient_reported_name='Various Needy Patients',recipient_reported_ein='',resolved_ein=? WHERE grant_id=2",(other,))
        original = [tuple(r) for r in c.execute(f"SELECT * FROM {ai.APPLIED_TABLE} ORDER BY grant_id")]
        c.execute(f"DROP VIEW {ai.FINAL_VIEW}")
        ai._create_final_view(c)
        assert c.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0] == 0
        result = list(map(tuple,c.execute(f"SELECT final_resolved_ein,final_confidence,final_match_source FROM {ai.FINAL_VIEW} ORDER BY grant_id")))
        assert result == [("",0.0,labels.ATTACHMENT),("",0.0,labels.GROUP)]
        from build_risk_network import _enhanced_artifact_projection, _enhanced_row_artifact_problem
        projection = _enhanced_artifact_projection("v", references=True)
        evidence = c.execute(f"""SELECT {projection} FROM {ai.FINAL_VIEW} v
            JOIN {ai.RESOLVED_TABLE} base ON base.grant_id=v.grant_id
            LEFT JOIN {ai.APPLIED_TABLE} applied ON applied.grant_id=base.grant_id
            {labels.join('base')} WHERE base.grant_id=1""").fetchone()
        assert _enhanced_row_artifact_problem(evidence) == ""
        assert _enhanced_row_artifact_problem(dict(evidence, __enhanced_final_resolved_ein=other)) == "final_resolved_ein_mismatch"
        assert _enhanced_row_artifact_problem(dict(evidence, __label_reason=labels.GROUP)) == "invalid_filed_recipient_label"
        assert original == [tuple(r) for r in c.execute(f"SELECT * FROM {ai.APPLIED_TABLE} ORDER BY grant_id")]
        monkeypatch.setattr(ngo_grants_out,"connect_ro",lambda:c)
        form=dict(ein_list=FILER_EIN,use_resolved_grants="on",dedupe="false")
        headers,rows=ngo_grants_out.run(form)
        assert list(map(tuple,rows))==list(map(tuple,ngo_grants_out.export_rows(form)))
        assert all(not r[headers.index("recipient_ein")] for r in rows)
        sql,params=fraud_risk_dashboard._indexed_incoming_grant_rows_sql(c,other)
        assert list(c.execute(sql,params))==[]
        # Independent evidence can still corroborate the very EIN that the donor supplied.
        c.execute(f"UPDATE {ai.APPLIED_TABLE} SET selected_ein=? WHERE grant_id=1",(TARGET_EIN,))
        c.execute("UPDATE grant_recipient_resolved SET recipient_reported_ein=?,resolved_ein=? WHERE grant_id=1",(TARGET_EIN,TARGET_EIN))
        assert c.execute(f"SELECT final_resolved_ein FROM {ai.FINAL_VIEW} WHERE grant_id=1").fetchone()[0] == TARGET_EIN
        c.execute("UPDATE grant_recipient_resolved SET recipient_reported_ein=grantor_ein WHERE grant_id=1")
        assert not c.execute(f"SELECT final_resolved_ein FROM {ai.FINAL_VIEW} WHERE grant_id=1").fetchone()[0]
        c.execute(f"DELETE FROM {labels.TABLE} WHERE reason=?",(labels.GROUP,))
        with pytest.raises(ValueError, match="label catalog"):
            labels.verify_catalog(c)


def test_v3_upgrade_only_reopens_source_labels_and_related_identity_inputs(tmp_path,monkeypatch):
    old,new,fresh=(tmp_path/n for n in ("old.db","new.db","fresh.db"))
    raw_main(old)
    ein="362167757"
    with closing(sqlite3.connect(old)) as c:
        c.execute("""INSERT INTO returns(filing_id,ein,tax_year,return_type,org_name,dba_name,us_address_line1,city,state,zip)
                     VALUES ('alias',?,2024,'990','Filed Family Charity','See Attached','800 Main St','Salem','OR','97301')""",(ein,))
        for gid,reported,name in ((10,None,"See Attached"),(11,None,"Various Needy Patients"),(12,ein,"See Attached"),
                                  (13,"000000000","See Attached"),(14,None,"Filed Family Charity"),(15,"913432164","See Attached")):
            c.execute("""INSERT INTO grants(id,filing_id,recipient_ein,business_name_line1_txt,us_address_line1_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd,cash_grant_amt)
                         VALUES (?,'grantor',?,?,'800 Main St','Salem','OR','97301',5000)""",(gid,reported,name))
        c.commit()
    original_policy=updates.policy
    with monkeypatch.context() as previous:
        previous.setattr(labels,"reason",lambda name,donor_name="":"")
        previous.setattr(updates,"policy",lambda args,legacy_names=False,version=None:original_policy(args,legacy_names,version=version or "nonfuzzy_v3_filed_conflicts"))
        previous.setattr(resolver,"now_stamp",lambda:"original")
        resolver.main(["--db",str(old),"--full-refresh","--track-updates"])
    with closing(sqlite3.connect(old)) as c:
        assert c.execute(f"SELECT resolved_ein FROM {resolver.RESOLVED_TABLE} WHERE grant_id=10").fetchone()[0]==ein
    for target in (new,fresh):
        clone_fixture(old,target)
    monkeypatch.setattr(resolver,"now_stamp",lambda:"updated")
    resolver.main(["--db",str(new),"--update-from",str(old),"--min-free-gib","0"])
    resolver.main(["--db",str(fresh),"--full-refresh","--track-updates"])
    with closing(sqlite3.connect(new)) as c, closing(sqlite3.connect(fresh)) as full:
        fields=",".join(f for f in resolver.FIELDNAMES if f!="processed_at")
        sql=f"SELECT {fields} FROM {resolver.RESOLVED_TABLE} ORDER BY grant_id"
        assert list(c.execute(sql))==list(full.execute(sql))
        outcomes=dict(c.execute(f"SELECT grant_id,resolved_ein FROM {resolver.RESOLVED_TABLE}"))
        assert outcomes[10]==outcomes[11]==outcomes[13]=="" and outcomes[12]==outcomes[14]==ein
        assert c.execute(f"SELECT resolved_ein,match_status FROM {resolver.RESOLVED_TABLE} WHERE grant_id=15").fetchone()==("","unresolved")
        assert c.execute(f"SELECT processed_at FROM {resolver.RESOLVED_TABLE} WHERE grant_id=2").fetchone()[0]=="original"
        assert json.loads(c.execute(f"SELECT policy FROM {updates.TABLE}").fetchone()[0])[0]==labels.POLICY
    assert ai.make_identity_row(ein=ein,source="returns_dba_name",source_detail="XML",source_rank=12,
                                legal_name="Filed Family Charity",alias_name="See Attached") is None


def test_repair_of_existing_staged_view_is_idempotent_and_protects_prior(tmp_path):
    from types import SimpleNamespace
    from risk_source_identity import read_risk_source_identity
    import stage_grant_update as stage
    target, work, prior, prior_work = (tmp_path / name for name in ("staged.db","work.db","old.db","old-work.db"))
    for path in (work,prior,prior_work):
        with closing(sqlite3.connect(path)) as c:
            c.execute("CREATE TABLE fixture(id)")
    with closing(build_fixture_db()) as source, closing(sqlite3.connect(target)) as db:
        source.execute("UPDATE grant_recipient_resolved SET recipient_reported_name='See Statement',recipient_reported_ein='' WHERE grant_id=1")
        source.commit()
        source.backup(db)
    settings = SimpleNamespace(db=target,work_db=work,prior_db=prior,prior_work_db=prior_work,min_free_gib=0)
    assert stage.refresh_recipient_references(settings)
    with closing(sqlite3.connect(target)) as db:
        db.row_factory = sqlite3.Row
        revision = read_risk_source_identity(db,required=True).revision_id
        assert tuple(db.execute(f"SELECT final_resolved_ein,final_match_source FROM {ai.FINAL_VIEW} WHERE grant_id=1").fetchone()) == ("",labels.ATTACHMENT)
    assert not stage.refresh_recipient_references(settings)
    with closing(sqlite3.connect(target)) as db:
        db.row_factory = sqlite3.Row
        assert read_risk_source_identity(db,required=True).revision_id == revision
    with pytest.raises((ValueError,RuntimeError)):
        stage.refresh_recipient_references(SimpleNamespace(**dict(vars(settings),db=prior)))
    command = ["refresh-recipient-references", "--db",str(target),"--work-db",str(work),"--prior-db",str(prior),
               "--prior-work-db",str(prior_work),"--min-free-gib","0","--execute"]
    with closing(sqlite3.connect(str(work)+".grant-update-lock")) as busy:
        busy.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            stage.main(command)
    assert stage.main(command) == 0
