from grant_shared_address_review import binds, filed_alias_review, _dba
import pytest


def test_explicit_alias_requires_both_names_and_role():
    p = "NEW AMERICA FOUNDATION DBA NEW AMERICA"
    assert binds(p, "New America Foundation Inc", "NEW AMERICA")
    assert not binds(p, "New America Fund Inc", "NEW AMERICA")
    assert not binds(p, "New America Foundation Inc", "NEW AMERICA TRUST")
    assert not binds("ABC", "XYZ", "ABC")
    assert binds("BROADSTAGE", "Madison Project", "THE BROAD STAGE")
    assert not binds("BROADSTAGE", "BROADSTAGE", "")


def test_no_override():
    for other in ["shared_site_first_filing", "shared_site_related_identity", "foundation_status_conflict"]:
        for reasons in ([other], [other, "shared_site_no_same_year_return"]):
            assert filed_alias_review(None,None,None,None,None,reasons)["reason"]=="preserve_hold"


def test_only_direct_form_field(tmp_path):
    p=tmp_path/"return.xml"
    field="<DoingBusinessAsName><BusinessNameLine1Txt>Rainbow Theater</BusinessNameLine1Txt></DoingBusinessAsName>"
    def run(body):
        p.write_text("<Return><ReturnData><IRS990>"+body+"</IRS990></ReturnData></Return>")
        return _dba(p)[0]
    assert run(field)=="Rainbow Theater"
    assert run("<Related>"+field+"</Related>")==""
    with pytest.raises(ValueError):run(field+field)
