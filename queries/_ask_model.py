"""Only the local Ollama servers configured by the operator receive model requests."""
from contextvars import ContextVar, copy_context
from contextlib import closing, contextmanager
import http.client
from queue import Empty, Queue
from threading import Thread
from time import monotonic
import json
import urllib.request

from flask import has_request_context
from access import web

from queries import _ask_runs as runs

# This exact local GGUF was verified on Brad. Re-approve the digest after any
# model upgrade. Pinning a name alone would also accept a retagged cloud model.
USER_MODEL = "qwen3.5:9b"
USER_DIGEST = "6488c96fa5faab64bb65cbd30d4289e20e6130ef535a93ef9a49f42eda893ea7"
_benchmark = ContextVar("offline_benchmark", default=False)
UNAVAILABLE = ("The approved local AI model is unavailable. Try a listed Research example, "
               "run existing SQL or use another report. No fallback was used.")


@contextmanager
def offline_benchmark():
    """A lost web context must never implicitly select the operator transport."""
    if has_request_context():
        raise ValueError("Benchmarks are available from the terminal only.")
    marker = _benchmark.set(True)
    try:
        yield
    finally:
        _benchmark.reset(marker)


def user_options():
    return {"num_ctx": 8192, "num_predict": 1000, "timeout": 45}


def restricted():
    # The offline benchmarks run without a browser. Web work must carry the
    # request context into its worker and revalidate before each model call.
    return has_request_context() and not web.is_admin()


def _local(method, path, body=None):
    # Direct socket to loopback. Never use HTTP(S)_PROXY or follow redirects.
    if not web.still_active():
        raise ValueError(UNAVAILABLE)
    with closing(http.client.HTTPConnection("127.0.0.1", 11434,
                                            timeout=runs.remaining(45))) as client:
        client.request(method, path, body, {"Content-Type": "application/json"})
        with client.getresponse() as response:
            if response.status != 200:
                raise ValueError(UNAVAILABLE)
            return json.loads(response.read(512 * 1024))


def _local_chat(body):
    records = [m for m in _local("GET", "/api/tags")["models"] if m["name"] == USER_MODEL]
    if (len(records) != 1 or records[0].get("digest") != USER_DIGEST
            or records[0].get("details", {}).get("format") != "gguf"
            or records[0].get("remote_model") or records[0].get("remote_host")):
        raise ValueError(UNAVAILABLE)
    runs.check()
    return _local("POST", "/api/chat", body)


def chat(endpoints, model, options, messages, *, topics=()):
    if not has_request_context() and not _benchmark.get():
        raise ValueError("An authenticated session is required for model requests.")
    local_only = restricted()
    if has_request_context() and not web.still_active():
        raise ValueError("Sign in again before using Ask Database.")
    if local_only:
        # Discard ALL operator settings, even on repair, routing and retries.
        endpoints, model = (None,), USER_MODEL
        options = user_options()
    if not model or not endpoints:
        raise ValueError("This question needs a configured Ollama model. Try a listed example.")
    runs.check("Matching the question to a source" if topics else "Drafting read-only SQL")
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "keep_alive": "10m",
        "think": False,
        "options": {"temperature": 0, "num_ctx": options["num_ctx"],
                    "num_predict": 80 if topics else options["num_predict"]},
    }
    if topics:
        payload["format"] = {
            "type": "object", "properties": {"topic": {"type": "string", "enum": list(topics)}},
            "required": ["topic"], "additionalProperties": False,
        }
    body = json.dumps(payload).encode()
    for endpoint in endpoints:
        runs.check()
        if has_request_context() and not web.still_active():
            raise ValueError(UNAVAILABLE)
        # The UI can cancel even during a blocking model call. The bounded
        # worker only receives the prompt and cannot save results or run SQL.
        responses = Queue(maxsize=1)

        def send(url=endpoint, out=responses):
            try:
                if local_only:
                    data = _local_chat(body)
                else:
                    if has_request_context() and not (web.is_admin() and web.still_active()):
                        raise ValueError(UNAVAILABLE)
                    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(request, timeout=runs.remaining(min(45, options["timeout"]))) as response:
                        data = json.loads(response.read(512 * 1024))
                content = data.get("message", {}).get("content") or data.get("response")
                out.put(str(content or "").strip())
            except (OSError, ValueError, AttributeError, TypeError, KeyError, http.client.HTTPException):
                out.put("")

        worker = Thread(target=copy_context().run, args=(send,), daemon=True)
        worker.start()
        check_at = monotonic() + 1
        while True:
            runs.check()
            if has_request_context() and monotonic() >= check_at:
                if not web.still_active():
                    raise ValueError(UNAVAILABLE)
                check_at = monotonic() + 1
            try:
                content = responses.get(timeout=0.15)
                break
            except Empty:
                if not worker.is_alive() and responses.empty():
                    content = ""
                    break
        if has_request_context() and not web.still_active():
            raise ValueError(UNAVAILABLE)
        if content:
            return content
    if local_only:
        raise ValueError(UNAVAILABLE)
    raise ValueError("Ollama could not answer. Try a listed question, another configured model or an existing SQL query.")
