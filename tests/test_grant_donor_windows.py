from copy import deepcopy
import sqlite3

import pytest
import grant_review_years as yr

EIN = "521234567"
DONOR = "121234567"
OTHER = "131234567"
GRANTOR = "141234567"
SITE = "MD21205|BALTIMORE|733 N BROADWAY STE 117"
LABEL = "PUBLIC UNIVERSITY FOUNDATION"


@pytest.fixture
def source(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE witness(id INTEGER PRIMARY KEY,ein,donor,label,yr,place,canonical);
        CREATE INDEX witness_site ON witness(place,label,yr,ein) WHERE place<>'';
        CREATE TABLE payment(id INTEGER PRIMARY KEY,filing,donor,yr,reported,name1,name2);
    """)
    def add(i, donor=DONOR, owner=EIN, year=2021, label=LABEL, canonical=1, filing=None):
        db.execute("INSERT INTO witness VALUES(?,?,?,?,?,?,?)", (i,owner,donor,label,year,SITE,canonical))
        db.execute("INSERT INTO payment VALUES(?,?,?,?,?,?,?)",
                   (i,filing or str(i),donor,year,owner,label,None))
    item = dict(place=SITE,label=LABEL,ids=[51],excluded_ids=[52],filings=["target"],years=[2018,2021,2024],
                target_donors=[GRANTOR],donors=[GRANTOR],noncanonical=False,mismatch=False,eids=[EIN])
    ctx = dict(reports=dict(verified={EIN:[]},attempts=0,crowded=False,competing=False,unverified=[]),
               filings={},period_gaps={EIN:[2021]},conflicts={})
    row = dict(input=item,facts=dict(corroboration=ctx))
    monkeypatch.setattr(yr,"_verify_claim",lambda db,root,w,check_empty: dict(w))
    yield db,add,row
    db.close()


def test_dated_gap_preserves_record_and_exclusions(source,tmp_path):
    db,add,r = source
    add(1);add(2);add(3,OTHER,year=2020);add(4,GRANTOR);add(5,EIN)
    add(6,canonical=0);add(7,filing="target");add(8,year=2015);add(51);add(52)
    saved=deepcopy(r)
    ctx,a=yr.refresh(db,None,tmp_path,r)
    assert saved==r and a["closed_gaps"]=={EIN:[2021]} and not ctx["period_gaps"]
    assert sorted(a["added"])==[1,2,3]
    r["facts"]["corroboration"]=ctx
    assert yr.donor_windows(r,EIN)=={2018:set(),2021:{DONOR,OTHER},2024:set()}
    assert not yr.refresh(db,None,tmp_path,r)[1]["added"]


def test_rival_is_a_hold_even_if_not_offered(source,tmp_path):
    db,add,r=source
    add(1);add(2,owner=OTHER)
    ctx,a=yr.refresh(db,None,tmp_path,r)
    assert ctx["reports"]["competing"] and ctx["period_gaps"] and not a["closed_gaps"]


def test_failed_verification_cannot_close_gap(source,tmp_path,monkeypatch):
    db,add,r=source
    add(1);add(2)
    monkeypatch.setattr(yr,"_verify_claim",lambda db,root,w,check_empty: None if w["id"]==1 else w)
    ctx,a=yr.refresh(db,None,tmp_path,r)
    assert a["failures"]==[1] and ctx["reports"]["unverified"]==[EIN] and ctx["period_gaps"]


def test_truncation_does_not_close_a_gap_or_enter_strict_count(source,tmp_path):
    db,add,r=source
    r["input"]["label"]="PUBLIC UNIVERSITY FOUNDAT"
    add(1);add(2,label="PUBLIC UNIVERSITY FOUNDAT TRUST")
    ctx,a=yr.refresh(db,None,tmp_path,r)
    assert a["added"]==[1] and ctx["period_gaps"] and not a["closed_gaps"]
    r["facts"]["corroboration"]=ctx
    assert not any(yr.donor_windows(r,EIN).values())


def test_unique_filing_contact_without_donors(source,monkeypatch):
    _,_,r=source
    monkeypatch.setattr(yr,"check_choice",lambda r,e:"source_review")
    monkeypatch.setattr(yr,"follow_up",lambda rows,votes:["a"])
    ctx=r["facts"]["corroboration"]
    ctx["reports"]["verified"]={}
    ctx["period_gaps"]={}
    ctx["filings"]={EIN:[dict(kind="contact_site",year=2021)]}
    r["facts"]["candidates"]={EIN:dict(returns=[],bmf=[dict(place=SITE,kind="bmf_name",status="01")])}
    assert yr.selective_referrals({"a":r},{})==["a"]
    r["facts"]["candidates"][EIN]["bmf"][0]["status"]="02"
    assert not yr.selective_referrals({"a":r},{})
    r["facts"]["candidates"][EIN]["returns"]=[dict(place=SITE,kind="returns_org_name",year=2021)]
    assert yr.selective_referrals({"a":r},{})==["a"]
    r["input"]["eids"].append(OTHER)
    ctx["filings"][OTHER]=ctx["filings"][EIN]
    r["facts"]["candidates"][OTHER]=r["facts"]["candidates"][EIN]
    assert not yr.selective_referrals({"a":r},{})


def test_abstention_rechecks_independent_donors(source,tmp_path,monkeypatch):
    db,add,r=source
    add(1);add(2)
    monkeypatch.setattr(yr,"check_choice",lambda r,e:"source_review")
    monkeypatch.setattr(yr,"follow_up",lambda rows,votes:["a"])
    r["facts"]["corroboration"]=yr.refresh(db,None,tmp_path,r)[0]
    assert not yr.selective_referrals({"a":r},{})
    r["facts"]["corroboration"]["filings"]={EIN:[dict(kind="contact_site",year=2021)]}
    assert yr.selective_referrals({"a":r},{})==["a"]
    r["facts"]["corroboration"]["filings"]={}
    add(3,OTHER)
    r["facts"]["corroboration"]=yr.refresh(db,None,tmp_path,r)[0]
    assert yr.selective_referrals({"a":r},{})==["a"]
    r["facts"]["corroboration"]["reports"]["unverified"]=[EIN]
    assert not yr.selective_referrals({"a":r},{})
