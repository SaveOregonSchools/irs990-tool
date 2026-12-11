"""Ollama control requests are isolated from inference and opt-in."""
import io
import json

import pytest

import grant_ai_batch_worker as worker
import stage_grant_update as stage


URL = "http://localhost:11434/ollama/api/chat"
GEMMA = "grant-ai-adjudicator:gemma4-12b"
BOLT = "nemotron-3.5-bolt:e4b"


def test_unload_only_explicit_residents_and_verify_before_return(monkeypatch):
    requests = []
    state = {GEMMA, "old:latest", "unrelated:latest"}

    def api(request, timeout):
        assert request.full_url.startswith(URL.removesuffix("chat"))
        route = request.full_url.rsplit("/", 1)[1]
        requests.append((request.get_method(), route))
        if route == "generate":
            payload = json.loads(request.data)
            assert payload == {"model": payload["model"], "stream": False, "keep_alive": 0}
            state.remove(payload["model"])
            result = {"done": True, "done_reason": "unload"}
        else:
            assert route in ("tags", "ps")
            result = {"models": [{"name": m} for m in (state | {BOLT} if route == "tags" else state)]}
        return io.BytesIO(json.dumps(result).encode())

    monkeypatch.setattr(worker.urllib.request, "urlopen", api)
    released = worker.unload_ollama_models(URL, [GEMMA, GEMMA, "old", "absent"], target=BOLT)
    assert set(released) == {GEMMA, "old:latest"}
    assert state == {"unrelated:latest"}
    assert requests == [("GET", "tags"), ("GET", "ps"), ("POST", "generate"),
                        ("POST", "generate"), ("GET", "ps")]


def test_preflight_never_evicts_target_or_unloads_for_unavailable_target(monkeypatch):
    requests = []

    def api(url, route, body=None, timeout=30):
        requests.append(route)
        return {"models": [{"name": GEMMA}]}

    monkeypatch.setattr(worker, "ollama_control", api)
    with pytest.raises(ValueError, match="selected"):
        worker.unload_ollama_models(URL, ["grant:latest"], target="grant")
    with pytest.raises(ValueError, match="not installed"):
        worker.unload_ollama_models(URL, [GEMMA], target=BOLT)
    assert requests == ["tags"]


@pytest.mark.parametrize("acknowledged", [True, False])
def test_worker_fails_closed_if_unload_is_unconfirmed_or_still_resident(monkeypatch, acknowledged):
    def api(url, route, body=None, timeout=30):
        if route == "generate":
            return {"done": acknowledged}
        return {"models": [{"name": GEMMA}, {"name": BOLT}]}

    monkeypatch.setattr(worker, "ollama_control", api)
    with pytest.raises(RuntimeError, match="still resident" if acknowledged else "did not confirm"):
        worker.unload_ollama_models(URL, [GEMMA], target=BOLT, timeout=0)


def test_switch_once_before_pending_work_and_never_for_codex_or_completed_resume(tmp_path, monkeypatch):
    calls = []

    def unload(url, names, *, target):
        calls.append(("unload", url, names, target))
        return names

    def process(packet, args):
        key = packet["signature_hash"]
        calls.append(("infer", key))
        return key, {"signature_hash": key, "input_sha256": worker.packet_input_sha256(packet["input"])}, None

    monkeypatch.setattr(worker, "unload_ollama_models", unload)
    monkeypatch.setattr(worker, "process_one", process)
    for n in (1, 2):
        (tmp_path / f"adjudication_packets_{n:06d}.jsonl").write_text(
            json.dumps({"signature_hash": str(n), "input": {"name": "Example"}}) + "\n")
    flags = ["--input-dir", str(tmp_path), "--output-dir", str(tmp_path / "review"),
             "--ollama-url", URL, "--model", BOLT, "--unload-ollama-model", GEMMA]
    assert worker.main(flags) == worker.main(flags) == 0
    with pytest.raises(ValueError, match="codex"):
        worker.main([*flags, "--provider", "codex"])
    assert calls == [("unload", URL, [GEMMA], BOLT), ("infer", "1"), ("infer", "2")]


def test_stage_forwards_only_explicit_local_switch(tmp_path):
    flags = ["--db", "new", "--work-db", "work", "--prior-db", "old", "--prior-work-db", "prior",
             "--run-dir", str(tmp_path / "stage"), "--bmf-dir", str(tmp_path), "--archive-root", str(tmp_path),
             "--model", BOLT, "--unload-ollama-model", GEMMA, "--unload-ollama-model", "other:1"]
    with pytest.raises(SystemExit):
        stage.arguments(flags)
    with pytest.raises(SystemExit):
        stage.arguments([*flags, "--ai", "--ai-provider", "codex", "--ai-credit-budget", "1"])
    plan = dict(stage.commands(stage.arguments([*flags, "--ai", "--ai-mode", "review"])))
    args = worker.build_parser().parse_args(plan["ai"][2:])
    assert args.model == BOLT and args.unload_ollama_model == [GEMMA, "other:1"]
    assert "apply_ai" not in plan
