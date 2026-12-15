"""Versioned monthly grant projection. Writes only new, private staging files."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3

from release_bundle import digest, load, require, stamp, utc
from risk_network_changes import Reserve

VERSION = "monthly-grant-fields-1"
RULESET = "grant-fields-1"
INDEXES = {
    "payment_in": "recipient_ein,yr,id",
    "payment_out": "grantor_ein,yr,id",
    "payment_filing": "filing_id,id",
    "payment_group": "sig,id",
}


def attach(db, name, path):
    require(name.isidentifier(), "Unsafe input alias")
    db.execute(f"ATTACH ? AS {name}", (Path(path).resolve(strict=True).as_uri() + "?mode=ro",))


def prepare(main, target, min_free_gib):
    """Never mutate a published index. Build a fresh projection under a private name."""
    target = Path(target)
    reserve = Reserve(target.parent, min_free_gib)
    reserve.check()
    original = stamp(main)
    tmp = target.with_name(target.name + ".building")
    require(not target.exists() and not target.is_symlink() and not tmp.is_symlink(), "Staging output is occupied")
    with tmp.open("xb"):
        pass
    db = sqlite3.connect(tmp.resolve().as_uri() + "?mode=rw", uri=True)
    db.execute("PRAGMA cache_size=-144000")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA threads=2")
    db.executescript("""
        CREATE TABLE payment(id INTEGER PRIMARY KEY,filing_id TEXT NOT NULL,grantor_ein TEXT NOT NULL,
            yr INTEGER NOT NULL,amount NUMERIC NOT NULL,recipient_ein TEXT NOT NULL,sig BLOB NOT NULL,
            method TEXT NOT NULL,confidence REAL,recipient_name TEXT,pending INTEGER NOT NULL DEFAULT 0,
            CHECK(length(sig)=20),CHECK(pending IN (0,1)));
        CREATE TABLE metadata(version TEXT,main_stamp TEXT,complete INTEGER,rule_version TEXT,created TEXT);
        CREATE TABLE summary(grants INTEGER,linked INTEGER,dollars NUMERIC,linked_dollars NUMERIC,created TEXT);
    """)
    db.execute("INSERT INTO metadata VALUES(?,?,0,?,?)", (VERSION, json.dumps(original), RULESET, utc()))
    db.commit()
    attach(db, "src", main)
    return db, tmp, reserve, original


def verify_totals(db, expected, bmf_dir=None):
    row = db.execute("""SELECT count(*),sum(recipient_ein<>''),sum(amount),sum((recipient_ein<>'')*amount),
            sum(recipient_ein<>'' AND (recipient_ein=grantor_ein OR length(recipient_ein)<>9
            OR recipient_ein GLOB '*[^0-9]*' OR recipient_ein IN ('000000000','111111111','222222222',
            '333333333','444444444','555555555','666666666','777777777','888888888','999999999',
            '123456789','987654321'))) FROM payment""").fetchone()
    require(row[4] == 0, f"Invalid or self-linked recipients: {row[4]}")
    require(row[:4] == tuple(expected), f"Unbalanced payment projection {row[:4]} vs {expected}")
    registry_exceptions(db, bmf_dir)
    require(not db.execute("""SELECT 1 FROM effective f LEFT JOIN payment p ON p.id=f.id
            WHERE p.id IS NULL OR f.chosen<>p.recipient_ein OR f.filing<>p.filing_id
            OR f.sig<>p.sig OR f.amount<>p.amount OR f.yr<>p.yr LIMIT 1""").fetchone(),
            "Corrected grants disagree with indexed payments")
    db.execute("INSERT INTO summary VALUES (?,?,?,?,?)", (*expected, utc()))
    db.commit()


def registry_exceptions(db, bmf_dir):
    """A trusted prior link can have a zero prefix. Require active BMF evidence for each use."""
    import csv
    from grant_evidence_keys import name_key, site
    db.execute("""CREATE TABLE IF NOT EXISTS registry_exception(id INTEGER PRIMARY KEY,ein TEXT,
                  file TEXT,sha256 TEXT,line INTEGER)""")
    rows = list(db.execute("""SELECT p.id,p.recipient_ein,g.business_name_line1_txt,g.business_name_line2_txt,
            g.us_address_line1_txt,g.us_address_line2_txt,g.us_city_nm,g.us_state_abbreviation_cd,g.us_zip_cd
            FROM payment p CROSS JOIN src.grants g ON g.id=p.id WHERE p.recipient_ein GLOB '00*'"""))
    if not rows:
        return
    require(bmf_dir, "Zero-prefixed grant identifiers require a registry")
    wanted = {row[1] for row in rows}
    records = {}
    for file in sorted(Path(bmf_dir).glob("eo[1-4].csv")):
        with file.open(encoding="utf-8-sig", newline="") as stream:
            lines = csv.DictReader(stream)
            for item in lines:
                eid = item["EIN"]
                if eid > max(wanted):
                    break  # BMF regional files are ordered by EIN.
                if eid in wanted and item["STATUS"] == "01":
                    require(eid not in records, "Multiple registry owners")
                    records[eid] = item, str(file), digest(file), lines.line_num
    for gid, eid, first, second, a, b, city, state, postal in rows:
        require(eid in records, f"Missing registry proof for grant {gid}")
        owner, path, sha, line = records[eid]
        place = site(a, b, (city or "").upper().replace("SO ", "SOUTH ", 1), state, postal)
        require(name_key(" ".join(filter(None, (first, second)))) == name_key(owner["NAME"]) and place
                and place == site(owner["STREET"], "", owner["CITY"], owner["STATE"], owner["ZIP"]),
                f"Registry site or name conflict for grant {gid}")
        db.execute("INSERT OR REPLACE INTO registry_exception VALUES(?,?,?,?,?)", (gid,eid,path,sha,line))


def finish(db, tmp, reserve, original, main, target, expected, bmf_dir=None):
    try:
        verify_totals(db, expected, bmf_dir)
        for name, columns in INDEXES.items():
            reserve.check()
            print(utc(), "Index", name, flush=True)
            db.execute(f"CREATE INDEX {name} ON payment({columns})")
        db.execute("CREATE INDEX effective_name ON effective(business_name_line1_txt COLLATE NOCASE,id)")
        db.execute("CREATE INDEX effective_reason ON effective(reason,id)")
        db.execute("PRAGMA analysis_limit=1000")
        db.execute("ANALYZE main")
        require(db.execute("PRAGMA main.quick_check").fetchone()[0] == "ok", "Invalid staging index")
        require(stamp(main) == original, "Grant source changed during staging")
        reserve.check()
        db.execute("UPDATE metadata SET complete=1")
        db.commit()
    finally:
        db.close()
    require(not target.exists(), "Target appeared during build")
    tmp.rename(target)
    return dict(verified=True, path=str(target), stamp=stamp(target), source=original,
                version=VERSION, totals=list(expected), ai_enabled=False, finished=utc())


def copy_fields(db, alias):
    # The historical table contains evidence-backed NULLs, not nullable patches.
    db.execute(f"CREATE TABLE effective AS SELECT * FROM {alias}.effective ORDER BY id")
    db.execute("CREATE UNIQUE INDEX effective_id ON effective(id)")
    db.execute(f"CREATE TABLE ledger AS SELECT * FROM {alias}.ledger ORDER BY id")
    db.execute("CREATE UNIQUE INDEX ledger_id ON ledger(id)")
    db.commit()


def guard_projection(db, reserve, expected):
    """Rescreen all automatic national links, including unchanged resolver rows.

    A new filing by another donor can contradict an older link. The guard only
    removes unsupported links. Reconcile its deltas against the resulting index
    in verify_totals instead of trusting a new count as the baseline.
    """
    import grant_national_guard as national

    result = national.apply(db, reserve)
    require(result["version"] == national.VERSION, "Unexpected national grant policy")
    grants, linked, dollars, linked_dollars = expected
    return result, [grants, linked - result["removed_links"], dollars, linked_dollars - result["removed_dollars"]]


def source_parity(main, historic):
    """Require a lossless mapping when attaching a separately rebuilt grant history."""
    with closing(sqlite3.connect(Path(main).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        attach(db, "source", historic)
        columns = [z[1] for z in db.execute("PRAGMA source.table_info(grants)")]
        require(columns and all(c.isidentifier() for c in columns), "Bad grant schema")
        tests = " OR ".join(f"g.{c} IS NOT s.{c}" for c in columns)
        count, errors = db.execute(f"""SELECT count(*),sum({tests}) FROM main.grants g NOT INDEXED
                LEFT JOIN source.grants s ON s.id=g.id""").fetchone()
        require(not errors and count == db.execute("SELECT count(*) FROM source.grants").fetchone()[0],
                "Source populations differ")
        return dict(main=stamp(main), historic=stamp(historic), rows=count, errors=errors)


def bootstrap(main, target, inputs, min_free_gib=200):
    """Index the verified historical outcome once. The old release stays independently readable."""
    from grant_national_guard import NATIONAL

    path = Path(inputs["review"])
    receipt = load(path.with_name("published.json"))
    require(receipt["version"] == RULESET and digest(path) == receipt["digest"], "Changed historical field review")
    require(digest(inputs["prior"]) == receipt["previous_plan"], "Changed prior decision plan")
    for name in ("prior", "base", "historic"):
        file = Path(inputs[name])
        require([file.stat().st_size, file.stat().st_mtime_ns] == receipt["stamps"][file.name],
                f"Unpaired historical file {name}")
    parity = load(inputs["parity"]) if inputs.get("parity") else source_parity(main, inputs["historic"])
    require(parity["main"] == stamp(main) and parity["historic"] == stamp(inputs["historic"])
            and parity["errors"] == 0 and parity["rows"] > 0, "Wrong source mapping")
    db, tmp, reserve, original = prepare(main, target, min_free_gib)
    try:
        for name in ("base", "prior", "review"):
            attach(db, name, inputs[name])
        copy_fields(db, "review")
        limit = db.execute("SELECT max(id) FROM base.payment").fetchone()[0]
        for first in range(0, limit, 500000):
            reserve.check()
            # Respect blank decisions. COALESCE(NULLIF(...)) applies to the previous
            # release only. A deliberate reopening in this review is authoritative.
            db.execute("""WITH rows AS (
                SELECT b.id,r.filing_id,r.grantor_ein,b.yr,b.amount,coalesce(f.sig,b.sig) sig,
                  coalesce(f.chosen,nullif(m.chosen,''),b.recipient_ein) chosen,
                  r.resolved_ein,r.resolved_org_name,r.match_method,r.confidence,
                  CASE WHEN f.id IS NULL THEN r.recipient_reported_name
                       ELSE trim(coalesce(f.business_name_line1_txt,'')||' '||coalesce(f.business_name_line2_txt,'')) END label,
                  f.reason,f.actor,f.hold,f.previous,m.chosen prior_review
                FROM base.payment b CROSS JOIN src.grant_recipient_resolved r ON r.grant_id=b.id
                LEFT JOIN prior.supervised_member m ON m.id=b.id
                LEFT JOIN review.effective f ON f.id=b.id
                WHERE b.id>? AND b.id<=? AND r.tax_year=b.yr AND coalesce(r.total_amount,0)=b.amount)
                INSERT INTO payment SELECT id,filing_id,grantor_ein,yr,amount,chosen,sig,
                   CASE WHEN reason IS NOT NULL THEN reason WHEN chosen='' THEN 'unlinked'
                        WHEN prior_review<>'' AND match_method=? THEN 'historical'
                        WHEN chosen=resolved_ein THEN coalesce(match_method,'historical') ELSE 'historical' END,
                   CASE WHEN chosen<>'' AND chosen=resolved_ein AND reason IS NULL THEN confidence END,
                   CASE WHEN chosen<>'' AND chosen=resolved_ein AND reason IS NULL
                        THEN coalesce(nullif(resolved_org_name,''),label) ELSE label END,
                   CASE WHEN actor<>'foreign' AND hold=1 AND chosen<>'' AND previous=chosen THEN 1 ELSE 0 END
                FROM rows""", (first, first + 500000, NATIONAL))
            db.commit()
            if first % 2500000 == 0:
                print(utc(), "Indexed through", first + 500000, flush=True)
        ref = receipt["after"]
        expected = [ref[k] for k in ("n", "linked_grants", "dollars", "linked_dollars")]
        guard, expected = guard_projection(db, reserve, expected)
        receipt = finish(db, tmp, reserve, original, main, target, expected, inputs.get("bmf_dir"))
        return dict(receipt, national=guard)

    finally:
        db.close()


def advance(main, prior, previous, target, bmf_dir, min_free_gib=200):
    """Retire superseded filings, replace controlled rows, and patch changed resolver results.

    Start with a private copy of the compact index. Existing B-trees stay usable
    and no full history of resolver outputs or source XML needs to be copied.
    """
    from grant_field_stage import effective_signature
    from grant_national_guard import NATIONAL
    from grant_recipient_source_reviews import CONFIRMED, PENDING, UNRESOLVED
    from grant_reported_ein import valid_ein
    from release_bundle import ro
    main, prior, previous, target = map(Path, (main,prior,previous,target))
    reserve = Reserve(target.parent, min_free_gib)
    reserve.check(previous.stat().st_size)
    inputs = [stamp(p) for p in (main,prior,previous)]
    tmp = target.with_name(target.name+".building")
    require(not target.exists() and not target.is_symlink(), "Index path occupied")
    with tmp.open("xb"):
        pass
    with closing(ro(previous)) as src, closing(sqlite3.connect(tmp.as_uri()+"?mode=rw",uri=True)) as db:
        version, bound, complete, rules = src.execute(
            "SELECT version,main_stamp,complete,rule_version FROM metadata").fetchone()
        require(complete==1 and version==VERSION and rules==RULESET and json.loads(bound)==inputs[1],
                "Prior payment release changed")
        src.backup(db,pages=4096,progress=lambda *_:reserve.check())
        db.set_progress_handler(reserve.progress,250000)
        db.execute("PRAGMA cache_size=-140000")
        db.execute("UPDATE metadata SET complete=0,main_stamp=?,created=?", (json.dumps(inputs[0]), utc()))
        db.execute("DELETE FROM summary")
        db.execute("DELETE FROM registry_exception")
        db.commit()
        attach(db, "src", main)
        attach(db, "old", prior)
        # The update runner appends immutable sources and can replace canonical
        # filings. Compare both sides so a superseded grant can never survive.
        db.executescript("""
            CREATE TEMP TABLE changed(id INTEGER PRIMARY KEY);
            CREATE TEMP TABLE retired(filing TEXT PRIMARY KEY) WITHOUT ROWID;
            INSERT INTO retired SELECT y.filing_id FROM old.canonical_by_ein_year y
                LEFT JOIN src.canonical_by_ein_year n ON n.ein=y.ein AND n.tax_year=y.tax_year
                WHERE n.filing_id IS NOT y.filing_id;
            DELETE FROM payment WHERE filing_id IN (SELECT filing FROM retired);
            INSERT INTO changed SELECT g.id FROM src.canonical_by_ein_year n
                LEFT JOIN old.canonical_by_ein_year o ON n.ein=o.ein AND n.tax_year=o.tax_year
                CROSS JOIN src.grants g ON g.filing_id=n.filing_id
                WHERE o.filing_id IS NOT n.filing_id;
            INSERT OR IGNORE INTO changed SELECT n.grant_id FROM src.grant_recipient_resolved n
                CROSS JOIN old.grant_recipient_resolved o ON n.grant_id=o.grant_id
                WHERE n.tax_year IS NOT NULL AND (n.resolved_ein IS NOT o.resolved_ein
                   OR n.resolved_org_name IS NOT o.resolved_org_name OR n.match_status IS NOT o.match_status
                   OR n.confidence IS NOT o.confidence OR n.match_method IS NOT o.match_method);
            INSERT OR IGNORE INTO changed SELECT a.grant_id FROM src.grant_recipient_ai_applied a
                LEFT JOIN old.grant_recipient_ai_applied b ON b.grant_id=a.grant_id
                WHERE a.selected_ein IS NOT b.selected_ein;
            INSERT OR IGNORE INTO changed SELECT b.grant_id FROM old.grant_recipient_ai_applied b
                LEFT JOIN src.grant_recipient_ai_applied a ON a.grant_id=b.grant_id WHERE a.grant_id IS NULL;
            INSERT OR IGNORE INTO changed SELECT id FROM effective;
            DELETE FROM effective;
            DELETE FROM ledger;
            INSERT INTO effective SELECT * FROM src.grant_monthly_fields;
            INSERT INTO ledger SELECT * FROM src.grant_monthly_ledger;
            INSERT OR IGNORE INTO changed SELECT id FROM effective;
            DELETE FROM changed WHERE id IN (SELECT id FROM effective);
            INSERT OR REPLACE INTO payment
                SELECT f.id,f.filing,r.grantor_ein,f.yr,f.amount,f.chosen,f.sig,f.reason,NULL,
                       trim(coalesce(f.business_name_line1_txt,'')||' '||coalesce(f.business_name_line2_txt,'')),
                       CASE WHEN f.actor<>'foreign' AND f.hold AND f.chosen<>'' AND f.previous=f.chosen THEN 1 ELSE 0 END
                  FROM effective f CROSS JOIN src.grant_recipient_resolved r ON r.grant_id=f.id
                 WHERE r.tax_year=f.yr AND r.filing_id=f.filing AND coalesce(r.total_amount,0)=f.amount;
        """)
        # Older monthly runs stored just "deterministic". Recover the rule
        # only when the underlying EIN still agrees and no review controls it.
        db.execute("""UPDATE payment AS p SET method=? WHERE p.method='deterministic'
            AND p.pending=0 AND p.recipient_ein<>''
            AND NOT EXISTS (SELECT 1 FROM effective f WHERE f.id=p.id)
            AND EXISTS (SELECT 1 FROM src.grant_recipient_resolved r WHERE r.grant_id=p.id
                AND r.match_method=? AND r.resolved_ein=p.recipient_ein)""", (NATIONAL, NATIONAL))
        count = 0
        db.row_factory = sqlite3.Row
        for z in db.execute("""SELECT g.*,r.tax_year AS yr,r.grantor_ein,r.total_amount AS amount,
                r.final_resolved_ein AS chosen,r.final_resolved_org_name AS owner,r.final_confidence,
                r.final_match_source,r.match_method,r.recipient_reported_name AS label,
                o.final_resolved_ein AS old_choice,o.match_method AS old_raw_method,
                p.recipient_ein AS retained,p.method AS old_method,p.pending
            FROM changed ch CROSS JOIN src.grants g ON g.id=ch.id
            CROSS JOIN src.grant_recipient_resolved_plus_ai_v1 r ON r.grant_id=g.id
            LEFT JOIN payment p ON p.id=ch.id
            LEFT JOIN old.grant_recipient_resolved_plus_ai_v1 o ON o.grant_id=ch.id
            WHERE r.tax_year IS NOT NULL"""):
            chosen = z["chosen"] or ""
            method = z["final_match_source"] or "unlinked"
            confidence = z["final_confidence"]
            if z["pending"]:
                continue
            raw = z["match_method"] or ""
            if raw == NATIONAL and method == "deterministic":
                method = NATIONAL
            # A stale applied decision must not supply a recipient for an
            # explicit hold. Independent filed reviews retain precedence.
            documentary = method in (CONFIRMED, PENDING, UNRESOLVED)
            blocked = raw.startswith("national_hold_") and not documentary
            # A policy upgrade can demote the old raw national answer to
            # reported_ein_review. Keep a separate supervised choice intact.
            if (z["old_method"] == "historical" and not documentary
                    and (blocked or method == NATIONAL or z["old_raw_method"] == NATIONAL)):
                continue
            if blocked:
                chosen, method, confidence = "", raw, None
            # A blind historical decision that differed from the old app's
            # answer must not silently revert when a candidate is rescored.
            elif z["retained"] is not None and z["retained"] != (z["old_choice"] or ""):
                if chosen == (z["old_choice"] or ""):
                    continue
                if chosen != z["retained"]:
                    chosen, method, confidence = "", "changed_evidence_review", None
            if chosen and (chosen==z["grantor_ein"] or valid_ein(chosen)!=chosen):
                chosen, method, confidence = "", "invalid_or_self", None
            db.execute("INSERT OR REPLACE INTO payment VALUES(?,?,?,?,?,?,?,?,?,?,0)",
                (z["id"],z["filing_id"],z["grantor_ein"],z["yr"],z["amount"] or 0,chosen,
                 effective_signature(dict(z)),method,confidence,(z["owner"] if chosen else "") or z["label"]))
            count += 1
        db.row_factory = None
        payment_totals = db.execute("SELECT count(*),sum(recipient_ein<>''),sum(amount),sum((recipient_ein<>'')*amount) FROM payment").fetchone()
        raw = db.execute("""SELECT count(*),sum(coalesce(g.cash_grant_amt,0)+coalesce(g.non_cash_assistance_amt,0))
                FROM src.canonical_by_ein_year y JOIN src.grants g ON g.filing_id=y.filing_id""").fetchone()
        require((payment_totals[0],payment_totals[2]) == raw, "Staged payments do not reconcile with canonical grants")
        require(not db.execute("""SELECT 1 FROM payment p LEFT JOIN src.grants g ON g.id=p.id
            WHERE g.id IS NULL OR g.filing_id<>p.filing_id OR
            coalesce(g.cash_grant_amt,0)+coalesce(g.non_cash_assistance_amt,0)<>p.amount LIMIT 1""").fetchone(),
            "Changed grant amount or source")
        guard, payment_totals = guard_projection(db, reserve, payment_totals)
        verify_totals(db,payment_totals,bmf_dir)
        require(db.execute("PRAGMA main.quick_check").fetchone()[0]=="ok","Invalid updated payment index")
        require(inputs==[stamp(p) for p in (main,prior,previous)],"Source changed during monthly index build")
        reserve.check()
        db.execute("UPDATE metadata SET complete=1")
        db.commit()
    tmp.rename(target)
    return dict(verified=True, path=str(target), stamp=stamp(target), source=inputs[0],
                version=VERSION, totals=list(payment_totals), rematched=count, national=guard,
                ai_enabled=False, finished=utc())
