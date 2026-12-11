"""Synthetic paid-grant source records only. No database or attachment files."""

from copy import deepcopy
from decimal import Decimal
import json

import pytest

from grant_attachment_review import reconcile, verify


XML = "c" * 64
PDF = "d" * 64
PARENT = dict(id=11, filing="return-1", canonical="return-1", donor="712389734", year=2023,
              ordinal=2, verified=True, name1="SEE ATTACHED", name2=None, section="paid",
              donor_name="WILLOW VALLEY FOUNDATION", cash="100.10", noncash=25, xml_sha256=XML)
SIBLING = dict(PARENT, id=12, ordinal=1, name1="VALLEY LIBRARY INC", reported="511204973",
               cash=50, noncash=None)
SOURCE = dict(filing="return-1", parent_id=11, xml_sha256=XML, sha256=PDF,
              path="local/return-1/grants.pdf", verified=True, complete=True)
TOTAL = dict(cash="150.10", noncash=25)
A = dict(name="WESTSIDE SCHOOL", page=2, row=1, cash=Decimal("60.10"),
         noncash=0, source_sha256=PDF, ein="510893722")
B = dict(name="EASTSIDE SCHOOL", page=2, row=2, cash=40, noncash=25, source_sha256=PDF)


def review(parent=PARENT, total=TOTAL, siblings=(SIBLING,), items=(A, B), source=SOURCE):
    result = reconcile(parent, total, siblings, items, source=source)
    assert result["review_only"] is True
    assert result["totals"]["net_addition"] == {"cash_cents": 0, "noncash_cents": 0}
    assert verify(json.loads(json.dumps(result, allow_nan=False)))
    return result


def test_balanced_itemization_never_counts_twice_or_modifies_inputs():
    original = deepcopy((PARENT, TOTAL, SIBLING, A, B, SOURCE))
    result = review()
    assert result["status"] == "reconciled_review" and result["holds"] == []
    totals = result["totals"]
    assert totals["original_rows"] == totals["filing"] == dict(cash_cents=15010, noncash_cents=2500)
    assert totals["parent"] == totals["extracted"] == dict(cash_cents=10010, noncash_cents=2500)
    assert totals["residual"] == dict(cash_cents=0, noncash_cents=0)
    assert result["rows"][0]["page"] == 2 and result["source"]["sha256"] == PDF
    assert (PARENT, TOTAL, SIBLING, A, B, SOURCE) == original


def test_partial_or_missing_page_never_balances_by_inference():
    part = review(items=[A])
    assert part["status"] == "partial"
    assert part["totals"]["residual"] == dict(cash_cents=4000, noncash_cents=2500)
    assert review(items=[])["status"] == "partial"
    missing = review(source=dict(SOURCE, complete=False))
    assert missing["status"] == "partial" and "incomplete_attachment" in missing["holds"]


def test_filing_scope_and_both_amount_channels_must_reconcile_exactly():
    for total in (dict(TOTAL, cash=100), dict(TOTAL, cash="150.09"),
                  dict(cash="175.10", noncash=0)):
        result = review(total=total)
        assert result["status"] == "hold" and "filing_total_mismatch" in result["holds"]
    bad = review(items=[A, dict(B, cash=41, noncash=24)])
    assert bad["status"] == "hold" and "overallocated" in bad["holds"]
    assert bad["totals"]["residual"] == dict(cash_cents=-100, noncash_cents=100)


@pytest.mark.parametrize("amount", [-1, True, None, "", "1.001", float("nan"), "1e2", "NaN",
                                    float("inf"), "1,000", "$50.00", 0])
def test_invalid_or_empty_amount_is_held_instead_of_rounded(amount):
    held = review(items=[dict(A, cash=amount), B])
    assert held["status"] == "hold"
    assert held["totals"]["extracted"] is None and held["totals"]["residual"] is None


@pytest.mark.parametrize("change", [
    {"sha256": "bad"}, {"verified": False}, {"verified": 1}, {"path": "../outside.pdf"},
    {"path": "https://example.org/return.pdf"}, {"path": ""}, {"xml_sha256": "0" * 64},
    {"filing": "return-2"}, {"parent_id": 12}, {"parent_ordinal": 1},
    {"donor": "541238600"}, {"year": 2022}, {"section": "approved_future"},
])
def test_attachment_must_be_trusted_and_bound(change):
    assert review(source=dict(SOURCE, **change))["status"] == "hold"


@pytest.mark.parametrize("change", [
    {"page": 0}, {"row": True}, {"row": None}, {"source_sha256": "0" * 64},
    {"parent_id": 12}, {"filing": "return-2"}, {"verified": False},
    {"name": "SEE ATTACHED"}, {"name": "SUBTOTAL"}, {"name": "Page 2 subtotal"},
    {"name": "TOTAL GRANTS PAID"}, {"name": ""}, {"name": PARENT["donor_name"]},
    {"ein": PARENT["donor"]}, {"ein": "000000000"}, {"reported": "541238600"},
])
def test_rows_need_source_pointers_and_real_named_payees(change):
    assert review(items=[dict(A, **change), B])["status"] == "hold"


def test_items_colliding_with_named_siblings_or_each_other_are_not_subtracted():
    for changes in (dict(name="Valley Library"), dict(ein="51-1204973")):
        result = review(items=[dict(A, **changes, cash=50), dict(B, cash="50.10")])
        assert "named_sibling_collision" in result["holds"]
        assert result["status"] == "hold" and result["totals"]["residual"]["cash_cents"] == 0
    repeated = review(items=[A, dict(A, page=3, name="Renamed School"), B])
    assert "duplicate_item" in repeated["holds"]
    assert "duplicate_pointer" in review(items=[A, dict(B, row=1)])["holds"]
    assert "duplicate_original" in review(siblings=[dict(SIBLING, id=11)])["holds"]
    assert "duplicate_original" in review(siblings=[dict(SIBLING, ordinal=2)])["holds"]


def test_exact_same_amount_with_distinct_payees_can_be_reviewed():
    result = review(parent=dict(PARENT, cash=100, noncash=0), total=dict(cash=100), siblings=[],
                    items=[dict(A, cash=50), dict(B, cash=50, noncash=None)])
    assert result["status"] == "reconciled_review"


def test_parent_and_named_grants_must_be_original_and_in_scope():
    assert review(parent=dict(PARENT, name1="NAMED HOSPITAL"))["status"] == "hold"
    assert "preserve_reported_ein" in review(parent=dict(PARENT, reported="511204973"))["holds"]
    for change in (dict(verified=False), dict(canonical="amendment"), dict(name1="VARIOUS"),
                   dict(filing="other"), dict(xml_sha256="a"*64), dict(section="pledges")):
        assert review(siblings=[dict(SIBLING, **change)])["status"] == "hold"


def test_digest_covers_provenance_totals_and_output_and_supports_external_pinning():
    original = review()
    for section, field in (("totals", "parent"), ("source", "path"), ("parent", "ordinal")):
        bad = deepcopy(original)
        bad[section][field] = "tampered"
        assert not verify(bad)
    assert not verify({}) and not verify(None)
    assert not verify(dict(original, review_only=1)) and not verify(dict(original, status="promote"))
    other = review(items=[dict(A, page=3), B])
    assert verify(other) and not verify(other, original["sha256"])
    assert verify(original, original["sha256"])


def rounded(amount="4083814.90", parent=4083815, printed=None, *, enabled=True,
            source=SOURCE, pointer=None):
    total = dict(cash=amount if printed is None else printed, noncash=0, page=4, row=2,
                 source_sha256=PDF)
    total.update(pointer or {})
    ledger = reconcile(dict(PARENT, cash=parent, noncash=0), dict(cash=parent), [],
                       [dict(A, cash=amount)], source=source, document_total=total,
                       review_rounding=enabled)
    assert verify(ledger)
    return ledger


@pytest.mark.parametrize("amount,cents", [("4083814.90", 10), ("4083815.49", -49),
                                          ("4083814.51", 49)])
def test_rounding_is_explicit_review_and_preserves_original_cents(amount, cents):
    result = rounded(amount)
    assert result["status"] == "rounding_review" and result["holds"] == ["rounding_review"]
    totals = result["totals"]
    assert totals["residual"]["cash_cents"] == cents
    assert totals["document"] == totals["extracted"]
    assert totals["net_addition"]["cash_cents"] == 0
    assert result["rows"][0]["cash"] == amount
    assert result["parent"]["cash"] == 4083815


def test_no_rounding_without_independent_supported_document_total():
    assert rounded(enabled=False)["status"] == "partial"
    assert rounded("4083815.00")["status"] == "reconciled_review"
    assert rounded("4083815.50")["status"] == "hold"
    assert rounded("4083814.50")["status"] == "partial"
    assert rounded(parent="4083815.01")["status"] == "partial"
    assert rounded(printed="4083814.91")["status"] == "hold"
    assert rounded(pointer=dict(page=2, row=1))["status"] == "hold"
    assert rounded(pointer=dict(source_sha256=XML))["status"] == "hold"
    assert rounded(source=dict(SOURCE, complete=False))["status"] == "partial"
    without = reconcile(PARENT, TOTAL, [SIBLING], [A, B], source=SOURCE, review_rounding=True)
    assert "missing_document_total" in without["holds"]


def test_cash_and_noncash_rounding_cannot_offset_or_create_a_channel():
    for cash, noncash, parent_noncash in [("99.90", "25.10", 25), ("100", "0.05", 0)]:
        record = dict(A, cash=cash, noncash=noncash)
        total = dict(record, row=3)
        result = reconcile(dict(PARENT, cash=100, noncash=parent_noncash),
                           dict(cash=100, noncash=parent_noncash), [], [record],
                           source=SOURCE, document_total=total, review_rounding=True)
        assert result["status"] == "hold" and "overallocated" in result["holds"]
