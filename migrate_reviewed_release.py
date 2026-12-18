"""Relocate an exact, sealed reviewed release into a fresh destination directory."""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path

import grant_app_review
import release_bundle as bundle
import risk_review_network as network
from queries import _risk_network as reader
from release_bundle import require, stamp
from risk_network_changes import Reserve
from risk_review_reader import REVIEW_VERSION, VERSION
from risk_source_identity import validate_portable_source


TOTALS = ("payments", "linked", "dollars", "linked_dollars")


def _paths(mapping):
    require(all(Path(p).is_absolute() for p in mapping.values()), "Use absolute destination paths")
    return {name: Path(p).resolve(strict=True) for name, p in mapping.items()}


def _receipts(paths):
    # Releases promoted by hand and monthly releases use different receipt names.
    for payment, graph in (("field-index", "reviewed-graph"), ("projection", "network"),
                           ("field_projection", "field_network")):
        if payment in paths and graph in paths:
            return bundle.load(paths[payment]), bundle.load(paths[graph])
    raise ValueError("Missing reviewed payment and network certification receipts")


def _validate_source(files, paths, receipts):
    """Check the original bindings as data. Never open a path embedded by the source host."""
    payment, graph = _receipts(receipts)
    inputs = dict(source=files["main"]["path"], graph=files["base_graph"]["path"],
                  source_stamp=files["main"]["stamp"], graph_stamp=files["base_graph"]["stamp"],
                  payment_stamp=files["grant_review"]["stamp"])
    require(payment["verified"] is True and payment["ai_enabled"] is False
            and payment["version"] == REVIEW_VERSION and payment["source"] == inputs["source_stamp"]
            and payment["stamp"] == inputs["payment_stamp"] and payment["path"] == files["grant_review"]["path"],
            "Wrong original payment receipt")
    require(graph["verified"] is True and graph["ai"] is False and graph["inputs"] == inputs
            and graph["stage"] == files["graph"]["stamp"], "Wrong original graph receipt")

    with closing(bundle.ro(paths["grant_review"])) as db:
        [(version, source, ready)] = db.execute("SELECT version,main_stamp,complete FROM metadata LIMIT 2")
        require(version == REVIEW_VERSION and ready == 1 and json.loads(source) == inputs["source_stamp"],
                "Wrong original payment binding")
        [summary] = db.execute("SELECT grants,linked,dollars,linked_dollars FROM summary LIMIT 2")
        require(list(summary) == payment["totals"]
                and summary == tuple(graph[k] for k in TOTALS)
                and graph["grants"] + graph["unrepresented"] == graph["payments"]
                and graph["verified_grants"] == graph["grants"], "Original grant totals disagree")

    for role in ("base_graph", "graph"):
        with closing(bundle.ro(paths[role])) as db:
            meta = dict(db.execute("SELECT key,value FROM risk_network_build_meta"))
            validate_portable_source(meta, paths["main"])
            require(meta["build_status"] == "complete" and meta["schema_version"] == "1"
                    and meta["canonical_filings_only"] == "1" and meta["full_source_preflight"] == "complete",
                    "Expected a certified graph")
            if role == "base_graph":
                require(not meta.get("review_version"), "Expected a full base graph")
                continue
            [(version, original)] = db.execute("SELECT version,inputs FROM risk_graph_review LIMIT 2")
            require(version == meta["review_version"] == VERSION and json.loads(original) == inputs,
                    "Wrong original graph binding")
            require(int(meta["review_grants"]) == graph["payments"]
                    and all(int(meta["review_" + k]) == graph[k]
                            for k in ("linked", "unrepresented", "unrepresented_dollars"))
                    and int(meta["edge_count_written"]) == graph["edges"], "Original graph totals disagree")
    return graph


def _check_pages(source, copy, page_size, root_page):
    """Allow changes only in the SQLite header and the singleton binding page."""
    offset = (root_page - 1) * page_size
    size = source.stat().st_size
    require(page_size <= offset < size and copy.stat().st_size == size, "Unexpected SQLite layout")
    with source.open("rb") as before, copy.open("rb") as after:
        for start, end in ((100, offset), (offset + page_size, size)):
            before.seek(start)
            after.seek(start)
            for pos in range(start, end, 2**20):
                n = min(2**20, end - pos)
                block = before.read(n)
                require(len(block) == n and block == after.read(n),
                        "A page outside the binding changed")


def _derive(original, target, sha256, table, column, binding):
    with original.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst, length=2**20)
    require(bundle.digest(target) == sha256, "Copy differs from the certified source")
    with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        require(not db.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger'").fetchone(),
                "Unexpected trigger in release derivative")
        [(root,)] = db.execute("SELECT rootpage FROM sqlite_schema WHERE type='table' AND name=?", (table,))
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        with db:
            updated = db.execute(f"UPDATE {table} SET {column}=?", (json.dumps(binding),))
            require(updated.rowcount == 1, "Expected exactly one binding row")
        require(db.execute("PRAGMA quick_check").fetchone() == ("ok",), "Derivative failed integrity check")
    _check_pages(original, target, page_size, root)
    return stamp(target)


def _reconcile(paths, graph, min_free_gib):
    with closing(bundle.ro(paths["main"])) as db:
        grant_app_review.attach_review(db, paths["main"], paths["grant_review"])
        counts = bundle.verify_dashboard_counts(db)
        require(network._source_counts(db) == tuple(graph[k] for k in TOTALS),
                "Payment rows disagree with receipt")
    env = {key: str(paths[k]) for k, key in (bundle.ENV | bundle.FIELD_ENV).items()}
    require(reader.available(environ=env), "Application rejected the migrated risk graph")
    result = network.verify_review_network(paths["graph"], paths["grant_review"], graph, min_free_gib)
    require(all(graph[k] == v for k, v in result.items()), "Migrated edge totals disagree with receipt")
    return dict(counts, linked=graph["linked"], dollars=graph["dollars"],
                linked_dollars=graph["linked_dollars"], **result)


def migrate(source, mapping, receipt_mapping, output, manifest_sha256, min_free_gib=1):
    """Publish candidate.json last. All inputs and the previous installation stay untouched."""
    require(source["manifest_sha256"] == manifest_sha256, "Unexpected source manifest digest")
    require(set(mapping) == set(source["files"]) == set(bundle.ENV | bundle.FIELD_ENV),
            "Exactly eight reviewed databases are required")
    paths = _paths(mapping)
    receipts = _paths(receipt_mapping)
    require(output.is_absolute() and not output.is_symlink() and not output.exists(),
            "Choose a new absolute output directory")
    output = output.resolve()
    reserve = Reserve(output.parent, min_free_gib)
    copies = sum(paths[k].stat().st_size for k in ("grant_review", "graph"))
    require(shutil.disk_usage(output.parent).free >= copies + reserve.floor + reserve.BUFFER,
            "Insufficient room for both reviewed copies and the free-space reserve")

    print(bundle.utc(), "Hashing all eight databases and original receipts", flush=True)
    checked = bundle.verify(source, mapping=paths, receipt_mapping=receipts, full=True)
    for k, local in checked.items():
        original = source["files"][k]["stamp"]
        # Device, inode and timestamps differ between hosts. Size and header must match.
        require(len(original) == 5 and original[2] == local["size"] and original[4] == local["stamp"][4],
                f"Invalid original size or header for {k}")
    expected = _validate_source(source["files"], paths, receipts)

    print(bundle.utc(), "Creating host-bound copies of the payment index and network overlay", flush=True)
    with ExitStack() as cleanup:
        output.mkdir(mode=0o750)
        cleanup.callback(output.rmdir)
        selected = dict(paths, grant_review=output / "grant-review.sqlite", graph=output / "risk_network.db")
        for key in ("grant_review", "graph"):
            cleanup.callback(selected[key].unlink, missing_ok=True)
        review = _derive(paths["grant_review"], selected["grant_review"], checked["grant_review"]["sha256"],
                         "metadata", "main_stamp", checked["main"]["stamp"])
        binding = network._inputs(paths["main"], paths["base_graph"], selected["grant_review"])
        overlay = _derive(paths["graph"], selected["graph"], checked["graph"]["sha256"],
                          "risk_graph_review", "inputs", binding)
        print(bundle.utc(), "Reconciling dashboard totals, payments, edges and scoring", flush=True)
        totals = _reconcile(selected, expected, min_free_gib)
        reserve.check()
        notes = dict(source_manifest_sha256=manifest_sha256, verified=totals,
                     scope="Read-only deployment. Inputs and receipts describe the source build.")
        candidate = bundle.seal(selected, receipts, source["inputs"], cache=checked,
                                parent=source["release_id"], notes=notes)
        require(candidate["files"]["grant_review"]["stamp"] == review
                and candidate["files"]["graph"]["stamp"] == overlay, "Changed derivative")
        require(all(stamp(p) == checked[k]["stamp"] for k, p in paths.items())
                and all(candidate["receipts"][k]["sha256"] == source["receipts"][k]["sha256"]
                        for k in receipts), "Inputs changed during relocation")
        require(bundle.verify(candidate) == candidate["files"], "File identities changed during sealing")
        cleanup.callback((output / "candidate.json").unlink, missing_ok=True)
        bundle.write(output / "candidate.json", candidate)
        cleanup.pop_all()
    return candidate


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--manifest-sha256", required=True, help="Trusted manifest_sha256 field from source")
    parser.add_argument("--paths", type=Path, required=True, help="Database key to absolute path JSON map")
    parser.add_argument("--receipt-paths", type=Path, required=True, help="Receipt key to absolute path JSON map")
    parser.add_argument("--output", type=Path, required=True, help="New absolute directory under an existing parent")
    parser.add_argument("--min-free-gib", type=float, default=1, help="Free space to retain beyond 2 GiB buffer")
    args = parser.parse_args()
    release = migrate(bundle.load(args.manifest), bundle.load(args.paths), bundle.load(args.receipt_paths),
                      args.output, args.manifest_sha256, args.min_free_gib)
    print("Verified", release["release_id"], json.dumps(release["notes"]["verified"]))
