"""Staging-only reverse index of donor-reported names. No decisions or canonical flags."""
from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3

from grant_evidence_keys import valid_ein
from release_bundle import require, ro, stamp


def _source(db):
    return Path(next(path for _, name, path in db.execute("PRAGMA database_list")
                     if name == "main")).resolve(strict=True)


def build_index(evidence, destination):
    """Create a new, sealed pointer index. A partial or stale build is never readable."""
    dest = Path(destination)
    src = _source(evidence)
    before = stamp(src)
    require(shutil.disk_usage(dest.parent).free > 203 * 2**30, "Disk reserve")
    with dest.open("xb"):
        pass
    with closing(sqlite3.connect(dest.as_uri() if dest.is_absolute() else dest.resolve().as_uri(),
                                 uri=True)) as conn:
        conn.execute("PRAGMA cache_size=-131072")
        conn.execute("ATTACH DATABASE ? AS src", (src.as_uri() + "?mode=ro",))
        conn.execute("CREATE TABLE lookup(name TEXT, id INTEGER, PRIMARY KEY(name,id)) WITHOUT ROWID")
        conn.execute("CREATE TABLE receipt(binding TEXT, n INTEGER)")
        end = evidence.execute("SELECT max(id) FROM witness").fetchone()[0] or 0
        for start in range(0, end, 500000):
            require(shutil.disk_usage(dest.parent).free > 202 * 2**30, "Disk reserve")
            conn.execute("""INSERT INTO lookup SELECT replace(label,' ',''),id FROM src.witness
                            WHERE id>? AND id<=? AND length(label)>=6 AND place<>''""",
                         (start, start + 500000))
            conn.commit()
        require(before == stamp(src), "Changed evidence during indexing")
        n = conn.total_changes
        conn.execute("INSERT INTO receipt VALUES (?,?)", (json.dumps(before), n))
        conn.commit()
        return n


class NameIndex:
    """Verify the paired database once, then read only bounded, exact-name buckets."""

    def __init__(self, evidence, path):
        self.evidence = evidence
        self.index = ro(path)
        try:
            receipts = self.index.execute("SELECT binding FROM receipt").fetchall()
            require(len(receipts) == 1 and json.loads(receipts[0][0]) == stamp(_source(evidence)),
                    "Stale or incomplete name index")
        except Exception:
            self.index.close()
            raise

    def close(self):
        self.index.close()

    def search(self, item):
        """Keep conflicting claims visible. A second address is never a positive site vote."""
        place = item["place"].split("|")
        name = item["label"].replace(" ", "")
        if len(place) != 3 or not all(place) or len(name) < 6:
            return {}
        ids = list(self.index.execute("SELECT id FROM lookup WHERE name=? LIMIT 257", (name,)))
        if not ids or len(ids) > 256:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = self.evidence.execute(f"""SELECT w.id,w.donor,p.filing,w.ein,w.yr,w.place,w.label
            FROM witness w CROSS JOIN payment p ON p.id=w.id WHERE w.id IN ({marks})
            AND w.donor=p.donor AND p.reported=w.ein""", [i for i, in ids])
        by_owner = defaultdict(list)
        for gid, donor, filing, owner, year, addr, label in rows:
            fields = addr.split("|")
            if (len(fields) != 3 or not year or abs(year - item["year"]) > 4
                    or label.replace(" ", "") != name or owner in item["donors"]
                    or donor == owner or not valid_ein(donor) or not valid_ein(owner)
                    or gid in item["excluded_ids"] or filing in item["filings"]
                    or donor in item["donors"] or fields[0][:2] != place[0][:2]
                    or (fields[0] != place[0] and fields[1] != place[1])):
                continue
            by_owner[owner].append(dict(grant=gid, donor=donor, filing=filing, year=year,
                                        same_site=addr == item["place"]))
        if len(by_owner) > 5:
            return {}
        return {e: refs for e, refs in sorted(by_owner.items())
                if any(z["same_site"] for z in refs) or len({z["donor"] for z in refs}) >= 2}
