import pytest

from grant_review_metrics import score


def sample():
    cases = [
        {"case_id": f"G{i}", "candidates": [{"id": "C1", "ein": "111111111"}] if i else []}
        for i in range(6)
    ]
    votes = {f"G{i}": {"case_id": f"G{i}", "choice": "C1" if i < 4 else ""}
             for i in range(1, 6)}
    ref = {f"G{i}": ("111111111" if i in (1, 2, 5) else "222222222") for i in range(6)}
    return cases, votes, ref


def test_score_accounts_for_absent_and_empty_separately():
    cases, votes, ref = sample()
    assert score(cases, votes, ref) == {
        "n": 6, "queried": 5, "agree": 2, "empty": 1, "available": 3,
        "absent": 2, "absent_different": 1, "absent_blank": 1, "available_blank": 1,
    }
    result = score(cases, votes, ref, exclude={"G3"})
    assert result["n"] == 5 and result["excluded"] == 1 and "absent_different" not in result


@pytest.mark.parametrize("fault", ["missing", "unknown", "invalid", "extra", "incomplete"])
def test_score_rejects_invalid_pairing(fault):
    cases, votes, ref = sample()
    if fault == "missing":
        del votes["G2"]
    elif fault == "unknown":
        votes["G4"]["choice"] = "C7"
    elif fault == "invalid":
        ref["G4"] = ""
    elif fault == "extra":
        votes["G0"] = {"case_id": "G0", "choice": ""}
    else:
        del ref["G2"]
    with pytest.raises((ValueError, RuntimeError)):
        score(cases, votes, ref)
