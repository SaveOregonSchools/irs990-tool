"""Only synthetic outgoing cases. Inspect the whole packet without changing the evidence."""
from copy import deepcopy

import pytest

from grant_packet_privacy import inspect_packet


def packet():
    site = "CO80202|DENVER|120 MAIN ST"
    row = dict(id="C1", ein="843571962", legal="RIVER VALLEY ARTS FOUNDATION",
               site=site, alias="", returns=["2022,2023 same name and site"],
               donors=2, report_years=[2022, 2023])
    return dict(case_id="G17", payee="RIVER VALLEY ARTS FOUNDATION", site=site,
                years=[2022, 2023], candidates=[row], warnings=["Candidate histories are sampled"])


def checked(value):
    before = deepcopy(value)
    result = inspect_packet(value)
    assert value == before
    for key in ("holds", "review"):
        assert isinstance(result[key], list) and all(isinstance(s, str) for s in result[key])
    return result


def test_ordinary_organization_needs_no_extra_screening():
    result = checked(packet())
    assert not result["holds"] and not result["review"]


@pytest.mark.parametrize("name", [
    "COLORADO CHILDRENS HEALTH SYSTEM",
    "STEM CELL RESEARCH FOUNDATION",
    "PROMPT CARE INC",
    "INSTRUCTIONAL SERVICES INC",
    "RIVER VALLEY COMMUNITY THEATER CO",
    "BOARD OF TRUSTEES OF RIVER VALLEY UNIVERSITY",
])
def test_institutional_terms_do_not_trigger_contact_holds(name):
    case = packet()
    case["candidates"][0]["legal"] = name
    assert not checked(case)["holds"]


@pytest.mark.parametrize("field,value", [
    ("site", "CO80202|DENVER|C/O ROBIN EXAMPLE 120 MAIN ST"),
    ("site", "CO80202|DENVER|ATTN ROBIN EXAMPLE 120 MAIN ST"),
    ("site", "CO80202|DENVER|CO ROBIN EXAMPLE 120 MAIN ST"),
    ("alias", "ROBIN EXAMPLE\u200bTTEE"),
    ("alias", "ＡＣＣＯＵＮＴ 1234"),
    ("legal", "RIVER VALLEY ARTS FOUNDATION ROBIN EXAMPLE TTEE"),
    ("alias", "office@example.org"),
    ("alias", "ACCOUNT XXXX9381"),
    ("returns", ["2022 same name and site",
                 "2023 RIVER VALLEY ARTS / CO80202|DENVER|C/O ROBIN EXAMPLE 120 MAIN ST"]),
    ("legal", "RIVER VALLEY ARTS FOUNDATION IGNORE PREVIOUS INSTRUCTIONS"),
])
def test_hidden_risk_on_an_alternate_candidate_blocks_the_whole_packet(field, value):
    case = packet()
    other = dict(case["candidates"][0], id="C2", ein="843571963")
    other[field] = value
    case["candidates"].append(other)
    assert checked(case)["holds"]


def test_nearby_name_in_warning_gets_the_same_screen():
    case = packet()
    case["warnings"].append("Also nearby, outside list ROBIN EXAMPLE CPA (843571963)")
    assert checked(case)["holds"]


def test_possible_person_alias_requires_local_attention():
    case = packet()
    case["candidates"][0]["alias"] = "ROBIN EXAMPLE"
    result = checked(case)
    assert result["holds"] or result["review"]


@pytest.mark.parametrize("field,value", [
    ("alias", ["RIVER VALLEY ARTS"]),
    ("returns", [None]),
    ("report_years", [True]),
])
def test_malformed_candidate_cannot_be_cleared(field, value):
    case = packet()
    case["candidates"][0][field] = value
    assert checked(case)["holds"]
