from copy import deepcopy

import pytest

from grant_rank_training import assess_ranks, eligible


def sample():
    return dict(input=dict(ids=[11], rebuilt=True, excluded_ids=[11], donors=["231234567"],
                           name="Local Hospital", label="LOCAL HOSPITAL", years=[2020], place="",
                           quarantined_count=0, mismatch=False, noncanonical=False, eids=["301234567"]),
                facts=dict(candidates={"301234567": dict(bmf=[], returns=[], reports=[], omitted={})}))


def test_filed_ein_outside_ballot_trains_abstention():
    data = sample()
    old = deepcopy(data)
    rows, stats = eligible([(11, "351234567", data)], [], [], [])
    assert rows[0][1] == 0 and stats["pairs"] == 1 and data == old
    rows, _ = eligible([(11, "301234567", data)], [], [], [])
    assert rows[0][1] == 1
    with pytest.raises(ValueError, match="Stale model"):
        assess_ranks({"G1": data}, {"features": "stale"})


@pytest.mark.parametrize("excluded", [([11], [], []), ([], ["301234567"], []), ([], [], ["LOCAL HOSPITAL"])])
def test_exclusions_by_any_key(excluded):
    with pytest.raises(ValueError, match="overlap"):
        eligible([(11, "301234567", sample())], *excluded)
