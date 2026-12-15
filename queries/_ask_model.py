"""Only the local Ollama servers configured by the operator receive model requests."""
from contextvars import copy_context
from queue import Empty, Queue
from threading import Thread
import json
import urllib.request

from queries import _ask_runs as runs


def chat(endpoints, model, options, messages, *, topics=()):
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
        # The UI can cancel even during a blocking model call. The bounded
        # worker only receives the prompt and cannot save results or run SQL.
        responses = Queue(maxsize=1)

        def send(url=endpoint, out=responses):
            try:
                request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(request, timeout=runs.remaining(min(45, options["timeout"]))) as response:
                    data = json.loads(response.read(512 * 1024))
                    content = data.get("message", {}).get("content") or data.get("response")
                    out.put(str(content or "").strip())
            except (OSError, ValueError, AttributeError, TypeError):
                out.put("")

        worker = Thread(target=copy_context().run, args=(send,), daemon=True)
        worker.start()
        while True:
            runs.check()
            try:
                content = responses.get(timeout=0.15)
                break
            except Empty:
                if not worker.is_alive() and responses.empty():
                    content = ""
                    break
        if content:
            return content
    raise ValueError("Ollama could not answer. Try a listed question, another configured model or an existing SQL query.")
