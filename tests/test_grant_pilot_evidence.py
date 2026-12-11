"""Synthetic, network-free tests of blind grant review evidence."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

import grant_pilot_evidence as pilot
from grant_evidence_index import INDEXES, SCHEMA
from stage_grant_evidence import SCHEMA as PAYMENT_SCHEMA

LABEL = "CASCADIA COMMUNITY HOSPITAL"
PLACE = "OR97205|PORTLAND|14 MAIN ST"
OTHER_SITE = "OR97205|PORTLAND|14 MAIN ST STE 2"
EIN, SECOND, OTHER = "301234567", "311234567", "321234567"
DONOR, D2, D3 = "411234567", "421234567", "431234567"


def request(**kw):
    default = pilot.EvidenceRequest(
        LABEL, PLACE, 2022, [EIN], exclude_donors={DONOR},
        exclude_filings={"hold"}, exclude_grant_ids={70},
    )
    return replace(default, **kw)


@pytest.fixture
def reader():
    with closing(sqlite3.connect(":memory:")) as ev, closing(sqlite3.connect(":memory:")) as work:
        ev.row_factory = work.row_factory = sqlite3.Row
        ev.executescript(PAYMENT_SCHEMA + SCHEMA)
        for key, ddl in INDEXES.items():
            ev.execute(f"CREATE INDEX {key} ON {ddl}")
        work.executescript("""
        CREATE TABLE org_identity(ein,source,display_name,street,city,state,zip5,
                                  filing_id,tax_year,status,subsection);
        CREATE INDEX idx_org_identity_ein ON org_identity(ein);
        """)
        yield pilot.PilotEvidence(ev, work)


def report(reader, i, d=D2, e=EIN, name=LABEL, year=2022, filing=None, canonical=1):
    reader.evidence.execute(
        "INSERT INTO witness VALUES(?,?,?,?,?,?,?)", (i, PLACE, LABEL, e, year, d, canonical)
    )
    # The previous decision disagrees deliberately. Only the original payment
    # fields may determine the evidence or its eligibility.
    reader.evidence.execute(
        """INSERT INTO payment(id,filing,donor,yr,reported,name1,live,status,label,live_name)
        VALUES(?,?,?,?,?,?,'901234567','conflicting_ein_match','SECRET','SECRET')""",
        (i, filing or f"grant-{i}", d, year, e, name),
    )


def profile(reader, ein, name, place=PLACE, year=2022, ref="f"):
    reader.evidence.execute(
        "INSERT INTO profile(place,label,ein,yr,kind,ref,active) VALUES(?,?,?,?,'return',?,1)",
        (place, name, ein, year, ref),
    )


def identity(reader, year, kind="returns_org_name", filing=None):
    reader.work.execute(
        "INSERT INTO org_identity VALUES(?,?,?,'14 Main Street','Portland','OR','97205',?,?,?,?)",
        (EIN, kind, LABEL, filing or (f"r{year}" if year else None), year, "01", "03"),
    )


def test_holdouts_self_reports_raw_name_and_other_eins(reader):
    report(reader, 1, DONOR)
    report(reader, 2, filing="hold")
    report(reader, 70)
    report(reader, 4, EIN)  # recipient reporting a payment to itself
    report(reader, 5, d=D3, name=LABEL + " FOUNDATION")
    report(reader, 6, d=D3, year=2018)
    report(reader, 7, year=2020)
    report(reader, 8, canonical=0)
    report(reader, 9, D3, OTHER)
    report(reader, 10, D3, SECOND)
    req = request(candidate_eins=[EIN, SECOND])
    x = reader.enrich(req)
    assert list(x["candidates"]) == [EIN, SECOND]
    assert x["candidates"][EIN]["donors"] == 1
    assert [r["id"] for r in x["candidates"][EIN]["reports"]] == [8]
    assert x["candidates"][SECOND]["reports"][0]["id"] == 10
    assert [(r["id"], r["ein"]) for r in x["other_reports"]] == [(9, OTHER)]
    assert "SECRET" not in json.dumps(x)
    assert "901234567" not in json.dumps(x)


def test_no_prior_outcome_reads_even_in_filter(reader):
    report(reader, 1, canonical=0)
    forbidden = {"status", "flags", "live", "live_name", "source", "method", "label"}

    def deny(action, table, column, *args):
        if action == sqlite3.SQLITE_READ and (
            (table == "payment" and column in forbidden)
            or (table == "witness" and column == "canonical")
            or table not in {"payment", "witness", "profile"}
        ):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    reader.evidence.set_authorizer(deny)
    reader.evidence.execute("PRAGMA query_only = 1")
    reader.work.execute("PRAGMA query_only = 1")
    assert reader.enrich(request())["candidates"][EIN]["donors"] == 1


def test_reuse_with_distinct_exclusions_and_identity_history(reader):
    report(reader, 1, D2)
    report(reader, 2, DONOR)
    for y in (2017, 2020, 2021, 2022, 2023):
        identity(reader, y)
    identity(reader, 2022, filing="hold")
    identity(reader, None, "bmf_name")
    identity(reader, 2022, "ai_assisted")
    traced = []
    reader.work.set_trace_callback(traced.append)
    a, b = reader.enrich_many([request(), request(exclude_donors={"42-1234567"})])
    assert len(traced) == 1
    first, second = a["candidates"][EIN], b["candidates"][EIN]
    assert first["reports"][0]["donor"] == D2
    assert second["reports"][0]["donor"] == DONOR
    assert {x["year"] for x in first["returns"]} == {2021, 2022, 2023}
    assert all(x["place"] == PLACE and x["filing"] != "hold" for x in first["returns"])
    assert first["omitted"]["returns"] == 2
    assert first["bmf"] == [dict(name=LABEL, place=PLACE, kind="bmf_name", status="01", subsection="03")]


def test_same_site_affiliates_and_other_address_in_same_zip(reader):
    profile(reader, EIN, LABEL)
    profile(reader, SECOND, LABEL + " FOUNDATION")
    profile(reader, OTHER, LABEL, OTHER_SITE)
    profile(reader, "331234567", "SOME OTHER HOSPITAL")
    profile(reader, "341234567", LABEL, year=2014)
    profile(reader, "351234567", LABEL, ref="hold")
    res = reader.enrich(request())
    assert [(r["ein"], r["place"]) for r in res["nearby"]] == [(SECOND, PLACE), (OTHER, OTHER_SITE)]
    assert list(res["candidates"]) == [EIN]
    assert not res["other_reports"]


def test_bounded_distinct_evidence_and_explicit_gaps(reader, monkeypatch):
    for i in range(6):
        donor = f"5{i}1234567"
        report(reader, 20 + i, donor)
        report(reader, 30 + i, donor, f"6{i}1234567")
        profile(reader, f"7{i}1234567", LABEL)
    a = reader.enrich_many([request()])[0]
    assert a["candidates"][EIN]["donors"] == 6
    assert len(a["candidates"][EIN]["reports"]) == 3
    assert a["candidates"][EIN]["omitted"]["reports"] == 3
    assert len(a["other_reports"]) == len(a["nearby"]) == 4
    assert a["omitted"] == dict(other_reports=2, nearby=2, incomplete=[])
    monkeypatch.setattr(pilot, "MAX_SITE", 5)
    b = reader.enrich(request())
    assert b["omitted"]["incomplete"] == ["reports", "nearby"]
    assert not b["candidates"][EIN]["donors"] and not b["other_reports"]
    assert reader.enrich(request(place=""))["omitted"]["incomplete"] == ["missing_name_or_site"]


def test_fail_closed_on_missing_blinding_inputs():
    with pytest.raises(ValueError):
        request(exclude_donors=())
    with pytest.raises(ValueError):
        request(exclude_donors=["bad"])
    with pytest.raises(ValueError):
        request(year=None)


def test_chapters_and_partial_addresses(reader):
    profile(reader, SECOND, "CASCADIA HEALTH CHAPTER EAST")
    reader.work.execute("""INSERT INTO org_identity
        VALUES(?, 'bmf_name', 'Cascadia Health Chapter West', NULL,
               'Portland', 'OR', '97205', NULL, NULL, '01', '03')""", (EIN,))
    row = reader.enrich(request(label="CASCADIA HEALTH CHAPTER WEST"))
    assert row["candidates"][EIN]["bmf"][0]["place"] == "OR97205|PORTLAND|"
    assert row["nearby"][0]["ein"] == SECOND
    assert not row["candidates"][EIN]["reports"]
