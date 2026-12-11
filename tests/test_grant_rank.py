import math

import pytest

import grant_rank as ranks


def test_fit_learns_to_decline_and_handles_ties(monkeypatch):
    def vector(value):
        return (1., value, *[0.] * (len(ranks.COLUMNS) - 2))

    rows = [([vector(1), vector(0)], 1), ([vector(0)], 0)] * 35
    model = ranks.fit(rows)
    assert model["loss"] < model["initial"]
    monkeypatch.setattr(ranks, "features", lambda item, x: vector(x)[1:])

    def predict(values):
        choices = {str(i): v for i, v in enumerate(values)}
        return ranks.rank({"input": {"eids": list(choices)}, "facts": {"candidates": choices}}, model)

    assert predict([0, 1])["lead"] == "1"
    assert predict([1, 1])["lead"] == ""
    assert predict([0])["outside"] > 0.5
    assert predict([])["outside"] == 1.
    assert predict([0, 1])["order"] == ["1", "0"]
    model["weights"][0] = math.nan
    with pytest.raises(ValueError, match="Incompatible"):
        predict([1])


def test_incomplete_answers_and_invalid_vectors_fail_closed():
    row = (1.,) * len(ranks.COLUMNS)
    for data in ([([row], 2)], [([row], 0)], [([row], 1)], [([row], 0), ([(1., math.inf)], 1)]):
        with pytest.raises(ValueError):
            ranks.fit(data)
