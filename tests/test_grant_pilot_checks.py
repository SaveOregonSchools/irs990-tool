"""Blind support is distinct from permission to change a payment."""

import sqlite3

import pytest

from grant_pilot_checks import Finding, _one_year, screen, support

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
    item = dict(ITEM, noncanonical=False, mismatch=False, place="IN46201|INDIANAPOLIS|200 MAIN ST",
                years=[2024], crowded=False)
    facts = dict(omitted={}, candidates={A: dict(omitted={}), B: dict(omitted={"unverified_headers": 1})})
    assert support(None, None, dict(input=item, facts=facts), {}).reason == "unverified_header"


@pytest.fixture
def exact_returns():
    """Two exact legal returns and the corresponding local, refreshed candidate facts."""
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE grants(id INTEGER PRIMARY KEY, filer_name, filing_id, filer_ein);
        CREATE TABLE canonical_by_ein_year(ein, tax_year, filing_id, PRIMARY KEY(ein,tax_year));
        CREATE TABLE profile(ein, label, yr, kind, ref, active, place);
        CREATE TABLE witness(id, place);
        CREATE TABLE payment(id, donor, filing, yr, reported, name1, name2);
    """)
    db.execute("INSERT INTO grants VALUES(1,'Other Grantmaker','target',?)", ITEM["target_donors"])
    place = "IN46201|INDIANAPOLIS|200 MAIN ST"
    item = dict(ITEM, ids=[1], name=LABEL, noncanonical=False, mismatch=False,
                place=place, years=[2024], crowded=False)
    candidates = {e: dict(omitted={}, returns=[]) for e in item["eids"]}
    facts = dict(omitted={}, candidates=candidates, other_reports=[], nearby=[])
    headers = {}
    for row in LEGAL:
        ein, name, year, _, ref, _ = row
        db.execute("INSERT INTO profile VALUES(?,?,?,?,?,?,?)", (*row, place))
        db.execute("INSERT INTO canonical_by_ein_year VALUES(?,?,?)", (ein, year, ref))
        common = dict(name=name, place=place, year=year)
        headers[ref] = dict(common, issue="", ein=ein)
        candidates[ein]["returns"].append(dict(common, kind="returns_org_name", filing=ref))
    try:
        yield db, dict(input=item, facts=facts), headers
    finally:
        db.close()


def test_batch_header_cannot_fill_a_gap_in_one_items_returns(exact_returns):
    db, record, headers = exact_returns
    assert support(db, db, record, headers) == Finding("direct", "two_dated_returns", A, ("r23", "r24"))
    record["facts"]["candidates"][A]["returns"].pop(0)
    alone = support(db, db, record, {"r24": headers["r24"]})
    assert alone == Finding("hold", "incomplete_or_conflicting_header")
    # Another item in the same batch requested r23. This item did not.
    assert support(db, db, record, headers) == alone


@pytest.mark.parametrize("change", [
    dict(kind="returns_dba_name"), dict(year=2022), dict(place="OTHER"), dict(name="Other Network"),
])
def test_local_evidence_must_match_the_verified_legal_header(exact_returns, change):
    db, record, headers = exact_returns
    record["facts"]["candidates"][A]["returns"][0].update(change)
    assert support(db, db, record, headers) == Finding("hold", "incomplete_or_conflicting_header")


def test_header_on_a_different_candidate_does_not_count(exact_returns):
    db, record, headers = exact_returns
    candidates = record["facts"]["candidates"]
    candidates[B]["returns"].append(candidates[A]["returns"].pop(0))
    assert support(db, db, record, headers) == Finding("hold", "incomplete_or_conflicting_header")


@pytest.mark.parametrize("replacement", ["amended23", None])
def test_superseded_or_absent_return_cannot_supply_positive_evidence(exact_returns, replacement):
    db, record, headers = exact_returns
    if replacement:
        db.execute("UPDATE canonical_by_ein_year SET filing_id=? WHERE tax_year=2023", (replacement,))
    else:
        db.execute("DELETE FROM canonical_by_ein_year WHERE tax_year=2023")
    assert support(db, db, record, headers) == Finding("hold", "noncanonical_return")


def test_unrelated_site_neighbor_needs_no_positive_header(exact_returns):
    db, record, headers = exact_returns
    db.execute("INSERT INTO profile VALUES(?, 'LIONS SPORTS LEAGUE', 2024, 'return', 'other', 1, ?)",
               (B, record["input"]["place"]))
    assert support(db, db, record, headers) == Finding("direct", "two_dated_returns", A, ("r23", "r24"))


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
