"""Disposable profile indexes only. No live filings, databases or model calls."""

import copy
import sqlite3

import pytest

import grant_review_retrieval as retrieval

SITE = "OR97301|SALEM|123 OAK ST"
EIN = "413581739"
LEGAL = "VALLEY COMMUNITY DEVELOPMENT PROJECTS"


def packet(label="VALLEY COMMUNITY DEVELPMNTPROJECTS", place=SITE):
    return dict(label=label, place=place, eids=[], donors=["451670892"], target_donors=["451670892"],
                filings=["held"], mismatch=False)


def database(*rows):
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE profile(k INTEGER PRIMARY KEY, place TEXT, label TEXT, ein TEXT,
                             yr INTEGER, kind TEXT, ref TEXT, active INTEGER);
        CREATE INDEX profile_site ON profile(place,label,ein,yr) WHERE place<>'';
        CREATE INDEX profile_area ON profile(substr(place,1,7),label,ein) WHERE place<>'';
    """)
    db.executemany("""INSERT INTO profile(place,label,ein,yr,kind,ref,active)
                      VALUES(?,?,?,2024,?,?,?)""", rows)
    db.execute("PRAGMA query_only=ON")
    return db


def row(name=LEGAL, addr=SITE, ein=EIN, kind="bmf_name", ref="reg", active=1):
    return (addr, name, ein, kind, ref, active)


def test_compression_and_missing_unit_are_review_leads_only():
    item = packet()
    old = copy.deepcopy(item)
    db = database(row(addr=SITE+" STE 401"), row(addr=SITE+" STE 401", kind="continuation", ref="file"))
    assert retrieval.expand(None, db, item) == {EIN: "compressed_missing_unit"}
    assert item == old
    item["eids"] = [EIN]
    assert not retrieval.expand(None, db, item)


@pytest.mark.parametrize("reported,official,reason", [
    ("VALLEYCOMMUNITY FUND", "VALLEY COMMUNITY FUND", "spacing"),
    ("VALLEY CMTYFOUNDATN", "VALLEY COMMUNITY FOUNDATION", "compressed"),
    ("VALLEY OR CMTYPARTNERSHP", "VALLEY OREGON COMMUNITY PARTNERSHIPS", "state_abbreviation"),
    ("VALLEY TRUST HISTORIC PRESERVATN PROJECT", "VALLEY TRUST FOR HISTORIC PRESERVATION PROJECT", "omitted_for"),
    ("VALLEY RESOURCE INSTITUTE", "VALLEY RESOURCES INSTITUTE", "spelling"),
    ("WATERHSED PROJECT", "WATERSHED PROJECT", "spelling"),
    ("WATERSHID PROJECT", "WATERSHED PROJECT", "spelling"),
    ("WATERSHED INST", "WATERSHED INSTITUTE", "abbreviation"),
])
def test_bounded_variants(reported, official, reason):
    assert retrieval.expand(None, database(row(official)), packet(reported)) == {EIN: reason+"_site"}


@pytest.mark.parametrize("reported,official", [
    ("VALLEY UNIVERSITY", "VALLEY UNIVERSITY FOUNDATION"),
    ("VALLEY FOUNDATION", "VALLEY FUND"),
    ("VALLEY UNIVERSITY NORTH", "VALLEY UNIVERSITY SOUTH"),
    ("VALLEY CHAPTER 18", "VALLEY CHAPTER 19"),
    ("VALLEY CHAPTER 18", "VALLEY CHAPTER 1 8"),
    ("VALLEY WA COUNCIL", "VALLEY OREGON COUNCIL"),
    ("VALLEY TRUSTEES ASSOCIATION", "VALLEY TRUST ASSOCIATION"),
    ("VALLEY EASTERN SCHOOL", "VALLEY WESTERN SCHOOL"),
    ("VALLEY ARTS ASSOCIATION", "VALLEY CRAFTS ASSOCIATION"),
    ("VALLEY COMMUNITY", "VALLEY COMMUNITY DEVELOPMENT PROJECTS"),
])
def test_role_geography_and_substitution(reported, official):
    assert not retrieval.expand(None, database(row(official)), packet(reported))


def test_reject_conflicting_unit_city_alias_inactive_exclusions_and_partial_header():
    item = packet(place=SITE+" STE 401")
    db = database(row(addr=SITE+" STE 402"), row(addr=SITE.replace("SALEM", "KEIZER")),
                  row(addr=SITE+" ANNEX"), row(ein="451670892"), row(ref="held"), row(active=0),
                  row(ein="000000000"), row(kind="bmf_sort_name"), row(kind="returns_dba_name"),
                  row(kind="return", ref="file"), row(LEGAL+" FOUNDATION", kind="continuation", ref="file"))
    assert not retrieval.expand(None, db, item)
    assert retrieval.expand(None, database(row()), item) == {EIN: "compressed_missing_unit"}
    assert not retrieval.expand(None, database(row()), {**item, "mismatch": True})


def test_lookup_is_indexed_bounded_and_does_not_choose_a_tie(monkeypatch):
    db = database(row("AAA"), row("BBB"), row(), row(ein="534789653"))
    for sql, args, index in (
        (retrieval._BUILDING, (SITE, SITE+"~", 3), "profile_site"),
        (retrieval._AREA, ("OR97301", "VALLE", "VALLE~", 3), "profile_area"),
    ):
        plans = [r[3] for r in db.execute("EXPLAIN QUERY PLAN "+sql, args)]
        assert len(plans) == 1 and "SEARCH" in plans[0] and index in plans[0]
    monkeypatch.setattr(retrieval, "_LIMIT", 2)
    assert list(retrieval.expand(None, db, packet())) == [EIN, "534789653"]
    monkeypatch.setattr(retrieval, "_LIMIT", 1)
    assert not retrieval.expand(None, db, packet())
