import io
import sqlite3
from contextlib import closing

import pytest

import check_irs_filing_index as discovery


HEADER = b"OBJECT_ID,XML_BATCH_ID,RETURN_TYPE,EIN\n"
IDS = [f"2026{n:014d}" for n in range(8)]


def csv_bytes(indices):
    return HEADER + b"".join(f"{IDS[n]},2026_TEOS_XML_01A,{'990T' if n == 5 else '990'},123456789\n".encode() for n in indices)


def setup_files(root):
    main, inventory = root / "published.db", root / "inventory.db"
    with closing(sqlite3.connect(main)) as c:
        c.execute("CREATE TABLE returns(filing_id TEXT PRIMARY KEY,ein TEXT,return_type TEXT)")
        c.executemany("INSERT INTO returns VALUES(?,?,'990')", [(IDS[0]+"_PuBliC","123456789"),(IDS[4],"987654321")])
        c.commit()
    with closing(sqlite3.connect(inventory)) as c:
        c.execute("CREATE TABLE source_files(object_id TEXT)")
        c.executemany("INSERT INTO source_files VALUES(?)", [(IDS[1],),(IDS[2],)])
        c.commit()
    root_xml = root / "xml"
    root_xml.mkdir()
    (root_xml / (IDS[2] + "_public.xml")).touch()
    (root_xml / (IDS[3] + ".xml")).touch()
    (root_xml / (IDS[3] + "_private.xml")).touch()
    index = root / "index.csv"
    index.write_bytes(csv_bytes(range(7)))
    return main, index, inventory, root_xml


def test_observed_coverage_retries_and_failed_index_preserve_prior_members(tmp_path):
    db, index, inv, root = setup_files(tmp_path)
    ledger = tmp_path / "discovery.db"
    def run():
        return discovery.check(db, index, ledger, 2026, inventory=inv, root=root, min_free_gib=0)
    result = run()
    assert result["supported_objects"] == {"loaded":1,"inventory_record_only":1,"extracted_on_disk":1,
        "multiple_local_copies_review":1,"loaded_metadata_conflict":1,"unlocated":1}
    assert result["batches"]["2026_TEOS_XML_01A"]["outside_supported_forms"] == 1
    assert result["archive_downloads"] == 0
    assert run()["change"] == {"previous_sha256":result["sha256"],"added":0,"removed":0,"changed":0}
    index.write_bytes(csv_bytes([0,1,4,5,7]))
    assert run()["change"] == {"previous_sha256":result["sha256"],"added":1,"removed":3,"changed":0}
    index.write_bytes(csv_bytes([6])+b"broken,entry\n")
    with pytest.raises(ValueError, match="Incomplete annual index"):
        run()
    with closing(sqlite3.connect(ledger)) as conn:
        assert conn.execute("SELECT count(*) FROM checks").fetchone() == (3,)
        assert conn.execute("SELECT count(*) FROM members").fetchone() == (5,)
        assert conn.execute("SELECT count(*) FROM attempts WHERE status='failed'").fetchone() == (1,)
        changes = dict(conn.execute("SELECT change_kind,count(*) FROM member_changes GROUP BY change_kind"))
        assert changes == {"added":1,"removed":3}
    with pytest.raises(ValueError, match="separate"):
        discovery.check(db,index,db,2026,min_free_gib=0)
    with pytest.raises(ValueError, match="not an IRS filing discovery ledger"):
        discovery.check(db,index,inv,2026,min_free_gib=0)


class Response(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = {"ETag":'"release"', "Content-Length":str(len(data))}


def test_separate_staging_tree_and_overlapping_roots(tmp_path):
    db, index, inv, root = setup_files(tmp_path)
    stage = tmp_path / "staging"
    nested = stage / "july"
    nested.mkdir(parents=True)
    (nested / (IDS[6] + "_public.xml")).touch()
    (stage / (IDS[2] + ".xml")).touch()
    result = discovery.check(db, index, tmp_path / "ledger", 2026, inventory=inv,
                             root=root, extra_roots=[stage, nested, root], min_free_gib=0)
    assert result["supported_objects"].get("unlocated", 0) == 0
    assert result["supported_objects"]["extracted_on_disk"] == 1
    assert result["supported_objects"]["multiple_local_copies_review"] == 2
    assert set(result["scanned_extracted_roots"]) == {str(root.resolve()), str(stage.resolve())}


def test_provider_changes_read_only_the_new_index_and_existing_size_stays_local(tmp_path, monkeypatch):
    db, index, _, _ = setup_files(tmp_path)
    ledger = tmp_path / "discovery.db"
    body = index.read_bytes()
    calls = []
    def request(url, method, headers=None):
        assert url.endswith("/xml/2026/index_2026.csv")
        calls.append(method)
        return Response(body)
    monkeypatch.setattr(discovery, "request_index", request)
    def run():
        return discovery.check(db,index,ledger,2026,remote=True,min_free_gib=0)
    result = run()
    assert result["index_status"] == "local_index_remote_equivalence_unverified" and calls == ["HEAD"]
    body = csv_bytes(range(8))
    result = run()
    assert result["index_bytes"] == len(body) and calls[-2:] == ["HEAD","GET"]
    result = run()
    assert result["index_status"] == "recorded_provider_index" and calls.count("GET") == 1
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("SELECT count(*) FROM returns").fetchone() == (2,)
