"""Synthetic public facts only. No resolutions, decisions or canonical witness flags."""
from contextlib import closing
from copy import deepcopy
import sqlite3
from types import SimpleNamespace

import pytest

from grant_evidence_keys import name_key
import grant_review_recovery as recovery


SITE = "OR97301|SALEM|777 RIVER ST STE 601"
COUNTY = "MARION COUNTY A POLITICAL SUBDIVISION OF THE STATE OF OREGON"
AGENCY = "STATE OF OREGON DEPARTMENT OF DIVISION OF WATER RESOURCES"
FUND = "INDEPENDENT CHARITABLE GIVING FUND FOR CLIENT MGMT"
FULL = FUND.removesuffix("MGMT") + "MANAGEMENT"
EIN, RIVAL, DONOR, HELD = "931234562", "931234563", "932111234", "932111235"


def packet(label=COUNTY, **changes):
    row = dict(label=label, name=label, place=SITE, ids=[50], excluded_ids=[51],
               donors=[HELD], target_donors=[DONOR], filings=["target"], eids=[],
               years=[2015, 2024], year=2015, rebuilt=True)
    return {**row, **changes}


@pytest.fixture
def stores():
    with closing(sqlite3.connect(":memory:")) as db, closing(sqlite3.connect(":memory:")) as names:
        db.executescript("""
            CREATE TABLE witness(id INTEGER PRIMARY KEY,place,label,ein,yr,donor);
            CREATE INDEX witness_site ON witness(place,label,yr,ein) WHERE place<>'';
            CREATE TABLE payment(id INTEGER PRIMARY KEY,filing,donor,yr,reported,name1,name2);
        """)
        names.execute("CREATE TABLE lookup(name TEXT,id INTEGER,PRIMARY KEY(name,id)) WITHOUT ROWID")
        yield db, SimpleNamespace(evidence=db, index=names)


def report(stores, gid, name="MARION COUNTY", *, site=SITE, ein=EIN, year=2024,
           donor=None, filing=None, second=None, reported=None):
    db, index = stores
    donor = donor or str(901234500 + gid)
    label = name_key(name)
    db.execute("INSERT INTO witness VALUES(?,?,?,?,?,?)", (gid, site, label, ein, year, donor))
    db.execute("INSERT INTO payment VALUES(?,?,?,?,?,?,?)",
               (gid, filing or f"external_{gid}", donor, year, reported or ein, name, second))
    index.index.execute("INSERT INTO lookup VALUES(?,?)", (label.replace(" ", ""), gid))


@pytest.mark.parametrize("label,first,other,why", [
    (COUNTY, "MARION COUNTY BOARD OF COUNTY COMMISSIONERS", "MARION COUNTY GOVERNMENT", "county_government"),
    (AGENCY, "OREGON DIVISION OF WATER RESOURCES", "OREGON WATER RESOURCES", "state_agency"),
    (FUND, FULL, FULL[:-6], "expanded_word"),
])
def test_fully_masked_indexed_recovery_and_private_proof(stores, label, first, other, why):
    db, names = stores
    report(stores, 1, first)
    report(stores, 2, other)
    report(stores, 50, first, ein=RIVAL)
    for con in (db, names.index):
        con.execute("PRAGMA query_only=ON")
    case = packet(label)
    old = deepcopy(case)
    proof = {}
    result = recovery.discover(db, case, names, proof=proof)
    assert result == {EIN: "reported_site_" + why}
    assert recovery.discover(db, case, names) == result
    assert proof == {EIN: [dict(id=n, donor=str(901234500+n), year=2024,
                                filing=f"external_{n}", label=text)
                           for n, text in enumerate((first, other), 1)]}
    assert case == old
    for con, query, args in [(names.index, recovery._BY_NAME, ("EXAMPLE", 5)),
                             (db, recovery._BY_SITE, (SITE, "A", "A~", 5)),
                             (db, recovery._REPORT, (2,))]:
        assert all("SEARCH" in r[-1] for r in con.execute("EXPLAIN QUERY PLAN " + query, args))


@pytest.mark.parametrize("kwargs", [
    {"year": 2019}, {"donor": DONOR}, {"donor": HELD}, {"donor": EIN},
    {"donor": "901234501"}, {"filing": "target"}, {"filing": "external_1"},
    {"site": SITE.replace("601", "602")}, {"site": SITE.removesuffix(" STE 601")},
    {"reported": RIVAL}, {"second": "SPECIAL FOUNDATION"},
])
def test_two_distinct_eligible_external_sources_are_required(stores, kwargs):
    report(stores, 1)
    report(stores, 2, **kwargs)
    proof = {}
    assert recovery.discover(stores[0], packet(), stores[1], proof=proof) == {}
    assert not proof


@pytest.mark.parametrize("changes", [
    {"ids": [1]}, {"excluded_ids": [2]}, {"target_donors": []}, {"years": []},
    {"donors": ["000000000"]}, {"filings": []}, {"noncanonical": True}, {"mismatch": True},
    {"quarantined_count": 1}, {"eids": [EIN]}, {"name": "Another Payee"},
    {"target_donors": [EIN]}, {"donors": [EIN]},
])
def test_no_repeated_or_unprotected_candidates(stores, changes):
    report(stores, 1)
    report(stores, 2)
    assert not recovery.discover(stores[0], packet(**changes), stores[1])


def test_existing_or_new_conflict_is_not_silently_removed(stores):
    report(stores, 1)
    report(stores, 2)
    report(stores, 3, "MARION COUNTY GOVERNMENT", ein=RIVAL)
    for existing in ([], [RIVAL]):
        proof = {}
        assert not recovery.discover(stores[0], packet(eids=existing), stores[1], proof=proof)
        assert proof == {}


@pytest.mark.parametrize("label,other", [
    (COUNTY, "MARION COUNTY SUBSTANCE ABUSE COALITION"),
    (COUNTY.replace("OREGON", "OHIO"), "MARION COUNTY"),
    (AGENCY, "OREGON WATER RESOURCES FOUNDATION"),
    (AGENCY.replace("OREGON", "OHIO"), "OHIO WATER RESOURCES"),
    (AGENCY + " FOUNDATION", "OREGON WATER RESOURCES FOUNDATION"),
    (FUND, FULL + " FISCAL SPONSOR"), (FUND, FULL[:-5]),
    (FUND + " CHAPTER 14", FULL + " CHAPTER 15"),
])
def test_other_roles_geographies_chapters_and_truncations_alone_do_not_qualify(stores, label, other):
    for gid in (1, 2):
        report(stores, gid, other)
    assert not recovery.discover(stores[0], packet(label), stores[1])


def test_refuse_partial_search_or_wrong_index(stores, monkeypatch):
    db, names = stores
    for gid in (1, 2, 3):
        report(stores, gid)
    monkeypatch.setattr(recovery, "_LIMIT", 2)
    assert not recovery.discover(db, packet(), names)
    assert not recovery.discover(db, packet(), None)
    with pytest.raises(ValueError, match="different evidence"):
        recovery.discover(db, packet(), SimpleNamespace(evidence=None))
