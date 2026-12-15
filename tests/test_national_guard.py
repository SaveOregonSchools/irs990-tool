"""Small payment release with raw donor evidence and protected prior decisions."""
import json
import sqlite3

import pytest

import grant_national_guard as guard
from grant_field_stage import FIELDS
from risk_network_changes import Reserve


@pytest.mark.parametrize("history,expected", [
    ([(2024, 2024), (2025, None)], 2024),
    ([(2024, "2024"), (2025, 2024)], 2024),
    ([(2024, 1980), (2025, 2024)], None),
    ([(2023, None), (2024, 2024)], None),
    ([(2020, 0), (2019, "N/A")], None),
    ([], None),
])
def test_formation_requires_consistent_history(history, expected):
    assert guard.formation_year(history) == expected


def test_conflicts_and_controls():
    base = dict(name="EDUCATION FUND", state="MA", assigned_state="ME", proposed="123456788",
                reported="", period_end="2024-03-31", formation=2024, states={"ME"})

    def check(**kw):
        return guard.national_reason(**dict(base, **kw))

    assert not check()  # A fiscal year that crosses into 2024 is not evidence of a date conflict.
    assert not check(period_end="2022-02-30")
    assert check(period_end="2023-12-31") == "national_hold_before_formation"
    assert check(reported="90-1234567", site_support=True) == "national_hold_different_filed_ein"
    assert not check(reported="12-3456788", competing=True)
    assert not check(reported="123456789")  # placeholder
    assert check(name="AYCO") == "national_hold_short_name"
    assert not check(name="AYCO", states={"MA", "ME"})
    assert not check(name="AYCO", site_support=True)
    assert not check(name="AYCO", assigned_state="")
    assert not check(name="AYCO", state="")
    assert not check(name="AYCO", reported=base["proposed"])


def test_unique_site_needs_independent_contemporaneous_donors():
    def evidence(*rows):
        return guard._support(rows, "YOUTH FUND", "700000001", 2021, "700000009")

    first = (2019, "700000002", "700000005", "THE YOUTH FUND INC", 42)
    other = (2023, "700000003", "700000005", "YOUTH FUND", 43)
    assert evidence(first, other)[1] == {"700000002": ("700000005", 42), "700000003": ("700000005", 43)}
    for second in [first, (2021, "700000001", *other[2:]), (2018, *other[1:]), (2024, *other[1:]),
                   (*other[:3], "YOUTH FUNDRAISING", 45)]:
        assert evidence(first, second) == (False, {})
    assert evidence(first, other, (2020, "700000004", "700000006", "TENANT", 4)) == (False, {})
    assert evidence(first, other, (2020, "700000004", "700000009", "YOUTH FUND", 4)) == (True, {})


@pytest.fixture
def projection(tmp_path):
    db = sqlite3.connect(":memory:")
    db.executescript(f"""
        ATTACH ':memory:' AS src;
        CREATE TABLE src.returns(filing_id PRIMARY KEY,ein,tax_year,state,us_address_line1,
            us_address_line2,city,zip,period_end);
        CREATE TABLE src.irs990_root(filing_id PRIMARY KEY,formation_yr);
        CREATE TABLE src.grants(id INTEGER PRIMARY KEY,filing_id,filer_ein,recipient_ein,
            business_name_line1_txt,business_name_line2_txt,us_address_line1_txt,us_address_line2_txt,
            us_city_nm,us_state_abbreviation_cd,us_zip_cd,cash_grant_amt,non_cash_assistance_amt);
        CREATE TABLE src.grant_recipient_resolved(grant_id INTEGER PRIMARY KEY,resolved_ein,
            resolved_state,match_method);
        CREATE TABLE payment(id INTEGER PRIMARY KEY,filing_id,grantor_ein,yr,amount,recipient_ein,
            sig,method,confidence,recipient_name,pending);
        CREATE TABLE effective(id INTEGER PRIMARY KEY,filing,yr,amount,actor,requested,applied,
            foreign_fields,previous,chosen,reported,input_ein,reason,hold,old_sig,sig,{','.join(FIELDS)});
        CREATE TABLE ledger(id INTEGER PRIMARY KEY,actor,previous,chosen,reason,evidence,approved);
        INSERT INTO src.returns VALUES('org','700000009',2024,'OR','11 Main',NULL,'Portland','97216',NULL);
        INSERT INTO src.irs990_root VALUES('org',2010);
    """)
    for gid in range(1, 13):
        donor = f"8000000{gid:02d}"
        filing = f"F{gid}"
        supplied = "700000005" if gid in (2, 3, 5) else None
        method = guard.NATIONAL if gid not in (2, 3, 11) else "as_filed"
        label = "AYCO" if gid in (1, 6, 7, 8, 9, 10, 11) else "YOUTH FUND"
        street = "25 First St" if label == "AYCO" else "16 Second St"
        db.execute("INSERT INTO src.returns VALUES(?,?,2021,NULL,NULL,NULL,NULL,NULL,?)",
                   (filing, donor, "2009-12-31" if gid == 6 else "2021-12-31"))
        db.execute("INSERT INTO src.grants VALUES(?,?,?,?,?,NULL,?,NULL,'Latham','NY','12110',100,5)",
                   (gid, filing, donor, supplied, label, street))
        db.execute("INSERT INTO src.grant_recipient_resolved VALUES(?,'700000009','OR',?)", (gid, method))
        db.execute("INSERT INTO payment VALUES(?,?,?,2021,105,'700000009',zeroblob(20),?,.88,'Portland',?)",
                   (gid, filing, donor, method, int(gid == 7)))
    db.executescript("""
        INSERT INTO effective(id,chosen) VALUES(8,'700000009');
        INSERT INTO ledger(id,chosen) VALUES(9,'700000009');
        UPDATE src.grants SET us_address_line2_txt='Suite 7' WHERE id=12;
        UPDATE src.grants SET recipient_ein='700000009',us_address_line2_txt='Unit 2' WHERE id=10;
    """)
    try:
        yield db, Reserve(tmp_path, .001)
    finally:
        db.close()


def reviewed():
    return dict(id=1, filing="F1", grantor="800000001", amount=105, previous="700000009",
                label="AYCO", site="NY12110|LATHAM|25 1ST ST")


def test_payments_ledger_idempotence_and_protections(projection):
    db, reserve = projection
    before = db.execute("SELECT * FROM src.grants ORDER BY id").fetchall()
    report = guard.apply(db, reserve, reviewed=[reviewed()])
    assert report["removed_links"] == 4 and report["removed_dollars"] == 420
    assert db.execute("SELECT id,method FROM payment WHERE recipient_ein='' ORDER BY id").fetchall() == [
        (1, guard.REVIEWED), (4, "national_hold_competing_site"),
        (5, "national_hold_different_filed_ein"), (6, "national_hold_before_formation")]
    assert db.execute("SELECT input_ein,reported,chosen FROM effective WHERE id=5").fetchone() == (
        "700000005", "700000005", "")
    assert db.execute("SELECT count(*),sum(amount),sum(pending),count(confidence) FROM payment").fetchone() == (
        12, 1260, 1, 8)
    proof = json.loads(db.execute("SELECT evidence FROM ledger WHERE id=4").fetchone()[0])
    assert len(proof["witnesses"]) == 2
    assert db.execute("SELECT * FROM src.grants ORDER BY id").fetchall() == before
    assert guard.apply(db, reserve)["removed_links"] == 0


def test_stale_or_duplicate_instructions_stop_the_transaction(projection):
    db, reserve = projection
    db.commit()
    with pytest.raises(ValueError, match="Repeated"):
        guard.apply(db, reserve, reviewed=[reviewed(), reviewed()])
    with pytest.raises(ValueError, match="does not match"):
        with db:
            guard.apply(db, reserve, reviewed=[dict(reviewed(), amount=1000)])
    with pytest.raises(ValueError, match="held"):
        with db:
            guard.apply(db, reserve, reviewed=[dict(reviewed(), id=7)])
    assert not db.execute("SELECT id FROM payment WHERE recipient_ein=''").fetchall()


def test_stage_is_a_fresh_copy_and_fails_closed_on_reuse(projection, tmp_path, monkeypatch):
    from contextlib import closing

    import stage_national_grants as stage
    from release_bundle import digest, stamp, ro

    db, _ = projection
    main, index = tmp_path / "main.db", tmp_path / "prior.db"
    out = tmp_path / "candidate"
    db.execute("DELETE FROM effective")
    db.execute("DELETE FROM ledger")
    db.execute("UPDATE payment SET method='protected' WHERE id IN (8,9)")
    db.commit()
    with closing(sqlite3.connect(main)) as raw, closing(sqlite3.connect(index)) as prior:
        db.backup(raw, name="src")
        db.backup(prior)
        prior.executescript("""
            CREATE TABLE metadata(version,main_stamp,complete,rule_version);
            CREATE TABLE summary(grants,linked,dollars,linked_dollars,created);
            INSERT INTO summary VALUES(12,12,1260,1260,NULL);
        """)
        prior.execute("INSERT INTO metadata VALUES(?,?,1,?)",
                      (stage.VERSION, json.dumps(stamp(main)), stage.RULESET))
        prior.commit()
    parent = {"release_id": "fixture", "files": {
        "main": {"path": str(main), "sha256": digest(main)},
        "grant_review": {"path": str(index), "sha256": digest(index)}}}
    monkeypatch.setattr(stage.rb, "verify", lambda manifest: manifest["files"])
    report = stage.project(parent, out, [reviewed()], .001)
    assert report["totals"] == [12, 8, 1260, 840]
    assert report["national"]["reasons"][guard.REVIEWED] == 1
    with closing(ro(report["path"])) as staged:
        assert staged.execute("SELECT count(*) FROM ledger").fetchone()[0] == 4
    with pytest.raises(ValueError, match="new staging directory"):
        stage.project(parent, out, [reviewed()], .001)
    report["national"]["version"] = "obsolete"
    stage.rb.write(out / "projection.json", report)
    with pytest.raises(ValueError, match="outdated national"):
        stage.graph(parent, out, .001)
    assert not (out / "review-network").exists()
    with pytest.raises(ValueError, match="does not match"):
        stage.project(parent, tmp_path / "stale", [dict(reviewed(), previous="000000000")], .001)
    assert not (tmp_path / "stale" / "grant-review.sqlite").exists()
    assert all(digest(row["path"]) == row["sha256"] for row in parent["files"].values())
