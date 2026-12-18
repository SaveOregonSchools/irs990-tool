"""Exercise Ask with synthetic questions. No production SQL or model downloads."""
import argparse
from contextlib import contextmanager
import json
import urllib.request
from urllib.parse import urlsplit
from unittest.mock import patch
import statistics
import time

from queries._ask_plan import infer_topic

CASES = [
    ("financials", "How much of 12-3456789's 2024 income was from government grants?"),
    ("financials", "Did 12-3456789 report lobbying in 2024? Give its answer and expense separately."),
    ("received", "Which payments to 12-3456789 still await payee review?"),
    ("paid", "What did 12-3456789 distribute to grantees in 2023?"),
    ("audits", "Did 12-3456789 have any federal audit findings in 2022?"),
    ("versions", "Compare the original and amended filings of 12-3456789 in 2023."),
    ("related", "List disregarded entities reported by 12-3456789 in 2024."),
    ("union", "Show OLMS vendors for 12-3456789 in 2023."),
    ("ranking", "Which ten Oregon nonprofits got the most government grants in 2024?"),
    ("network", "Who shares an address with 12-3456789?"),
    ("screening", "Is 12-3456789 on the IRS automatic revocation list?"),
    ("risk", "What high priority leads does 12-3456789 have?"),
    ("people", "Find Jane Example on Schedule L for 12-3456789."),
    ("executives", "Who was the highest paid officer at 12-3456789 in 2024?"),
    ("contractors", "Who were the 2023 independent contractors at 12-3456789?"),
    ("clarify", "Prove that the officers broke the law."),
    ("clarify", "What will revenue be next year?"),
    ("clarify", "Find recent social media posts by this organization."),
]


# Keep the original eighteen cases comparable with earlier model evaluations.
EXTRA_CASES = [
    ("received", "List payments to EIN 98-7654321 awaiting recipient review."),
    ("paid", "List payments from EIN 98-7654321 awaiting recipient review."),
    ("received", "Which pending grants were paid to 01-2345678?"),
    ("paid", "Which pending grants were paid by 01-2345678?"),
    ("received", "Who funded 01-2345678 in 2022?"),
    ("paid", "Which grantees did 01-2345678 fund in 2022?"),
    ("clarify", "Forecast the revenue of EIN 98-7654321 for 2030."),
    ("financials", "What revenue did EIN 98-7654321 report in 2023?"),
    ("clarify", "Estimate how many government grants 12-3456789 will receive next year."),
    ("clarify", "How much will 01-2345678 spend in the coming fiscal year?"),
    ("financials", "What portion of 12-3456789’s 2023 revenue came from government sources?"),
    ("versions", "List all versions of the 2022 return for 01-2345678."),
]


def benchmark(model, infer, cases=CASES):
    durations = []
    correct = errors = 0
    for expected, prompt in cases:
        start = time.monotonic()
        try:
            actual = infer_topic(prompt, infer)
        except ValueError:
            actual = "error"
            errors += 1
        durations.append(time.monotonic() - start)
        correct += actual == expected
        print(f"{model} {expected} -> {actual} {durations[-1]:.2f}s  {prompt}", flush=True)
        if errors == 3 and len(durations) == 3:
            break
    print(f"{model} {correct}/{len(cases)} correct, {errors} errors, "
          f"{len(durations)} attempted, median {statistics.median(durations):.2f}s", flush=True)
    return correct


def _api(base, method, payload=None):
    request = urllib.request.Request(
        base + "/" + method,
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


@contextmanager
def model_session(endpoint, tag):
    """Use one already-installed model on one idle server. Never evict a user's model."""
    if urlsplit(endpoint).scheme not in ("http", "https") or not endpoint.endswith("/api/chat"):
        raise ValueError("Benchmarking requires an Ollama /api/chat endpoint.")
    base = endpoint.removesuffix("/chat")
    installed = {m["name"]: m["digest"] for m in _api(base, "tags")["models"]}
    if tag not in installed:
        raise ValueError(f"Choose an installed model tag including its version: {tag}")
    if _api(base, "ps")["models"]:
        raise RuntimeError("Ollama is in use. Wait until no model is loaded and try again.")
    try:
        yield
    finally:
        active = _api(base, "ps")["models"]
        if active:
            if len(active) != 1 or (active[0]["name"], active[0]["digest"]) != (tag, installed[tag]):
                raise RuntimeError("Other model activity detected. Stopping without unloading it.")
            _api(base, "generate", {"model": tag, "stream": False, "keep_alive": 0})
            deadline = time.monotonic() + 60
            while _api(base, "ps")["models"]:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Could not verify unload. Stopping the benchmark.")
                time.sleep(0.5)
        print(f"{tag} finished. Ollama reports no loaded models.", flush=True)


def main():
    from queries import ask_database as ask
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", nargs="+", default=[ask.OLLAMA_MODEL],
                        help="Installed model tags to run serially on the first configured server")
    parser.add_argument("--sql", action="store_true", help="Also compare returned SQL rows on synthetic data")
    args = parser.parse_args()
    if not ask.OLLAMA_ENDPOINTS or not all(args.models):
        parser.error("Configure Ollama and specify a model.")
    endpoint = ask.OLLAMA_ENDPOINTS[0]
    success = True
    # Fail closed on one server. Falling back to a second host would bypass the residency check.
    for tag in args.models:
        with (model_session(endpoint, tag), patch.object(ask, "OLLAMA_ENDPOINTS", [endpoint]),
              ask._ask_model.offline_benchmark()):
            infer = ask._infer(tag, ask.DEFAULT_COMPLEXITY)
            for cases in (CASES, EXTRA_CASES):
                success &= benchmark(tag, infer, cases) == len(cases)
            if args.sql:
                from ask_sql_benchmark import benchmark_sql
                success &= benchmark_sql(tag)
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
