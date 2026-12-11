"""Tests for the staged, dated-name review. All records are local fixtures."""
import sqlite3

import pytest

import grant_review_acceptance as gate
from grant_review_name_variants import match, variation


SITE = "OR97209|PORTLAND|123 MAIN ST STE 21"
OWNER = "321765433"
RIVAL = "421755389"


def source(root, legal="ORCHARD FILM SOCIETY", alias="ORCHARD ART HOUSE", place=SITE,
           suffix="a", inside=""):
    dbaname = f"<DoingBusinessAsName><BusinessNameLine1Txt>{alias}</BusinessNameLine1Txt></DoingBusinessAsName>" if alias else ""
    path = root / (suffix + ".xml")
    path.write_text(f"<Return><ReturnData><IRS990>{dbaname}{inside}</IRS990></ReturnData></Return>")
    return dict(name=legal, dba="", filing=suffix, place=place, path=path.name, issue="")


@pytest.mark.parametrize("left,right,expected", [
    ("BLACKFEET COMMUNNITY COLLEGE", "BLACKFEET COMMUNITY COLLEGE", "repeated_letter"),
    ("ORCHARD SCHOOL OF ARTS", "ORCHARD SCHOOL OF THE ARTS", "connecting_word"),
    ("UNIVERSITY OF LAKETOWN FOUNDAT", "UNIVERSITY OF LAKETOWN FOUNDATION", "cut_final_word"),
    ("ORCHARD GOVT RESEARCH", "ORCHARD GOVERNMENT RESEARCH", "word_expansion"),
    ("NORTH VALLEY UNIVERSITY", "NORTH VALLEY UNIVERSITY FOUNDATION", ""),
    ("SIMMONS COLLEGE OF KENT", "SIMMONS COLLEGE OF KENTUCKY", ""),
    ("ORCHARD REGIONAL HOSPITAL", "ORCHARD REGIONAL HOSPITALS", ""),
    ("ORCHARD COLLEGE CHAPTER 11", "ORCHARD COLLEGE CHAPTER 12", ""),
    ("ORCHARD COMMUNITY FOUNDATION", "ORCHARD COMMERCIAL FOUNDATION", ""),
    ("ORCHARD NORTH FOUNDATION", "ORCHARD SOUTH FOUNDATION", ""),
    ("ORCHARD SCHOOL", "ORCHARD SCHOOL OF EDUCATION", ""),
    ("ST LOUIS COMMUNITY CENTER", "SAINT LOUIS COMMUNITY CENTER", ""),
    ("FIU FOUNDATION", "FLORIDA INTERNATIONAL UNIVERSITY FOUNDATION", ""),
])
def test_whole_titles_and_fixed_roles(left, right, expected):
    assert variation(left, right) == expected


def test_alias_is_from_the_filers_body_and_both_names_must_bind(tmp_path):
    h = source(tmp_path, place=SITE.replace("STE", "NO"))
    item = dict(label="ORCHARD ART HOUSE", place=SITE)
    assert match(tmp_path, item, h)["kind"] == "filed_dba"
    assert match(tmp_path, dict(item, label="ORCHARD FILM SOCIETY DBA ORCHARD ART HOUSE"), h)
    assert not match(tmp_path, dict(item, label="ANOTHER FOUNDATION DBA ORCHARD ART HOUSE"), h)
    assert not match(tmp_path, item, dict(h, dba="A CONFLICTING ALIAS"))
    for place in ("", SITE.replace("21", "22"), SITE[:-7], SITE.replace("OR97209", "WA97209")):
        assert not match(tmp_path, item, dict(h, place=place))
    h = source(tmp_path, alias="", inside="<Other><DoingBusinessAsName>"
               "<BusinessNameLine1Txt>ORCHARD ART HOUSE</BusinessNameLine1Txt></DoingBusinessAsName></Other>")
    assert not match(tmp_path, item, h)
    h = source(tmp_path, alias="", legal="Orchard Film Society Inc DBA Orchard Art House")
    assert match(tmp_path, dict(item, label="ORCHARD FILM SOCIETY"), h)["kind"] == "legal_before_dba"
    (tmp_path / h["path"]).write_text("<!DOCTYPE return><Return/>")
    assert not match(tmp_path, item, h)


def test_only_a_dated_site_can_close_a_missing_window(tmp_path, monkeypatch):
    db = sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE returns(filing_id,ein,tax_year,source_file);
       CREATE TABLE canonical_by_ein_year(filing_id,ein,tax_year);
       CREATE TABLE profile(place,label,ein,yr,kind,ref,active);
       CREATE INDEX profile_area ON profile(substr(place,1,7),label,ein) WHERE place<>'';
       CREATE INDEX profile_site ON profile(place,ein) WHERE place<>'';""")
    h = source(tmp_path)
    for table in ["returns", "canonical_by_ein_year"]:
        db.execute(f"insert into {table}(filing_id,ein,tax_year) values(?,?,?)", ("a", OWNER, 2022))
    item = dict(label="ORCHARD ART HOUSE", place=SITE, filings=["target"], ids=[1],
                eids=[OWNER], donors=["823333499"], target_donors=["823333499"], years=[2023])
    reports = dict(verified={}, crowded=False, competing=False, unverified=[])
    record = dict(input=item, intake=dict(holds=[]), facts=dict(corroboration=dict(reports=reports)))
    packet = dict(case_id="G", candidates=[dict(id="C1", ein=OWNER)])
    vote = dict(case_id="G", choice="C1")
    monkeypatch.setattr(gate, "present", lambda *a: packet)
    monkeypatch.setattr(gate, "selective_reasons", lambda *a, **kw: [])
    monkeypatch.setattr(gate, "check_choice", lambda *a: "source_review")
    monkeypatch.setattr(gate, "_verify", lambda job: ("a", h))
    def run(second=None, holds=()):
        return gate.assess(db, db, tmp_path, record, OWNER, second, holds, case=packet, vote=vote, policy="dated")
    assert run()["needs_second"] and not run()["passed"]
    assert run()["challenge_reasons"] == ["dated_name_variant"]
    assert not run("")["passed"] and not run(RIVAL)["passed"]
    assert run(OWNER)["passed"] and run(OWNER)["periods"]["2023"]["variant_years"] == [2022]
    assert not run(OWNER, ["manual"])["passed"]
    item["years"].append(2019)
    assert "missing_filed_name_by_year" in run(OWNER)["issues"]
    item["years"].pop()
    item["target_donors"].append(OWNER)
    assert "invalid_choice" in run(OWNER)["issues"]
    item["target_donors"].pop()
    db.execute("insert into profile values(?,?,?,?,?,?,?)",
               (SITE.replace("STE", "NO"), "UNRELATED", RIVAL, 2022, "return", "b", 1))
    assert "unverified_neighbor" in run(OWNER)["issues"]
    for table in ["returns", "canonical_by_ein_year"]:
        db.execute(f"insert into {table}(filing_id,ein,tax_year) values(?,?,?)", ("b", RIVAL, 2022))
    other = source(tmp_path, legal="SECOND ORGANIZATION", suffix="b")
    monkeypatch.setattr(gate, "_verify", lambda job: (job[1], h if job[1] == "a" else other))
    for second in (None, OWNER):
        test = run(second)
        assert "shared_site_name_variant" in test["issues"]
        assert not test["needs_second"] and not test["passed"]
    item["filings"] = ["b"]
    assert "ambiguous_filing" in run(OWNER)["issues"]
    item["target_donors"] = [RIVAL]
    assert "shared_site_name_variant" in run(OWNER)["issues"]
    other = source(tmp_path, legal="SECOND ORGANIZATION", alias="", suffix="b")
    assert run(OWNER)["passed"]
    assert not gate.assess(db, db, tmp_path, record, RIVAL, RIVAL, (), policy="dated")["passed"]
    item["filings"] = ["a"]
    assert "ambiguous_filing" in run(OWNER)["issues"]
    db.close()
