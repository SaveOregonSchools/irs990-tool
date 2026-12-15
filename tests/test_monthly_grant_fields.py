"""Offline end-to-end grant correction tests. These databases are disposable."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3

import pytest

import monthly_grant_fields as projection
import monthly_field_rules as rules
from grant_national_guard import NATIONAL, VERSION
from grant_field_stage import FIELDS, ORGANIZATION, FOREIGN
from release_bundle import stamp, ro
from rebuild_irs990_slim_clean import build_schema
from resolve_grant_recipients import grant_sql


def payment(**kwargs):
    row = dict(id=1,filing_id="new",yr=2021,recipient_ein=None,filer_ein="810000001",
               filer_name="Donor",recipient_person_nm="Northside Museum",business_name_line1_txt=None,
               business_name_line2_txt=None,us_address_line1_txt="12 Main St",us_address_line2_txt=None,
               us_city_nm="Detroit",us_state_abbreviation_cd="MI",us_zip_cd="48201",
               purpose_of_grant_txt="Operating",ircsection_desc="PC")
    row.update(kwargs)
    return row


def test_corrected_role_requires_an_unambiguous_operating_recipient():
    g = payment()
    _, _, label, place = rules.description(g)
    claims = {"810000002":(2019,"owner")}
    def result(**changes):
        return rules.assess(dict(g, **changes), {(label,place):claims})
    assert result()["applied"] == ORGANIZATION
    assert result()["chosen"] == "810000002"
    assert not result(recipient_foundation_status="I")["chosen"]
    assert not result(yr=2015)["chosen"]
    assert not result(recipient_ein="810000001")["chosen"]
    claims["810000003"]=(2017,"other")
    assert not result()["chosen"]


def test_care_of_and_displaced_numbers_do_not_reassign_money():
    g = payment(recipient_person_nm=None,business_name_line1_txt="A College",business_name_line2_txt="ATTN Office",
                recipient_ein="810000003")
    _, _, label, place = rules.description(g)
    result = rules.assess(g, {(label,place):{"810000002":(2019,"owner")}},neighbors=["810000002"])
    assert result["reason"] == "suspected_displaced_ein" and result["chosen"] == ""
    assert result["row"]["name_routing"] == "ATTN Office" and g["recipient_ein"] == "810000003"
    assert result["row"]["recipient_ein"] is None


def test_foreign_name_alone_never_matches():
    row = payment(recipient_person_nm=None,business_name_line1_txt="Northside Museum",
                  foreign_country_cd="CA",foreign_city_nm="Toronto",foreign_address_line1_txt="12 Main St")
    _, _, label, place = rules.description(row)
    assert not rules.assess(row,{})["chosen"]
    approved = rules.assess(row,{(label,place):{"810000002":(2020,"owner")}})
    assert approved["applied"] == FOREIGN and approved["chosen"] == "810000002" and approved["hold"]


def database(path, newer):
    with closing(sqlite3.connect(path)) as c:
        build_schema(c)
        c.executescript("""
            CREATE TABLE IF NOT EXISTS canonical_by_ein_year(ein,tax_year,filing_id,return_type,PRIMARY KEY(ein,tax_year));
            CREATE TABLE grant_recipient_resolved(grant_id INTEGER PRIMARY KEY,grantor_ein,filing_id,tax_year,
                total_amount,resolved_ein,resolved_org_name,match_method,match_status,confidence);
            CREATE TABLE grant_recipient_ai_applied(grant_id INTEGER PRIMARY KEY,selected_ein);
            CREATE VIEW grant_recipient_resolved_plus_ai_v1 AS SELECT *,resolved_ein final_resolved_ein,
               resolved_org_name final_resolved_org_name,confidence final_confidence,
               match_method final_match_source,'Sample' recipient_reported_name FROM grant_recipient_resolved;
        """)
        rows = [("old","810000001","Donor"),("owner","810000002","Northside Museum")]
        if newer:
            rows += [("new","810000001","Donor")]
        for fid,ein,label in rows:
            c.execute("""INSERT INTO returns(filing_id,ein,tax_year,return_type,org_name,source_file,
                 us_address_line1,city,state,zip) VALUES (?,?,2021,'990',?,?,'12 Main St','Detroit','MI','48201')""",
                 (fid,ein,label,fid+".xml"))
            if fid=="old" and newer:
                continue
            c.execute("INSERT INTO canonical_by_ein_year(ein,tax_year,filing_id,return_type) VALUES(?,2021,?,'990')",(ein,fid))
        for i,fid in [(1,"old"),(2,"new"),(3,"new")]:
            if not newer and i>1:
                continue
            c.execute("""INSERT INTO grants(id,filing_id,filer_ein,filer_name,recipient_person_nm,business_name_line1_txt,
                        us_address_line1_txt,us_city_nm,us_state_abbreviation_cd,us_zip_cd,cash_grant_amt,ircsection_desc)
                        VALUES(?,?,'810000001','Donor',?,?,'12 Main St','Detroit','MI','48201',100,'PC')""",
                      (i,fid,"Northside Museum" if i==2 else None,"Sample" if i!=2 else None))
            c.execute("""INSERT INTO grant_recipient_resolved VALUES(?,'810000001',?,?,100,'','','none','unresolved',0)""",
                      (i,fid,None if newer and i==1 else 2021))
        c.commit()


def seed(path, main):
    db, tmp, reserve, original = projection.prepare(main, path, 0.01)
    db.executescript(f"""
        CREATE TABLE effective(id INTEGER PRIMARY KEY,filing,yr,amount,actor,requested,applied,foreign_fields,
            previous,chosen,reported,input_ein,reason,hold,old_sig,sig,{','.join(FIELDS)});
        CREATE TABLE ledger(id INTEGER PRIMARY KEY,actor,previous,chosen,reason,evidence,approved);
        INSERT INTO payment VALUES(1,'old','810000001',2021,100,'',zeroblob(20),'unlinked',NULL,'Sample',0);
    """)
    projection.finish(db,tmp,reserve,original,main,path,[1,0,100,0])


def test_private_append_replaces_amended_filing_and_preserves_original(tmp_path):
    previous, main, index, new = [tmp_path/x for x in ("old.db","main.db","prior-index.db","new-index.db")]
    database(previous,False)
    database(main,True)
    seed(index,previous)
    before = stamp(previous),stamp(index)
    with pytest.raises(ValueError):
        rules.install(previous,previous,index,tmp_path,tmp_path,0.01)
    result = rules.install(main,previous,index,tmp_path,tmp_path,0.01)
    assert result["approved"]==1
    with closing(ro(main)) as q:
        q.row_factory = sqlite3.Row
        assert q.execute("SELECT recipient_person_nm FROM grants WHERE id=2").fetchone()[0]=="Northside Museum"
        fixed=q.execute("SELECT * FROM grant_monthly_fields WHERE id=2").fetchone()
        sql, args = grant_sql(False,2,2)
        rr=rules.local_result(q.execute(sql,args).fetchone(),fixed)
        assert rr.match_status==rules.STATUS and rr.recipient_reported_name=="Northside Museum"
        assert rr.resolved_ein=="" and rr.candidate_count==0
    result=projection.advance(main,previous,index,new,tmp_path,0.01)
    assert result["totals"]==[2,1,200,100]
    with closing(ro(new)) as q:
        assert q.execute("SELECT id,recipient_ein FROM payment ORDER BY id").fetchall()==[(2,"810000002"),(3,"")]
        assert q.execute("SELECT count(*) FROM ledger").fetchone()[0]==1
    assert before==(stamp(previous),stamp(index))


def test_corrected_receipt_passes_real_incremental_resolver_and_candidate_generation(tmp_path, monkeypatch):
    import csv
    import grant_ai_assist_v1 as ai
    import rebuild_irs990_slim_clean as loader
    import stage_grant_update as stage
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED","1")
    monkeypatch.delenv("IRS_GRANT_REVIEW_DB_PATH",raising=False)
    for name in ("GRANT_WORK_DB_PATH", "GRANT_WORK_SIDECAR_ENABLED", "ORG_IDENTITY_TABLE",
                 "ORG_TOKEN_TABLE", "ORG_IDENTITY_FTS_TABLE", "SIG_TABLE", "SIG_GRANT_TABLE",
                 "CAND_TABLE", "CAND_RUN_TABLE"):
        monkeypatch.setattr(ai,name,getattr(ai,name))
    prior, first, main = (tmp_path/n for n in ("prior.db","seed.db","main.db"))
    with closing(sqlite3.connect(prior)) as d:
        loader.build_schema(d)
        d.executemany("""INSERT INTO returns(filing_id,ein,tax_year,return_type,org_name,us_address_line1,city,state,zip)
            VALUES(?,?,2021,'990',?,'12 Main St','Detroit','MI','48201')""",
            [("old","810000001","Donor"),("owner","810000002","Northside Museum")])
        d.execute("""INSERT INTO grants(id,filing_id,filer_ein,business_name_line1_txt,cash_grant_amt)
            VALUES(1,'old','810000001','An Example Recipient',100)""")
        loader.rebuild_canonical(d)
        loader.build_views_indexes(d)
        ai.create_decision_schema(d)
        d.commit()
        with closing(sqlite3.connect(first)) as target:
            d.backup(target)
    old_work, work, new_work = (tmp_path/k for k in ("old-work.db","work.db","next-work.db"))
    sqlite3.connect(old_work).close()
    bmf = tmp_path/"bmf"
    bmf.mkdir()
    archive = tmp_path/"archive"
    archive.mkdir()
    for i in range(1,5):
        with (bmf/f"eo{i}.csv").open("w",newline="") as f:
            csv.writer(f).writerow(("EIN","NAME","SORT_NAME","STREET","CITY","STATE","ZIP","STATUS"))
    def run(old,old_work,target,new_work,where,flags):
        return stage.main(["--prior-db",str(old),"--prior-work-db",str(old_work),"--db",str(target),
            "--work-db",str(new_work),"--run-dir",str(tmp_path/where),"--min-free-gib","0",
            "--bmf-dir",str(bmf),"--archive-root",str(archive),"--execute",*flags])
    assert run(prior,old_work,first,work,"bootstrap",["--bootstrap"])==0
    index=tmp_path/"index.db"
    seed(index,first)
    with closing(ro(first)) as prev, closing(sqlite3.connect(main)) as c:
        prev.backup(c)
        c.execute("""INSERT INTO returns(filing_id,ein,tax_year,return_type,org_name)
              VALUES('new','810000001',2022,'990','Donor')""")
        c.execute("""INSERT INTO grants(id,filing_id,filer_ein,recipient_person_nm,us_address_line1_txt,
            us_city_nm,us_state_abbreviation_cd,us_zip_cd,cash_grant_amt,filed_payee_source,
            filed_payee_group,filed_payee_ordinal) VALUES(2,'new','810000001','Northside Museum',
            '12 Main St','Detroit','MI','48201',100,'RecipientPersonNm','RecipientTable',1)""")
        c.execute("""INSERT INTO grants(id,filing_id,filer_ein,business_name_line1_txt,
            foreign_city_nm,foreign_country_cd,cash_grant_amt)
            VALUES(3,'new','810000001','Northside Museum','Toronto','CA',700)""")
        loader.rebuild_canonical(c)
        c.commit()
    assert rules.install(main,first,index,bmf,tmp_path,0.01)["approved"]==1
    assert run(first,work,main,new_work,"incremental",[])==0
    with closing(ro(new_work)) as c:
        assert not c.execute("SELECT 1 FROM grant_recipient_signature_grant WHERE grant_id IN (2,3)").fetchone()
        assert not c.execute("SELECT 1 FROM grant_person_recipient_member WHERE grant_id=2").fetchone()
    result=projection.advance(main,first,index,tmp_path/"next-index.db",bmf,0.01)
    assert result["totals"]==[3,1,900,100]


def test_bmf_only_and_unchanged_replay_reuse_original_fields(tmp_path):
    # Disappearance and later return of a sole BMF owner reopens and restores
    # the matching input without editing the reported person field.
    import csv
    old=tmp_path/"old.db"
    database(old,False)
    index=tmp_path/"first.db"
    seed(index,old)
    for i,active in enumerate([True, True, False, True]):
        run=tmp_path/str(i)
        run.mkdir()
        main=run/"main.db"
        if i==0:
            database(main,True)
            with closing(sqlite3.connect(main)) as c:
                c.execute("UPDATE returns SET org_name='Other legal entity' WHERE filing_id='owner'")
                c.commit()
        else:
            with closing(ro(old)) as a, closing(sqlite3.connect(main)) as b:
                a.backup(b)
        with (run/"eo1.csv").open("w",newline="") as f:
            writer=csv.writer(f)
            writer.writerow(("EIN","NAME","STREET","CITY","STATE","ZIP","STATUS","RULING"))
            if active:
                writer.writerow(("810000002","Northside Museum","12 Main St","Detroit","MI","48201","01","201010"))
        rules.install(main,old,index,run,run,0.01)
        target=run/"index.db"
        projection.advance(main,old,index,target,run,0.01)
        with closing(ro(target)) as d:
            assert d.execute("SELECT recipient_ein FROM payment WHERE id=2").fetchone()[0] == ("810000002" if active else "")
            assert d.execute("SELECT count(*) FROM payment").fetchone()[0]==2
        with closing(ro(main)) as d:
            assert d.execute("SELECT recipient_person_nm FROM grants WHERE id=2").fetchone()[0]=="Northside Museum"
        old,index=main,target


@pytest.mark.parametrize("method", [NATIONAL, "deterministic"])
def test_new_formation_evidence_rechecks_unchanged_national_link_once(tmp_path, method):
    previous, index = tmp_path / "old.db", tmp_path / "review.db"
    database(previous, False)
    with closing(sqlite3.connect(previous)) as c, c:
        c.executescript("""
            ALTER TABLE grant_recipient_resolved ADD COLUMN resolved_state TEXT DEFAULT 'MI';
            UPDATE returns SET period_end='2021-12-31' WHERE filing_id='old';
            UPDATE returns SET tax_year=2023 WHERE filing_id='owner';
            UPDATE canonical_by_ein_year SET tax_year=2023 WHERE filing_id='owner';
        """)
        c.execute("""UPDATE grant_recipient_resolved SET resolved_ein='810000002',
            match_method=?, match_status='name_exact', confidence=0.88""", (NATIONAL,))
    seed(index, previous)
    with closing(sqlite3.connect(index)) as c, c:
        c.execute("UPDATE payment SET method=?,recipient_ein='810000002',confidence=0.88", (method,))
        c.execute("UPDATE summary SET linked=1,linked_dollars=100")
    for month in (1, 2):
        directory = tmp_path / str(month)
        directory.mkdir()
        main, next_index = directory / "main.db", directory / "review.db"
        with closing(ro(previous)) as old, closing(sqlite3.connect(main)) as db, db:
            old.backup(db)
            if month == 1:
                db.execute("INSERT INTO irs990_root(filing_id,formation_yr) VALUES('owner',2023)")
        rules.install(main, previous, index, directory, directory, 0.01)
        before = stamp(previous), stamp(index), stamp(main)
        receipt = projection.advance(main, previous, index, next_index, directory, 0.01)
        assert before == (stamp(previous), stamp(index), stamp(main))
        assert receipt["totals"] == [1, 0, 100, 0]
        guard = receipt["national"]
        assert guard["version"] == VERSION
        assert guard["examined"] == guard["removed_links"] == (1 if month == 1 else 0)
        with closing(ro(next_index)) as db:
            assert db.execute("SELECT recipient_ein,method,confidence FROM payment").fetchall() == [
                ("", "national_hold_before_formation", None)]
            assert db.execute("SELECT previous,chosen FROM ledger").fetchall() == [("810000002", "")]
            assert db.execute("SELECT chosen,hold FROM effective").fetchall() == [("", 1)]
        previous, index = main, next_index


@pytest.mark.parametrize("source,expected", [
    ("national_hold", ""),
    ("ai_assisted", ""),
    ("deterministic", ""),
    ("filed_recipient_confirmed", "810000002"),
])
def test_new_resolver_hold_rejects_fallback_and_respects_documentary_review(tmp_path, source, expected):
    previous, main, index, target = [tmp_path / x for x in ("old.db", "main.db", "old-index.db", "review.db")]
    database(previous, False)
    database(main, True)
    seed(index, previous)
    with closing(sqlite3.connect(main)) as db, db:
        db.execute("""UPDATE grant_recipient_resolved SET match_status='national_hold',
            match_method='national_hold_short_name' WHERE grant_id=3""")
        db.executescript(f"""
            ALTER TABLE grant_recipient_resolved ADD COLUMN resolved_state TEXT DEFAULT 'MI';
            DROP VIEW grant_recipient_resolved_plus_ai_v1;
            CREATE VIEW grant_recipient_resolved_plus_ai_v1 AS
                SELECT *, '810000002' final_resolved_ein, 'Prior inference' final_resolved_org_name,
                    0.99 final_confidence, '{source}' final_match_source, 'Sample' recipient_reported_name
                FROM grant_recipient_resolved;
        """)
    rules.install(main, previous, index, tmp_path, tmp_path, 0.01)
    result = projection.advance(main, previous, index, target, tmp_path, 0.01)
    assert result["totals"] == ([2, 2, 200, 200] if expected else [2, 1, 200, 100])
    with closing(ro(target)) as db:
        value = db.execute("SELECT recipient_ein,method,confidence,recipient_name FROM payment WHERE id=3").fetchone()
        assert value == ((expected, source, 0.99, "Prior inference") if expected else
                         ("", "national_hold_short_name", None, "Sample"))


def test_bootstrap_checks_only_unsupervised_national_payments(tmp_path):
    from release_bundle import digest, write

    main = tmp_path / "main.db"
    target = tmp_path / "target.db"
    inputs = {name: tmp_path / (name + ".db") for name in ("review", "prior", "base", "historic")}
    database(main, False)
    with closing(sqlite3.connect(main)) as db, db:
        db.executescript("""
            INSERT INTO grants(id,filing_id,filer_ein,business_name_line1_txt,cash_grant_amt)
                VALUES(2,'old','810000001','Sample',100);
            UPDATE grants SET recipient_ein='810000003';
            INSERT INTO grant_recipient_resolved VALUES(2,'810000001','old',2021,100,'','','none','unresolved',0);
            ALTER TABLE grant_recipient_resolved ADD COLUMN resolved_state TEXT DEFAULT 'MI';
            ALTER TABLE grant_recipient_resolved ADD COLUMN recipient_reported_name TEXT DEFAULT 'Sample';
        """)
        db.execute("""UPDATE grant_recipient_resolved SET resolved_ein='810000002',match_method=?,
            match_status='name_exact',confidence=0.88""", (NATIONAL,))
    with closing(ro(main)) as src, closing(sqlite3.connect(inputs["historic"])) as dst:
        src.backup(dst)
    seed(inputs["review"], main)
    with closing(sqlite3.connect(inputs["base"])) as db, db:
        db.execute("CREATE TABLE payment(id INTEGER PRIMARY KEY,yr,amount,sig,recipient_ein)")
        db.executemany("INSERT INTO payment VALUES(?,2021,100,zeroblob(20),'810000002')", [(1,), (2,)])
    with closing(sqlite3.connect(inputs["prior"])) as db, db:
        db.execute("CREATE TABLE supervised_member(id INTEGER PRIMARY KEY,chosen)")
        db.execute("INSERT INTO supervised_member VALUES(2,'810000002')")
    write(tmp_path / "published.json", dict(
        version=projection.RULESET, digest=digest(inputs["review"]), previous_plan=digest(inputs["prior"]),
        stamps={p.name: stamp(p)[2:4] for p in inputs.values()},
        after=dict(n=2, linked_grants=2, dollars=200, linked_dollars=200)))
    result = projection.bootstrap(main, target, inputs, 0.01)
    assert result["totals"] == [2, 1, 200, 100]
    assert result["national"]["examined"] == 1
    with closing(ro(target)) as db:
        assert db.execute("SELECT id,recipient_ein,method FROM payment ORDER BY id").fetchall() == [
            (1, "", "national_hold_different_filed_ein"), (2, "810000002", "historical")]


def test_new_deterministic_short_names_require_site_support(tmp_path):
    previous, main, index, target = [tmp_path / x for x in ("old.db", "main.db", "old-index.db", "review.db")]
    database(previous, False)
    database(main, True)
    seed(index, previous)
    with closing(sqlite3.connect(main)) as db, db:
        db.executescript("""
            INSERT INTO returns(filing_id,ein,tax_year,return_type,org_name)
                VALUES('other','810000003',2021,'990','Other donor');
            INSERT INTO canonical_by_ein_year(ein,tax_year,filing_id,return_type)
                VALUES('810000003',2021,'other','990');
            UPDATE returns SET org_name='NABC' WHERE filing_id='owner';
            UPDATE grants SET business_name_line1_txt='NABC',us_address_line1_txt='10 Main St',
                us_city_nm='Albany',us_state_abbreviation_cd='NY',us_zip_cd='12207' WHERE id=3;
            INSERT INTO grants(id,filing_id,filer_ein,business_name_line1_txt,us_address_line1_txt,
                    us_city_nm,us_state_abbreviation_cd,us_zip_cd,cash_grant_amt,recipient_ein) VALUES
                (4,'new','810000001','NABC','20 Main St','Albany','NY','12207',300,NULL),
                (5,'other','810000003','NABC','10 Main Street','Albany','NY','12207',400,'810000002');
            INSERT INTO grant_recipient_resolved VALUES
                (4,'810000001','new',2021,300,'','','none','unresolved',0),
                (5,'810000003','other',2021,400,'810000002','NABC','ein_exact','resolved',1);
            ALTER TABLE grant_recipient_resolved ADD COLUMN resolved_state TEXT DEFAULT 'MI';
            DROP VIEW grant_recipient_resolved_plus_ai_v1;
            CREATE VIEW grant_recipient_resolved_plus_ai_v1 AS SELECT *, resolved_ein final_resolved_ein,
                resolved_org_name final_resolved_org_name,confidence final_confidence,
                'deterministic' final_match_source,'NABC' recipient_reported_name FROM grant_recipient_resolved;
        """)
        db.execute("""UPDATE grant_recipient_resolved SET resolved_ein='810000002',
            resolved_org_name='NABC',match_method=?,match_status='name_exact',confidence=0.88
            WHERE grant_id IN (3,4)""", (NATIONAL,))
    rules.install(main, previous, index, tmp_path, tmp_path, 0.01)
    result = projection.advance(main, previous, index, target, tmp_path, 0.01)
    assert result["national"]["examined"] == 2
    assert result["national"]["removed_dollars"] == 300
    with closing(ro(target)) as db:
        assert db.execute("SELECT id,recipient_ein,method FROM payment WHERE id IN (3,4) ORDER BY id").fetchall() == [
            (3, "810000002", NATIONAL), (4, "", "national_hold_short_name")]


def test_upgrade_keeps_supervised_choice_when_old_national_answer_becomes_as_filed(tmp_path):
    previous, main, index, target = [tmp_path / x for x in ("old.db", "main.db", "old-index.db", "review.db")]
    for path in (previous, main):
        database(path, False)
        with closing(sqlite3.connect(path)) as c, c:
            c.execute("UPDATE grants SET recipient_ein='810000003'")
            if path == previous:
                c.execute("UPDATE grant_recipient_resolved SET resolved_ein='810000002',match_method=?",
                          (NATIONAL,))
            else:
                c.execute("""UPDATE grant_recipient_resolved SET resolved_ein='',match_method='grantor_reported_ein',
                         match_status='as_filed'""")
                c.executescript("""
                    DROP VIEW grant_recipient_resolved_plus_ai_v1;
                    CREATE VIEW grant_recipient_resolved_plus_ai_v1 AS SELECT *,'' final_resolved_ein,
                        '' final_resolved_org_name,0 final_confidence,'reported_ein_review' final_match_source,
                        'Sample' recipient_reported_name FROM grant_recipient_resolved;
                """)
    seed(index, previous)
    with closing(sqlite3.connect(index)) as c, c:
        c.execute("UPDATE payment SET method='historical',recipient_ein='810000004'")
        c.execute("UPDATE summary SET linked=1,linked_dollars=100")
    rules.install(main, previous, index, tmp_path, tmp_path, 0.01)
    receipt = projection.advance(main, previous, index, target, tmp_path, .01)
    assert receipt["totals"] == [1, 1, 100, 100]
    with closing(ro(target)) as db:
        assert db.execute("SELECT recipient_ein,method FROM payment").fetchone() == ("810000004", "historical")
