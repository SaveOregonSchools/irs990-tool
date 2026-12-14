import io
import sqlite3
import zipfile

import pytest

import check_irs_filing_index as index_check
import inspect_irs_filing_batches as inspect
import stage_irs_filing_batches as acquire

BATCH = "2026_TEOS_XML_07A"
OID = "202600000000000001"
OTHER = "202600000000000002"
URL = "https://apps.irs.gov/pub/epostcard/990/xml/2026/" + BATCH + ".zip"


def source(held=()):
    return dict(
        url=URL,
        index="annual",
        index_sha256="index-one",
        members_sha256="batch-one",
        members={OID: ("990", "123456789"), OTHER: ("990T", "987654321")},
        held=set(held),
    )


def archive_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("public/" + OID + "_public.xml", b"<Return/>")
        z.writestr(OTHER + "_public.xml", b"<Other/>")
    return buf.getvalue()


def serve(monkeypatch, data, *, ignore_range=False):
    calls = []

    def request(url, method, headers):
        assert url == URL and method == "GET"
        span = headers.get("Range")
        calls.append(span)
        payload = data
        values = {"ETag": '"one"', "Last-Modified": "Wed, 19 Aug 2026 13:00:50 GMT"}
        status = 200
        if span and not ignore_range:
            left, right = span.removeprefix("bytes=").split("-")
            start, end = int(left), int(right) if right else len(data) - 1
            status = 206
            payload = data[start : end + 1]
            values["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
        response = io.BytesIO(payload)
        response.headers, response.status = values, status
        return response

    monkeypatch.setattr(inspect, "request_index", request)
    monkeypatch.setattr(acquire, "request_index", request)
    return calls


def test_archives_are_reused_and_completed_staging_never_fetches_again(tmp_path, monkeypatch):
    originals, out = tmp_path / "originals", tmp_path / "staged"
    originals.mkdir()
    calls = serve(monkeypatch, archive_bytes())
    monkeypatch.setattr(
        acquire,
        "preflight_file",
        lambda p: dict(
            status="ok", ein="123456789", return_type="990", recognized_forms=["990"], caveats=[]
        ),
    )
    state = source()
    result = acquire.stage_batch(BATCH, state, originals, out, 1, 0)
    assert result["status"] == "staged" and result["file_count"] == 1
    assert result["preflight_totals"] == {"preflight_ok": 1} and calls.count(None) == 1
    assert not list(out.rglob("*.part")) and not list(out.rglob("*.zip"))
    assert (out / BATCH / (OID + "_public.xml")).read_bytes() == b"<Return/>"
    assert not (out / BATCH / (OTHER + "_public.xml")).exists()
    calls.clear()
    moved_index = dict(source(held=[OID]), index_sha256="new-month-added")
    assert (
        acquire.stage_batch(BATCH, moved_index, originals, out, 1, 0)["archive_transfer_bytes_this_run"]
        == 0
    )
    assert not calls
    (out / BATCH / (OID + "_public.xml")).write_bytes(b"bad")
    with pytest.raises(ValueError, match="differs from its acquisition receipt"):
        acquire.stage_batch(BATCH, moved_index, originals, out, 1, 0)
    assert not calls


def test_partial_or_mixed_batch_never_downloads_a_whole_archive(tmp_path, monkeypatch):
    calls = serve(monkeypatch, archive_bytes())
    state = source(held=[OTHER])
    assert inspect.inspect_batch(BATCH, state, tmp_path)["status"] == "partly_obtained"
    assert None not in calls
    calls.clear()
    assert inspect.inspect_batch(BATCH, source(held=[OID]), tmp_path)["status"] == "already_covered"
    assert not calls
    alternate = tmp_path / "prior"
    alternate.mkdir()
    (alternate / (BATCH + ".zip")).write_bytes(archive_bytes())
    state["local_archives"] = [alternate / (BATCH + ".zip")]
    monkeypatch.setattr(
        acquire,
        "preflight_file",
        lambda p: dict(
            status="ok", ein="000000000", return_type="990", recognized_forms=["990"], caveats=[]
        ),
    )
    report = acquire.stage_batch(BATCH, state, tmp_path, tmp_path / "out", 1, 0)
    assert report["preflight_totals"] == {"review": 1} and report["archive_transfer_bytes_this_run"] == 0
    assert (alternate / (BATCH + ".zip")).is_file() and not calls


def test_index_or_archive_disagreement_needs_review(tmp_path, monkeypatch):
    calls = serve(monkeypatch, archive_bytes())
    state = source()
    del state["members"][OTHER]
    report = inspect.inspect_batch(BATCH, state, tmp_path)
    assert (
        report["status"] == "review_archive_membership"
        and report["unexpected_members"] == 1
        and None not in calls
    )
    serve(monkeypatch, archive_bytes(), ignore_range=True)
    with pytest.raises(ValueError, match="bounded ZIP inspection"):
        inspect.inspect_batch(BATCH, source(), tmp_path)


def test_changed_extractor_rechecks_local_xml_and_preserves_the_previous_audit(tmp_path, monkeypatch):
    originals, out = tmp_path / "archives", tmp_path / "staging"
    originals.mkdir()
    calls = serve(monkeypatch, archive_bytes())
    monkeypatch.setattr(acquire, "extractor_version", lambda: "first")
    audit = dict(status="ok", ein="123456789", return_type="990", recognized_forms=["990"], caveats=[])
    monkeypatch.setattr(acquire, "preflight_file", lambda _: audit)
    initial = acquire.stage_batch(BATCH, source(), originals, out, 1, 0)
    calls.clear()
    monkeypatch.setattr(acquire, "extractor_version", lambda: "second")

    def interrupted(_):
        raise RuntimeError("interrupted local preflight")

    monkeypatch.setattr(acquire, "preflight_file", interrupted)
    with pytest.raises(RuntimeError, match="interrupted"):
        acquire.stage_batch(BATCH, source(held=[OID]), originals, out, 1, 0)
    receipt = out / ".acquisition" / BATCH / "receipt.sqlite"
    with sqlite3.connect(receipt) as c:
        assert acquire.meta(c)["preflight_extractor"] == "first"
        assert c.execute("SELECT disposition FROM files").fetchone()[0] == "preflight_ok"
    monkeypatch.setattr(acquire, "preflight_file", lambda _: dict(audit, caveats=[{"code": "new_warning"}]))
    second = acquire.stage_batch(BATCH, source(held=[OID]), originals, out, 1, 0)
    assert not calls and initial["completed_at"] == second["completed_at"]
    assert second["preflight_extractor"] == "second"
    assert second["preflight_totals"] == {"preflight_with_caveats": 1}
    with sqlite3.connect(receipt) as c:
        old = c.execute("SELECT extractor,disposition,audit_json FROM preflight_versions").fetchone()
        assert old[:2] == ("first", "preflight_ok") and '"caveats": []' in old[2]


@pytest.mark.parametrize("helper", [acquire.risk_filing_evidence, acquire.schedule_r, acquire.grant_filing_disclosures])
def test_helper_only_edit_invalidates_cached_preflight(tmp_path, monkeypatch, helper):
    originals, out = tmp_path / "archives", tmp_path / "staging"
    originals.mkdir()
    calls = serve(monkeypatch, archive_bytes())
    checks = []

    def check(path):
        checks.append(path)
        return dict(status="ok", ein="123456789", return_type="990", recognized_forms=["990"], caveats=[])

    helper_path = tmp_path / (helper.__name__ + ".py")
    helper_path.write_text("# initial")
    monkeypatch.setattr(helper, "__file__", str(helper_path))
    monkeypatch.setattr(acquire, "preflight_file", check)
    before = acquire.stage_batch(BATCH, source(), originals, out, 1, 0)
    calls.clear()
    held = source(held=[OID])
    acquire.stage_batch(BATCH, held, originals, out, 1, 0)
    assert len(checks) == 1
    helper_path.write_text("# changed helper only")
    after = acquire.stage_batch(BATCH, held, originals, out, 1, 0)
    assert after["preflight_extractor"] != before["preflight_extractor"]
    assert len(checks) == 2 and checks[0] == checks[1] and not calls
    with sqlite3.connect(out / ".acquisition" / BATCH / "receipt.sqlite") as db:
        assert db.execute("SELECT extractor,object_id FROM preflight_versions").fetchall() == [
            (before["preflight_extractor"], OID)]


def test_partial_transfer_uses_the_verified_revision_and_byte_offset(tmp_path, monkeypatch):
    data = archive_bytes()
    calls = serve(monkeypatch, data)
    partial = tmp_path / "in-progress"
    partial.write_bytes(data[:12])
    report = dict(url=URL, bytes=len(data), etag='"one"', last_modified="Wed, 19 Aug 2026 13:00:50 GMT")
    assert acquire.download(report, partial, 0) == len(data) - 12
    assert partial.read_bytes() == data and calls == ["bytes=12-"]
    assert acquire.download(report, partial, 0) == 0 and len(calls) == 1


def test_live_coverage_includes_other_forms_disk_files_and_discarded_archives(tmp_path):
    ledger, db, inventory = (tmp_path / n for n in ("index.db", "main.db", "inventory.db"))
    url = URL.rsplit("/", 1)[0] + "/index_2026.csv"
    extra = "202600000000000003"
    with sqlite3.connect(ledger) as c:
        index_check.schema(c)
        c.execute("INSERT INTO assets VALUES (?,?,1,NULL,NULL,'date',0)", (url, "index-hash"))
        for oid, form in ((OID, "990"), (OTHER, "990T"), (extra, "990PF")):
            c.execute("INSERT INTO members VALUES(?,?,?,?,?,?)", (url, oid, BATCH, form, "123456789", oid))
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE returns(filing_id TEXT PRIMARY KEY)")
        c.execute("INSERT INTO returns VALUES (?)", (OID + "_PUBLIC",))
    with sqlite3.connect(inventory) as c:
        c.execute("CREATE TABLE source_files(object_id TEXT PRIMARY KEY)")
        c.execute("INSERT INTO source_files VALUES (?)", (OTHER,))
    root = tmp_path / "xml"
    root.mkdir()
    (root / (extra + "_public.xml")).write_text("<Return/>")
    (root / (BATCH + ".zip")).write_bytes(archive_bytes())
    r = inspect.local_state(ledger, db, inventory, [root], [BATCH])[BATCH]
    assert r["held"] == {OID, OTHER, extra}
    assert r["local_archives"] == [root / (BATCH + ".zip")]
    assert inspect.inspect_batch(BATCH, r, tmp_path)["metadata_transfer_bytes"] == 0

    # The archive previously obtained under a different name remains discoverable
    # even when the matching XML and old inventory entry are absent.
    archives = tmp_path / "archives"
    archives.mkdir()
    local = archives / "renamed.zip"
    (root / (BATCH + ".zip")).rename(local)
    (root / (extra + "_public.xml")).unlink()
    with sqlite3.connect(db) as c:
        c.execute("DELETE FROM returns")
    with sqlite3.connect(inventory) as c:
        c.execute("DELETE FROM source_files")
    state = inspect.local_state(ledger, db, inventory, [root], [BATCH], archives)[BATCH]
    assert state["archived_members"] == {OID, OTHER}
    assert inspect.inspect_batch(BATCH, state, archives)["status"] == "partly_archived"
    with zipfile.ZipFile(local, "a") as z:
        z.writestr(extra + "_public.xml", "<Return/>")
    state = inspect.local_state(ledger, db, inventory, [root], [BATCH], archives)[BATCH]
    assert state["local_archives"] == [local]
    assert inspect.inspect_batch(BATCH, state, archives)["status"] == "use_local_archive"
