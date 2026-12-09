import monthly_update as monthly
import release_bundle as bundle
from test_monthly_update import sealed


def test_archive_only_dol_revision_reuses_every_database_and_preserves_receipts(tmp_path, monkeypatch):
    source, parent = sealed(tmp_path, monkeypatch)
    old = tmp_path / "old"
    old.mkdir()
    parent["inputs"].update(olms_inputs=str(old), olms_receipts=str(old))
    parent["manifest_sha256"] = bundle.content_hash(parent)
    cfg = dict(
        min_free_gib=0.001,
        bmf_cache=str(tmp_path / "cache"),
        acquisition_root=str(tmp_path / "acq"),
        witness_grants=[1],
    )
    rows = [dict(asset="2026", status="changed", family="olms")]
    directory = tmp_path / "cycle"
    directory.mkdir()

    def years(rows, inputs, folder, opener):
        receipts = folder / "years"
        bundle.write(receipts / "2026.json", {"members": {"example.txt": "same"}})
        return folder / "input", receipts, []

    monkeypatch.setattr(monthly, "_opener", lambda: None)
    monkeypatch.setattr(monthly.reference, "olms_years", years)

    def forbid(*args, **kwargs):
        raise AssertionError("Repackaging started an unnecessary OLMS or grant build")

    monkeypatch.setattr(monthly.reference, "stage_olms", forbid)
    monkeypatch.setattr(monthly.matching, "main", forbid)
    monkeypatch.setattr(monthly.graph, "update", forbid)
    monkeypatch.setattr(bundle, "rehearse", lambda prior, candidate, ids: {"verified": True})
    result = monthly.stage(cfg, parent, dict(batches=[], holds=[], groups={"olms": rows}), directory, source)
    assert result["files"] == parent["files"] and result["parent"] == parent["release_id"]
    assert "dol_2026" in result["receipts"]
    assert bundle.verify(bundle.load(directory / "candidate.json")) == parent["files"]
    assert not list(directory.glob("*.db"))
