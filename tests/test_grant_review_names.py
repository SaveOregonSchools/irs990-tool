import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

import grant_review_names as names
from grant_history_candidates import prior_veto


def test_reverse_lookup_independence_and_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(names.shutil, "disk_usage", lambda p: SimpleNamespace(free=300*2**30))
    path = tmp_path / "links.sqlite"
    with closing(sqlite3.connect(tmp_path / "evidence.sqlite")) as db:
        db.executescript("""
            CREATE TABLE payment(id INTEGER PRIMARY KEY,filing,reported,donor);
            CREATE TABLE witness(id INTEGER PRIMARY KEY, label,ein,yr,place,donor);
        """)
        for i in range(1, 6):
            row = (i, "EXAMPLE TRUST", "121234567", 2022, "OR97301|SALEM|12 MAIN", f"31234567{i}")
            db.execute("INSERT INTO witness VALUES (?,?,?,?,?,?)", row)
            db.execute("INSERT INTO payment VALUES (?,?,?,?)", (i, f"F{i}", row[2], row[-1]))
        db.commit()
        assert names.build_index(db, path) == 5
        item = dict(label="EXAMPLETRUST", place="OR97306|SALEM|3 NEW", year=2020,
                    donors=["312345671"], filings=["F2"], excluded_ids=[3])
        with closing(names.NameIndex(db, path)) as index:
            assert [x["grant"] for x in index.search(item)["121234567"]] == [4, 5]
            item["excluded_ids"].append(4)
            assert not index.search(item)
            item["place"] = "OR97301|SALEM|12 MAIN"
            assert index.search(item)["121234567"][0]["same_site"]
        db.execute("DELETE FROM witness")
        db.commit()
        with pytest.raises(ValueError, match="Stale"):
            names.NameIndex(db, path)
        with pytest.raises(FileExistsError):
            names.build_index(db, path)


@pytest.mark.parametrize("category,reason", [("nearby", "nearby_rival"), ("other_reports", "opposing_report")])
def test_new_leads_never_remove_rival_hold(category, reason):
    facts = dict(other_reports=[], nearby=[], omitted={})
    facts[category].append({"ein": "121234567"})
    assert prior_veto({"facts": facts}) == reason
