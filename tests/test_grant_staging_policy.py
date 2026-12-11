import pytest

from grant_staging_policy import WEAK, inference_gate, staged_action

EIN = "741234567"
ALT = "372345678"


def gate(method="address_zip_unique", **kw):
    opts = dict(reported=False, self_link=False, excluded=False, source_hold="",
                campus=None, dated=None)
    return inference_gate(method, EIN, **{**opts, **kw})


@pytest.mark.parametrize("method", sorted(WEAK))
def test_later_rule_cannot_reinstate_a_single_signal(method):
    assert gate(method).startswith("require_")
    assert gate(method, assisted=True).startswith("require_")
    assert gate(method, dated=ALT) == "dated_conflict"
    assert gate(method, dated=EIN) == "dated_supported"
    assert gate(method, source_hold="agency", dated=EIN) == "source_hold"


def test_campus_abstention_is_binding_and_different_signals_do_not_overwrite():
    assert gate(campus="", dated=EIN) == "campus_hold"
    assert gate(campus=EIN, dated=ALT) == "campus_conflict"
    assert gate(campus=ALT) == "campus_conflict"
    assert gate(campus=EIN) == "campus_supported"
    assert gate(campus=EIN, excluded=True) == "excluded_pair"
    assert gate(campus=EIN, self_link=True) == "self_link"
    assert gate(reported=True, dated=EIN) == "preserve_filed"
    assert gate("none", assisted=True) == "require_candidate_corroboration"


def test_history_and_independent_audit_are_both_required():
    kw = dict(current=ALT, proposed=EIN, gate=gate(dated=EIN), protected=False,
              contradictory=False, checked=True)
    def outcome(**changes):
        return staged_action(**{**kw, **changes})
    assert outcome() == "correct"
    assert outcome(current="") == "add"
    assert outcome(checked=False) == "review"
    assert outcome(protected=True) == "preserve"
    assert outcome(protected=True, contradictory=True) == "protected_review"
    assert outcome(contradictory=True) == "review"
    assert outcome(gate=gate()) == "review"
    assert outcome(proposed="") == "retain"
    assert outcome(proposed="", current="") == "open"
    assert gate(reported=EIN, self_link=True) == "self_link"
    assert outcome(current=EIN, donor=EIN, protected=True) == "suppress"
    assert outcome(donor=EIN) == "retain"
    assert outcome(donor=EIN, current="") == "open"
    assert outcome(donor=EIN, gate="self_link", proposed="") == "retain"
