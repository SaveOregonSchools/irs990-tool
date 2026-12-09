"""Blind support is distinct from permission to change a payment."""

import pytest

from grant_pilot_checks import Finding, _one_year, screen

A = "473201111"
B = "563201222"
LABEL = "TEST EDUCATION NETWORK"
ITEM = dict(
    label=LABEL,
    filings=["target", "answer"],
    target_donors=["803201111"],
    excluded_ids=[1, 2],
    donors=["803201111", "903201222"],
    eids=[A, B],
)
LEGAL = [(A, LABEL, 2023, "return", "r23", 1), (A, LABEL, 2024, "return", "r24", 1)]
DONOR = (3, "193201222", "other", 2024, A, LABEL)
BMF = (A, LABEL, None, "bmf_name", "reg", 1)


def check(profiles, witnesses=()):
    return _one_year(ITEM, 2024, profiles, witnesses)


def test_missing_candidate_header_vetoes_even_an_unrelated_rival():
    from grant_pilot_checks import support

    item = dict(ITEM, noncanonical=False, mismatch=False, place="IN46201|INDIANAPOLIS|200 MAIN ST",
                years=[2024], crowded=False)
    facts = dict(omitted={}, candidates={A: dict(omitted={}), B: dict(omitted={"unverified_headers": 1})})
    assert support(None, None, dict(input=item, facts=facts), {}).reason == "unverified_header"


def test_corroboration_and_unique_donors():
    assert check(LEGAL).category == "direct"
    assert check(LEGAL[:1]).category == "review"
    assert check([BMF, LEGAL[0]]).category == "corroborated"
    assert check([BMF], [DONOR, (4, *DONOR[1:])]).category == "corroborated"
    assert check([BMF], [DONOR, (4, "353201111", *DONOR[2:])]).category == "direct"
    assert check([LEGAL[0]], [DONOR]).category == "direct"
    assert check([(A, LABEL, 2011, "return", "old", 1)]).category == "hold"
    assert check([(A, LABEL, None, "bmf_name", "reg", 0)]).category == "hold"
    assert check([(A, LABEL, None, "bmf_sort_name", "reg", 1)]).category == "hold"


@pytest.mark.parametrize(
    "row",
    [
        (2, "193201222", "other", 2024, A, LABEL),
        (3, "903201222", "other", 2024, A, LABEL),
        (3, "803201111", "other", 2024, A, LABEL),
        (3, "193201222", "answer", 2024, A, LABEL),
        (3, A, "other", 2024, A, LABEL),
    ],
)
def test_no_votes_from_target_or_reference(row):
    assert check([BMF], [row]).category == "review"


def test_cross_candidate_veto_from_full_source():
    assert check(LEGAL + [(B, LABEL, 2024, "return", "other", 1)]).reason == "competing_eins"
    assert (
        check(LEGAL + [(B, LABEL + " FOUNDATION", 2024, "return", "other", 1)]).reason
        == "possible_affiliate"
    )
    assert check(LEGAL + [(B, LABEL, None, "bmf_sort_name", "reg", 1)]).category == "hold"
    assert check(LEGAL, [(4, "193201222", "opposed", 2021, B, LABEL)]).category == "hold"
    assert check([(ITEM["target_donors"][0], LABEL, 2024, "return", "foo", 1)]).reason == "self_link"


def test_only_concordant_unprotected_identity_reaches_original_verification():
    case = dict(
        case_id="G1",
        candidates=[dict(id="C1", ein=A, legal=LABEL), dict(id="C2", ein=B, legal="Other")],
    )
    vote = dict(case_id="G1", choice="C1", confidence="high", reason="identity")
    f = check(LEGAL)
    assert screen(case, vote, f, "").category == "verify_originals"
    for reason in ("prior_review", "prior_decision", "preserve_source", "partial_signature"):
        assert screen(case, vote, f, reason).category == "hold"
    for changes in (
        dict(choice=""),
        dict(choice="C2"),
        dict(choice="C3"),
        dict(case_id="G2"),
        dict(confidence="medium"),
        dict(reason="conflict"),
    ):
        assert screen(case, dict(vote, **changes), f, "").category == "hold"
    assert screen(case, vote, Finding("review", "one_source", A), "").category == "hold"
