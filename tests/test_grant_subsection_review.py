import pytest

from grant_subsection_review import review, subsection


@pytest.mark.parametrize("raw", ["501 (C) 3", "501c3", "501(c)(3)", " 501 c ( 3 ) "])
def test_explicit_subsection(raw):
    assert subsection(raw) == "03"


@pytest.mark.parametrize("raw", ["3", "509(A)(1)", "501(c)3 project", "501(3)", "501c30", None])
def test_ambiguous_descriptions_never_set_status(raw):
    assert not subsection(raw)


def test_review_holds_wrong_role_without_nominating_an_alternate():
    ein = "932345678"
    profile = dict(kind="bmf_name", subsection="04")
    record = dict(input=dict(ids=[1, 2], eids=[ein]),
                  facts=dict(candidates={ein: dict(bmf=[profile])}))
    original = dict(verified=True, grants=[dict(id=i, verified=True, canonical="f", filing="f",
                                               irc="501 (C) 3") for i in (1, 2)])
    assert review(record, original, ein) == "check_historical_subsection"
    assert review(record, original, "") == ""
    profile["kind"] = "bmf_sort_name"
    assert not review(record, original, ein)
    profile.update(kind="bmf_name", subsection="03")
    assert not review(record, original, ein)
    original["grants"][1]["irc"] = "501c4"
    assert review(record, original, ein) == "inconsistent_filed_subsections"
    original["grants"][1]["canonical"] = "other"
    with pytest.raises(ValueError):
        review(record, original, ein)
