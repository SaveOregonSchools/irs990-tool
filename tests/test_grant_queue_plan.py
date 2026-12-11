import pytest

import grant_queue_plan as plan


def row(**options):
    return dict(dict(signature="A", tag="G1", ids=[11, 12], amount=100000, status="pending"), **options)


def test_group_total_is_inclusive_and_distinct_from_transport_approval():
    values = [row(), row(signature="B", tag="G2", ids=[13], amount=250000, status="transport_hold"),
              row(signature="C", tag="G3", ids=[15], amount=300000, status="identity_hold")]
    output = plan.summarize(values, [100000, 250000, 500000])
    t = output["thresholds"]
    assert not output["ai_enabled"] and not output["authorized_for_dispatch"]
    assert t[100000]["eligible"] == dict(groups=2, grants=3, dollars=350000)
    assert t[100000]["pending"] == dict(groups=1, grants=2, dollars=100000)
    assert t[250000]["eligible"]["groups"] == t[250000]["transport_hold"]["groups"] == 1
    assert t[500000]["eligible"]["groups"] == 0


@pytest.mark.parametrize("bad", [
    row(), row(signature="B", tag="G2", ids=[11]), row(ids=[11, 11]),
    row(status="approved"), row(amount=float("nan")), row(amount=-1),
])
def test_bad_groups_are_rejected(bad):
    with pytest.raises(ValueError):
        plan.summarize([row(), bad] if bad["status"] == "pending" and bad["amount"] == 100000
                       else [bad], [100000])


def test_payment_protection_and_ballot(monkeypatch):
    ein = "741234567"
    packet = dict(case_id="G1", candidates=[dict(ein=ein)])
    monkeypatch.setattr(plan, "present", lambda *a: packet)
    monkeypatch.setattr(plan, "inspect_packet", lambda p: dict(holds=[], review=["name"]))
    record = dict(input=dict(ids=[1, 2], eids=[ein], target_donors=["461234567"]), facts={})
    grants = [dict(id=i, verified=True, canonical="T", filing="T", xml_sha256="x",
                   cash=40000, noncash=10000) for i in (1, 2)]
    opts = dict(grants=grants, amount=100000, membership=[1, 2], protected=False,
                excluded=[], issues=[], proof_hash="evidence")
    def run(**kw):
        return plan.screened_row("A", record, packet, **{**opts, **kw})
    assert run()["status"] == "pending"
    assert run(issues=["routed"])["status"] == "identity_hold"
    for bad in [dict(amount=90000), dict(protected=True), dict(excluded=[ein]), dict(membership=[1]),
                dict(grants=[dict(grants[0], cash=-1, noncash=50001), grants[1]]),
                dict(grants=[dict(grants[0], reported=ein), grants[1]])]:
        with pytest.raises(ValueError):
            run(**bad)
