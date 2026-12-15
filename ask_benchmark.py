"""Compare topic routing on synthetic questions. No tax records or model downloads."""
import argparse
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
        print(f"{model} {expected} -> {actual} {durations[-1]:.2f}s", flush=True)
        if errors == 3 and len(durations) == 3:
            break
    print(f"{model} {correct}/{len(cases)} correct, {errors} errors, "
          f"{len(durations)} attempted, median {statistics.median(durations):.2f}s", flush=True)
    return correct


if __name__ == "__main__":
    from queries.ask_database import _infer, OLLAMA_MODEL, DEFAULT_COMPLEXITY
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", nargs="+", default=[OLLAMA_MODEL], help="Local Ollama tags already installed")
    args = parser.parse_args()
    for tag in args.models:
        benchmark(tag, _infer(tag, DEFAULT_COMPLEXITY))
