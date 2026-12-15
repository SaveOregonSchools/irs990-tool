"""Run grant matching on a prepared staging pair, keeping the published pair available."""

import argparse
from contextlib import ExitStack, closing
import json
import math
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

import common
from audit_grant_review_archive import archives
from data_import import GUIDED_CANDIDATE_RULES
import grant_ai_assist_v1 as ai
import grant_ai_batch_worker as batch_worker
import grant_recipient_source_reviews as filed_reviews
import grant_nonspecific_recipients as nonspecific
import grant_person_groups as person_groups
from plan_grant_update import file_digest


ROOT = Path(__file__).resolve().parent
GIB = 1024 ** 3


def arguments(argv):
    p = argparse.ArgumentParser(description=__doc__)
    for flag in ("--prior-db", "--prior-work-db", "--db", "--work-db", "--run-dir"):
        p.add_argument(flag, required=True, type=Path)
    p.add_argument("--bmf-dir", type=Path, default=ROOT / "eo-bmf")
    p.add_argument("--archive-root", type=Path, default=ROOT / "imports", help="Local worker decision directory or parent of ai_decisions_* directories")
    p.add_argument("--prior-review-audit", type=Path, help="Previous applied decision-migration CSV for rechecking quarantines")
    p.add_argument("--payee-evidence", type=Path, default=argparse.SUPPRESS, help="Reviewed historical paid-grant XML evidence database")
    p.add_argument("--payee-xml-root", type=Path, default=argparse.SUPPRESS, help="Root of the retained XML for --payee-evidence (default: IRS_XML_ROOT)")
    p.add_argument("--filed-recipient-reviews", type=Path, default=argparse.SUPPRESS, help="Grant-level documentary review records in JSONL format")
    p.add_argument("--filed-review-xml-root", type=Path, default=argparse.SUPPRESS, help="Original XML directory for documentary reviews (default: IRS_XML_ROOT)")
    p.add_argument("--bootstrap", action="store_true", help="Certify a first release using complete resolver and candidate passes")
    p.add_argument("--ai", action="store_true", help="Run the chosen provider on undecided groups after deterministic matching")
    p.add_argument("--ai-provider", choices=("ollama", "codex"), default=argparse.SUPPRESS)
    p.add_argument("--ai-mode", choices=("review", "apply"), default=argparse.SUPPRESS,
                   help="Review writes an audit only. Codex defaults to review. Ollama retains its apply default.")
    p.add_argument("--ai-groups-per-request", type=int, default=argparse.SUPPRESS)
    p.add_argument("--ai-workers", type=int, default=argparse.SUPPRESS)
    p.add_argument("--ai-credit-budget", type=float, default=argparse.SUPPRESS)
    p.add_argument("--ai-reasoning-effort", choices=("low", "medium", "high"), default=argparse.SUPPRESS)
    p.add_argument("--ai-include-backlog", action="store_true", default=argparse.SUPPRESS,
                   help="With --ai, include unchanged groups deferred in earlier releases")
    p.add_argument("--ai-min-total-amount", type=float, default=0, help="Inclusive total dollars across grants sharing a recipient signature")
    p.add_argument("--model", default=os.getenv("IRS_GRANT_AI_MODEL") or ai.DEFAULT_MODEL)
    p.add_argument("--ollama-url", default=os.getenv("IRS_GRANT_AI_OLLAMA_URL") or ai.DEFAULT_OLLAMA_URL)
    p.add_argument("--unload-ollama-model", action="append", default=argparse.SUPPRESS, metavar="NAME",
                   help="Explicitly release a resident Ollama model before the first review. Repeat for others.")
    p.add_argument("--omit-system-message", action="store_true", help="Use a grant model with the system prompt embedded in its Modelfile")
    p.add_argument("--min-free-gib", type=float, default=200)
    p.add_argument("--execute", action="store_true", help="Write to the staging pair and run directory. Default prints the plan.")
    p.add_argument("--resume", action="store_true", help="Continue the same isolated staging run from its first incomplete step")
    args = p.parse_args(argv)
    if getattr(args, "ai_include_backlog", False) and not args.ai:
        p.error("--ai-include-backlog requires --ai.")
    provider = getattr(args, "ai_provider", "ollama")
    if hasattr(args, "unload_ollama_model") and (not args.ai or provider != "ollama"):
        p.error("--unload-ollama-model requires --ai with the Ollama provider.")
    codex_fields = ("ai_groups_per_request", "ai_workers", "ai_credit_budget", "ai_reasoning_effort")
    if provider == "codex":
        import grant_codex
        if not args.ai or args.omit_system_message:
            p.error("Codex requires --ai and the complete adjudication instructions.")
        grant_codex.options(getattr(args, "ai_groups_per_request", 5),
                            getattr(args, "ai_workers", 2), getattr(args, "ai_credit_budget", None))
        args.model = grant_codex.MODEL
    elif any(hasattr(args, key) for key in codex_fields):
        p.error("Request size, parallelism, reasoning and credit limits here apply only to --ai-provider codex.")
    for key in ("db", "work_db", "prior_db", "prior_work_db", "run_dir", "bmf_dir", "archive_root"):
        setattr(args, key, getattr(args, key).expanduser().resolve())
    if args.prior_review_audit:
        args.prior_review_audit = args.prior_review_audit.expanduser().resolve(strict=True)
    for key in ("filed_recipient_reviews", "filed_review_xml_root"):
        if hasattr(args, key):
            setattr(args, key, getattr(args, key).expanduser().resolve(strict=True))
    if hasattr(args, "payee_evidence"):
        args.payee_evidence = args.payee_evidence.expanduser().resolve(strict=True)
        root = getattr(args, "payee_xml_root", None) or common.configured_xml_root()
        if not root or not root.is_dir():
            p.error("--payee-evidence requires the retained XML directory in --payee-xml-root or IRS_XML_ROOT.")
        args.payee_xml_root = root.expanduser().resolve(strict=True)
    elif hasattr(args, "payee_xml_root"):
        p.error("--payee-xml-root accompanies --payee-evidence.")
    for number in (args.ai_min_total_amount, args.min_free_gib):
        if not math.isfinite(number) or number < 0:
            p.error("Dollar threshold and free-space reserve must be finite, nonnegative values.")
    return args


def validate_pair(a):
    for path in (a.db, a.prior_db, a.prior_work_db):
        if not path.is_file():
            raise FileNotFoundError(path)
    if not a.work_db.parent.is_dir():
        raise FileNotFoundError(a.work_db.parent)
    # Include the live configuration as well as the explicitly named prior pair.
    protected = [a.prior_db, a.prior_work_db, common.DB_PATH, common.GRANT_WORK_DB_PATH]
    if getattr(a, "payee_evidence", None):
        protected.append(a.payee_evidence)
    for target, other in ((a.db, a.work_db), (a.work_db, a.db)):
        ai._reject_database_output_path(target, [str(p) for p in [*protected, other]])
        for companion in ai._database_and_companion_paths(str(target))[1:]:
            ai._reject_database_output_path(Path(companion), [str(p) for p in protected])
    if a.prior_db.samefile(a.prior_work_db):
        raise ValueError("Prior main and work databases must be distinct.")


def validate_paths(a):
    validate_pair(a)
    if not a.archive_root.is_dir():
        raise FileNotFoundError(a.archive_root)
    ai.verify_bmf_files(a.bmf_dir, require=True)


def reconcile_command(a):
    return [sys.executable, str(ROOT / "stage_grant_update.py"), "reconcile-applied", "--db", str(a.db),
            "--work-db", str(a.work_db), "--prior-db", str(a.prior_db), "--prior-work-db", str(a.prior_work_db),
            "--min-free-gib", str(a.min_free_gib), "--execute"]


def commands(a):
    main, work = str(a.db), str(a.work_db)
    db_args = ["--db", main, "--work-db", work]
    def enhancement(task, *flags):
        return [sys.executable, str(ROOT / "grant_ai_assist_v1.py"), task, *db_args, *map(str, flags)]
    resolver = ["--full-refresh", "--track-updates"] if a.bootstrap else ["--update-from", str(a.prior_db)]
    candidates = ["--stable-order"] if a.bootstrap else ["--reuse-work-db", str(a.prior_work_db)]
    root = getattr(a, "filed_review_xml_root", None) or getattr(a, "payee_xml_root", None) or common.configured_xml_root()
    if root and Path(root).is_dir():
        resolver.extend(["--filed-xml-root", str(root), "--min-free-gib", str(a.min_free_gib)])
        yield "filer_identities", [sys.executable, str(ROOT / "stage_grant_update.py"), "read-filer-identities",
                *db_args, "--prior-db", str(a.prior_db), "--prior-work-db", str(a.prior_work_db),
                "--filed-review-xml-root", str(root), "--min-free-gib", str(a.min_free_gib), "--execute"]
    if getattr(a, "payee_evidence", None):
        yield "filed_payees", [sys.executable, str(ROOT / "backfill_grant_payees.py"), "--db", main,
                "--prior-db", str(a.prior_db), "--evidence-db", str(a.payee_evidence), "--xml-root", str(a.payee_xml_root),
                "--min-free-gib", str(a.min_free_gib), "--execute"]
    yield "resolve", [sys.executable, str(ROOT / "resolve_grant_recipients.py"), "--db", main, *resolver]
    yield "identities", enhancement("build-identity", "--bmf-dir", a.bmf_dir, "--full-refresh")
    yield "signatures", enhancement("build-signatures", "--full-refresh")
    yield "fast", enhancement("generate-candidates", "--full-refresh", "--candidate-mode", "fast", *candidates)
    yield "balanced", enhancement("generate-candidates", "--queue-status", "no_candidates", "--candidate-mode", "balanced", *candidates)
    yield "reviewed", enhancement("migrate-reviewed-decisions", "--staged-update", "--apply", "--source-db", a.prior_db,
                                  "--audit-csv", a.run_dir / "reviews.csv", "--quarantine-jsonl", a.run_dir / "held-reviews.jsonl")
    yield "reported_ein", enhancement("reported-ein-triage", "--placeholder-action", "human_review")
    yield "unidentifiable", enhancement("nonadjudicable-recipient-triage", "--action", "human_review", "--include-blank-recipient-name")
    yield "rules", enhancement("candidate-rule-decisions", "--rules", GUIDED_CANDIDATE_RULES, "--guided-import-rule-plan")
    apply = enhancement("apply-decisions", "--full-refresh") if a.bootstrap else reconcile_command(a)
    yield "apply_deterministic", apply
    archive_report = a.run_dir / "archive-reconciliation.csv"
    archive = [sys.executable, str(ROOT / "audit_grant_review_archive.py"), *db_args,
               "--prior-db", str(a.prior_db), "--archive-root", str(a.archive_root), "--csv", str(archive_report),
               "--min-total-amount", str(a.ai_min_total_amount), "--replace-report"]
    yield "archive", archive + (["--prior-review-audit", str(a.prior_review_audit)] if a.prior_review_audit else [])
    review_command = None
    if (root and Path(root).is_dir()) or getattr(a, "filed_recipient_reviews", None) or contains_filed_reviews(a.prior_db) or contains_filed_reviews(a.db):
        review_command = [sys.executable, str(ROOT / "stage_grant_update.py"), "review-filed-recipients", *db_args,
                          "--prior-db", str(a.prior_db), "--prior-work-db", str(a.prior_work_db),
                          "--min-free-gib", str(a.min_free_gib), "--execute"]
        if getattr(a, "filed_recipient_reviews", None):
            review_command.extend(["--filed-recipient-reviews", str(a.filed_recipient_reviews)])
        if getattr(a, "filed_review_xml_root", None):
            review_command.extend(["--filed-review-xml-root", str(a.filed_review_xml_root)])
        yield "filed_recipients", review_command
    if a.ai:
        packets, decisions = a.run_dir / "packets", a.run_dir / "decisions"
        scope = [] if a.bootstrap or getattr(a, "ai_include_backlog", False) else ["--changed-since", a.prior_db, a.prior_work_db]
        yield "export_ai", enhancement("export-adjudication-batches", "--out-dir", packets, "--batch-size", "250",
                                       "--min-total-amount", a.ai_min_total_amount, "--review-holds-csv", archive_report, *scope, "--overwrite")
        codex = getattr(a, "ai_provider", "ollama") == "codex"
        worker = [sys.executable, str(ROOT / "grant_ai_batch_worker.py"), "--input-dir", str(packets),
                  "--output-dir", str(decisions), "--model", a.model, "--stop-on-error"]
        if codex:
            worker.extend(["--provider", "codex", "--credit-budget", str(a.ai_credit_budget),
                           "--reasoning-effort", getattr(a, "ai_reasoning_effort", "low"),
                           "--groups-per-request", str(getattr(a, "ai_groups_per_request", 5)),
                           "--parallel-workers", str(getattr(a, "ai_workers", 2))])
        else:
            worker.extend(["--ollama-url", a.ollama_url])
            for name in getattr(a, "unload_ollama_model", []):
                worker.extend(["--unload-ollama-model", name])
            if a.omit_system_message:
                worker.append("--omit-system-message")
        yield "ai", worker
        validate = enhancement("import-adjudication-decision-dir", "--in-dir", decisions,
                               "--require-input-fingerprint", "--fail-on-invalid")
        yield "validate_ai", validate + ["--dry-run", "--audit-dir", str(a.run_dir / "review-audits")]
        if getattr(a, "ai_mode", "review" if codex else "apply") == "apply":
            yield "import_ai", validate + ["--audit-dir", str(a.run_dir / "import-audits")]
            yield "apply_ai", reconcile_command(a)
            if review_command:
                yield "recheck_filed_recipients", review_command
    yield "statistics", [sys.executable, str(ROOT / "refresh_data_stats.py"), *db_args,
                          "--grant-stats-csv", str(a.run_dir / "grant-match-stats.csv")]


def check_ai_outputs(run_dir, expected_count, provider):
    """Verify complete one-to-one responses before either validation or real import."""
    packets = run_dir / "packets"
    decisions = run_dir / "decisions"
    files = sorted(packets.glob("adjudication_packets_*.jsonl"))
    expected = {batch_worker.decision_output_path(p, decisions, "decisions"): p for p in files}
    if not expected or len(expected) != len(files) or set(decisions.glob("decisions_*.jsonl")) != set(expected):
        raise ValueError("Incomplete or unexpected AI decision files")
    manifest = ai.load_external_decision_manifest(decisions)
    if not manifest or manifest["settings"].get("provider", "ollama") != provider:
        raise ValueError("Incorrect AI provider for these grant decisions")
    seen = set()
    if provider == "codex":
        import grant_codex
        if manifest["settings"].get("model") != grant_codex.MODEL or manifest.get("packet_sha256") != {
                p.name: file_digest(p) for p in files}:
            raise ValueError("Unexpected Codex model or changed packet files")
    for path, source in expected.items():
        pending = {}
        for packet in batch_worker.read_jsonl(source):
            sig = batch_worker.packet_signature(packet)
            if not sig or sig in seen:
                raise ValueError("Missing or duplicate AI recipient signature")
            seen.add(sig)
            pending[sig] = batch_worker.packet_input_sha256(packet["input"])
        for record in batch_worker.read_jsonl(path):
            sig = record.get("signature_hash")
            if record.get("worker", {}).get("provider", "ollama") != provider:
                raise ValueError("Mixed grant AI providers")
            if sig not in pending or record.get("input_sha256") != pending.pop(sig):
                raise ValueError("Duplicate, foreign or outdated AI grant decision")
        if pending:
            raise ValueError("Incomplete AI grant decisions")
    if len(seen) != expected_count:
        raise ValueError("Adjudication coverage differs from export")


def check_space(paths, reserve):
    for path in paths:
        free = shutil.disk_usage(path).free / GIB
        # The buffer lets a growing journal stop short of the requested floor.
        if free < reserve + 5:
            raise RuntimeError(f"{path} has {free:.1f} GiB available. Staging requires {reserve:g} GiB free plus a 5 GiB buffer.")


def sqlite_stamp(path):
    # Readers may create empty WAL/SHM files. A populated WAL holds real input.
    result = []
    for file in (path, Path(str(path) + "-wal"), Path(str(path) + "-journal")):
        try:
            info = file.stat()
        except FileNotFoundError:
            continue
        if info.st_size or file == path:
            result.append([str(file), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns])
    return result


def input_hashes(a):
    files = [a.bmf_dir / n for n in ai.BMF_FILES] + archives(a.archive_root)
    # A resumed signature step and its consumers must use the same grouping policy.
    files.extend(ROOT / name for name in ("grant_person_groups.py", "grant_filed_payees.py",
                                           "grant_ai_assist_v1.py", "grant_review_evidence.py",
                                           "grant_resolver_updates.py", "monthly_field_rules.py",
                                           "monthly_grant_fields.py", "grant_field_stage.py",
                                           "grant_nonspecific_recipients.py", "grant_recipient_source_reviews.py",
                                           "grant_national_guard.py", "resolve_grant_recipients.py"))
    if getattr(a, "filed_recipient_reviews", None):
        files.append(a.filed_recipient_reviews)
    if getattr(a, "payee_evidence", None):
        if len(sqlite_stamp(a.payee_evidence)) != 1:
            raise ValueError("The payee evidence database needs a completed SQLite checkpoint.")
        files.append(a.payee_evidence)
    if a.prior_review_audit:
        files.append(a.prior_review_audit)
    return {str(path): file_digest(path) for path in files}


def stop_worker_tree(child):
    """Stop this staging step and its descendants when the reserve or operator interrupts it."""
    if child.poll() is not None:
        return
    if os.name == "nt":
        # A virtualenv launcher can exit while a nested Python worker keeps writing.
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        try:
            stopped = subprocess.run([str(taskkill), "/PID", str(child.pid), "/T", "/F"],
                                     capture_output=True, text=True, errors="replace")
            if stopped.returncode and child.poll() is None:
                raise OSError((stopped.stderr or stopped.stdout).strip())
        except OSError as exc:
            if child.poll() is None:
                child.terminate()
                child.wait()
            raise RuntimeError(f"Windows could not verify that all workers for staging PID {child.pid} stopped.") from exc
    else:
        # Keep the group leader unreaped until the final signal to its private group.
        try:
            os.killpg(child.pid, signal.SIGTERM)
            time.sleep(0.25)
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    child.wait()


def run_step(command, log, paths, reserve):
    with subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, cwd=ROOT,
                          start_new_session=os.name == "posix") as child:
        try:
            while True:
                try:
                    status = child.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    check_space(paths, reserve)
        except BaseException:
            stop_worker_tree(child)
            raise
        if status:
            raise RuntimeError(f"{Path(command[1]).name} exited with status {status}. See {log.name}.")


def verify_stage(a):
    with closing(ai._connect_migration_target(str(a.db), str(a.work_db), readonly=True)) as conn:
        ai.configure_grant_work_sidecar(str(a.db), str(a.work_db))
        conn.execute("BEGIN")
        for schema in ("main", ai.GRANT_WORK_SCHEMA):
            if [r[0] for r in conn.execute(f"PRAGMA {schema}.quick_check")] != ["ok"]:
                raise RuntimeError(f"{schema} failed SQLite quick_check.")
        fast, balanced = ai._require_candidate_generation_run_chain(conn)
        ai._require_candidate_generation_consistency(conn, fast, balanced)
        ai._require_signature_grant_coverage(conn)
        if conn.execute(f"SELECT 1 FROM {ai.GRANT_WORK_SCHEMA}.{person_groups.PENDING} LIMIT 1").fetchone():
            raise RuntimeError("Incomplete legacy person-group repair.")
        if conn.execute(f"""SELECT 1 FROM {ai.GRANT_WORK_SCHEMA}.{person_groups.MEMBERS} p
                JOIN {ai.SIG_GRANT_TABLE} m ON m.grant_id=p.grant_id LIMIT 1""").fetchone():
            raise RuntimeError("A filed person-field payment is still in an organizational AI group.")
        ai._require_adjudicated_decision_integrity(conn, True)
        ai._check_filed_grant_exclusions(conn)
        conn.execute(f"SELECT * FROM {ai.FINAL_VIEW} LIMIT 1").fetchone()


def reconcile_applied(a):
    """Replace changed matches and remove obsolete ones in a single staged transaction."""
    validate_pair(a)
    if not a.work_db.is_file():
        raise FileNotFoundError(a.work_db)
    if not math.isfinite(a.min_free_gib) or a.min_free_gib < 0:
        raise ValueError("The disk reserve must be finite and nonnegative.")
    paths = [a.db.parent, a.work_db.parent]
    check_space(paths, a.min_free_gib)
    ai.configure_grant_work_sidecar(str(a.db), str(a.work_db))
    with closing(ai._connect_migration_target(str(a.db), str(a.work_db), readonly=False)) as conn:
        modes = ai._prepare_migration_journal_modes(conn)
        next_check = 0.0
        space_error = None
        def monitor_space():
            nonlocal next_check, space_error
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 2
                try:
                    check_space(paths, a.min_free_gib)
                except (RuntimeError, OSError) as exc:
                    space_error = exc
                    return 1
            return 0
        conn.set_progress_handler(monitor_space, 100000)
        try:
            conn.execute("BEGIN IMMEDIATE")
            ai._require_table_object(conn, ai.APPLIED_TABLE)
            ai._require_apply_decision_readiness(conn)
            ai._hold_excluded_selections(conn)
            source, params = ai._applied_source_sql(None, conn=conn)
            # Revocations include grants removed from the queue and newly non-accepted decisions.
            removed = conn.execute(f"""DELETE FROM {ai.APPLIED_TABLE} AS a WHERE NOT EXISTS (
                SELECT 1 FROM ({source}) e WHERE e.grant_id=a.grant_id)""", params).rowcount
            changed = conn.execute(f"""INSERT INTO {ai.APPLIED_TABLE}
                (grant_id,signature_hash,selected_ein,selected_name,ai_confidence,ai_decision,model,applied_at)
                SELECT e.grant_id,e.signature_hash,e.selected_ein,e.selected_name,e.confidence,e.decision,e.model,?
                FROM ({source}) e LEFT JOIN {ai.APPLIED_TABLE} a ON a.grant_id=e.grant_id
                WHERE {ai.APPLIED_DIFFERENCE}
                ON CONFLICT(grant_id) DO UPDATE SET signature_hash=excluded.signature_hash,
                    selected_ein=excluded.selected_ein,selected_name=excluded.selected_name,
                    ai_confidence=excluded.ai_confidence,ai_decision=excluded.ai_decision,
                    model=excluded.model,applied_at=excluded.applied_at""", [ai.now_stamp(), *params]).rowcount
            total = ai._require_staged_applied_matches(conn, ai.APPLIED_TABLE, source, params)
            conn.execute(f"DROP VIEW IF EXISTS {ai.FINAL_VIEW}")
            ai._create_final_view(conn)
            ai._check_filed_grant_exclusions(conn)
            ai.rotate_risk_source_revision(conn)
            check_space(paths, a.min_free_gib)
            conn.commit()
        except BaseException:
            conn.set_progress_handler(None, 0)
            conn.rollback()
            if space_error is not None:
                raise space_error
            raise
        finally:
            conn.set_progress_handler(None, 0)
            ai._restore_migration_journal_modes(conn, modes)
    print(f"Verified {total:,} applied grant rows. Inserted or updated {changed:,}, removed {removed:,}.", flush=True)
    return total, changed, removed


def lock_staging_pair(stack, a):
    for target in sorted((a.db, a.work_db)):
        lock = stack.enter_context(closing(sqlite3.connect(str(target) + ".grant-update-lock", timeout=0)))
        lock.execute("BEGIN EXCLUSIVE")


def refresh_recipient_references(a):
    """Recheck recipient references and filed corrections on a completed staging pair."""
    validate_pair(a)
    if not math.isfinite(a.min_free_gib) or a.min_free_gib < 0:
        raise ValueError("Invalid free-space reserve.")
    check_space([a.db.parent, a.work_db.parent], a.min_free_gib)
    with closing(sqlite3.connect(a.db.resolve().as_uri() + "?mode=rw", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("ATTACH DATABASE ? AS grant_work", (a.work_db.resolve(strict=True).as_uri() + "?mode=ro",))
        try:
            conn.execute("BEGIN IMMEDIATE")
            def view():
                row = conn.execute("SELECT sql FROM main.sqlite_schema WHERE type='view' AND name=?", (ai.FINAL_VIEW,)).fetchone()
                if row is None:
                    raise ValueError("A completed staged grant view is required.")
                return row[0]
            before = view()
            original_changes = conn.total_changes
            removed = ai.remove_superseded_reported_shortcuts(conn)
            conn.execute(f"DROP VIEW {ai.FINAL_VIEW}")
            ai._create_final_view(conn)
            changed = before != view() or conn.total_changes != original_changes
            ai._check_filed_grant_exclusions(conn)
            check_space([a.db.parent, a.work_db.parent], a.min_free_gib)
            if changed:
                ai.rotate_risk_source_revision(conn)
                conn.commit()
            else:
                conn.rollback()
            count = conn.execute(f"SELECT count(*) FROM {nonspecific.TABLE}").fetchone()[0] if nonspecific.exists(conn) else 0
            print(f"Verified {count:,} distinct nonspecific recipient labels. Removed {removed:,} superseded "
                  f"per-grant shortcuts. Staging changed: {changed}.", flush=True)
            return changed
        except BaseException:
            conn.rollback()
            raise


def contains_filed_reviews(path):
    path = Path(path)
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return filed_reviews.exists(conn) and conn.execute(f"SELECT 1 FROM {filed_reviews.TABLE} LIMIT 1").fetchone() is not None


def reconcile_filed_reviews(a):
    """Apply and recheck grant-specific documentary decisions in one staging transaction."""
    validate_pair(a)
    if not math.isfinite(a.min_free_gib) or a.min_free_gib < 0:
        raise ValueError("Invalid free-space reserve.")
    xml_root = a.filed_review_xml_root or common.configured_xml_root()
    if not xml_root or not Path(xml_root).is_dir():
        raise ValueError("The retained XML directory for documentary verification is required.")
    records = []
    if a.filed_recipient_reviews:
        with a.filed_recipient_reviews.open(encoding="utf-8-sig") as source:
            records = [json.loads(line) for line in source if line.strip()]
        if not records:
            raise ValueError("The supplied documentary review file is empty.")
    paths = [a.db.parent, a.work_db.parent]
    check_space(paths, a.min_free_gib)
    with closing(sqlite3.connect(a.db.resolve().as_uri() + "?mode=rw", uri=True, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        for alias, path in (("grant_work", a.work_db), ("prior", a.prior_db)):
            conn.execute("ATTACH DATABASE ? AS " + alias, (path.resolve(strict=True).as_uri() + "?mode=ro",))
        try:
            conn.execute("BEGIN")
            with ExitStack() as stack:
                prior_context = None
                if filed_reviews.exists(conn, "prior"):
                    original = stack.enter_context(closing(ai._connect_migration_target(
                        str(a.prior_db), str(a.prior_work_db), readonly=True)))
                    original.execute("BEGIN")
                    prior_context = filed_reviews.ReviewContext(original, xml_root)
                activity = {}
                carried, pending = filed_reviews.carry_and_refresh(conn, xml_root, prior_context, activity=activity)
            installed = filed_reviews.install(conn, records, xml_root) if records else 0
            campus_changes = filed_reviews.campus.refresh(conn, lambda: check_space(paths, a.min_free_gib), xml_root=xml_root)
            if carried or installed or campus_changes:
                conn.execute(f"DROP VIEW IF EXISTS {ai.FINAL_VIEW}")
                ai._create_final_view(conn)
                filed_reviews.verify_materialized(conn)
                ai._check_filed_grant_exclusions(conn)
                ai.rotate_risk_source_revision(conn)
            if filed_reviews.exists(conn):
                pending = conn.execute(f"SELECT count(*) FROM {filed_reviews.TABLE} WHERE state='needs_review'").fetchone()[0]
            check_space(paths, a.min_free_gib)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    print(f"Installed {installed:,} documentary decisions and rebound {activity.get('rebound', 0):,}. "
          f"Reopened original filings to reconfirm {activity.get('reconfirmed', 0):,}. "
          f"Updated {campus_changes:,} campus grant comparisons. "
          f"{pending:,} require fresh evidence.", flush=True)
    return installed, pending


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["refresh-recipient-references"]:
        p = argparse.ArgumentParser(description=refresh_recipient_references.__doc__)
        for flag in ("--db", "--work-db", "--prior-db", "--prior-work-db"):
            p.add_argument(flag, type=lambda path: Path(path).resolve(strict=True), required=True)
        p.add_argument("--min-free-gib", type=float, default=200)
        p.add_argument("--execute", action="store_true")
        a = p.parse_args(argv[1:])
        validate_pair(a)
        if a.execute:
            with ExitStack() as stack:
                lock_staging_pair(stack, a)
                refresh_recipient_references(a)
        else:
            print(f"Would recheck nonspecific recipient labels in {a.db}.")
        return 0
    if argv[:1] == ["read-filer-identities"]:
        from backfill_grant_filer_identities import refresh
        p = argparse.ArgumentParser(description=refresh.__doc__)
        for flag in ("--db", "--prior-db", "--prior-work-db", "--filed-review-xml-root"):
            p.add_argument(flag, type=lambda path: Path(path).resolve(strict=True), required=True)
        p.add_argument("--work-db", type=lambda path: Path(path).resolve(), required=True)
        p.add_argument("--min-free-gib", type=float, default=200)
        p.add_argument("--execute", action="store_true")
        a = p.parse_args(argv[1:])
        validate_pair(a)
        if not math.isfinite(a.min_free_gib) or a.min_free_gib < 0:
            p.error("The disk reserve must be finite and nonnegative.")
        if a.execute:
            monitor = lambda: check_space([a.db.parent], a.min_free_gib)
            monitor()
            with closing(sqlite3.connect(a.db.as_uri() + "?mode=rw", uri=True)) as conn, closing(sqlite3.connect(a.prior_db.as_uri() + "?mode=ro", uri=True)) as prior:
                conn.row_factory = sqlite3.Row
                prior.row_factory = sqlite3.Row
                prior.execute("BEGIN")
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    counts = refresh(conn, a.filed_review_xml_root, check_space=monitor, comparison_source=prior)
                print(json.dumps(counts, sort_keys=True))
        return 0
    if argv[:1] == ["review-filed-recipients"]:
        p = argparse.ArgumentParser(description=reconcile_filed_reviews.__doc__)
        for flag in ("--db", "--work-db", "--prior-db", "--prior-work-db"):
            p.add_argument(flag, type=lambda path: Path(path).resolve(strict=True), required=True)
        for flag in ("--filed-recipient-reviews", "--filed-review-xml-root"):
            p.add_argument(flag, type=lambda path: Path(path).resolve(strict=True))
        p.add_argument("--min-free-gib", type=float, default=200)
        p.add_argument("--execute", action="store_true")
        a = p.parse_args(argv[1:])
        validate_pair(a)
        if a.execute:
            reconcile_filed_reviews(a)
        else:
            print(f"Would recheck documentary grant recipients in {a.db}.")
        return 0
    if argv[:1] == ["reconcile-applied"]:
        p = argparse.ArgumentParser(description=reconcile_applied.__doc__)
        for flag in ("--db", "--work-db", "--prior-db", "--prior-work-db"):
            p.add_argument(flag, type=lambda path: Path(path).resolve(strict=True), required=True)
        p.add_argument("--min-free-gib", type=float, default=200)
        p.add_argument("--execute", action="store_true")
        a = p.parse_args(argv[1:])
        validate_pair(a)
        if a.execute:
            reconcile_applied(a)
        else:
            print(f"Would reconcile accepted grant matches in {a.db} using {a.work_db}.")
        return 0
    a = arguments(argv)
    validate_paths(a)
    plan = list(commands(a))
    for name, command in plan:
        print(name, subprocess.list2cmdline(command), flush=True)
    if not a.execute:
        return 0
    # Freeze this run's selected inputs and steps. Resume assumes the operator
    # has kept the named prior release, staged XML and BMF snapshot isolated.
    settings = {key: str(value) for key, value in vars(a).items() if key not in ("execute", "resume")}
    if a.ai and not a.bootstrap and not getattr(a, "ai_include_backlog", False):
        settings["ai_scope"] = "changed_since_prior_release"
    paths = [a.db.parent, a.work_db.parent, Path(tempfile.gettempdir())]
    check_space(paths, a.min_free_gib)
    if not a.resume:
        # Allow for the replacement work DB, index sorting and a rollback
        # journal before launching the expensive stages, even on one volume.
        work_size = a.prior_work_db.stat().st_size
        existing_size = a.work_db.stat().st_size if a.work_db.exists() else 0
        growth = max(0, work_size - existing_size)
        scratch = max(work_size, a.db.stat().st_size)
        for path in paths:
            estimate = scratch + (growth if path.stat().st_dev == a.work_db.parent.stat().st_dev else 0)
            check_space([path], a.min_free_gib + estimate / GIB)
    a.run_dir.mkdir(parents=True, exist_ok=a.resume)
    paths.append(a.run_dir)
    check_space(paths, a.min_free_gib)
    state_path = a.run_dir / "run-state.json"
    def save():
        temp = state_path.with_suffix(".tmp")
        temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        for attempt in range(6):
            try:
                os.replace(temp, state_path)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                    raise
                time.sleep(0.05 * 2 ** attempt)
    with ExitStack() as stack:
        lock_staging_pair(stack, a)
        sources = [sqlite_stamp(a.prior_db), sqlite_stamp(a.prior_work_db)]
        inputs = input_hashes(a)
        if a.resume:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            # Before changed-only exports, an incremental AI run always covered
            # the backlog. Resume its existing packets only with explicit opt-in.
            recorded = state["settings"]
            if (getattr(a, "ai_include_backlog", False) and recorded.get("ai") == "True"
                    and "ai_scope" not in recorded and "ai_include_backlog" not in recorded):
                recorded["ai_include_backlog"] = "True"
            if (state["settings"], state["sources"], state["input_sha256"]) != (settings, sources, inputs):
                raise ValueError("Inputs or settings differ from the recorded staging run.")
            if not state.get("running") and state.get("targets") != [sqlite_stamp(a.db), sqlite_stamp(a.work_db)]:
                raise ValueError("Staging databases changed outside the recorded run.")
            if state.get("running") == "balanced":
                # An interrupted balanced generation invalidates the two-phase
                # ledger. Re-establish fast coverage before retrying balanced.
                state["completed_seconds"].pop("fast", None)
        else:
            state = {"settings": settings, "sources": sources, "input_sha256": inputs, "completed_seconds": {}}
        log = stack.enter_context((a.run_dir / "matching.log").open("a", encoding="utf-8"))
        state["verified"] = False
        save()
        for name, command in plan:
            if name in state["completed_seconds"]:
                continue
            if name in ("ai", "validate_ai", "import_ai", "apply_ai", "recheck_filed_recipients") and state.get("eligible_packets") == 0:
                continue
            if name in ("validate_ai", "import_ai"):
                check_ai_outputs(a.run_dir, state["eligible_packets"], getattr(a, "ai_provider", "ollama"))
            check_space(paths, a.min_free_gib)
            if [sqlite_stamp(a.prior_db), sqlite_stamp(a.prior_work_db)] != sources:
                raise ValueError("The prior release changed while staging.")
            started = time.monotonic()
            state["running"] = name
            save()
            print(f"Running {name}", flush=True)
            print(name, subprocess.list2cmdline(command), file=log, flush=True)
            run_step(command, log, paths, a.min_free_gib)
            if name == "export_ai":
                manifest = a.run_dir / "packets" / "adjudication_packets_manifest.json"
                state["eligible_packets"] = json.loads(manifest.read_text(encoding="utf-8"))["exported"]
            state["completed_seconds"][name] = round(time.monotonic() - started, 2)
            state["running"] = None
            state["targets"] = [sqlite_stamp(a.db), sqlite_stamp(a.work_db)]
            save()
        verify_stage(a)
        if ([sqlite_stamp(a.prior_db), sqlite_stamp(a.prior_work_db)] != sources or
                input_hashes(a) != inputs):
            raise ValueError("The release inputs changed while staging.")
        state["verified"] = True
        save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
