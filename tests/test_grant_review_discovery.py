"""Discovery is bounded, does not read decisions and never writes a choice."""

import copy
import sqlite3

import pytest

import grant_review_discovery as search
from grant_evidence_keys import name_key


SITE = "OR97301|SALEM|120 MAIN ST"
EIN = "731645289"
OTHER = "734561892"
DONOR = "912563781"
WITNESS = "853214769"
NAME = "WILLOW VALLEY HIGH SCHOOL"


def packet(name=NAME, place=SITE, **kwargs):
    fields = dict(label=name_key(name), name=name, place=place, eids=[],
                  donors=[DONOR], target_donors=[DONOR], excluded_ids=[9, 10],
                  ids=[9], filings=["held"], years=[2018, 2025])
    return {**fields, **kwargs}


def profile(name=NAME, place=SITE, ein=EIN, year=2019, kind="return", ref="ref", active=1):
    return (place, name_key(name), ein, year, kind, ref, active)


def report(name=NAME, place=SITE, ein=EIN, year=2018, gid=1, donor=WITNESS, filing="file",
           line2=None, actual=None):
    return ((gid, place, name_key(name), ein, year),
            (gid, filing, donor, year, actual or ein, name, line2))


def database(profiles=(), reports=()):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    # No inferred, live, canonical or model fields available in this fixture.
    db.executescript("""
        CREATE TABLE profile(k INTEGER PRIMARY KEY,place,label,ein,yr,kind,ref,active);
        CREATE INDEX profile_site ON profile(place,label,ein,yr) WHERE place<>'';
        CREATE TABLE witness(id INTEGER PRIMARY KEY,place,label,ein,yr);
        CREATE INDEX witness_site ON witness(place,label,yr,ein) WHERE place<>'';
        CREATE TABLE payment(id INTEGER PRIMARY KEY,filing,donor,yr,reported,name1,name2);
    """)
    db.executemany("INSERT INTO profile VALUES(NULL,?,?,?,?,?,?,?)", profiles)
    db.executemany("INSERT INTO witness VALUES(?,?,?,?,?)", [w for w, _ in reports])
    db.executemany("INSERT INTO payment VALUES(?,?,?,?,?,?,?)", [p for _, p in reports])
    db.execute("PRAGMA query_only=ON")
    return db


def test_continuation_compression_preserves_all_words_and_source():
    item = packet("ASSOCIATION OF BDS IN SCIENCEED")
    old = copy.deepcopy(item)
    rows = [profile("ASSOCIATION OF BOARDS IN SCIENCE", SITE + " STE 410"),
            profile("ASSOCIATION OF BOARDS IN SCIENCE EDUCATION", SITE + " STE 410",
                    kind="continuation")]
    db = database(rows)
    assert search.discover(db, item) == {EIN: "discovery_profile_compressed_education_missing_unit"}
    assert not search.discover(db, packet("ASSOCIATION OF BOARDS IN SCIENCE"))
    assert item == old


def test_short_leading_code_only_with_raw_parentheses_and_exact_place():
    raw = "(071) WILLOW VALLEY HIGH SCHOOL INC"
    db = database([profile(), profile(ein=OTHER, place=SITE + " STE 1")])
    assert search.discover(db, packet(raw)) == {EIN: "discovery_profile_parenthesized_code"}
    assert not search.discover(db, packet("071 " + NAME))
    assert not search.discover(db, packet("(2023) " + NAME))
    assert not search.discover(db, packet("(071) " + NAME + " 3"))
    chapter = "WILLOW VALLEY CHAPTER"
    assert not search.discover(database([profile(chapter)]), packet("(071) " + chapter))


@pytest.mark.parametrize("target,external,reason", [
    ("SAINT LUCY CHURCH", "ST LUCY CHURCH CORP", "abbreviation"),
    ("WILLOW VALLEY HS", NAME, "abbreviation"),
    ("WILLOW JOURNALSIM INSTITUTE", "WILLOW JOURNALISM INSTITUTE", "spelling"),
    ("CATHOLIC DIOCESE OF SALEM", "THE DIOCESE OF SALEM IN OREGON", "local_diocese"),
])
def test_original_reports_introduce_leads(target, external, reason):
    db = database(reports=[report(external)])
    assert search.discover(db, packet(target)) == {EIN: "discovery_report_" + reason + "_site"}


def test_campus_text_not_treated_as_a_different_payee_or_address():
    label = "WILLOW UNIVERSITY"
    item = packet(label, SITE + " SCHOOL OF LAW SALEM CAMPUS")
    db = database(reports=[report(label), report(label + " FOUNDATION", gid=2, ein=OTHER)])
    assert search.discover(db, item) == {EIN: "discovery_report_campus_street"}
    for suffix in (" SCHOOL OF LAW CAMPUS 2", " COLLEGE OF LAW FOUNDATION CAMPUS",
                   " UNIT 8 SCHOOL OF LAW SALEM CAMPUS"):
        assert not search.discover(db, packet(label, SITE + suffix))


@pytest.mark.parametrize("left,right", [
    ("WILLOW UNIVERSITY", "WILLOW UNIVERSITY FOUNDATION"),
    ("CATHOLIC DIOCESE OF SALEM", "EPISCOPAL DIOCESE OF SALEM"),
    ("CATHOLIC DIOCESE OF SALEM", "DIOCESE OF SALEM IN TENNESSEE"),
    ("WILLOW VALLEY HS", "WILLOW VALLEY HIGH SCHOOL AND ACADEMY"),
    ("WILLOW CHAPTER 35", "WILLOW CHAPTER 36"),
    ("WILLOW CHAPTER 35", "WILLOW CHAPTER 3 5"),
])
def test_no_role_or_identifier_substitution(left, right):
    assert not search.discover(database([profile(right)], [report(right)]), packet(left))


def test_all_exclusions_are_applied_to_original_rows():
    reports = [report(gid=1, donor=DONOR), report(gid=2, filing="held"),
               report(gid=3, donor=EIN), report(gid=4, actual=OTHER),
               report(gid=5, line2="FOUNDATION"), report(gid=6, donor="000000000"),
               report(gid=7, ein=DONOR), report(gid=8, year=2014), report(gid=9), report(gid=10)]
    profiles = [profile(ref="held"), profile(active=0), profile(ein=DONOR),
                profile(ein="000000000"), profile(year=2029), profile(kind="bmf_sort_name")]
    assert not search.discover(database(profiles, reports), packet())
    db = database([profile()], [report()])
    for kwargs in ({"eids": [EIN]}, {"target_donors": [EIN]}, {"donors": []},
                   {"mismatch": True}, {"noncanonical": True}, {"excluded_ids": []},
                   {"filings": []}, {"years": []}, {"years": [2001, 2030]}):
        assert not search.discover(db, packet(**kwargs))


def test_different_units_and_building_prefixes_do_not_match():
    target = packet(place=SITE + " STE 10")
    for addr in (SITE + " STE 11", SITE + " STE 100", SITE + " ANNEX", SITE + "REET",
                 SITE.replace("SALEM", "KEIZER"), SITE.replace("120 ", "1200 ")):
        assert not search.discover(database([profile(place=addr)], [report(place=addr)]), target)
    db = database(reports=[report(), report(place=target["place"], gid=2)])
    assert search.discover(db, target) == {EIN: "discovery_report_exact_site"}


def test_indexes_caps_and_ties(monkeypatch):
    db = database([profile(), profile(ein=OTHER)], [report(gid=2), report(gid=3)])
    for sql, params, source in (
        (search._PROFILES, (SITE, SITE+"~", 3), "profile_site"),
        (search._REPORTS, (SITE, SITE+"~", 3), "witness_site"),
        (search._PAYMENT, (1,), "INTEGER PRIMARY KEY"),
    ):
        plan = [x[3] for x in db.execute("EXPLAIN QUERY PLAN " + sql, params)]
        assert len(plan) == 1 and "SEARCH" in plan[0] and source in plan[0]
    assert set(search.discover(db, packet())) == {EIN, OTHER}
    monkeypatch.setattr(search, "_LIMIT", 1)
    assert not search.discover(db, packet())
    assert not search.discover(database([profile()], [report(), report(gid=2)]), packet())
    monkeypatch.setattr(search, "_LIMIT", 2)
    monkeypatch.setattr(search, "_MAX_LEADS", 1)
    assert not search.discover(db, packet())
    monkeypatch.setattr(search, "_MAX_CHECKS", 1)
    assert not search.discover(database(reports=[report(gid=1, filing="held"), report(gid=2)]), packet())
