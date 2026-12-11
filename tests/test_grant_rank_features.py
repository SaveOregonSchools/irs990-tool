"""Pair features must not depend on private IDs, prior decisions, or row order."""

from copy import deepcopy
from math import isfinite

import pytest

from grant_rank_features import FEATURES, features


SITE = "OR97301|SALEM|180 MARKET ST"
NAME = "WILLOW VALLEY SCHOOL"
ITEM = dict(label=NAME, place=SITE, years=[2017, 2024])


def row(name=NAME, place=SITE, year=2017, kind="returns_org_name", **extra):
    return dict(name=name, place=place, year=year, kind=kind, **extra)


def values(*rows, item=ITEM, **entry):
    data = features(item, dict(returns=rows, **entry))
    assert isinstance(data, tuple) and len(data) == len(set(FEATURES)) == len(FEATURES)
    assert all(type(v) is float and isfinite(v) and 0 <= v <= 1 for v in data)
    return dict(zip(FEATURES, data))


def test_only_verified_legal_rows_establish_joint_signals():
    assert not any(values().values())
    matched = values(row(), row(year=2023))
    for col in ("legal_identity", "dated_return", "legal_name_exact", "name_at_site",
                "return_year_coverage", "return_recency", "name_site_year_coverage"):
        assert matched[col] == 1
    split = values(row(place="OR97301|SALEM|100 RIVER RD"), row(name="BRIDGE FUND", year=2024))
    assert split["same_site"] == split["legal_name_exact"] == 1
    assert split["name_site_year_coverage"] == 0 and split["name_at_site"] < 1
    assert split["return_year_coverage"] == 1


def test_registry_and_alias_do_not_manufacture_return_coverage():
    aliases = values(row(kind="returns_dba_name"), bmf=[row(kind="bmf_sort_name")])
    assert aliases["alias_similarity"] == aliases["alias_at_site"] == 1
    assert aliases["legal_identity"] == aliases["dated_return"] == aliases["same_site"] == 0
    bmf = values(bmf=[row(kind="bmf_name", status="01")])
    assert bmf["active_registry"] == bmf["legal_identity"] == bmf["name_at_site"] == 1
    assert bmf["dated_return"] == bmf["name_site_year_coverage"] == 0
    assert values(bmf=[row(kind="bmf_name", status="02")])["active_registry"] == 0


@pytest.mark.parametrize("place,site,building,missing,conflict,number", [
    (SITE+" STE 10", 1, 1, 0, 0, 0),
    (SITE+" NO 10", 1, 1, 0, 0, 0),
    (SITE+" STE 20", 0, 1, 0, 1, 0),
    (SITE+" FL 10", 0, 1, 0, 1, 0),
    (SITE, 0, 1, 1, 0, 0),
    (SITE.replace("180", "18"), 0, 0, 0, 0, 1),
    (SITE.replace("97301", "97302"), 0, 0, 0, 0, 0),
    ("OR|97301|SALEM|180 MARKET ST", 0, 0, 0, 0, 0),
    ("", 0, 0, 0, 0, 0),
])
def test_unit_and_street_distinctions(place, site, building, missing, conflict, number):
    v = values(row(place=place), item={**ITEM, "place": SITE+" STE 10"})
    assert (v["same_site"], v["same_building"], v["unit_missing"],
            v["unit_conflict"], v["street_number_conflict"]) == (
                site, building, missing, conflict, number)


def test_no_blank_equality_and_no_role_or_chapter_substitution():
    assert not any(values(row(name="", place=""), item={}).values())
    v = values(row(name=NAME+" FOUNDATION"))
    assert v["role_conflict"] == 1 and v["legal_name_equivalent"] == 0
    v = values(row(name="WILLOW CHAPTER 20"), item={**ITEM, "label": "WILLOW CHAPTER 19"})
    assert v["name_number_conflict"] == 1 and v["legal_name_equivalent"] == 0
    v = values(row(name="WILLOW VALLEY HIGH SCHOOL"), item={**ITEM, "label": "WILLOW VALLEY HS"})
    assert v["legal_name_equivalent"] == 1 and v["role_conflict"] == 0
    assert 0 < values(row(name="WILOLW VALLEY SCHOOL"))["name_trigrams"] < 1


def test_campus_qualifier_is_a_clue_not_an_exact_site():
    name = "WILLOW UNIVERSITY"
    item = dict(ITEM, label=name, place=SITE + " COLLEGE OF LAW SALEM CAMPUS")
    found = values(row(name=name), item=item)
    assert found["campus_relation"] == found["campus_street"] == 1
    assert found["same_site"] == found["name_site_year_coverage"] == 0
    assert not values(row(name=name+" FOUNDATION"), item=item)["campus_street"]


def test_dates_and_independent_donor_count_are_not_row_counts():
    v = values(row(year=2020), donors=1, reports=[{"year": 2017}] * 8)
    assert v["independent_donors"] == .25 and v["multiple_donors"] == 0
    assert v["report_year_coverage"] == .5
    assert v["return_recency"] == .25 and v["return_year_coverage"] == 0
    assert values(donors=10_000)["independent_donors"] == 1
    assert values(donors=2)["multiple_donors"] == 1
    assert values(donors=-1)["independent_donors"] == 0


def test_invariance_to_ids_answers_rank_and_row_order():
    entry = dict(returns=[row(), row(place=SITE+" STE 1", year=2025)],
                 donors=2, reports=[dict(year=2019), dict(year=2024)])
    original = deepcopy(entry)
    expected = features(ITEM, entry)
    assert entry == original
    poison = object()
    item = dict(ITEM, aliases=poison, ids=poison, donors=poison, eids=poison,
                answer=poison, target_donors=poison, candidate_rank=poison, original=poison)
    revised = dict(entry, ein=poison, score=poison, truth=poison, decision=poison,
                   returns=[dict(r, filing=poison) for r in reversed(entry["returns"])],
                   reports=[dict(r, donor=poison, id=poison) for r in reversed(entry["reports"])])
    assert features(item, revised) == expected
