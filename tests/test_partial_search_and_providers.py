from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Event, Lock
import sqlite3

import pytest

import common
import query_name_index as exact
import query_substring_index as partial
from queries import _filing_sources, _risk_external, federal_lobbying as lda, people_lookup as people
from queries import ngo_ein_by_name as bulk


def test_substring_rechecks_source_and_legacy_caps(tmp_path, monkeypatch):
    path = tmp_path / "fixture.db"
    monkeypatch.setattr(common, "DB_PATH", path)
    monkeypatch.setattr(common, "GRANT_REVIEW_DB_PATH", None)
    monkeypatch.setattr(exact, "CACHE", tmp_path / "exact")
    monkeypatch.setattr(partial, "CACHE", tmp_path / "partial")
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE returns(filing_id TEXT PRIMARY KEY,ein,org_name,tax_year,state,in_care_of_name,
                                 us_address_line1,city,zip);
            CREATE INDEX care ON returns(UPPER(in_care_of_name));
            INSERT INTO returns VALUES ('a','111111111','First',2023,'OR','Ann Smith','Street','City','12345'),
                                       ('b','222222222','Second',2024,'CA',NULL,NULL,NULL,NULL);
            CREATE TABLE officers(id INTEGER PRIMARY KEY, filing_id,person_name,title_txt,avg_hours_week,
                                  comp_from_org,comp_from_related,other_compensation);
            CREATE INDEX names ON officers(UPPER(person_name));
            INSERT INTO officers VALUES (1,'b','Zoe Smith','director',0,0,0,0),
                                        (2,'a','Alan Smith','president',0,0,0,0);
            CREATE TABLE vw_contractors(id INTEGER PRIMARY KEY,filing_id,contractor_name,
                                        business_name_line1_txt,business_name_line2_txt);
            INSERT INTO vw_contractors VALUES (1,'b','Same','Same','Smith');
            CREATE TABLE grants_compat_v1(filing_id TEXT,recipient_name,cash_amount);
            CREATE INDEX payments ON grants_compat_v1(filing_id);
            INSERT INTO grants_compat_v1 VALUES ('a','Same Smith',100), ('a','Other label',101),
                                                ('b','SAME SMITH',200);
        """)
    forms = [dict(fuzzy_match="on", person_name=name) for name in
             ("sMit", "mi", "S_ith", "Zoe Sm", "Same Smith", "no such match")]
    forms += [dict(forms[0], state="OR", min_year=2023), dict(forms[0], max_rows=1)]
    before = [people.run(f) for f in forms]
    assert len(before[0][1]) == 6
    exact.build()
    assert partial.build() == partial.build()
    with closing(common.connect_ro()) as db:
        db.execute("PRAGMA query_only=ON")
        assert partial.attach(db) and partial.attach(db)
        assert partial.candidates(db, "mi") is None
        assert partial.candidates(db, "Smith")
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM substrings.metadata")
    for form, expected in zip(forms, before):
        assert people.run(form) == expected
        assert list(people.export_rows(form)) == expected[1]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO grants_compat_v1 VALUES ('b','New Smith',333)")
    with closing(common.connect_ro()) as db:
        assert not partial.attach(db)
    assert len(people.run(forms[0])[1]) == 7


def test_inventory_batch_retains_duplicate_quarantine_and_missing_rows():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE source_files(filing_id,object_id,relative_path,source_file,
                                      duplicate_status,keep_source_file,quarantine_status);
            INSERT INTO source_files VALUES ('1_public','1','b','B','exact_duplicate','a','hold'),
                                            ('1_public','1','a','A','primary_duplicate_group','a',NULL);
        """)
        records = _filing_sources.inventory_groups(db, ["1_public", "1_private", "2_public"])
        assert records["1_private"] == records["1_public"]
        assert [r[3] for r in records["1_public"]] == ["A", "B"]
        assert records["1_public"][1][-1] == "hold" and not records["2_public"]


def test_bulk_normalized_input_reuses_work_and_preserves_submitted_names():
    calls = []

    class Search:
        def candidates(self, name, *a, **kw):
            calls.append(name)
            return [("123456789", "The Company", "OR", None, 2024, "A", "", "")]

    names = ["The Company", "The  Company"]
    hits = bulk._matches(Search(), names, False, True, 5, 100, False, 0.9)
    assert calls == [names[0]] and [r[0] for r in hits] == names


def test_lda_roles_overlap_and_failures_retry(monkeypatch):
    sync = Barrier(2, timeout=5)
    calls = []
    with lda._CACHE_LOCK:
        lda._CACHE.clear()

    def fetch(endpoint, params, **kwargs):
        calls.append(endpoint)
        sync.wait()
        if endpoint == lda._REGISTRANTS_URL and len(calls) == 2:
            raise RuntimeError("rate limited")
        return [{"id": 2, "name": "Example"}]

    monkeypatch.setattr(lda, "_fetch_collection", fetch)
    form = {"organization_name": "Example"}
    with pytest.raises(RuntimeError, match="rate limited"):
        lda.run(form)
    assert [r[0] for r in lda.run(form)[1]] == ["Registrant", "Client"]
    assert len(calls) == 4
    assert len(lda.run(form)[1]) == 2 and len(calls) == 4
    with lda._CACHE_LOCK:
        lda._CACHE.clear()


def test_identical_inflight_risk_requests_share_work_and_isolate_results(monkeypatch):
    _risk_external._clear_cache()
    gate, ready = Event(), Event()
    waits = Event()
    calls = []
    lock = Lock()

    def fetch(*args):
        with lock:
            calls.append(args[0])
        ready.set()
        assert gate.wait(timeout=5)
        return {"fac": {"reports": [{"id": "A"}]}}

    from queries import _pending
    original = _pending.Future.result

    def waiting(self, *args, **kwargs):
        waits.set()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(_risk_external, "_fetch_sources", fetch)
    monkeypatch.setattr(_pending.Future, "result", waiting)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_risk_external.fetch_external_checks, "123456789", "Example")
        assert ready.wait(timeout=5)
        second = pool.submit(_risk_external.fetch_external_checks, "123456789", "Example")
        assert waits.wait(timeout=5)
        gate.set()
        a, b = first.result(), second.result()
    a["fac"]["reports"].clear()
    assert b["fac"]["reports"] == [{"id": "A"}]
    assert calls == ["123456789"]
    _risk_external._clear_cache()
