import pytest

from grant_recipient_triage import cues, hold, check_recipient
import grant_supervised_checks as review


def payment(name, second=None, status="PC", **extra):
    return dict(grants=[dict(name1=name, name2=second,
                            other_fields={"RecipientFoundationStatusTxt": [status]}, **extra)])


@pytest.mark.parametrize("suffix", ["LLC", "L.L.P.", "PLLC", "Limited Liability Company"])
def test_second_line_corporate_form(suffix):
    case = payment("Orchard Park", "Development " + suffix)
    assert hold(case) == "legal_form_review"
    assert hold(payment("Orchard " + suffix, reported="123456781")) == "preserve_source"
    assert hold(payment("Orchard " + suffix, reported="123456789")) == "legal_form_review"


def test_individual_status_anywhere_in_the_group():
    case = payment("West Creek College")
    case["grants"] += payment("Grant Recipient", "West Creek College", "I - INDIVIDUAL")["grants"]
    assert hold(case) == "individual_status_review"
    assert hold(payment("College", status="I")) == "individual_status_review"
    assert not hold(payment("Institute", status="SO I"))
    assert not hold(payment("Union of Individuals"))


def test_agency_versus_other_legal_roles():
    case = payment("Maple Public Schools")
    assert cues(case) == ["agency_wording"]
    assert check_recipient(case, "Maple Schools Foundation") == "different_public_role"
    assert not check_recipient(case, "Maple Public Schools")
    assert not cues(payment("Friends of Maple Public Schools"))
    assert hold(payment("Municipal Office", status="GOV: 170(C)(1)")) == "government_status"
    assert not hold(payment("City of Hope"))
    assert hold(payment("See Grants Attachment")) == "statement_review"
    assert hold(payment("Community Center -Various")) == "statement_review"
    assert not hold(payment("Attachment Research Institute"))


def test_recheck_unseen_owner_and_all_vetoes(monkeypatch):
    monkeypatch.setattr(review, "inspect_payments", lambda *args: {"holds": []})
    monkeypatch.setattr(review, "protected", lambda *args: "")
    monkeypatch.setattr(review, "screen", lambda *args, **kwargs: {"status": "source_review"})
    monkeypatch.setattr(review, "check_choice", lambda *args: "source_review")
    monkeypatch.setattr(review, "collect", lambda *args: {"A": [{"kind": "formed_later"}]})
    reports = dict(verified={"B": []}, competing=False, crowded=False)
    rec = dict(input=dict(eids=["A"], donors=[], target_donors=[]),
               facts=dict(corroboration=dict(filings={}, reports=reports)))
    result = review.examine(None, None, None, None, rec, payment("Town School District"),
                            dict(ein="A", legal="District Foundation"))
    assert not result["previously_checked"]
    assert result["holds"] == ["different_public_role", "different_reported_identity", "formed_later"]
