"""Indexed reviewer searches run with tiny public-source fixtures only."""
import sqlite3
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace

import pytest

from grant_evidence_index import INDEXES, SCHEMA
import grant_review_lookups as search

LABEL = "GLENWOOD HS"
FULL = "GLENWOOD HIGH SCHOOL"
HERE = "OR97301|SALEM|14 MAIN ST"
THERE = "OR97303|SALEM|88 RIVER ST"
OWNER = "931234560"
RIVAL = "931234561"
DONOR = "941234567"
TARGET = "951234567"
OTHER = "961234567"


@pytest.fixture
def dbs():
    with closing(sqlite3.connect(":memory:")) as db, closing(sqlite3.connect(":memory:")) as index:
        db.executescript(SCHEMA + """
            CREATE TABLE payment(id INTEGER PRIMARY KEY,donor,filing,yr,reported,name1,name2);
        """)
        for key, ddl in INDEXES.items():
            db.execute(f"CREATE INDEX {key} ON {ddl}")
        index.execute("CREATE TABLE lookup(name TEXT,id INTEGER,PRIMARY KEY(name,id)) WITHOUT ROWID")
        item = dict(label=LABEL, place=HERE, ids=[1], excluded_ids=[2], donors=[DONOR],
                    target_donors=[TARGET], filings=["target"], years=[2015, 2024],
                    year=2015, eids=[OWNER], mismatch=False)
        yield db, SimpleNamespace(evidence=db, index=index), item


def profile(db, label=LABEL, ein=OWNER, site=HERE, yr=2024, source="return", ref="F1", active=1):
    db.execute("INSERT INTO profile(place,label,ein,yr,kind,ref,active) VALUES (?,?,?,?,?,?,?)",
               (site, label, ein, yr, source, ref, active))


def witness(db, names, gid, *, label=LABEL, site=HERE, ein=OWNER, donor=OTHER,
            filing=None, year=2024, lines=None):
    names.index.execute("INSERT INTO lookup VALUES (?,?)", (label.replace(" ", ""), gid))
    db.execute("INSERT INTO witness VALUES (?,?,?,?,?,?,0)", (gid, site, label, ein, year, donor))
    db.execute("INSERT INTO payment VALUES (?,?,?,?,?,?,?)",
               (gid, donor, filing or f"W{gid}", year, ein, *(lines or (label, None))))


def test_readonly_lookup_in_sealed_indexes_and_query_plans(dbs):
    db, names, item = dbs
    profile(db)
    witness(db, names, 60)
    original = deepcopy(item)
    for con in (db, names.index):
        con.execute("PRAGMA query_only=ON")
    for action in search.ACTIONS:
        assert search.lookup(db, item, action, names)
    assert original == item
    for query, args in ((search._LOCAL, (HERE[:7], LABEL, LABEL+"~", 2)),
                        (search._BUILDING, (HERE, HERE+"~", 2)),
                        (search._BY_NAME, (LABEL.replace(" ", ""), 2)),
                        (search._BY_SITE, (HERE, LABEL, 2)), (search._PAYMENT, (60,))):
        con = names.index if query == search._BY_NAME else db
        plan = list(con.execute("EXPLAIN QUERY PLAN " + query, args))
        assert plan and all("SEARCH" in row[-1] for row in plan), plan
    with pytest.raises(ValueError, match="Unsupported"):
        search.lookup(db, item, "name; DELETE FROM profile", names)
    names.evidence = None
    with pytest.raises(ValueError, match="Unpaired"):
        search.lookup(db, item, "reports", names)


def test_reports_verify_both_original_lines_and_exclude_all_target_sources(dbs):
    db, names, item = dbs
    witness(db, names, 1)
    witness(db, names, 2)
    witness(db, names, 3, donor=DONOR)
    witness(db, names, 4, donor=TARGET)
    witness(db, names, 5, ein=TARGET)
    witness(db, names, 6, filing="target")
    witness(db, names, 7, donor=OWNER)
    witness(db, names, 8, site="WA97301|SALEM|14 MAIN ST")
    witness(db, names, 9, lines=(LABEL, "FOUNDATION"))
    witness(db, names, 10, year=2005)
    witness(db, names, 11)
    witness(db, names, 12)
    witness(db, names, 13, ein="000000000")
    db.execute("UPDATE payment SET reported=? WHERE id=11", (RIVAL,))
    db.execute("UPDATE payment SET donor=? WHERE id=12", (TARGET,))
    assert search.lookup(db, item, "reports", names) == []
    # An independent report is a statement of fact even if a prior resolver
    # declined it. Use both raw name lines, never a match decision or its flags.
    witness(db, names, 14, lines=("GLENWOOD", "HS"), site=THERE)
    witness(db, names, 15, site=THERE, year=2023)
    assert search.lookup(db, item, "reports", names) == [
        dict(ein=OWNER, name=LABEL, site=THERE, year=2024, filing="W14", source="report")
    ]


def test_reverse_reports_recover_old_names_and_other_postcodes(dbs):
    db, names, item = dbs
    witness(db, names, 17, site=THERE, ein=RIVAL)
    profile(db, LABEL, RIVAL, THERE, 2022, ref="F2")
    profile(db, "OLD GLENWOOD SECONDARY SCHOOL", RIVAL, THERE, 2014, ref="F3")
    profile(db, "AN UNRELATED TRUSTEE", RIVAL, THERE, None, "bmf_sort_name", "private")
    assert search.lookup(db, item, "name", None) == []
    assert search.lookup(db, item, "name", names) == [
        dict(ein=RIVAL, name=LABEL, site=THERE, year=2022, source="return", filing="F2")
    ]
    assert {r["year"] for r in search.lookup(db, item, "history", names)} == {2014, 2022}


def test_variant_discovers_new_identity_and_leaves_chapter_and_role_intact(dbs):
    db, names, item = dbs
    profile(db, FULL, RIVAL, HERE, None, "bmf_name", "not-a-filing")
    profile(db, FULL + " FOUNDATION", ref="other")
    profile(db, FULL + " CHAPTER 7", ref="chapter")
    witness(db, names, 20, label=FULL, ein=RIVAL)
    assert not search.lookup(db, item, "name", names)
    facts = search.lookup(db, item, "variant", names)
    assert facts == [dict(ein=RIVAL, name=FULL, site=HERE, source="bmf_name", year=None),
                     dict(ein=RIVAL, name=FULL, site=HERE, source="report", year=2024, filing="W20")]


def test_address_keeps_competing_owners_but_excludes_donor_and_different_unit(dbs):
    db, names, item = dbs
    item["place"] = HERE + " STE 4"
    profile(db, ref="target")
    profile(db, ein=TARGET, ref="F2")
    profile(db, ein=DONOR, ref="F3")
    profile(db, site=HERE + " STE 14", ref="F4")
    profile(db, site=HERE + "1", ref="F5")
    profile(db, ref="F6", active=0)
    profile(db, ein="000000000", ref="F7")
    profile(db, ref="F8", source="ai_assisted")
    profile(db, ref="F9", source="continuation")
    profile(db, ref="F9")
    profile(db, ein=RIVAL, source="bmf_sort_name", yr=None, ref="registry")
    rows = search.lookup(db, item, "address", names)
    assert {(r["ein"], r["source"]) for r in rows} == {(OWNER, "continuation"), (RIVAL, "bmf_sort_name")}
    assert len(rows) == 2


def test_no_partial_winner_broad_bucket_or_input_without_exclusions(dbs, monkeypatch):
    db, names, item = dbs
    for i in range(8):
        profile(db, ein=str(931234570+i), ref=f"L{i}")
    assert len(search.lookup(db, item, "name", names)) == 8
    profile(db, ein=RIVAL)
    assert not search.lookup(db, item, "name", names)
    for key in ("donors", "target_donors", "filings", "excluded_ids", "ids", "years"):
        assert not search.lookup(db, {**item, key: []}, "address", names)
    monkeypatch.setattr(search, "_BUCKET", 1)
    witness(db, names, 30)
    witness(db, names, 31)
    assert not search.lookup(db, item, "reports", names)
    assert not search.lookup(db, item, "variant", names)


@pytest.mark.parametrize("label", ["SEE ATTACHMENT", "GLENWOOD 123456789", "CHURCH", "X'; DROP TABLE profile"])
def test_unsafe_input_is_not_searched(dbs, label):
    db, names, item = dbs
    item["label"] = label
    profile(db, label)
    assert not search.lookup(db, item, "name", names)
