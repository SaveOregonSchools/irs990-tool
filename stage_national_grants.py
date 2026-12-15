"""Create a fresh grant projection and reviewed graph. No release activation."""
import argparse
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import grant_national_guard as guard
import release_bundle as rb
from monthly_grant_fields import VERSION, RULESET, attach
from release_bundle import require
from risk_network_changes import Reserve


def _copy(source, dest):
    with source.open("rb") as src, dest.open("xb") as out:
        shutil.copyfileobj(src, out, 4 * 1024 * 1024)
    require(not dest.is_symlink() and dest.stat().st_nlink == 1, "Non-private staged file")


def project(manifest, directory, reviewed=(), min_free_gib=50):
    """Start from an intact, sealed parent. Publish only after independent reconciliation."""
    files = rb.verify(manifest)
    parent = Path(files["grant_review"]["path"])
    source = Path(files["main"]["path"])
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / "grant-review.sqlite"
    tmp = directory / "grant-review.sqlite.building"
    receipt = directory / "projection.json"
    for p in (dest, tmp, receipt):
        require(not p.is_symlink() and not p.exists(), "Use a new staging directory")
    reserve = Reserve(directory, min_free_gib)
    reserve.check(parent.stat().st_size)
    _copy(parent, tmp)
    require(rb.digest(tmp) == files["grant_review"]["sha256"], "Copy differs from sealed payment index")
    print(rb.utc(), "Screening staged payments", flush=True)
    with closing(sqlite3.connect(tmp.resolve().as_uri() + "?mode=rw", uri=True)) as db:
        db.set_progress_handler(reserve.progress, 500000)
        db.execute("PRAGMA cache_size=-160000")
        db.execute("PRAGMA temp_store=FILE")
        attach(db, "src", source)
        version, bound, ready, rules = db.execute(
            "SELECT version,main_stamp,complete,rule_version FROM metadata").fetchone()
        require((version, ready, rules) == (VERSION, 1, RULESET) and json.loads(bound) == rb.stamp(source),
                "Unpaired or obsolete payment index")
        before = db.execute("SELECT grants,linked,dollars,linked_dollars FROM summary").fetchone()
        db.execute("BEGIN IMMEDIATE")
        report = guard.apply(db, reserve, reviewed=reviewed)
        print(rb.utc(), report, flush=True)
        expected = [before[0], before[1] - report["removed_links"], before[2],
                    before[3] - report["removed_dollars"]]
        actual = db.execute("""SELECT count(*),sum(recipient_ein<>''),sum(amount),
            sum((recipient_ein<>'')*amount) FROM payment NOT INDEXED""").fetchone()
        require(list(actual) == expected, "Projected totals do not reconcile")
        require(not db.execute("""SELECT 1 FROM effective e LEFT JOIN payment p ON p.id=e.id
            LEFT JOIN ledger l ON l.id=e.id WHERE p.id IS NULL OR l.id IS NULL
            OR e.chosen IS NOT p.recipient_ein OR e.filing IS NOT p.filing_id
            OR e.amount IS NOT p.amount OR e.sig IS NOT p.sig OR e.yr IS NOT p.yr LIMIT 1""").fetchone(),
            "Inconsistent review or payment evidence")
        require(db.execute("UPDATE summary SET linked=?,linked_dollars=?,created=?",
                           (expected[1], expected[3], rb.utc())).rowcount == 1, "Ambiguous summary")
        db.commit()
        require(db.execute("PRAGMA main.quick_check").fetchone()[0] == "ok", "Invalid payment index")
    reserve.check()
    require(files == rb.verify(manifest), "Release changed during staging")
    require(not dest.exists() and not dest.is_symlink(), "Output appeared during staging")
    tmp.rename(dest)
    result = dict(verified=True, source=rb.stamp(source), stamp=rb.stamp(dest), path=str(dest),
                  version=version, parent=manifest["release_id"], finished=rb.utc(), totals=expected,
                  ai_enabled=False, rematched=0, national=report, reviewed=list(reviewed))
    rb.write(receipt, result)
    return result


def graph(manifest, directory, min_free_gib):
    """Allow the expensive verified graph step to run separately from the projection."""
    import risk_review_network as network

    files = rb.verify(manifest)
    payment = directory / "grant-review.sqlite"
    projection = rb.load(directory / "projection.json")
    receipt = directory / "network.json"
    require(not receipt.exists() and not receipt.is_symlink(), "Graph receipt already exists")
    require(projection.get("national", {}).get("version") == guard.VERSION
            and projection.get("version") == VERSION and projection.get("ai_enabled") is False,
            "Missing or outdated national safeguards")
    require(projection["verified"] and projection["parent"] == manifest["release_id"]
            and projection["source"] == files["main"]["stamp"]
            and projection["stamp"] == rb.stamp(payment), "Projection changed or has another parent")
    target = directory / "review-network" / "risk_network.db"
    target.parent.mkdir(exist_ok=False)
    related = Path(files["graph"]["path"]).with_name("schedule-r-targets.sqlite")
    if related.is_file():
        _copy(related, target.parent / related.name)
    result = network.build_review_network(files["main"]["path"], files["base_graph"]["path"],
                                          payment, target, min_free_gib=min_free_gib)
    require(result["verified"] and projection["totals"] ==
            [result[k] for k in ("payments", "linked", "dollars", "linked_dollars")],
            "Grant projection and graph differ")
    require(files == rb.verify(manifest), "Release changed during graph build")
    rb.write(receipt, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--reviewed", type=Path, help="JSON array of source-bound, approved unlinks")
    parser.add_argument("--min-free-gib", type=float, default=50)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--projection-only", action="store_true")
    mode.add_argument("--graph-only", action="store_true")
    args = parser.parse_args()
    manifest = rb.load(args.manifest)
    require(not (args.graph_only and args.reviewed), "Reviews must be provided with the projection")
    if not args.graph_only:
        project(manifest, args.directory, rb.load(args.reviewed) if args.reviewed else (), args.min_free_gib)
    if not args.projection_only:
        graph(manifest, args.directory, args.min_free_gib)


if __name__ == "__main__":
    main()
