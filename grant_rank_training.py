"""Local-only fitting and application helpers for the masked ranking experiment."""
from collections import Counter
from pathlib import Path

from grant_evidence_keys import name_key, valid_ein
from grant_rank import fit, rank, vectors
from release_bundle import digest, require


def eligible(records, blocked_ids, blocked_eins, blocked_names):
    """Pair a masked ballot with its source only after feature extraction.

    Each training entry is (grant id, source EIN, masked audit). Before calling,
    verify donor and recipient against the canonical filing, never an inferred link.
    """
    seen, owners, names = set(blocked_ids), set(blocked_eins), set(blocked_names)
    stats, rows = Counter(), []
    for gid, owner, record in records:
        item = record["input"]
        require(item["ids"] == [gid] and item["rebuilt"] and gid in item["excluded_ids"],
                "Unmasked training payment")
        require(owner and valid_ein(owner) == owner and owner not in item["donors"],
                "Bad training reference")
        key = name_key(item["name"])
        require(key and key == item["label"] and gid not in seen and owner not in owners
                and key not in names, "Training or holdout overlap")
        seen.add(gid)
        owners.add(owner)
        names.add(key)
        if item["quarantined_count"] or item["mismatch"] or item["noncanonical"] or not item["eids"]:
            stats["invalid_or_empty"] += 1
            continue
        if any(z["omitted"].get("unverified_headers") for z in record["facts"]["candidates"].values()):
            stats["header_failed"] += 1
            continue
        x = vectors(record)
        opts = item["eids"]
        rows.append((x, opts.index(owner) + 1 if owner in opts else 0))
        stats["pairs"] += len(opts)
    return rows, dict(stats)


def train(records, *, blocked_ids, blocked_eins, blocked_names, draw_hash):
    rows, stats = eligible(records, blocked_ids, blocked_eins, blocked_names)
    model = fit(rows, iterations=45)
    model.update(draw=draw_hash, stats=stats, features=digest(Path(__file__).with_name("grant_rank_features.py")),
                 script=digest(Path(__file__).with_name("grant_rank.py")))
    return model


def assess_ranks(audit, model):
    """Return advisory results separately. Do not modify any ballot or decision."""
    require(model["features"] == digest(Path(__file__).with_name("grant_rank_features.py"))
            and model["script"] == digest(Path(__file__).with_name("grant_rank.py")), "Stale model")
    return {key: rank(record, model) for key, record in audit.items()}
