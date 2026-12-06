"""Reconcile locally saved worker decisions with the current grant queue, read-only."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing, nullcontext
import csv
import hashlib
import json
from pathlib import Path

import grant_ai_assist_v1 as ai


def archives(root):
    if not root.is_dir():
        raise FileNotFoundError(root)
    return sorted({*root.glob("decisions_*.jsonl"), *root.glob("ai_decisions_*/decisions_*.jsonl")})


def inventory(files):
    indexed = {}
    failures = 0
    for path in files:
        with path.open(encoding="utf-8-sig") as source:
            for line_number, line in enumerate(source, 1):
                if not line.strip():
                    continue
                record = json.loads(line)
                key, output = ai.external_output_from_record(record)
                if not key or not output.get("decision"):
                    raise ValueError(f"Missing signature or decision in {path}:{line_number}")
                if (record.get("worker", {}).get("failure_recorded_as_human_review") or
                        {"worker_ollama_call_failed", "ollama_call_failed"}.intersection(ai._reason_codes_from_any(output.get("reason_codes")))):
                    failures += 1
                    continue
                digest = hashlib.sha256(json.dumps(output, sort_keys=True, ensure_ascii=False).encode()).digest()
                entry = indexed.setdefault(key, {})
                entry.setdefault(digest, []).append((path, line_number))
    return indexed, failures


def quarantined_candidate_sets(report, keys):
    sources = {}
    if report:
        with report.open(encoding="utf-8-sig", newline="") as source:
            for row in csv.DictReader(source):
                key = row["signature_hash"]
                original = row["source_candidate_set_hash"]
                if (key in keys and row["status"] == "quarantined" and "candidate_set_changed" in row["reasons"].split(";")
                        and original and original == row["derived_source_candidate_set_hash"]):
                    if key in sources and sources[key] != original:
                        raise ValueError(f"Conflicting source candidate sets for {key} in {report}")
                    sources[key] = original
    return sources


def ranked_hashes(conn, keys):
    results = defaultdict(list)
    if keys:
        placeholders = ",".join("?" for _ in keys)
        for row in conn.execute(f"""SELECT signature_hash,candidate_id,ein,candidate_score
            FROM grant_work.grant_recipient_ai_candidate WHERE signature_hash IN ({placeholders})
            ORDER BY signature_hash,candidate_rank""", keys):
            results[row["signature_hash"]].append(row)
    return {key: ai.candidate_set_fingerprint(rows) for key, rows in results.items()}


def audit(main, work, root, *, prior_main=None, review_audit=None, csv_path=None, min_total_amount=0):
    files = archives(root)
    indexed, failures = inventory(files)
    historical_sets = quarantined_candidate_sets(review_audit, indexed)
    counts = Counter(files=len(files), distinct_signatures=len(indexed), worker_failures=failures)
    keys = list(indexed)
    if csv_path:
        ai._reject_database_output_path(csv_path, [str(p) for p in (main, work, prior_main) if p])
    with (closing(ai._connect_migration_target(str(main), str(work), True)) as conn,
          closing(ai._connect_main_readonly(str(prior_main or main))) as prior,
          csv_path.open("x", newline="", encoding="utf-8-sig") if csv_path else nullcontext() as out):
        conn.execute("BEGIN")
        prior.execute("BEGIN")
        writer = csv.writer(out) if out else None
        if writer:
            writer.writerow(("signature_hash", "current_status", "prior_decision", "distinct_outputs", "total_amount", "archive_disposition",
                             "hold_for_archive_review", "source_locations_json"))
        for offset in range(0, len(keys), 400):
            batch = keys[offset:offset + 400]
            marks = ",".join("?" for _ in batch)
            sql = f"SELECT signature_hash, model FROM {ai.DECISION_TABLE} WHERE signature_hash IN ({marks})"
            decisions = dict(conn.execute(sql, batch))
            previous = dict(prior.execute(sql, batch)) if prior_main else decisions
            signatures = {r["signature_hash"]: r for r in conn.execute(
                f"SELECT signature_hash,candidate_count,total_amount FROM grant_work.grant_recipient_signature WHERE signature_hash IN ({marks})", batch)}
            compare = [key for key in batch if key in historical_sets and key not in decisions and key in signatures and signatures[key]["candidate_count"]]
            current_hashes = ranked_hashes(conn, compare)
            for key in batch:
                versions = indexed[key]
                counts["records"] += sum(map(len, versions.values()))
                if len(versions) > 1:
                    counts["multiple_outputs"] += 1
                old = "absent" if key not in previous else ("rule" if (previous[key] or "").lower().startswith("rule:") else "nonrule")
                if key in decisions:
                    status = "stored_rule" if (decisions[key] or "").lower().startswith("rule:") else "stored_nonrule"
                elif key not in signatures:
                    status = "absent_signature"
                else:
                    status = "undecided_with_candidates" if signatures[key]["candidate_count"] else "undecided_without_candidates"
                amount = signatures[key]["total_amount"] if key in signatures else None
                # A former stored review has already been revalidated against
                # the stage. Archive-only evidence must first be reconciled to
                # the original packet before we spend time repeating that work.
                hold = status == "undecided_with_candidates" and old != "nonrule"
                disposition = status
                if hold:
                    disposition = "hold_for_original_packet"
                    if key in current_hashes:
                        if current_hashes[key] != historical_sets[key]:
                            hold = False
                            disposition = "changed_candidates_requeue"
                            counts["changed_candidates_requeue"] += 1
                            if amount is not None and amount >= min_total_amount:
                                counts["changed_candidates_at_or_above_minimum"] += 1
                        else:
                            disposition = "original_candidate_set_returned"
                counts[status] += 1
                counts["held_for_archive_review"] += int(hold)
                if writer:
                    locations = [[str(p.relative_to(root)), n] for entries in versions.values() for p, n in entries]
                    writer.writerow((key, status, old, len(versions), amount, disposition, int(hold), json.dumps(locations)))
    return dict(counts)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", type=Path, required=True)
    p.add_argument("--work-db", type=Path, required=True)
    p.add_argument("--archive-root", type=Path, required=True)
    p.add_argument("--prior-db", type=Path)
    p.add_argument("--prior-review-audit", type=Path, help="Applied migration audit identifying previously quarantined candidate-set changes")
    p.add_argument("--min-total-amount", type=float, default=0, help="Count archived re-review candidates at or above this signature total")
    p.add_argument("--csv", type=Path)
    p.add_argument("--replace-report", action="store_true", help="Replace a previous generated CSV after a successful audit")
    args = p.parse_args(argv)
    outputs = {}
    temporary = None
    if args.csv:
        report = args.csv.resolve()
        ai._reject_database_output_path(report, [str(p) for p in (args.db, args.work_db, args.prior_db, args.prior_review_audit) if p])
        if report.suffix.lower() != ".csv":
            p.error("Choose a .csv filename for the reconciliation report.")
        outputs = ai._atomic_output_paths([report], args.replace_report)
        temporary = outputs[report]
    try:
        results = audit(args.db, args.work_db, args.archive_root, prior_main=args.prior_db,
                        review_audit=args.prior_review_audit, csv_path=temporary, min_total_amount=args.min_total_amount)
        ai._publish_staged_migration_outputs(outputs)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
