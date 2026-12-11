"""No live grant input or model endpoint is used in these tests."""
from types import SimpleNamespace

import pytest

import grant_pilot_packets as packets
import grant_pilot_run as run
import grant_pilot_transport as transport


def data():
    entry=dict(bmf=[dict(kind="bmf_name",name="SAINT PAUL CHARITY",place="OR97301|SALEM|123 MAIN ST")],
               donors=2,returns=[],reports=[dict(year=2022),dict(year=2024)])
    info=dict(name="St Paul Charity",label="ST PAUL CHARITY",display_place="OR97301|SALEM|123 MAIN ST",
              place="OR97301|SALEM|123 MAIN ST",years=[2023],eids=["123456789"],aliases={},
              mismatch=False,crowded=False,noncanonical=False,target_donors=["223456789"])
    facts=dict(candidates={"123456789":entry},other_reports=[],nearby=[])
    return dict(input=info,facts=facts)


def test_frozen_input_excludes_private_keys(tmp_path):
    x=data()
    x["input"].update(selected_ein="TOP SECRET",reported_ein="TOP SECRET",signature_hash="DO NOT SEND")
    c=packets.present("G7",x["input"],x["facts"])
    packets.freeze(tmp_path,[c],{"G7":x},{})
    jobs=[next(run.requests(run.checked_cases(tmp_path),m)) for m in (transport.TERRA,transport.SOL,transport.NEMOTRON)]
    assert len({j.prompt for j in jobs})==1
    assert "SECRET" not in jobs[0].prompt and "DO NOT SEND" not in jobs[0].prompt
    assert c["candidates"][0]["report_years"]==[2022,2024]
    (tmp_path/"cases.json").write_text("[]")
    with pytest.raises(ValueError,match="Changed pilot"):
        run.checked_cases(tmp_path)


def test_unknown_grant_ein_never_used():
    s=packets.normalized_signature(dict(label="Program A",street="100 Main",line2="Suite 5",city="Salem",
                                        state="OR",zip="973012345",reported="123456789"))
    assert s["reported_ein"]=="" and s["zip5"]=="97301" and s["street"].endswith("Suite 5")


def test_pause_drains_pending_and_resumes_without_rebilling(tmp_path, monkeypatch):
    monkeypatch.setattr(run.shutil, "disk_usage", lambda _: SimpleNamespace(free=300 * 2**30))
    monkeypatch.setattr(transport, "codex_client", lambda: object())
    audit = {k: data() for k in ("G1", "G2")}
    cases = [packets.present(k, r["input"], r["facts"]) for k, r in audit.items()]
    packets.freeze(tmp_path, cases, audit, {})
    dest = tmp_path / "trial"
    pause = dest / "pause.requested"
    calls = []

    def mock(req, **kwargs):
        calls.append(req.case_ids)
        if len(calls) == 1:
            pause.touch()
        return dict(usage=dict(input_tokens=80, output_tokens=10, cached_input_tokens=0),
                    elapsed_seconds=.01, results=[dict(case_id=req.case_ids[0], choice="C1",
                                                      confidence="high", reason="identity")])

    monkeypatch.setattr(transport, "invoke", mock)
    args = tmp_path, dest, transport.TERRA
    with pytest.raises(ValueError, match="Pilot paused"):
        run.trial(*args, workers=1, budget=10, stop_on_unknown=True)
    progress = run.load(dest / "progress.json")
    assert progress["saved"] == 1 and progress["unknown"] == 0
    pause.unlink()
    report = run.trial(*args, workers=1, budget=10, stop_on_unknown=True)
    assert report["saved"] == report["attempts"] == 2
    assert calls == [("G1",), ("G2",)]


def test_cost_retry_resume_and_case_separation(tmp_path,monkeypatch):
    monkeypatch.setattr(run.shutil,"disk_usage",lambda _:SimpleNamespace(free=300*2**30))
    monkeypatch.setattr(transport,"codex_client",lambda:object())
    audit={k:data() for k in ("G1","G2")}
    cases=[packets.present(k,r["input"],r["facts"]) for k,r in audit.items()]
    packets.freeze(tmp_path,cases,audit,{})
    calls=[]
    def mock(req,**kwargs):
        calls.append(req.case_ids)
        if len(calls)==1:
            raise transport.TransportError("no response",None,0.1)
        return dict(usage=dict(input_tokens=80,output_tokens=10,cached_input_tokens=0),elapsed_seconds=.01,
                    results=[dict(case_id=req.case_ids[0],choice="C1",confidence="high",reason="identity")])
    monkeypatch.setattr(transport,"invoke",mock)
    args=tmp_path,tmp_path/"test",transport.TERRA
    with pytest.raises(ValueError,match="cap reached"):
        run.trial(tmp_path,tmp_path/"tiny",transport.TERRA,workers=1,budget=.01)
    assert not calls
    report=run.trial(*args,workers=1,budget=10)
    assert report["groups"]==2 and report["unknown"]==1 and len(calls)==3
    assert all(len(batch)==1 for batch in calls)
    assert report["charged_or_reserved"]>report["credits"]
    assert run.trial(*args,workers=1,budget=10)["groups"]==2
    assert len(calls)==3
    with pytest.raises(ValueError,match="mix runs"):
        run.trial(*args,workers=1,budget=20)
    with pytest.raises(ValueError, match="Missing prior usage"):
        run.trial(*args,workers=1,budget=10,stop_on_unknown=True)
    calls.clear()
    with pytest.raises(ValueError, match="Missing usage receipt"):
        run.trial(tmp_path,tmp_path/"strict",transport.TERRA,workers=1,budget=10,stop_on_unknown=True)
    assert len(calls) == 1


def test_supervised_referrals_require_abstention_and_evidence():
    from grant_review_trial import referrals

    cases = [dict(case_id=k, candidates=[dict(donors=n) for n in donors])
             for k, donors in [("G1", [1]), ("G2", [0]), ("G3", [0, 1]), ("G4", [0, 0])]]
    votes = {r["case_id"]: dict(choice="") for r in cases}
    votes["G1"]["choice"] = "C1"
    assert referrals(cases, votes) == ["G2", "G3"]
    del votes["G2"]
    with pytest.raises(ValueError, match="Incomplete Terra"):
        referrals(cases, votes)


def test_supervised_queue_uses_all_three_seals(tmp_path):
    from grant_review_trial import plan
    from stage_grant_pilot import checked_findings

    records = {"G1": data()}
    checks = {"G1": dict(route="terra", protection="", finding={"proof": (1, 2)})}
    args = (tmp_path, "terra", records, checks, {}, {"a": "private"})
    stage, _ = plan(*args, ceiling=25)
    assert checked_findings(stage)["G1"]["finding"]["proof"] == [1, 2]
    assert plan(*args, ceiling=25) == (stage, 25)
    with pytest.raises(ValueError, match="terms"):
        plan(*args, ceiling=30)
    (stage / "headers.json").write_text("{}")
    with pytest.raises(ValueError, match="Changed source checks"):
        plan(*args, ceiling=25)
