import io
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import monthly_historical_indexes as historic
from release_bundle import digest


def test_stable_old_indexes_need_only_headers_and_ambiguous_same_length_is_held(tmp_path, monkeypatch):
    local = tmp_path / "index_2025.csv"
    local.write_bytes(b"retained large CSV")
    ledger = tmp_path / "index.sqlite"
    with closing(sqlite3.connect(ledger)) as db:
        db.execute("CREATE TABLE assets(source)")
    url = "https://apps.irs.gov/pub/epostcard/990/xml/2025/index_2025.csv"
    headers = {"ETag": '"saved"', "Content-Length": str(local.stat().st_size), "Last-Modified": None}
    base = {"file": str(local), "url": url, "sha256": digest(local), "headers": headers.copy()}
    cfg = {
        "xml_roots": [str(tmp_path)],
        "irs_ledger": str(ledger),
        "inventory_db": str(tmp_path / "inventory"),
        "min_free_gib": 200,
    }

    def head(url, method):
        assert method == "HEAD"
        stream = io.BytesIO()
        stream.headers = headers.copy()
        return stream

    def unexpected(*args, **kwargs):
        raise AssertionError("Previously held IRS data was downloaded")

    monkeypatch.setattr(historic.index, "request_index", head)
    monkeypatch.setattr(historic.index, "check", unexpected)
    result = historic.check_year(2025, base, cfg, local, SimpleNamespace(open=unexpected))
    assert result["detail"]["index_transfer_bytes"] == 0
    headers["ETag"] = '"other"'
    monkeypatch.setattr(historic.reference, "probe", lambda *args: dict(status="inconclusive"))
    assert (
        historic.check_year(2025, base, cfg, local, SimpleNamespace(open=unexpected))["status"]
        == "needs_review"
    )
