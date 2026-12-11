"""Local conditional logistic ranking. The outside option is always in the choice set.

Its fixed logit is zero. A filed recipient absent from the list trains the outside
option, never a convenient substitute. Scores are relative model weights, not
calibrated probabilities or permission to import any decision.
"""
import math

from grant_rank_features import FEATURES, features
from release_bundle import require

COLUMNS = ("intercept", *FEATURES)


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


def _distribution(weights, choices):
    logits = [0.] + [_dot(weights, x) for x in choices]
    largest = max(logits)
    exps = [math.exp(x - largest) for x in logits]
    norm = sum(exps)
    return [x / norm for x in exps], largest + math.log(norm), logits


def _loss_gradient(weights, rows, penalty):
    loss = penalty * _dot(weights, weights) / 2
    grad = [penalty * w for w in weights]
    for choices, answer in rows:
        probs, lognorm, logits = _distribution(weights, choices)
        loss += lognorm - logits[answer]
        for i, x in enumerate(choices, 1):
            d = probs[i] - (answer == i)
            for j, value in enumerate(x):
                grad[j] += value * d
    return loss, grad


def vectors(record):
    item = record["input"]
    entries = record["facts"]["candidates"]
    require(len(item["eids"]) == len(entries) and set(item["eids"]) == set(entries), "Bad ballot")
    return [(1., *features(item, entries[e])) for e in item["eids"]]


def fit(rows, *, penalty=2.0, iterations=60):
    """Minimize penalized joint log loss using BFGS with an Armijo line search."""
    rows = [(x, y) for x, y in rows if x]
    require(rows and penalty > 0 and 0 < iterations <= 150, "Invalid training configuration")
    require(all(type(y) is int and 0 <= y <= len(x) for x, y in rows)
            and any(y == 0 for x, y in rows) and any(y for x, y in rows), "Missing outcome class")
    n = len(COLUMNS)
    require(all(len(x) == n and x[0] == 1 and all(math.isfinite(v) and -1 <= v <= 1 for v in x)
                for xs, _ in rows for x in xs), "Invalid training feature")
    w = [0.] * n
    h = [[float(i == j) / math.sqrt(len(rows)) for j in range(n)] for i in range(n)]
    initial, grad = _loss_gradient(w, rows, penalty)
    loss = initial
    for step in range(iterations):
        if max(map(abs, grad)) < 1e-5:
            break
        direction = [-_dot(row, grad) for row in h]
        slope = _dot(grad, direction)
        require(slope < 0, "Loss is not descending")
        for shrink in range(30):
            delta = [d * 0.5 ** shrink for d in direction]
            new = [a + b for a, b in zip(w, delta)]
            value, next_grad = _loss_gradient(new, rows, penalty)
            if value <= loss + 0.0001 * slope * 0.5 ** shrink:
                break
        else:
            raise ValueError("Line search failed")
        change = [b - a for a, b in zip(grad, next_grad)]
        curvature = _dot(delta, change)
        w, grad, loss = new, next_grad, value
        if curvature < 1e-11:
            break
        v = [_dot(row, change) for row in h]
        scale = 1 + _dot(change, v) / curvature
        h = [[h[i][j] + (scale * delta[i] * delta[j] - delta[i] * v[j] - v[i] * delta[j])
              / curvature for j in range(n)] for i in range(n)]
    require(math.isfinite(loss) and loss < initial, "No improvement in training loss")
    return dict(columns=list(COLUMNS), weights=w, groups=len(rows), missing=sum(y == 0 for _, y in rows),
                iterations=step + 1, loss=loss, initial=initial, penalty=penalty)


def rank(record, model):
    """Preserve all choices and include a no-link alternative. Never break ties by EIN."""
    require(model["columns"] == list(COLUMNS) and len(model["weights"]) == len(COLUMNS)
            and all(math.isfinite(v) for v in model["weights"]), "Incompatible ranker")
    probs, _, _ = _distribution(model["weights"], vectors(record))
    order = sorted(zip([""] + record["input"]["eids"], probs), key=lambda x: -x[1])
    first, score = order[0]
    margin = score - (order[1][1] if len(order) > 1 else 0.)
    return dict(lead=first if margin > 1e-9 else "", margin=margin, weight=score,
                outside=probs[0], order=[e for e, _ in order if e])
