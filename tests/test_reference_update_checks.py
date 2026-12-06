import hashlib
import io
import json
import sqlite3
import zipfile
from urllib.error import HTTPError

import pytest

import check_reference_updates as updates

URL = "https://example.test/data"


def response(data, status=200, **headers):
    value = io.BytesIO(data)
    value.status = status
    value.headers = headers
    return value


def test_short_matches_and_different_lengths(tmp_path):
    raw = b"ein,name\n001,Example\n"
    path = tmp_path / "old.csv"
    path.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()

    def fetch(request, timeout):
        assert request.get_header("Range").startswith("bytes=0-")
        return response(raw, **{"Content-Length": str(len(raw))})

    result = updates.probe(fetch, URL, path, len(raw), sha)
    assert (result["status"], result["basis"]) == ("unchanged", "complete_sha256")
    assert updates.probe(fetch, URL, path, len(raw) + 1, sha)["status"] == "changed"


def test_matching_prefix_and_a_damaged_cache_do_not_establish_a_change(tmp_path):
    raw = b"X" * (updates.PROBE + 80)
    path = tmp_path / "old.csv"
    path.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()

    def fetch(request, timeout):
        return response(
            raw[: updates.PROBE], 206, **{"Content-Range": f"bytes 0-{updates.PROBE - 1}/{len(raw)}"}
        )

    assert updates.probe(fetch, URL, path, len(raw), sha)["status"] == "inconclusive"
    path.write_bytes(b"Y" * len(raw))
    assert updates.probe(fetch, URL, path, len(raw), sha)["status"] == "inconclusive"
    verified = hashlib.sha256(path.read_bytes()).hexdigest()
    result = updates.probe(fetch, URL, path, len(raw), verified)
    assert (result["status"], result["basis"]) == ("changed", "different_verified_prefix")


@pytest.mark.parametrize(
    "body,status,headers",
    [
        (b"<html>Service unavailable</html>", 200, {"Content-Type": "text/html"}),
        (b"PKnot-a-zip", 200, {}),
        (b"PK\x03\x04", 206, {"Content-Range": "bytes 0-8/100"}),
        (b"PK\x03\x04", 206, {"Content-Range": "bytes 0-3/100", "Content-Length": "100"}),
        (b"PK\x03\x04", 200, {"Content-Length": "12"}),
    ],
)
def test_failed_or_truncated_sources_cannot_establish_a_change(body, status, headers):
    with pytest.raises(ValueError):
        updates.probe(
            lambda request, timeout: response(body, status, **headers), URL, None, 999, zipped=True
        )


def test_conditional_response_requires_the_saved_validator():
    def conditional(request, timeout):
        raise HTTPError(URL, 304, "Unchanged", {"ETag": '"v2"'}, io.BytesIO())

    result = updates.probe(conditional, URL, None, 10, validators={"etag": '"v2"'})
    assert result["status"] == "unchanged" and result["body_bytes_read"] == 0
    with pytest.raises(HTTPError):
        updates.probe(conditional, URL, None, 10)
    with pytest.raises(ValueError, match="contradictory"):
        updates.probe(conditional, URL, None, 10, validators={"etag": '"other"'})


def test_unchanged_large_revision_and_contradictory_etag_lengths():
    def same(request, timeout):
        return response(
            b"a" * updates.PROBE,
            206,
            **{"Content-Range": f"bytes 0-{updates.PROBE - 1}/150000", "ETag": '"known"'},
        )

    validator = {"etag": '"known"'}
    assert (
        updates.probe(same, URL, None, 150000, validators=validator)["basis"]
        == "matching_strong_etag_and_length"
    )
    with pytest.raises(ValueError, match="byte length"):
        updates.probe(same, URL, None, 140000, validators=validator)


def test_screening_validators_belong_to_the_installed_snapshot(tmp_path):
    folder = tmp_path / "versions" / "irs-fixture"
    folder.mkdir(parents=True)
    (tmp_path / "irs.current.json").write_text(
        json.dumps({"group": "irs", "relative_directory": "versions/irs-fixture"})
    )
    url, name = updates.PUBLIC_FILES["irs_pub78"]
    asset = dict(file_name=name, source_url=url, sha256="prior", size_bytes=12, retrieved_at="2026-01-01")
    with sqlite3.connect(tmp_path / "screening_data.db") as c:
        c.execute("CREATE TABLE screening_dataset(dataset_key, components_json)")
        c.execute("INSERT INTO screening_dataset VALUES (?,?)", ("irs_pub78", json.dumps([asset])))
    meta = folder / (name + ".metadata.json")
    for actual, has_validator in (("prior", True), ("separate", False)):
        meta.write_text(json.dumps({"sha256": actual, "source_url": url, "etag": '"v1"'}))
        calls = []
        absent = updates.check_screening(tmp_path, tmp_path, lambda *args, **kwargs: calls.append(args))
        assert len(calls) == 1 and calls[0][3] == folder / name
        assert bool(calls[0][-1].get("etag")) == has_validator
        assert len(absent) == len(updates.PUBLIC_FILES) - 1


def test_uninstalled_sidecars_do_not_block_other_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "compatible_tls_context", lambda: None)
    monkeypatch.setattr(updates, "HTTPSHandler", lambda **kwargs: object())

    class Opener:
        def open(self, request, timeout):
            return response(b"changed", **{"Content-Length": "7"})

    monkeypatch.setattr(updates, "build_opener", lambda *handlers: Opener())
    for name in updates.BMF_FILES:
        (tmp_path / name).write_bytes(b"old")
    report = updates.scan(tmp_path, tmp_path, tmp_path, tmp_path)
    assert report["group_counts"]["eo_bmf"] == {"changed": 4}
    assert all(
        report["group_counts"][family] == {"unavailable": 1} for family in ("fac", "olms", "screening")
    )
    assert not list(tmp_path.glob("*.db"))


def test_dol_archive_evidence_matches_the_import_even_after_zip_disposal(tmp_path):
    year = "2026"
    payload = b"rpt_id|name\n1|Example"
    member = "lm_data_data_2026.txt"
    members = {member: hashlib.sha256(payload).hexdigest()}
    archive = tmp_path / "2026.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(member, payload)
        z.writestr("Readme.rtf", b"Notes")
    path, size, sha = updates.olms_archive(year, archive, None, members)
    assert path == archive and size == archive.stat().st_size
    with pytest.raises(ValueError, match="contents differ"):
        updates.olms_archive(year, archive, None, {member: "obsolete"})
    (tmp_path / "2026.json").write_text(
        json.dumps(
            dict(year=2026, source=updates.OLMS, archive_sha256=sha, zip_bytes=size, members=members)
        )
    )
    archive.unlink()
    assert updates.olms_archive(year, archive, tmp_path, members) == (None, size, sha)
    with pytest.raises(ValueError, match="receipt differs"):
        updates.olms_archive(year, archive, tmp_path, {member: "changed"})


def test_bmf_provider_validators_must_match_the_raw_snapshot(tmp_path):
    items = []
    for name in sorted(updates.BMF_FILES):
        path = tmp_path / name
        path.write_bytes(b"entry")
        items.append(
            dict(
                name=name,
                url="https://www.irs.gov/pub/irs-soi/" + name,
                bytes=5,
                sha256=updates.file_digest(path),
                expected={"ETag": '"snapshot"'},
            )
        )
    (tmp_path / "manifest.json").write_text(json.dumps({"files": items, "acquired_at": "2026-12-01"}))
    checks = []
    updates.check_bmf(tmp_path, lambda *args: checks.append(args))
    assert len(checks) == 4 and all(r[5] == "2026-12-01" and r[-1]["etag"] == '"snapshot"' for r in checks)
    (tmp_path / items[0]["name"]).write_bytes(b"other")
    with pytest.raises(ValueError, match="receipt differs"):
        updates.check_bmf(tmp_path, lambda *args: None)
