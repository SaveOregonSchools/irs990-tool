import pytest

from review_grant_pilot import compare


def test_model_proposals_are_separate_from_protected_work():
    rows = [dict(case_id="G1",suggested="123456789",blind_check="123456789",verify_originals=""),
            dict(case_id="G2",suggested="987654321",blind_check="",verify_originals=""),
            dict(case_id="G3",suggested="",blind_check="",verify_originals="")]
    counts = compare(rows, {"G1":"123456789", "G2":"", "G3":"987654321"})
    assert counts["suggested"] == dict(correct=1, incorrect=1, abstained=1, negative_held=0)
    assert counts["blind_check"] == dict(correct=1, incorrect=0, abstained=1, negative_held=1)
    assert counts["verify_originals"] == dict(correct=0, incorrect=0, abstained=2, negative_held=1)
    with pytest.raises(ValueError):
        compare(rows, {"G1":"123456789","G2":""})
    with pytest.raises(ValueError):
        compare(rows, {"G1":"123456789","G2":"","G3":None})
