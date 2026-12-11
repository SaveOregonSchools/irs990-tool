"""Compact, resumable search indexes derived from the immutable release."""

import hashlib
import inspect
import time
from pathlib import Path

import grant_evidence_keys as keys
import grant_reported_ein
from release_bundle import require, utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS profile(
  k INTEGER PRIMARY KEY, place TEXT, label TEXT, ein TEXT, yr INTEGER, kind TEXT, ref TEXT, active INTEGER);
CREATE TABLE IF NOT EXISTS witness(
  id INTEGER PRIMARY KEY, place TEXT, label TEXT, ein TEXT, yr INTEGER, donor TEXT, canonical INTEGER);
CREATE TABLE IF NOT EXISTS subject(
  id INTEGER PRIMARY KEY, place TEXT, label TEXT, masked INTEGER);
CREATE TABLE IF NOT EXISTS risk(
  id INTEGER, reason TEXT, PRIMARY KEY(id,reason)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS version(phase TEXT PRIMARY KEY,sha TEXT);
"""

# Restrict dated legal evidence and donor votes to canonical filings. Keep
# reported contradictions in the index, even when ineligible as support.
RETURNS = """
INSERT INTO profile
SELECT r.rowid,site(r.us_address_line1,r.us_address_line2,r.city,r.state,r.zip),
       label_key(coalesce(f.legal_name,r.org_name)),valid_ein(r.ein),c.tax_year,
       'return',r.filing_id,1
  FROM source.returns r
  JOIN source.canonical_by_ein_year c ON c.filing_id=r.filing_id AND c.ein=r.ein
  LEFT JOIN source.grant_filer_name_source f ON f.filing_id=r.filing_id AND f.ein=r.ein
 WHERE r.rowid BETWEEN ? AND ? AND r.us_address_line1 IS NOT NULL
   AND r.state IS NOT NULL AND r.zip IS NOT NULL AND c.tax_year IS NOT NULL
"""

REGISTER = """
INSERT INTO profile
SELECT -identity_id,site(street,NULL,city,state,zip5),label_key(display_name),valid_ein(ein),
       NULL,source,identity_key,CASE WHEN status='01' THEN 1 ELSE 0 END
  FROM work.org_identity
 WHERE identity_id BETWEEN ? AND ? AND source IN ('bmf_name','bmf_sort_name')
"""

# Older returns sometimes split the legal name into the legacy DBA column.
# This alternate is a search lead only until the actual XML lines verify it.
CONTINUATIONS = """
INSERT INTO profile(place,label,ein,yr,kind,ref,active)
SELECT site(r.us_address_line1,r.us_address_line2,r.city,r.state,r.zip),
       label_key(r.org_name||' '||r.dba_name),valid_ein(r.ein),c.tax_year,
       'continuation',r.filing_id,1
  FROM source.returns r
  JOIN source.canonical_by_ein_year c ON c.filing_id=r.filing_id AND c.ein=r.ein
  LEFT JOIN source.grant_filer_name_source f ON f.filing_id=r.filing_id AND f.ein=r.ein
 WHERE r.rowid BETWEEN ? AND ? AND r.dba_name<>'' AND f.filing_id IS NULL
   AND r.us_address_line1 IS NOT NULL AND c.tax_year IS NOT NULL
"""

WITNESSES = """
INSERT INTO witness
SELECT p.id,site(p.street,p.line2,p.city,p.state,p.zip),label_key(p.label),
       valid_ein(p.reported),p.yr,valid_ein(p.donor),
       CASE WHEN c.filing_id IS NOT NULL AND p.reported<>'' AND p.yr=c.tax_year
         AND p.source NOT LIKE 'filed_%' AND p.source<>'ai_assisted'
         AND p.status<>'conflicting_ein_match'
         AND label_key(trim(coalesce(p.name1,'')||' '||coalesce(p.name2,'')))=label_key(p.label)
         AND coalesce(p.flags,'') NOT LIKE '%disagree%'
         AND (p.live='' OR p.live=valid_ein(p.reported)) THEN 1 ELSE 0 END
  FROM payment p LEFT JOIN source.canonical_by_ein_year c
    ON c.filing_id=p.filing AND c.ein=p.donor
 WHERE p.id BETWEEN ? AND ? AND p.reported<>'' AND p.yr IS NOT NULL
   AND p.label<>'' AND p.street<>'' AND p.zip<>'' AND valid_ein(p.reported)<>''
"""

# Deterministic one-in-503 masked controls. The model and adjudication archive
# never participate in this sample. The target donor is excluded from its votes.
SUBJECTS = """
INSERT INTO subject
SELECT id,site(street,line2,city,state,zip),label_key(label),reported<>''
  FROM payment WHERE id BETWEEN ? AND ? AND
    ((live='' AND reported='' AND status='unresolved' AND method='none' AND source='deterministic')
     OR (id%503=37 AND reported<>'' AND valid_ein(reported)<>'' AND valid_ein(reported)<>donor))
"""

SELF = """
INSERT INTO risk
SELECT id, 'self_link' FROM payment WHERE id BETWEEN ? AND ?
  AND live<>'' AND live=donor
UNION ALL
SELECT id, 'reported_self' FROM payment WHERE id BETWEEN ? AND ?
  AND reported<>'' AND valid_ein(reported)=donor AND donor<>''
"""

# Cheap prefilter. Resolve the actual legal name of an apparent campus or
# foundation before clearing any suspect link. Review flags never rewrite it.
ROLE = """
INSERT INTO risk
SELECT id, 'different_role' FROM payment WHERE id BETWEEN ? AND ?
 AND live<>'' AND reported='' AND label<>'' AND live_name<>'' AND label<>live_name
 AND source NOT LIKE 'filed_%' AND (method LIKE 'address_%' OR method='none'
     OR method LIKE 'name_%' OR source IN ('ai_assisted','reported_ein_rule'))
 AND role_conflict(label,live_name)
"""

INDEXES = {
    "profile_site": "profile(place,label,ein,yr) WHERE place<>''",
    "profile_area": "profile(substr(place,1,7),label,ein) WHERE place<>''",
    "witness_site": "witness(place,label,yr,ein) WHERE place<>''",
}


def modules_hash(*modules):
    h = hashlib.sha256()
    for module in modules:
        # A checkout on Windows can use CRLF. Compare the actual Python
        # source while ignoring only the platform line endings.
        h.update(Path(inspect.getfile(module)).read_text(encoding="utf8").encode())
    return h.hexdigest()


def version(db, phase, sha):
    db.execute("INSERT OR IGNORE INTO version VALUES (?,?)", (phase, sha))
    require(
        db.execute("SELECT sha FROM version WHERE phase=?", (phase,)).fetchone()[0] == sha,
        f"{phase} logic changed. Use a fresh evidence run.",
    )
    db.commit()


def register(db):
    db.create_function("label_key", 1, keys.name_key, deterministic=True)
    db.create_function("valid_ein", 1, keys.valid_ein, deterministic=True)
    db.create_function("site", 5, keys.site, deterministic=True)
    db.create_function(
        "role_conflict",
        2,
        lambda a, b: int(keys.relationship(keys.name_key(a), keys.name_key(b)) == "different_role"),
        deterministic=True,
    )


def build(db, root, reserve):
    import sys

    from stage_grant_evidence import CHUNK, advance, checkpoint, space

    require(checkpoint(db, "payments")[1], "Payments incomplete")
    db.executescript(SCHEMA)
    version(db, "index", modules_hash(keys, grant_reported_ein, sys.modules[__name__]))
    register(db)
    last = checkpoint(db, "payments")[0]
    bounds = db.execute("SELECT coalesce(max(rowid),0) FROM source.returns").fetchone()[0]
    bmf = db.execute("SELECT coalesce(max(identity_id),0) FROM work.org_identity").fetchone()[0]
    for key, end, statements in [
        ("legal", bounds, [RETURNS]),
        ("continuations", bounds, [CONTINUATIONS]),
        ("register", bmf, [REGISTER]),
        ("evidence", last, [WITNESSES, SUBJECTS, SELF, ROLE]),
    ]:
        start, done, elapsed = checkpoint(db, key)
        if done:
            continue
        for low in range(start + 1, end + 1, CHUNK):
            space(root, reserve)
            tick = time.monotonic()
            high = min(end, low + CHUNK - 1)
            for sql in statements:
                db.execute(sql, (low, high) * (2 if sql == SELF else 1))
            elapsed += time.monotonic() - tick
            advance(db, key, high, high == end, elapsed)
            if low == start + 1 or high == end or high % 1000000 == 0:
                print(utc(), key, high, "/", end, round(elapsed, 1), "seconds", flush=True)
        if not end:
            advance(db, key, 0, True, elapsed)
    for name, ddl in INDEXES.items():
        if not checkpoint(db, name)[1]:
            # A whole sort can temporarily consume several GiB.
            space(root, reserve + 6)
            tick = time.monotonic()
            db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {ddl}")
            advance(db, name, 1, True, time.monotonic() - tick)
            print(utc(), name, "ready", flush=True)
