from contextlib import closing
import sqlite3

import pytest

from grant_final_rules import dated_proof, decision, filing_conflict, intake, site_issue

OWNER = "548941231"
PLACE = "OR97201|PORTLAND|1 MAIN ST"
NAME = "FIR TREE CENTER"


def payment(ein=OWNER, **extra):
    return dict(verified=True, reported=ein, filing="T", canonical="T", donor="459183271",
                name1=NAME, year=2022, **extra)


def test_filed_and_missing_are_distinct():
    make = lambda *rows: intake(dict(grants=rows, verified=True))[1]
    assert make(payment())["level"] == "A"
    for invalid in ("000000000", "123456789", "bad548941231", "00-2345678"):
        assert make(payment(invalid)) is None
        assert make(payment(), payment(invalid))["reason"] == "invalid_or_mixed_filed_ein"
    for row in [payment("459183271"), payment(recipient_person_nm="X")]:
        assert make(row)["level"] == "E" and not make(row)["ein"]
    assert make(payment(), payment(""))["reason"] == "invalid_or_mixed_filed_ein"
    assert make(payment("", country="MX"))["level"] == "F"
    assert make(payment("")) is None
    with pytest.raises(ValueError):
        decision("D", "model", ein=OWNER)


def proof(years, reports=(), active=False, target=(2022,), superseded=(), **extras):
    item = dict(years=target, place=PLACE, label=NAME, donors=["459183271"],
                target_donors=["459183271"], ids=[7], excluded_ids=[7], filings=["T"])
    headers = {str(y): dict(ein=OWNER, name=NAME, place=PLACE, year=y, issue="")
               for y in years}
    for h in headers.values():
        h.update(extras)
    candidate = dict(returns=[dict(kind="returns_org_name", filing=str(y), year=y) for y in years],
                     bmf=[dict(kind="bmf_name", status="01" if active else "03", name=NAME, place=PLACE)])
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE canonical_by_ein_year(ein, tax_year, filing_id)")
        filings = [(OWNER, y, str(y)) for y in years]
        filings.extend((r["donor"], r["year"], r["filing"]) for r in reports)
        db.executemany("INSERT INTO canonical_by_ein_year VALUES(?,?,?)",
                       (r for r in filings if r[2] not in superseded))
        return dated_proof(db, item, OWNER, candidate, headers, reports)


def witness(donor="912831245", gid=1, year=2022):
    return dict(donor=donor, id=gid, filing="OUT" + str(gid), ein=OWNER, place=PLACE,
                label=NAME, year=year)


def test_independent_sources_and_year_coverage():
    assert proof([2022, 2023])["level"] == "B"
    assert proof([2022], [witness()])["level"] == "B"
    assert proof([2021], active=True)["level"] == "C"
    assert proof([], [witness(), witness("483322224", 2)], active=True)["level"] == "C"
    assert not proof([2021, 2023])
    assert not proof([2023], active=True)
    assert not proof([], [witness(year=2023), witness("483322224", 2, 2023)], active=True)
    assert not proof([2022, 2023], target=(2016, 2022))
    assert not proof([2022], [witness(gid=7)])
    assert not proof([2022], [witness("459183271")])
    assert not proof([2022], [witness(OWNER)])
    assert not proof([2022, 2023], issue="wrong filing")
    assert not proof([2022, 2023], place=PLACE + " STE 4")
    assert not proof([], [witness(), witness(gid=2)], active=True)


def test_superseded_returns_and_donors_never_count():
    assert not proof([2022, 2023], superseded={"2022"})
    assert not proof([2022], [witness()], superseded={"OUT1"})
    assert proof([2022, 2023], active=True, superseded={"2023"})["level"] == "C"
    result = proof([2023], [witness(), witness(gid=2, year=2023)], active=True)
    assert result["proof"]["2022"]["donors"] == [1]


def test_shared_sites_include_off_list_legal_names_and_only_current_returns():
    item = dict(years=[2022], place=PLACE, label=NAME)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""CREATE TABLE canonical_by_ein_year(ein, tax_year, filing_id);
            CREATE TABLE profile(place,label,ein,yr,kind,ref,active);
            CREATE INDEX profile_site ON profile(place,label,ein,yr) WHERE place<>'';
            INSERT INTO canonical_by_ein_year VALUES('548941231',2022,'M');""")
        db.execute("INSERT INTO profile VALUES(?,?,?,2022,'return','M',1)", (PLACE,NAME,OWNER))
        db.execute("INSERT INTO profile VALUES(?,?,?,2022,'return','R',1)", (PLACE,"BLUE BIRD","781234561"))
        assert not site_issue(db, db, item, OWNER)
        db.execute("INSERT INTO canonical_by_ein_year VALUES('781234561',2022,'R')")
        assert site_issue(db, db, item, OWNER) == "shared_site_first_filing"
        db.execute("INSERT INTO canonical_by_ein_year VALUES(?,2020,'P')", (OWNER,))
        assert not site_issue(db, db, item, OWNER)
        db.execute("UPDATE profile SET label=? WHERE ref='R'", (NAME + " FOUNDATION",))
        assert site_issue(db, db, item, OWNER) == "shared_site_related_identity"
        db.execute("UPDATE profile SET place=? WHERE ref='R'", (PLACE + " STE 4",))
        assert not site_issue(db, db, item, OWNER)
        db.execute("UPDATE profile SET kind='bmf_name' WHERE ref='M'")
        db.execute("INSERT INTO profile VALUES(?,?,?,NULL,'bmf_name','U',1)", (PLACE,"OTHER","781234562"))
        assert site_issue(db, db, item, OWNER) == "shared_site_no_same_year_return"


@pytest.mark.parametrize("name", ["Under the Health Insurance Portability and Account",
                                  "284 nonprofit agencies that feed hungry people",
                                  "Various foodshelves", "River Trust 2021 Grants"])
def test_anonymous_schedules_never_enter_inference(name):
    row = dict(payment(""), name1=name, donor_name="RIVER TRUST")
    assert intake(dict(grants=[row], verified=True))[1]["level"] == "F"


def test_public_versus_private_filing():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""CREATE TABLE returns(ein, filing_id, tax_year, return_type);
                       CREATE VIEW canonical_by_ein_year AS SELECT * FROM returns;
                       INSERT INTO returns VALUES('548941231','F',2022,'990-PF');""")
        original = dict(grants=[payment("", other_fields={"RecipientFoundationStatusCd": ["PC"]})])
        assert filing_conflict(db, original, OWNER) == "foundation_status_conflict"
        original["grants"][0]["year"] = 2018
        assert not filing_conflict(db, original, OWNER)
