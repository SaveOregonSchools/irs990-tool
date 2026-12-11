"""Source and routing regression tests, requiring no operational data."""
import pytest

from grant_pilot_checks import hold
from grant_review_intake import group_label, identifier, inspect_payments
from grant_review_stage import check_choice, public_notes, route


@pytest.mark.parametrize("name", [
    "420 Food Distribution Agencies", "SEE 642(c) ELECTION STATEMENT",
    "NameSchedule Attached", "Various businesses and foundation on file with organization",
    "OTHER (LESS THAN 100K)", "Statement 4b", "Attachment 21", "Scholarships to providers",
    "Good and Welfare", "County distribution - food drive etc", "Scholarship program",
])
def test_disclosure_names(name):
    assert group_label(name)


@pytest.mark.parametrize("name", [
    "Various Artists Foundation", "Good and Welfare Foundation",
    "Scholarship Program of Chicago", "Meals on Wheels", "Annex 21 Association",
    "123 Food Distribution Agencies Foundation", "Statement Arts Inc",
])
def test_real_named_payee(name):
    assert not group_label(name)


def test_identifier_formats_and_sensitive_inputs():
    assert identifier("Org #012-345678") == (True, ["012345678"])
    assert identifier("School EIN: 12-3456700") == (True, ["123456700"])
    assert identifier("Org 12-3456700") == (True, ["123456700"])
    assert identifier("Org account 123456701") == (True, [])
    assert identifier("Org 555-22-2222") == (True, [])
    assert identifier("Org #001-232345") == (True, [])
    assert identifier("Chapter 233") == (False, [])


def record():
    ein = "123456700"
    item = dict(ids=[1, 2], filings=["a", "b"], target_donors=["114445550"],
                place="TX01234|TOWN|15 STREET STE 4", label="SAMPLE HEALTH", eids=[ein],
                noncanonical=False, mismatch=False)
    payments = [dict(id=i, canonical=f, filing=f, name1="Sample Health", name2="#123-456700",
                     cash=50, verified=True, ordinal=1, donor=item["target_donors"][0])
                for i, f in enumerate(item["filings"], 1)]
    orig = dict(grants=payments, verified=True, amount=100, xml_amount=100)
    entry = dict(donors=0, bmf=[dict(place=item["place"], name="Sample Health Local Chapter",
                                    status="01", kind="bmf_name")], returns=[])
    dates = dict(candidates={ein: dict(hold=False, reason="", events=[], issues=[])})
    review = dict(dates=dates, expanded={}, documents={ein: dict(receipts=[])})
    data = dict(input=item, intake=inspect_payments(item, orig),
                facts=dict(candidates={ein: entry}, review=review))
    return item, orig, data, ein


def test_attachment_in_purpose_does_not_suppress_named_recipient():
    item, orig, _, _ = record()
    for payment in orig["grants"]:
        payment.update(name1="Exhibit 3000", name2=None, purpose="See E-File Attachment")
    assert not inspect_payments(item, orig)["holds"]
    orig["grants"][0].update(name1="Statement", name2="30A")
    assert inspect_payments(item, orig)["holds"] == ["attachment"]


def test_agreeing_embedded_identifiers_only_produce_a_document_review():
    item, orig, data, ein = record()
    finding = hold("no_exact_legal_site")
    assert route(data, finding, "") == ("embedded_review", ein)
    assert route(data, finding, "prior_decision") == ("protected", "")
    orig["grants"][1]["name2"] = "School"
    data["intake"] = inspect_payments(item, orig)
    assert route(data, finding, "") == ("identifier_in_name", "")
    orig["grants"].pop()
    with pytest.raises(ValueError, match="Missing or repeated"):
        inspect_payments(item, orig)


def test_closure_blocks_the_link_even_when_a_receipt_exists():
    item, orig, data, ein = record()
    data["intake"] = dict(holds=[], common_lead="")
    rev = data["facts"]["review"]
    rev["documents"][ein]["receipts"] = [dict(grant_id=1)]
    assert route(data, hold("nearby_rival"), "")[0] == "partial_or_conflicting_receipt"
    rev["documents"][ein]["receipts"].append(dict(grant_id=2))
    assert route(data, hold("nearby_rival"), "") == ("receipt_review", ein)
    rev["dates"]["candidates"][ein].update(hold=True, reason="incomplete_dates")
    assert route(data, hold("nearby_rival"), "") == ("period_review", "")
    assert check_choice(data, ein) == "period_review"
    assert check_choice(data, "") == "abstained"
    assert check_choice(data, "123123111") == "unknown_choice"


def test_notes_keep_receipt_details_private_and_prevent_self_grants():
    item, orig, data, ein = record()
    rev = data["facts"]["review"]
    rev["documents"][ein]["receipts"].append(dict(grant_id=12, contributor="PRIVATE", amount=456789))
    item["target_donors"] = [ein]
    msg = " ".join(public_notes(rev, [dict(id="C1", ein=ein)], [ein]))
    assert "PRIVATE" not in msg and "456789" not in msg and "Do not select" in msg
    assert check_choice(data, ein) == "self_link"
