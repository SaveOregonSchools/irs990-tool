import pytest

import grant_source_screen as checks


def test_prior_protection_ends_check_before_file_access():
    assert checks.screen(None, None, {}, {}, "123", previous_hold="protected")["status"] == "protected"
    assert checks.screen(None, None, {"prior_veto": "opposing_report"}, {}, "123")["status"] == "opposing_report"


@pytest.mark.parametrize("section,disclosure", [
    ("", ""), ("check_historical_subsection", ""), ("", "daf_sponsor_conflict"),
    ("inconsistent_filed_subsections", "daf_disclosure_conflict")
])
def test_independent_flags_can_only_add_review_holds(monkeypatch, section, disclosure):
    monkeypatch.setattr(checks, "check_choice", lambda *a: "source_review")
    monkeypatch.setattr(checks, "subsection", lambda *a: section)
    monkeypatch.setattr(checks, "sponsor", lambda *a: dict(hold=disclosure, evidence=[{"year": 2024}]))
    result = checks.screen(None, None, {"intake": {"holds": []}}, {}, "932345678")
    assert result["holds"] == list(filter(bool, [section, disclosure]))
    assert result["status"] == ("hold" if section or disclosure else "source_review")
    assert result["sponsor_evidence"] == [{"year": 2024}]
