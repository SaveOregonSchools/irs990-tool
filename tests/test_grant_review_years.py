"""A missing year must not make a vetoed group eligible for model review."""

import pytest

import grant_pilot_checks as checks

A, B = "473201111", "563201222"
LABEL = "TEST EDUCATION NETWORK"


@pytest.fixture
def evaluate(monkeypatch):
    monkeypatch.setattr(checks, "rival", lambda *a: False)

    def run(years, profiles=(), witnesses=()):
        item = dict(years=years, label=LABEL, place="OR97205|PORTLAND|10 MAIN ST",
                    eids=[A, B], target_donors=["803201111"], donors=["803201111"],
                    excluded_ids=[1], filings=["target"])
        return checks._across_years(None, item, profiles, witnesses)
    return run


def legal(ein, year, name=LABEL):
    return ein, name, year, "return", f"{ein}-{year}", 1


@pytest.mark.parametrize("years", [[2015, 2024], [2024, 2015]])
def test_missing_and_identified_years_never_route_to_a_model(evaluate, years):
    assert evaluate(years, [legal(A, 2024)]).reason == "partial_year_support"
    assert evaluate(years, [legal(A, 2024), legal(B, 2024)]).reason == "competing_eins"
    assert evaluate(years, [legal(A, 2024), legal(B, 2024, LABEL + " FOUNDATION")]).reason == "possible_affiliate"


def test_missing_site_does_not_hide_later_rival_or_owner_change(evaluate, monkeypatch):
    result = evaluate([2015, 2019, 2024], [legal(A, 2019), legal(B, 2024)])
    assert result.reason == "owner_changed"
    monkeypatch.setattr(checks, "rival", lambda *a: True)
    assert evaluate([2015, 2024], [legal(A, 2024)]).reason == "nearby_rival"


def test_separated_independent_claims_and_exclusions(evaluate):
    first = (2, "353201111", "f1", 2015, A, LABEL)
    second = (3, "553201111", "f2", 2024, B, LABEL)
    years = [2015, 2024]
    assert evaluate(years, witnesses=[first, second]).reason == "competing_eins"
    assert evaluate(years, witnesses=[first, (1, *second[1:])]).reason == "no_exact_legal_site"
    assert evaluate(years).reason == "no_exact_legal_site"


def test_same_owner_preserves_weakest_year_and_evidence(evaluate):
    result = evaluate([2015, 2024], [legal(A, 2015), legal(A, 2016), legal(A, 2024)])
    assert result.category == "review" and result.ein == A and len(result.proof) == 3
