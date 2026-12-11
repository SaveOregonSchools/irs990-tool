"""Fail-closed tests for the staging recommendation gate."""
from copy import deepcopy
import sqlite3
import pytest
import grant_review_acceptance as ar


def test_nearby_evidence_cannot_replace_an_earlier_anchor():
    claims=[dict(year=2023,donor="a"),dict(year=2023,donor="b")]
    result,problems=ar.period_summary([2022,2023],claims,{2023})
    assert result["2022"]["donors"]==["a","b"]
    assert not result["2022"]["by_year"]
    assert problems=={"missing_filed_name_by_year"}
    assert ar.period_summary([2023],claims,{2022})[1]==set()


def test_years_and_grantmakers_are_independent():
    claims=[dict(year=y,donor="a")for y in (2021,2022,2023)]
    assert not ar.period_summary([2022],claims,{2022})[1]
    assert not ar.period_summary([2010, 2022], [], {2009, 2022})[1]
    assert ar.period_summary([2010, 2022], [], {2022})[1] == {"missing_filed_name_by_year"}
    claims.append(dict(year=2022,donor="b"))
    assert ar.period_summary([2021,2023],claims,{2021,2022})[1]==set()
    assert "missing_years"in ar.period_summary([],claims,{2022})[1]
    staggered = [dict(year=2018, donor="a"), dict(year=2024, donor="b")]
    assert not ar.period_summary([2017, 2024], staggered, {2017, 2023})[1]
    assert not ar.period_summary([2017, 2021, 2024], staggered, {2017, 2021, 2023})[1]
    assert not ar.period_summary([2017], staggered, {2017})[1]


@pytest.fixture
def example(monkeypatch,tmp_path):
    db=sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE returns(filing_id,ein,tax_year,source_file);
      CREATE TABLE canonical_by_ein_year(filing_id,ein,tax_year);
      CREATE TABLE profile(place,label,ein,yr,kind,ref,active);
      CREATE INDEX profile_area ON profile(substr(place,1,7),label,ein) WHERE place<>'';
      INSERT INTO returns VALUES('a','123412341',2021,'a.xml');
      INSERT INTO canonical_by_ein_year VALUES('a','123412341',2021);""")
    e="123412341";site="TX75275|DALLAS|1 MAIN ST";label="EXAMPLE UNIVERSITY"
    it=dict(label=label,place=site,donors=["113456789"],target_donors=["113456789"],years=[2022],
            filings=["f"],ids=[1],excluded_ids=[1],eids=[e])
    claims=[dict(id=i+2,ein=e,year=2022,place=site,label=label,filing="f"+str(i),donor=d,
                 ordinal=1,sha256="ok")for i,d in enumerate(["213456789","313456789"])]
    reports=dict(crowded=False,competing=False,unverified=[],verified={e:claims})
    r=dict(input=it,intake=dict(holds=[]),facts=dict(corroboration=dict(reports=reports)))
    monkeypatch.setattr(ar,"check_choice",lambda *a:"source_review")
    monkeypatch.setattr(ar,"verify",lambda db,p,row:deepcopy(row))
    monkeypatch.setattr(ar,"_verify",lambda job:(job[1],dict(issue="",name="EXAMPLE UNIVERSITY")))
    def run(second=e,holds=()):
        return ar.assess(db,db,tmp_path,r,e,second,holds,policy="dated")
    yield run,r,claims,db
    db.close()


def test_pass_requires_both_ballots_and_clean_gates(example):
    run,r,claims,db=example
    assert run()["passed"]
    for second in ("","111111111"):
        assert not run(second=second)["passed"]
    assert not run(holds=["shared_site_related_identity"])["passed"]
    r["prior_veto"]="earlier_review"
    assert not run()["passed"]


def test_exclude_target_donor_and_payments(example):
    run,r,claims,db=example
    base=deepcopy(claims[0])
    for field,value in [("donor","113456789"),("filing","f"),("id",1),("year",2024),
                        ("place",""),("label","EXAMPLE UNIVERSITY FOUNDATION"),("donor","123412341")]:
        claims[0]=dict(base,**{field:value})
        result = run()
        assert result["passed"] and result["reports"] == [claims[1]["id"]]


def test_rival_in_same_zip_requires_full_title(example,monkeypatch):
    run,r,claims,db=example
    db.executescript("""INSERT INTO profile VALUES('TX75275|DALLAS|2 MAIN ST','EXAMPLE UNIVERSITY',
        '423456789',2022,'return','b',1);
      INSERT INTO returns VALUES('b','423456789',2022,'b.xml');
      INSERT INTO canonical_by_ein_year VALUES('b','423456789',2022);""")
    assert "local_filing_namesake" in run()["issues"]
    monkeypatch.setattr(ar,"_verify",lambda job:(job[1],dict(issue="",name="EXAMPLE UNIVERSITY"+
                (" FOUNDATION" if job[1]=="b" else ""))))
    assert run()["passed"]
    db.execute("UPDATE profile SET kind='bmf_name'")
    assert "local_registry_namesake" in run()["issues"]


def test_preflight_only_requests_decisions_that_can_change_the_result(example, monkeypatch, tmp_path):
    _, r, claims, db = example
    item = r["input"]
    e = item["eids"][0]
    item.update(name=item["label"], display_place=item["place"], mismatch=False, aliases={},
                noncanonical=False, crowded=False)
    entry = dict(bmf=[dict(name=item["name"], place=item["place"], kind="bmf_name")],
                 returns=[], reports=[], donors=0)
    r["facts"].update(candidates={e: entry}, other_reports=[], nearby=[],
                      review=dict(expanded={}, documents={}, dates=dict(candidates={e: {"hold": False}})))
    original = dict(verified=True, amount=200, xml_amount=200, grants=[dict(id=1, donor=item["donors"][0])])
    vote = dict(case_id="G1", choice="C1", reason="identity", confidence="high")
    # The blind packet is frozen separately from the private verification evidence.
    monkeypatch.setattr(ar, "present", lambda key, it, facts: dict(case_id=key,
        candidates=[dict(id="C1", ein=e, legal=it["name"], site=it["place"])]))
    packet = ar.present("G1", item, r["facts"])
    monkeypatch.setattr(ar, "check_proposal", lambda *args: {"holds": ["shared_site_first_filing"]})
    def check(**kw):
        return ar.review_selection(db, db, db, tmp_path, r, original, packet, vote, policy="dated", **kw)
    result = check()
    assert result["passed"] and not result["needs_second"]
    assert result["site_notes"] == ["shared_site_first_filing"]
    assert not check(second="")["passed"]
    assert not check(second="713456789")["passed"]
    vote["confidence"] = "medium"
    pending = check()
    assert pending["needs_second"] and not pending["passed"]
    assert check(second=e)["passed"] and not check(second="")["needs_second"]
    for hold in ("manual", "shared_site_related_identity", "foundation_status_conflict"):
        assert not check(holds=[hold])["needs_second"]
        assert not check(holds=[hold], second=e)["passed"]
    claims.clear()
    assert check()["needs_second"] and check(second=e)["passed"]
    vote["confidence"] = "high"
    assert check()["passed"] and not check()["reports"]
    r["facts"]["corroboration"]["reports"]["competing"] = True
    assert "donor_conflict" in check(second=e)["issues"]
    original["grants"][0]["donor"] = e
    with pytest.raises(ValueError, match="Unverified targets"):
        check()
    packet["candidates"][0]["legal"] = "OTHER ENTITY"
    with pytest.raises(ValueError, match="Changed primary"):
        check()


def test_corrupt_source_hash_cannot_pass(example,monkeypatch):
    run,r,claims,db=example
    monkeypatch.setattr(ar,"verify",lambda db,p,row:dict(row,sha256="changed"))
    assert "unverified_witness" in run()["issues"]
