from contextlib import closing
import sqlite3

import pytest

from grant_final_rules import dated_proof, decision, filing_conflict, intake, shared_site_start

OWNER = "548941231"
PLACE = "OR97201|PORTLAND|1 MAIN ST"
NAME = "FIR TREE CENTER"


def payment(ein=OWNER, **extra):
    return dict(verified=True, reported=ein, filing="T", canonical="T", donor="459183271",
                name1=NAME, year=2022, **extra)


def test_filed_and_missing_are_distinct():
    make = lambda *rows: intake(dict(grants=rows, verified=True))[1]
    assert make(payment())["level"] == "A"
    for row in [payment("000000000"), payment("459183271"), payment(recipient_person_nm="X")]:
        assert make(row)["level"] == "E" and not make(row)["ein"]
    assert make(payment(), payment(""))["reason"] == "invalid_or_mixed_filed_ein"
    assert make(payment("", country="MX"))["level"] == "F"
    assert make(payment("")) is None
    with pytest.raises(ValueError):
        decision("D", "model", ein=OWNER)


def proof(years, reports=(), active=False, target=(2022,), **extras):
    item = dict(years=target, place=PLACE, label=NAME, donors=["459183271"],
                target_donors=["459183271"], ids=[7], excluded_ids=[7], filings=["T"])
    headers = {str(y): dict(ein=OWNER, name=NAME, place=PLACE, year=y, issue="")
               for y in years}
    for h in headers.values():
        h.update(extras)
    candidate = dict(returns=[dict(kind="returns_org_name", filing=str(y), year=y) for y in years],
                     bmf=[dict(kind="bmf_name", status="01" if active else "03", name=NAME, place=PLACE)])
    return dated_proof(item, OWNER, candidate, headers, reports)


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


def test_hold_at_shared_site_in_first_known_filing_year():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""CREATE TABLE canonical_by_ein_year(ein, tax_year);
                            INSERT INTO canonical_by_ein_year VALUES('548941231', 2022);""")
        rival = dict(kind="returns_org_name", year=2022, place=PLACE)
        candidates = {OWNER: {"returns": [dict(rival)]}, "123456789": {"returns": [rival]}}
        row = dict(input=dict(years=[2022, 2023], place=PLACE), facts=dict(candidates=candidates))
        assert shared_site_start(db, row, OWNER)
        for change in (dict(year=2021), dict(year=2023), dict(place=PLACE+" B"), dict(kind="alias")):
            candidates["123456789"]["returns"] = [dict(rival, **change)]
            assert not shared_site_start(db, row, OWNER)
        candidates["123456789"]["returns"] = [rival]
        db.execute("INSERT INTO canonical_by_ein_year VALUES(?, 2020)", (OWNER,))
        assert not shared_site_start(db, row, OWNER)


def test_public_versus_private_filing():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""CREATE TABLE returns(ein, filing_id, tax_year, return_type);
                       CREATE VIEW canonical_by_ein_year AS SELECT * FROM returns;
                       INSERT INTO returns VALUES('548941231','F',2022,'990-PF');""")
        original = dict(grants=[payment("", other_fields={"RecipientFoundationStatusCd": ["PC"]})])
        assert filing_conflict(db, original, OWNER) == "foundation_status_conflict"
        original["grants"][0]["year"] = 2018
        assert not filing_conflict(db, original, OWNER)
