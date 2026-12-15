import hashlib
import io
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import fac_revision_sources as fac
import monthly_filings
import monthly_update as monthly
import pytest
import release_bundle as bundle


def inputs():
    refs = {
        k: {"status": "checked", "detail": {"assets": [{"asset": "x", "status": "unchanged"}]}}
        for k in monthly.discovery.FAMILIES
    }
    refs["irs_xml_2026"] = {
        "status": "checked",
        "detail": {"change": {}, "batches": {"2026_TEOS_XML_10A": {"loaded": 21}}},
    }
    return refs


def sealed(tmp_path, monkeypatch):
    from queries import _risk_network

    monkeypatch.setattr(_risk_network, "available", lambda *a: True)
    paths = {k: tmp_path / (k + ".db") for k in bundle.ENV}
    for k, p in paths.items():
        with closing(sqlite3.connect(p)) as c:
            c.execute("CREATE TABLE sample(value)")
            c.execute("INSERT INTO sample VALUES (?)", (k,))
            c.commit()
    receipt = tmp_path / "receipt.json"
    bundle.write(receipt, {"date": "2026-11-10"})
    manifest = bundle.seal(paths, {"source": receipt}, {})
    source = tmp_path / "release.json"
    bundle.write(source, manifest)
    return source, manifest


def test_explicit_50_gib_floor_keeps_runtime_buffer(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    settings = dict(state_dir=str(tmp_path), min_free_gib=50, workers=1, ai_enabled=False, ai_min_total_amount=0)
    bundle.write(config, settings)
    cfg = monthly.checked_config(config)
    free = 52 * monthly.GIB
    monkeypatch.setattr(monthly.shutil, "disk_usage", lambda _: SimpleNamespace(free=free))
    reserve = monthly.Reserve(tmp_path, cfg["min_free_gib"])
    free -= 1
    with pytest.raises(RuntimeError, match="Free-space guard"):
        reserve.check()
    bundle.write(config, dict(settings, min_free_gib=49.99))
    with pytest.raises(ValueError, match="min_free_gib"):
        monthly.checked_config(config)


def test_worker_uses_configured_filing_sources_in_isolation(tmp_path, monkeypatch):
    ledger = tmp_path / "ledger"
    ledger.touch()
    config = tmp_path / "settings.json"
    bundle.write(config, dict(
        state_dir=str(tmp_path), min_free_gib=100, workers=1, ai_enabled=False,
        ai_min_total_amount=0, xml_roots=[str(tmp_path / "originals")],
        inventory_db=str(tmp_path / "inventory.db"), acquisition_root=str(tmp_path / "acquired"),
        bmf_cache=str(tmp_path), irs_ledger=str(ledger),
    ))
    (tmp_path / "acquired").mkdir()
    monkeypatch.setenv("IRS_XML_INVENTORY_PATH", "unrelated.db")
    monkeypatch.setenv("IRS_XML_ACQUISITION_ROOT", "unrelated")
    monkeypatch.setattr(monthly.sys, "argv", ["monthly_update.py", "--config", str(config)])
    monkeypatch.setattr(monthly.Reserve, "check", lambda *_: None)

    def launch(command, *, env, **kwargs):
        assert "--worker" in command and env["PYTHON_DOTENV_DISABLED"] == "1"
        assert env["IRS_XML_ROOT"] == str(tmp_path / "originals")
        assert env["IRS_XML_INVENTORY_PATH"] == str(tmp_path / "inventory.db")
        assert env["IRS_XML_ACQUISITION_ROOT"] == str(tmp_path / "acquired")
        return SimpleNamespace(returncode=0, poll=lambda: 0)

    monkeypatch.setattr(monthly.subprocess, "Popen", launch)
    assert monthly.main() == 0


def test_once_per_month_current_release_needs_no_database_copy(tmp_path, monkeypatch):
    path, parent = sealed(tmp_path, monkeypatch)
    conf = {"state_dir": str(tmp_path / "state"), "initial_manifest": str(path), "ai_enabled": False}
    checked = []

    def observe(*args):
        checked.append(1)
        return {"parent": parent["release_id"], "sources": inputs()}

    def forbid(*args):
        pytest.fail("A current release started a build")

    for _ in range(2):
        got = monthly.run(conf, month="2026-12", discover=observe, build=forbid)
        assert got["status"] == "current"
    assert checked == [1]
    assert not list((tmp_path / "state").rglob("*.db"))
    monthly.run(conf, month="2027-01", discover=observe, build=forbid)
    assert len(checked) == 2


@pytest.mark.parametrize("policy", [{}, {"national": {"version": "obsolete"}}])
def test_resume_rejects_stale_national_projection_before_graph(tmp_path, policy):
    directory = (tmp_path / "stage").resolve()
    directory.mkdir()
    files = {k: {"path": str(tmp_path / f"old-{k}.db")} for k in ("main", "grant_review")}
    parent = {"files": files, "inputs": {}}
    cfg = dict(field_review="seed.json", ai_enabled=False, min_free_gib=0.01,
               bmf_cache=tmp_path / "bmf", acquisition_root=tmp_path / "acquired")
    for key in files:
        Path(files[key]["path"]).touch()
        with closing(sqlite3.connect(directory / f"{key}.db")) as db:
            db.execute("CREATE TABLE stub(id INTEGER)")
    bundle.write(directory / "acquisition.json", {"filings": 1, "holds": []})
    bundle.write(directory / "append.json", {"filings": 1})
    for step in ("field-inputs", "grant-update"):
        bundle.write(directory / f"{step}.json", {"verified": True})
    bundle.write(directory / "field-index.json", dict(
        stamp=bundle.stamp(directory / "grant_review.db"),
        source=bundle.stamp(directory / "main.db"), **policy))
    with pytest.raises(ValueError, match="national safeguards"):
        monthly.stage(cfg, parent, dict(holds=[], groups={}), directory, tmp_path / "observations.json")


def test_failed_stage_does_not_advance_head_and_resumes_pinned_observations(tmp_path, monkeypatch):
    path, parent = sealed(tmp_path, monkeypatch)
    conf = {
        "state_dir": str(tmp_path / "state"),
        "initial_manifest": str(path),
        "build_root": str(tmp_path / "build"),
        "min_free_gib": 0.001,
    }
    s = inputs()
    s["fac"]["detail"]["assets"][0]["status"] = "changed"
    s["olms"]["detail"]["assets"][0]["status"] = "inconclusive"

    def fail(*args):
        raise RuntimeError("disk floor")

    def check(*args):
        return {"parent": parent["release_id"], "sources": s}

    with pytest.raises(RuntimeError, match="disk floor"):
        monthly.run(conf, month="2026-12", discover=check, build=fail)
    head = tmp_path / "state" / "staging-head.json"
    assert not head.exists()
    with pytest.raises(ValueError, match="already started"):
        monthly.run(conf, month="2026-12", discover=check, build=fail)

    def build(cfg, prior, plan, folder, _):
        assert set(plan["groups"]) == {"fac"} and plan["holds"][0]["source"] == "olms"
        bundle.write(folder / "candidate.json", parent)
        return parent

    done = monthly.run(conf, month="2026-12", resume=True, discover=fail, build=build)
    assert done["status"] == "verified_with_holds"
    assert bundle.load(head)["manifest"] == done["candidate"]
    assert Path(done["candidate"]).parent == tmp_path / "build" / "2026-12"


def test_estimated_disk_shortfall_pauses_before_acquisition_then_resumes(tmp_path, monkeypatch):
    source, parent = sealed(tmp_path, monkeypatch)
    directory = tmp_path / "state"
    cfg = dict(state_dir=str(directory), initial_manifest=str(source), min_free_gib=200)
    s = inputs()
    s["eo_bmf"]["detail"]["assets"][0]["status"] = "changed"
    opened = []

    def check(*args):
        opened.append(1)
        return {"parent": parent["release_id"], "sources": s}

    def build(cfg, prior, plan, folder, observed):
        assert len(opened) == 1
        bundle.write(folder / "candidate.json", parent)
        return parent

    core_size = sum(parent["files"][k]["size"] for k in ("main", "grants", "graph"))
    available = SimpleNamespace(free=202 * monthly.GIB + core_size - 1)
    monkeypatch.setattr(monthly.shutil, "disk_usage", lambda _: available)
    result = monthly.run(cfg, month="2026-12", discover=check, build=build)
    assert result["status"] == "paused_for_space"
    assert result["space_estimate"]["shortfall_bytes"] == 1
    assert not (directory / "staging-head.json").exists()
    assert not list(directory.rglob("*.db"))
    assert not list(directory.rglob("candidate.json"))
    available.free += 1
    done = monthly.run(cfg, month="2026-12", resume=True, discover=check, build=build)
    assert done["status"] == "verified" and len(opened) == 1


def test_first_review_when_new_filings_arrive_accounts_for_both_graphs(tmp_path, monkeypatch):
    _, parent = sealed(tmp_path, monkeypatch)
    review = tmp_path / "review.db"
    overlay = tmp_path / "overlay.db"
    review.write_bytes(b"12345678")
    overlay.write_bytes(b"1234")
    record, seed = tmp_path / "record.json", tmp_path / "seed.json"
    bundle.write(record, dict(path=str(review)))
    bundle.write(seed, dict(graph=str(overlay),projection=str(record)))
    plan = dict(groups={},batches=["new"])
    directory = tmp_path / "build"
    directory.mkdir()
    estimate = monthly.space_estimate(directory,parent,plan,200,seed)
    assert estimate["components"]["grant_review"] == 8
    assert estimate["components"]["graph"] == 4
    assert estimate["components"]["base_graph"] == parent["files"]["graph"]["size"]
    assert estimate["remaining_database_bytes"] == sum(estimate["components"].values())


def test_review_keeps_stale_source_out_of_the_apply_plan():
    s = inputs()
    s["irs_xml_2026"]["detail"]["change"] = {"changed": 1}
    s["irs_xml_2026"]["detail"]["batches"]["2026_TEOS_XML_11A"] = {"unlocated": 4}
    s["screening"] = {"status": "partial", "detail": {"assets": [{"asset": "x", "status": "changed"}]}}
    todo = monthly.plan(s)
    assert not todo["groups"] and not todo["batches"]
    assert {x["source"] for x in todo["holds"]} == {"screening", "irs_xml_2026"}


def test_index_corrections_stay_open_until_the_specific_review_has_been_resolved():
    s = inputs()
    detail = s["irs_xml_2026"]["detail"]
    detail.update(change={"removed": 1}, sha256="compared-revision")
    held = monthly.plan(s)["holds"]
    detail.update(change=None, batches={"2026_TEOS_XML_11A": {"unlocated": 1}})
    assert monthly.plan(s, held)["holds"] == held
    cleared = monthly.plan(s, held, [held[0]["id"]])
    assert cleared["batches"] == ["2026_TEOS_XML_11A"] and not cleared["holds"]


def test_only_changed_signatures_are_sent_when_ai_is_selected(tmp_path):
    prior = {"main": "old-main", "grants": "old-grants"}
    paths = {"main": "main", "grants": "grants"}
    base = dict(bmf_dir="bmf", grant_archive="arc", prior_review_audit="audit")
    cfg = dict(xml_roots=["originals"], min_free_gib=200, ai_enabled=False, ai_min_total_amount=2_000_000)
    args = monthly_filings.grant_args(prior, paths, base, cfg, tmp_path)
    assert "--ai" not in args and "--bootstrap" not in args
    cfg["ai_enabled"] = True
    args = monthly_filings.grant_args(prior, paths, base, cfg, tmp_path)
    assert (
        "--ai" in args
        and args[args.index("--ai-min-total-amount") + 1] == "2000000"
        and "--ai-include-backlog" not in args
    )


def test_cached_dashboard_totals_must_agree_with_the_release():
    with closing(sqlite3.connect(":memory:")) as c:
        c.executescript("""CREATE TABLE returns(filing_id); CREATE TABLE grants(grant_id);
            CREATE TABLE app_data_stats(section,metric,count);
            INSERT INTO returns VALUES ('a'); INSERT INTO grants VALUES (1);
            INSERT INTO app_data_stats VALUES ('filings','total_filings',1),('final_view','total_rows',1);""")
        assert bundle.verify_dashboard_counts(c) == {"filings": 1, "grants": 1}
        c.execute("INSERT INTO grants VALUES (2)")
        with pytest.raises(ValueError, match="counts differ"):
            bundle.verify_dashboard_counts(c)


def test_release_rejects_mixed_files_and_amended_receipts(tmp_path, monkeypatch):
    path, manifest = sealed(tmp_path, monkeypatch)
    verified = bundle.verify(manifest, full=True)
    different = {k: v["path"] for k, v in verified.items()}
    different["main"], different["grants"] = different["grants"], different["main"]
    with pytest.raises(ValueError, match="digests"):
        bundle.verify(manifest, mapping=different)
    bundle.write(tmp_path / "receipt.json", {"date": "2026-12-07"})
    with pytest.raises(ValueError, match="receipt changed"):
        bundle.verify(manifest)


@pytest.mark.parametrize("new,full", [(b"unchanged-prefix-A2", False), (b"completely-altered!", True)])
def test_fac_reconstruction_requires_publisher_hash(tmp_path, monkeypatch, new, full):
    old = b"unchanged-prefix-A1"
    cache = tmp_path / "old.csv"
    cache.write_bytes(old)
    tag = hashlib.md5(new).hexdigest()
    url = fac.fac_bulk.CURRENT_DOWNLOAD_URLS[0]
    asset = dict(
        source_url=url,
        asset=url.rsplit("/", 1)[1],
        local_file=str(cache),
        installed_sha256=hashlib.sha256(old).hexdigest(),
        status="changed",
        provider_bytes=len(new),
        etag=tag,
    )
    calls = []

    class Reply(io.BytesIO):
        pass

    def get(request, timeout):
        span = request.get_header("Range")
        calls.append(span)
        prefix = int(span.split("=")[1].split("-")[0]) if span else 0
        r = Reply(new[prefix:])
        r.status = 206 if span else 200
        r.headers = {"ETag": tag, "Content-Range": f"bytes {prefix}-{len(new) - 1}/{len(new)}"}
        return r

    monkeypatch.setattr(fac, "TAIL", 3)
    result = fac.acquire(asset, tmp_path / "new", opener=SimpleNamespace(open=get))
    assert Path(result["file"]).read_bytes() == new and (None in calls) == full
    assert (
        fac.acquire(
            asset, tmp_path / "new", opener=SimpleNamespace(open=lambda *a: pytest.fail("repeated download"))
        )["transfer_bytes"]
        == 0
    )
