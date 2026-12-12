"""Source access across the historical inventory and completed IRS acquisitions."""

import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from queries import _filing_sources as sources
from queries import fraud_risk_dashboard as dashboard
from queries import nonprofit_deep_dive as deep


@pytest.fixture
def acquired(tmp_path, monkeypatch):
    batch = "2026_TEOS_XML_10A"
    oid = "202642959349302404"
    fid = oid + "_public"
    ein = "111111111"
    path = tmp_path / batch / (fid + ".xml")
    path.parent.mkdir()
    path.write_bytes(b"<Return/>")
    receipt = tmp_path / ".acquisition" / batch / "receipt.sqlite"
    receipt.parent.mkdir(parents=True)
    audit = dict(status="ok", filing_id=fid, ein=ein, return_type="990")
    with closing(sqlite3.connect(receipt)) as db:
        db.executescript("""
            CREATE TABLE metadata(name TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE files(object_id TEXT PRIMARY KEY, archive_member TEXT, xml_bytes INTEGER,
                               xml_sha256 TEXT, disposition TEXT, preflight_json TEXT);
        """)
        db.executemany(
            "INSERT INTO metadata VALUES (?,?)",
            [
                (k, json.dumps(v))
                for k, v in dict(batch=batch, completed_at="done", preflight_verified_at="now").items()
            ],
        )
        db.execute(
            "INSERT INTO files VALUES (?,?,?,?,?,?)",
            (
                oid,
                path.name,
                path.stat().st_size,
                hashlib.sha256(path.read_bytes()).hexdigest(),
                "preflight_with_caveats",
                json.dumps(audit),
            ),
        )
        db.commit()
    inv = tmp_path / "inventory.db"
    with closing(sqlite3.connect(inv)) as db:
        db.execute("""CREATE TABLE source_files(filing_id, object_id, relative_path, source_file,
                    duplicate_status, keep_source_file, quarantine_status)""")
    main = tmp_path / "main.db"
    with closing(sqlite3.connect(main)) as db:
        db.executescript("""
            CREATE TABLE returns(filing_id TEXT PRIMARY KEY, ein, return_type, source_file);
            CREATE TABLE canonical_by_ein_year(ein, tax_year, filing_id);
        """)
        db.execute("INSERT INTO returns VALUES (?,?,?,?)", (fid, ein, "990", str(path)))
        db.execute("INSERT INTO canonical_by_ein_year VALUES (?,2025,?)", (ein, fid))
        db.commit()
    monkeypatch.setenv("IRS_XML_ACQUISITION_ROOT", str(tmp_path))
    monkeypatch.setattr(sources, "SOURCE_INVENTORY_DB_PATH", inv)
    monkeypatch.setattr(deep, "connect_ro", lambda: sqlite3.connect(main.as_uri() + "?mode=ro", uri=True))
    monkeypatch.setattr(sources, "connect_ro", deep.connect_ro)
    return fid, ein, path, receipt


def test_new_sources_available_to_download_and_governance(acquired, monkeypatch):
    fid, ein, path, _ = acquired
    assert deep.filing_xml_paths({"ein": ein}) == [path]
    monkeypatch.setattr(dashboard, "_extract_governance_xml", lambda xml: {"checked": xml == path})
    result = dashboard._load_governance_xml(ein, [{"filing_id": fid, "tax_year": 2025}])
    assert result["coverage"]["loaded"] == 1 and result["records"][0]["checked"]


@pytest.mark.parametrize("problem", ["quarantine", "xml", "identity", "incomplete", "review", "unconfigured"])
def test_monthly_source_requires_matching_evidence(acquired, problem, monkeypatch):
    fid, ein, path, receipt = acquired
    if problem == "xml":
        path.write_bytes(b"<Alterd/>")
    elif problem == "quarantine":
        with closing(sqlite3.connect(sources.SOURCE_INVENTORY_DB_PATH)) as db:
            db.execute(
                "INSERT INTO source_files VALUES (?,?,?,?,?,?,?)",
                (fid, fid.split("_")[0], path.name, str(path), None, None, "quarantined"),
            )
            db.commit()
    elif problem == "unconfigured":
        monkeypatch.delenv("IRS_XML_ACQUISITION_ROOT")
    else:
        with closing(sqlite3.connect(receipt)) as db:
            db.execute(
                {
                    "identity": "UPDATE files SET preflight_json=replace(preflight_json,'111111111','222222222')",
                    "incomplete": "DELETE FROM metadata WHERE name='completed_at'",
                    "review": "UPDATE files SET disposition='review'",
                }[problem]
            )
            db.commit()
    with pytest.raises(FileNotFoundError):
        deep.filing_xml_paths({"ein": ein})
