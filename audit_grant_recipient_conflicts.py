"""Report archived grant reviews whose previously applied and filed EIN conflicts with staging."""

import argparse
from contextlib import closing
import csv
from decimal import Decimal
import json
from pathlib import Path

import grant_ai_assist_v1 as ai
import grant_review_evidence as evidence
import grant_recipient_source_reviews as filed_reviews


FIELDS = ("signature_hash", "grant_id", "filing_id", "grant_amount", "filed_recipient_name",
          "filed_ein", "prior_review_ein", "prior_review_name", "staged_ein", "staged_name",
          "staged_source", "first_pass_status", "first_pass_method")


def collect(conn, writer):
    """Both databases must be in one read snapshot, with the previous one attached as prior."""
    writer.writerow(FIELDS)
    count = 0
    groups = set()
    total = Decimal(0)
    query = f"""SELECT p.signature_hash, p.grant_id, g.filing_id, v.total_amount,
                       v.recipient_reported_name, g.recipient_ein, pg.recipient_ein,
                       p.selected_ein, p.selected_name, v.final_resolved_ein,
                       v.final_resolved_org_name, v.final_match_source, v.match_status, v.match_method
                FROM (SELECT DISTINCT signature_hash FROM main.{evidence.QUARANTINED}) AS a
                CROSS JOIN prior.{ai.APPLIED_TABLE} AS p ON p.signature_hash=a.signature_hash
                CROSS JOIN prior.grants AS pg ON pg.id=p.grant_id
                CROSS JOIN main.grants AS g ON g.id=pg.id AND g.filing_id=pg.filing_id
                CROSS JOIN main.{ai.FINAL_VIEW} AS v ON v.grant_id=g.id
                WHERE lower(trim(coalesce(p.model,''))) NOT LIKE 'rule:%'
                ORDER BY a.signature_hash, p.grant_id"""
    for signature, grant, filing, amount, name, raw, previous_raw, prior, prior_name, current, current_name, source, status, method in conn.execute(query):
        reported = ai.digits9(raw)
        previous = ai.digits9(prior)
        current = ai.digits9(current)
        if not reported or reported == current or source == filed_reviews.CONFIRMED:
            continue
        if not current and source not in (filed_reviews.UNRESOLVED, filed_reviews.PENDING):
            continue
        if reported != previous or reported != ai.digits9(previous_raw):
            continue
        writer.writerow((signature, grant, filing, amount, name, reported, previous, prior_name,
                         current, current_name, source, status, method))
        groups.add(signature)
        count += 1
        total += Decimal(str(amount or 0))
    return {"conflicting_grants": count, "recipient_groups": len(groups), "grant_dollars": str(total)}


def report(db, prior_db, destination, *, replace=False):
    db = db.resolve(strict=True)
    prior_db = prior_db.resolve(strict=True)
    destination = destination.resolve()
    if destination.suffix.lower() != ".csv" or db.samefile(prior_db):
        raise ValueError("Choose distinct release databases and a .csv output file.")
    ai._reject_database_output_path(destination, [str(db), str(prior_db)])
    outputs = ai._atomic_output_paths([destination], replace)
    temporary = outputs[destination]
    try:
        with closing(ai._connect_main_readonly(str(db))) as conn:
            conn.execute("ATTACH DATABASE ? AS prior", (prior_db.as_uri() + "?mode=ro",))
            conn.execute("BEGIN")
            with temporary.open("x", newline="", encoding="utf-8-sig") as output:
                result = collect(conn, csv.writer(output))
        ai._publish_staged_migration_outputs(outputs)
        return result
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Completed staged grant database")
    parser.add_argument("--prior-db", type=Path, required=True, help="Prior published grant database")
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--replace-report", action="store_true")
    args = parser.parse_args()
    print(json.dumps(report(args.db, args.prior_db, args.csv, replace=args.replace_report), indent=2))


if __name__ == "__main__":
    main()
