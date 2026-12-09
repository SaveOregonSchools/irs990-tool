"""Offline provider contract tests. No CLI, HTTP calls or live databases."""
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

import grant_ai_assist_v1 as ai
import grant_ai_batch_worker as worker
import grant_codex as luna
import monthly_filings
import stage_grant_update as stage


def packet(key):
    return {"signature_hash": key, "input": {
        "grant_recipient_signature": {"signature_hash": key, "name": "Example"},
        "first_pass": {}, "candidates": [{"candidate_id": "C1", "ein": "123456789"}]}}


def decision(**override):
    return dict({"decision": "SELECT_CANDIDATE", "candidate_id": "C1", "needs_human_review": False,
                 "confidence": .98, "confidence_label": "high", "reason_codes": ["name_address"],
                 "explanation": "Name, street and ZIP match."}, **override)


def test_new_matches_hold_unsafe_choices_without_redeciding_history():
    sig = {"reported_ein": ""}
    c = dict(candidate_id="C1", candidate_name="A", ein="123456789",
             name_score=1, exact_address=1, zip_match=1)
    def validate(output, **opts):
        return ai.validate_ai_output(output, [c], sig, .90, **opts)
    assert validate(decision())["auto_accept"] == 1
    alias = dict(c, source="bmf_sort_name")
    assert ai.validate_ai_output(decision(), [alias], sig, .90)["review_hold"] == "bmf_sort_name_requires_review"
    assert ai.validate_ai_output(decision(), [alias], sig, .90, historical=True)["auto_accept"] == 1
    for output in (decision(confidence=.12), decision(needs_human_review=True),
                   decision(candidate_id="", explanation="C1"), decision(confidence=float("nan")),
                   decision(confidence_label="low"), decision(needs_human_review=None)):
        assert validate(output)["auto_accept"] == 0
    legacy = decision(confidence=.12, needs_human_review=True)
    assert validate(legacy, historical=True)["auto_accept"] == 1
    assert validate(decision(candidate_id=""), historical=True)["auto_accept"] == 1
    sig["reported_ein"] = "932224567"
    assert validate(decision())["review_hold"] == "conflicting_filing_evidence"
    sig["reported_ein"] = ""
    also = dict(c, candidate_id="C2", ein="222222222")
    assert not ai.validate_ai_output(decision(), [c, also], sig, .9)["auto_accept"]
    checked = validate(decision())
    ai.hold_filed_conflict(checked, "sig", ({"sig": {"222222222"}}, set()))
    assert not checked["auto_accept"]
    assert worker.normalize_model_output(decision(candidate_id=""), packet("a"))["decision"] == "HUMAN_REVIEW"


def test_codex_only_receives_evidence_and_binds_ids_to_each_group():
    packets = [dict(packet("key1"), batch_export={"source_db": "PRIVATE"}), packet("key2")]
    packets[0]["input"]["grant_recipient_signature"]["prior_decision"] = "PRIVATE"
    packets[0]["input"]["first_pass"]["output"] = "PRIVATE"
    packets[1]["input"]["candidates"][0]["private_note"] = "PRIVATE"
    text, keys = luna.request(packets, "Use the evidence")
    assert "PRIVATE" not in text and "key1" not in text
    rows = [decision(case_id=k, candidate_id=k+"-C1") for k in keys]
    def validate(values):
        return luna.validate_results({"results": values}, keys, worker.AI_DECISION_SCHEMA)
    assert validate(rows) == [decision(), decision()]
    for wrong in (rows[:1], rows[::-1], [rows[1],rows[1]], [rows[0],dict(rows[1],candidate_id="G01-C1")],
                  [rows[0],dict(rows[1],confidence=True)], [rows[0],dict(rows[1],needs_human_review="false")]):
        with pytest.raises(ValueError):
            validate(wrong)


def fake_cli(monkeypatch):
    calls = []
    monkeypatch.setattr(luna, "client", lambda: object())
    def invoke(auth, prompt, schema, timeout, effort):
        assert effort in luna.OUTPUT_RESERVES
        cases = json.loads(prompt.split("<case-data>\n")[1].split("\n</case-data>")[0])
        calls.append(len(cases))
        rows = [decision(case_id=r["case_id"],candidate_id=r["candidates"][0]["candidate_id"]) for r in cases]
        return json.dumps({"results":rows}), {"input_tokens":1000, "cached_input_tokens":500, "output_tokens":100}
    monkeypatch.setattr(luna,"invoke",invoke)
    return calls


def run_flags(tmp_path, n=3):
    path = tmp_path/"adjudication_packets_000001.jsonl"
    path.write_text("".join(json.dumps(packet(str(i)))+"\n" for i in range(n)), encoding="utf8")
    return ["--input-file", str(path), "--output-dir", str(tmp_path/"out"), "--provider", "codex",
            "--groups-per-request","2", "--parallel-workers","2","--credit-budget","1"]


def test_batch_resume_no_duplicate_spend_and_reject_changed_input(monkeypatch,tmp_path):
    calls = fake_cli(monkeypatch)
    flags = run_flags(tmp_path)
    assert worker.main(flags) == worker.main(flags) == 0
    assert sorted(calls) == [1,2]
    rows = list(worker.read_jsonl(tmp_path/"out"/"decisions_000001.jsonl"))
    assert len(rows) == 3 and all(r["output"]==decision() for r in rows)
    assert len({r["signature_hash"] for r in rows})==3
    assert luna.credits(dict(input_tokens=1000,cached_input_tokens=500,output_tokens=100)) == pytest.approx(.002625)
    p=Path(flags[1])
    p.write_text(p.read_text().replace("Example","Other"), encoding="utf8")
    with pytest.raises(ValueError,match="Packet changed"):
        worker.main(flags)
    with pytest.raises(RuntimeError,match="different settings"):
        worker.main(flags[:4])


def test_effort_changes_the_reservation_and_cannot_mix_with_prior_outputs(monkeypatch, tmp_path):
    calls = fake_cli(monkeypatch)
    flags = run_flags(tmp_path, 1)
    assert worker.main([*flags, "--reasoning-effort", "high"]) == 0
    manifest = json.loads((tmp_path/"out"/"worker_run_manifest.json").read_text())
    assert manifest["settings"]["reasoning_effort"] == "high"
    with pytest.raises(RuntimeError, match="different settings"):
        worker.main(flags)
    assert calls == [1]
    assert luna.reservation(b"data", 5, "high") > luna.reservation(b"data", 5, "medium") > luna.reservation(b"data", 5)
    with pytest.raises(ValueError, match="reasoning"):
        luna.options(1, 1, 1, "unknown")


def test_import_requires_codex_manifest_and_matching_request_metadata():
    manifest = {"settings": {"model": luna.MODEL, "provider": "codex", "groups_per_request": 10}}
    run = ai.external_import_row_args(SimpleNamespace(), manifest)
    record = {"worker": {"provider": "codex", "request_id": "c" * 32}}
    review = ai.decision_provenance(run, record)
    assert review.provider_options == {"groups_per_request": 10, "request_id": "c" * 32}
    assert "request_id" not in run.provider_options
    with pytest.raises(ValueError, match="manifest"):
        ai.decision_provenance(ai.external_import_row_args(SimpleNamespace(), {}), record)
    with pytest.raises(ValueError, match="request ID"):
        ai.decision_provenance(run, {"worker": {"provider": "codex"}})
    with pytest.raises(ValueError, match="original model"):
        ai.decision_provenance(run, {"worker": {"provider": "ollama"}})


def test_cannot_resume_with_missing_ledger_or_changed_unsent_group(monkeypatch, tmp_path):
    calls = fake_cli(monkeypatch)
    flags = run_flags(tmp_path)
    worker.main([*flags, "--limit", "2"])
    assert calls == [2]
    p = Path(flags[1])
    lines = p.read_text().splitlines()
    p.write_text("\n".join([*lines[:-1], lines[-1].replace("Example", "Edited")]) + "\n")
    with pytest.raises(ValueError, match="Packet changed"):
        worker.main(flags)
    (tmp_path / "out" / "codex-usage.sqlite").rename(tmp_path / "saved-ledger.sqlite")
    with pytest.raises(ValueError, match="original Codex usage ledger"):
        worker.main(flags)
    assert calls == [2]


def test_credit_guard_accounts_for_inflight_and_unknown_usage(monkeypatch,tmp_path):
    calls = fake_cli(monkeypatch)
    flags = run_flags(tmp_path,4)
    budget = luna.reservation(luna.request([packet("0"), packet("1")],
                              worker.get_system_prompt(worker.build_parser().parse_args(flags)))[0].encode(), 2)
    flags[-1] = str(budget + .001)
    with pytest.raises(RuntimeError,match="budget"):
        worker.main(flags)
    assert calls==[2]
    with pytest.raises(RuntimeError,match="budget"):
        worker.main([*flags[:-1], "0.001"])
    assert calls==[2]
    def timeout(*args):
        raise TimeoutError()
    monkeypatch.setattr(luna, "invoke", timeout)
    with pytest.raises(TimeoutError):
        worker.main([*flags[:-1],"1"])
    with sqlite3.connect(tmp_path/"out"/"codex-usage.sqlite") as db:
        assert db.execute("select count(*) from requests where status='failed' and estimated_credits>0").fetchone()==(1,)
    assert len(list(worker.read_jsonl(tmp_path/"out"/"decisions_000001.jsonl")))==2


def test_stage_rejects_mixed_incomplete_stale_or_extra_results(tmp_path):
    packets = tmp_path/"packets"
    answers = tmp_path/"decisions"
    packets.mkdir()
    answers.mkdir()
    data = [packet("a"),packet("b")]
    (packets/"adjudication_packets_000001.jsonl").write_text(
        "".join(json.dumps(item)+"\n" for item in data))
    def manifest():
        (answers/"worker_run_manifest.json").write_text(json.dumps({
            "settings": {"provider": "codex", "model": luna.MODEL},
            "packet_sha256": {p.name: worker.packet_file_sha256(p) for p in packets.glob("*.jsonl")},
        }))
    manifest()
    path = answers/"decisions_000001.jsonl"
    rows = [{"signature_hash":p["signature_hash"],"input_sha256":worker.packet_input_sha256(p["input"]),
             "worker":{"provider":"codex"}, "output":decision()} for p in data]
    def put(items):
        path.write_text("".join(json.dumps(r)+"\n" for r in items))
    put(rows)
    stage.check_ai_outputs(tmp_path,2,"codex")
    with pytest.raises(ValueError):
        stage.check_ai_outputs(tmp_path,2,"ollama")
    for items in (rows[:1], rows+rows[:1], [rows[0],dict(rows[1],input_sha256="old")],
                  [rows[0], dict(rows[1], worker={"provider":"ollama"})]):
        put(items)
        with pytest.raises(ValueError):
            stage.check_ai_outputs(tmp_path,2,"codex")
    put(rows)
    (packets/"adjudication_packets_000002.jsonl").write_text(json.dumps(data[0])+"\n")
    (answers/"decisions_000002.jsonl").write_text(json.dumps(rows[0])+"\n")
    manifest()
    with pytest.raises(ValueError, match="duplicate AI recipient"):
        stage.check_ai_outputs(tmp_path,3,"codex")


def test_cli_refuses_api_key_or_untrusted_tool_events(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY","never-forward")
    monkeypatch.setattr(luna.shutil,"which",lambda name: "codex.exe")
    def login(cmd,**kw):
        assert "OPENAI_API_KEY" not in kw["env"]
        return SimpleNamespace(returncode=0,stdout=b"Logged in using API key",stderr=b"")
    monkeypatch.setattr(luna.subprocess,"run",login)
    with pytest.raises(RuntimeError,match="ChatGPT"):
        luna.client()
    def tool(cmd,**kw):
        assert "read-only" in cmd and "--ephemeral" in cmd and "--ignore-user-config" in cmd
        assert "gpt-6-luna" in cmd and "--output-schema" in cmd
        events=[dict(type="item.completed",item=dict(type="command_execution")),dict(type="turn.completed",usage={})]
        return SimpleNamespace(returncode=0,stdout=b"\n".join(json.dumps(e).encode() for e in events))
    monkeypatch.setattr(luna.subprocess,"run",tool)
    with pytest.raises(RuntimeError,match="tool activity"):
        luna.invoke(("codex.exe",{}),"synthetic",worker.AI_DECISION_SCHEMA,10)


def test_monthly_disabled_local_and_explicit_codex_modes(tmp_path,monkeypatch):
    prior={"main":"old","grants":"old-work"}
    paths={"main":"new","grants":"new-work"}
    (tmp_path/"reviews").touch()
    inputs=dict(bmf_dir="bmf",grant_archive="arc",prior_review_audit=tmp_path/"reviews")
    cfg=dict(xml_roots=[str(tmp_path)],min_free_gib=200,ai_enabled=False,ai_min_total_amount=100000)
    def plan():
        args=monthly_filings.grant_args(prior,paths,inputs,cfg,tmp_path)
        return dict(stage.commands(stage.arguments(args)))
    assert "ai" not in plan()
    cfg.update(ai_enabled=True)
    assert "--ollama-url" in plan()["ai"] and "apply_ai" in plan()
    cfg.update(ai_provider="codex",ai_workers=3,ai_credit_budget=20,ai_reasoning_effort="high")
    p=plan()
    assert "--ollama-url" not in p["ai"] and "gpt-6-luna" in p["ai"]
    assert p["ai"][p["ai"].index("--reasoning-effort")+1] == "high"
    assert "--changed-since" in p["export_ai"] and "--dry-run" in p["validate_ai"]
    assert "import_ai" not in p and "apply_ai" not in p
    cfg.update(ai_mode="apply")
    assert "apply_ai" in plan() and "recheck_filed_recipients" in plan()
    cfg.update(ai_workers=99)
    with pytest.raises(ValueError):
        plan()
