# Enhanced Grant Matching Guide

This guide covers the optional enhanced grant-recipient matching workflow.

For staging corrections, evidence requirements and the recommended monthly sequence, see
[Correcting grant fields before matching](grant-field-review.md).

For a read-only evaluation against original filings and other donors, see
[Recipient evidence in staging](deterministic-grant-evidence.md).

The goal is to match raw IRS grant rows to recipient EINs as accurately as possible while keeping decisions explainable, reviewable, and reversible.

Back up the database before running real write steps.

## Components

| File | Purpose |
|---|---|
| `resolve_grant_recipients.py` | Deterministic first-pass grant-recipient matching. |
| `grant_ai_assist_v1.py` | Identity building, recipient signatures, candidate generation, rule decisions, optional Ollama adjudication, imports, and applied views. |
| `grant_ai_batch_worker.py` | Resumable packet worker for local Ollama or opt-in Codex CLI review. |
| `grant_codex.py` | Restricted GPT-6 Luna requests, case validation and estimated credit accounting. |
| `refresh_data_stats.py` | Refreshes cached web-app database statistics after grant matching changes. |
| `batch_enhanced_grant_matches.bat` | Windows launcher for the full enhanced matching rebuild workflow. |
| `batch_enhanced_grant_matches.ps1` | PowerShell implementation used by the launcher. |

## Expected layout and configuration

The workflow can use project-relative paths locally or absolute paths on a
server. Keep the main database, work sidecar, and EO BMF inputs out of Git.

Typical Windows project folder:

```text
C:\Projects\irs990-tool
```

Typical database:

```text
C:\Projects\irs990-tool\db\irs990.db
```

Typical Linux layout:

```text
/opt/irs990-tool
/var/lib/irs990-tool/db/irs990.db
/var/lib/irs990-tool/db/grant_matching_work.db
```

Expected EO BMF files for the AI-assist identity layer:

```text
eo-bmf\eo1.csv
eo-bmf\eo2.csv
eo-bmf\eo3.csv
eo-bmf\eo4.csv
```

Useful environment variables:

```text
IRS_DB_PATH
IRS_PROJECT_DIR
IRS_GRANT_WORK_DB_PATH
OLLAMA_ENDPOINTS
OLLAMA_URL
OLLAMA_MODEL
OLLAMA_NUM_CTX
OLLAMA_NUM_PREDICT
OLLAMA_TIMEOUT
```

Set `IRS_PROJECT_DIR`, `IRS_DB_PATH`, and `IRS_GRANT_WORK_DB_PATH` explicitly on
Linux because legacy command defaults were originally Windows oriented.
`OLLAMA_ENDPOINTS` is used by Ask Database; grant adjudication commands use
`OLLAMA_URL` or their `--ollama-url` option.

## Database objects

The deterministic resolver creates or refreshes:

```text
grant_recipient_resolved
```

The AI-assist workflow stores bulky working data in the grant work sidecar DB
(`IRS_GRANT_WORK_DB_PATH`, or `db\grant_matching_work.db` by default):

```text
org_identity
org_identity_token
org_identity_fts
grant_recipient_signature
grant_recipient_signature_grant
grant_recipient_ai_candidate
```

The final accepted/enhanced matching data stays in the main application DB:

```text
grant_recipient_ai_decision
grant_recipient_ai_applied
grant_recipient_resolved_plus_ai_v1
```

The web-app statistics refresh creates or replaces cached rows in:

```text
app_data_stats
app_data_stats_meta
```

The final enhanced matching view is:

```text
grant_recipient_resolved_plus_ai_v1
```

Use these fields for enhanced grants-received analysis:

```text
final_resolved_ein
final_resolved_org_name
final_match_source
final_confidence
```

## Recommended full workflow

For the standard post-XML-load rebuild, run the launcher from the repo root:

```powershell
.\batch_enhanced_grant_matches.bat
```

For unattended runs:

```powershell
.\batch_enhanced_grant_matches.ps1 -Yes
```

The PowerShell workflow:

1. Confirms the database path.
2. Runs deterministic grant-recipient resolution.
3. Verifies EO BMF files.
4. Rebuilds `org_identity`.
5. Rebuilds recipient signatures.
6. Generates fast candidates.
7. Generates balanced candidates for signatures with `no_candidates`.
8. Runs reported-EIN triage.
9. Parks nonadjudicable/list-style and blank-recipient signatures.
10. Applies deterministic candidate-rule decisions.
11. Rebuilds the applied/final enhanced matching layer.
12. Writes `exports\grant_match_stats_after_enhanced_grants.csv`.
13. Refreshes the web app's cached Database Statistics page data.
14. Prints the remaining AI/human adjudication queue count.
15. Runs a SQLite WAL checkpoint unless `-SkipCheckpoint` is passed.

Common PowerShell options:

```powershell
.\batch_enhanced_grant_matches.ps1 `
  -DbPath C:\Projects\irs990-tool\db\irs990.db `
  -WorkDbPath C:\Projects\irs990-tool\db\grant_matching_work.db `
  -ProjectDir C:\Projects\irs990-tool `
  -Yes
```

## Manual Workflow

### Step 0: Back Up The Database

```powershell
sqlite3 db\irs990.db ".backup db\irs990_before_grant_ai.db"
```

If you are migrating an existing main DB that still contains the enhanced
matching working tables, move them to the sidecar before rebuilding:

```powershell
py migrate_grant_work_sidecar.py --db db\irs990.db --drop-main --yes
```

The migration verifies sidecar row counts before dropping working tables from
the main DB. It does not move `grant_recipient_ai_decision`,
`grant_recipient_ai_applied`, `grant_recipient_resolved`, or the final enhanced
view because the Flask app and query modules read those from the main DB.

### Step 1: Run Deterministic First-Pass Resolver

```powershell
py resolve_grant_recipients.py --db db\irs990.db --full-refresh --batch-size 100000
```

Dry-run sample:

```powershell
py resolve_grant_recipients.py --db db\irs990.db --dry-run --csv-out exports\grant_recipient_resolved_dry_run.csv --limit 100000
```

Review fields such as:

```text
match_status
match_method
confidence
warning_flags
resolved_ein
candidate_count
```

### Step 2: Verify EO BMF Files

```powershell
py grant_ai_assist_v1.py verify-bmf
```

With a custom BMF folder:

```powershell
py grant_ai_assist_v1.py verify-bmf --bmf-dir C:\Some\Path\eo-bmf
```

### Step 3: Build Organization Identity Tables

```powershell
py grant_ai_assist_v1.py build-identity --full-refresh
```

Identity sources usually include `returns.org_name`, `returns.dba_name`, and EO BMF names/sort names.

### Step 4: Build Recipient Signatures

```powershell
py grant_ai_assist_v1.py build-signatures --full-refresh
```

Signatures collapse many raw grant rows into unique review units based on recipient EIN/name/address/city/state/ZIP/country.

### Step 5: Generate Candidates

Start with fast mode:

```powershell
py grant_ai_assist_v1.py generate-candidates --full-refresh --candidate-mode fast
```

Then run balanced mode for signatures without candidates:

```powershell
py grant_ai_assist_v1.py generate-candidates --candidate-mode balanced --queue-status no_candidates
```

These two commands are one certified workflow. The generator now records a
durable run ledger plus each signature's phase, run ID, and generator version.
It marks the exact selected scope pending before changing candidates and marks a
run complete only after its selected and processed counts match. Balanced mode
requires the immediately preceding completed, unfiltered, current-version fast
full refresh. If either command is interrupted or fails, do not infer progress
from candidate/status rows and do not resume with balanced alone: rerun the
unfiltered fast `--full-refresh` command, then rerun the balanced
`--queue-status no_candidates` command. Candidate runs produced by older code
have no durable completion evidence and require the same two-command rerun.
The default `--status-update-every 0` now means an automatic bounded
100,000-signature status/provenance flush (never an all-run in-memory staging
table). Set a positive value only for deliberate tuning; it changes flush
frequency, not candidate results or certification rules.

Use broad mode only for targeted batches:

```powershell
py grant_ai_assist_v1.py generate-candidates --candidate-mode broad --queue-status no_candidates --min-total-amount 10000 --limit 10000
```

Candidate modes:

```text
fast      reported EIN + exact name/address/location lookups
balanced  fast + geo-constrained token fallback
broad     balanced + FTS fallback
```

## Triage Before Using Ollama

Use deterministic decisions before spending model time.

### Reported-EIN Triage

Dry run:

```powershell
py grant_ai_assist_v1.py reported-ein-triage --dry-run --include-skips-in-dry-run --limit 10000 --csv-out exports\reported_ein_triage_sample.csv
```

Run for real:

```powershell
py grant_ai_assist_v1.py reported-ein-triage --placeholder-action human_review
```

Purpose: keep valid filing-supplied recipient EINs unless strong evidence suggests they are wrong.
List-style/nonadjudicable reported-EIN rows are parked for human review so they
do not get auto-kept before the nonadjudicable-recipient triage pass.

### Nonadjudicable Recipient Triage

For rows like `See attachment`, `Various recipients`, `Multiple recipients`, or blank recipient names, park them rather than sending them to Ollama.

Dry run:

```powershell
py grant_ai_assist_v1.py nonadjudicable-recipient-triage --dry-run --action human_review --include-blank-recipient-name --csv-out exports\nonadjudicable_sample.csv --limit 10000
```

Run for real:

```powershell
py grant_ai_assist_v1.py nonadjudicable-recipient-triage --action human_review --include-blank-recipient-name
```

This writes decision rows. It does not delete grant records.

## Candidate-Rule Decisions

Candidate-rule decisions write deterministic `SELECT_CANDIDATE` decisions to:

```text
grant_recipient_ai_decision
```

Always dry-run new or changed rules first:

```powershell
py grant_ai_assist_v1.py candidate-rule-decisions --dry-run --rules single_candidate_high_score --limit 10000 --csv-out exports\single_candidate_sample.csv
```

Inspect fields such as:

```text
action
rule_bucket
validation_status
auto_accept
recipient_name
candidate_name
candidate_score
name_score
address_score
candidate_reason
first_pass_warning_flags
```

Common production sequence:

```powershell
py grant_ai_assist_v1.py candidate-rule-decisions --rules exact_name_zip,exact_name_city_state,exact_address_zip_good_name
py grant_ai_assist_v1.py candidate-rule-decisions --rules single_candidate_high_score
py grant_ai_assist_v1.py candidate-rule-decisions --rules exact_name_state_only
py grant_ai_assist_v1.py candidate-rule-decisions --rules large_safe_remaining
py grant_ai_assist_v1.py candidate-rule-decisions --rules address_name_remaining --addr-name-min-name-score 0.70 --high-address-geo-min-name-score 0.70
py grant_ai_assist_v1.py candidate-rule-decisions --rules exact_name_no_geo_distinctive
```

Then rebuild the applied layer:

```powershell
py grant_ai_assist_v1.py apply-decisions --full-refresh
```

Avoid `--regenerate` unless deliberately replacing existing decisions.

## Direct Ollama Adjudication

Use Ollama after deterministic and rule passes have reduced the queue.

Test the endpoint:

```powershell
py grant_ai_assist_v1.py test-ollama --model gemma4:12b --ollama-url http://localhost:11434/api/chat --format-mode schema --debug-raw-out exports\ollama_raw_debug.txt
```

Dry-run a small batch:

```powershell
py grant_ai_assist_v1.py adjudicate --model gemma4:12b --ollama-url http://localhost:11434/api/chat --limit 25 --dry-run --csv-out exports\ai_decisions_25.csv --progress-every 1 --format-mode schema --max-call-failures 3 --num-predict 700
```

Run a real batch:

```powershell
py grant_ai_assist_v1.py adjudicate --model gemma4:12b --ollama-url http://localhost:11434/api/chat --limit 1000 --progress-every 25 --format-mode schema --max-call-failures 3 --num-predict 700
```

Then apply:

```powershell
py grant_ai_assist_v1.py apply-decisions --full-refresh
```

## External Batch AI Adjudication

For larger runs, export adjudication packets and process them with `grant_ai_batch_worker.py`. Ollama remains the default. The examples below use the existing Linux/Ollama workflow. [Optional grant adjudication](automatic-updates.md#optional-grant-adjudication) covers staged Codex review, limits and the monthly switch.

To review an existing packet directory separately with a signed-in native Codex CLI, run the worker from the repository on a trusted machine. Keep the output directory separate from Ollama. This example sends grant evidence to OpenAI and writes local results for review.

```powershell
py grant_ai_batch_worker.py --provider codex --input-dir exports\ai_packets --output-dir exports\luna_review --groups-per-request 5 --parallel-workers 2 --credit-budget 25
py grant_ai_assist_v1.py import-adjudication-decision-dir --in-dir exports\luna_review --dry-run --fail-on-invalid --require-input-fingerprint --audit-dir exports\luna_review_audits
```

For either provider, fresh AI selections now need independent identity evidence, a confidence of at least 0.90 and no review request. Check `review_hold` in the audit's `model_options_json` for any additional restriction on a selected candidate. For Codex, the same field also includes a `request_id` that links to the usage ledger. Preserve the original packets, usage ledger, manifest and decisions together to resume an interrupted run.

### Export Packets

Single packet file:

```powershell
py grant_ai_assist_v1.py export-adjudication-packets --limit 500 --min-total-amount 10000 --out exports\adjudication_packets_500.jsonl --summary-csv exports\adjudication_packets_500_summary.csv
```

Batch packet directory:

```powershell
py grant_ai_assist_v1.py export-adjudication-batches --out-dir exports\ai_packets --batch-size 10000 --summary-csv exports\ai_packets_summary.csv
```

### Recommended Linux Worker Command

Use 4 workers as a good default based on prior local benchmarking.

```bash
python3 grant_ai_batch_worker.py \
  --input-dir /data/irs990_ai/packets_100k \
  --output-dir /data/irs990_ai/decisions_100k \
  --model gemma4:12b \
  --ollama-url http://127.0.0.1:11434/api/chat \
  --parallel-workers 4 \
  --error-retries 2 \
  --candidate-id-retries 1 \
  --retry-backoff-seconds 2 \
  --progress-every 25
```

The default worker behavior includes:

```text
--error-retries 2
--candidate-id-retries 1
--retry-backoff-seconds 2
--retry-backoff-multiplier 1.5
--think disabled
--format-mode schema
--max-explanation-words 35
```

The worker writes shared run settings once to `worker_run_manifest.json` in the
decision output directory. Individual `decisions_*.jsonl` rows keep only
per-record details such as `processed_at`, retry attempt, and candidate-id retry
count.

### Switch local Ollama models

Choose the local model with `--model`. Use a new decision directory for each model and the same input directory for paired reviews. The following example runs a review with a locally installed Nemotron model. Replace the URL with the native chat endpoint of the server that holds both models.

```powershell
py grant_ai_batch_worker.py --input-dir exports\ai_packets --output-dir exports\nemotron_review --ollama-url http://127.0.0.1:11434/api/chat --model nemotron-3.5-bolt:e4b --unload-ollama-model grant-ai-adjudicator:gemma4-12b --parallel-workers 4
```

The optional `--unload-ollama-model` flag takes one model name. Repeat it to release other known residents. Before the first pending packet, the worker verifies that the target is installed, checks [Ollama's resident model list](https://docs.ollama.com/api/ps), sends [a zero keep-alive request](https://docs.ollama.com/faq#how-do-i-keep-a-model-loaded-in-memory-or-make-it-unload-immediately) for each named resident and waits for it to leave memory. A failed check stops the run before inference. Installed files stay on the server. With no flag or no pending work, the worker skips the switch.

On a shared server, coordinate with other users before releasing a model. A resident model may still be serving requests. Other clients can reload a released model. The worker never restarts the server or evicts unlisted models. The same option is available on `stage_grant_update.py` with `--ai --ai-provider ollama --ai-mode review`. The monthly job does not request model unloading.

### Test A Single Packet File

```bash
python3 grant_ai_batch_worker.py \
  --input-file /data/irs990_ai/packets_100k/adjudication_packets_000001.jsonl \
  --output-dir /data/irs990_ai/decisions_test \
  --model gemma4:12b \
  --ollama-url http://127.0.0.1:11434/api/chat \
  --parallel-workers 4 \
  --limit 25 \
  --overwrite \
  --progress-every 1
```

### Retry And Resume Behavior

`--error-retries` retries transient failures such as Ollama API errors, empty responses, invalid JSON, and malformed structured output.

`--candidate-id-retries` retries when the model appears to select a candidate but omits or garbles the required `candidate_id`.

The worker is resumable by default. If a decision file already contains a `signature_hash`, that signature is skipped on rerun.

Use `--overwrite` only when intentionally deleting and recreating the decision/error files.

Rows that still fail after all retries are written to `errors_*.jsonl`. By default, failed calls are not written as decisions, so they can be retried later. Usually leave `--write-failures-as-human-review` off.

### Optional Custom Ollama Model

If using a Modelfile that embeds the system prompt:

```bash
ollama create grant-ai-adjudicator:gemma4-12b -f Modelfile.grant-ai-adjudicator-v1_27
```

Then run:

```bash
python3 grant_ai_batch_worker.py \
  --input-dir /data/irs990_ai/packets_100k \
  --output-dir /data/irs990_ai/decisions_100k \
  --model grant-ai-adjudicator:gemma4-12b \
  --ollama-url http://127.0.0.1:11434/api/chat \
  --parallel-workers 4 \
  --omit-system-message
```

This may reduce repeated prompt tokens slightly, but each request still needs the grant-recipient packet and candidate list.

### Import Decisions

After copying decisions back to Windows, always dry-run import first:

```powershell
py grant_ai_assist_v1.py import-adjudication-decision-dir `
  --in-dir imports\ai_decisions_100k `
  --glob "decisions_*.jsonl" `
  --dry-run `
  --audit-dir imports\ai_decisions_100k_audit
```

If the audit looks good:

```powershell
py grant_ai_assist_v1.py import-adjudication-decision-dir `
  --in-dir imports\ai_decisions_100k `
  --glob "decisions_*.jsonl" `
  --audit-dir imports\ai_decisions_100k_audit_real
```

When `worker_run_manifest.json` is present beside the decision files, import
uses it to store the actual worker model and model options. Pass
`--source-model` only when you intentionally want to override that label.

Then rebuild the applied/final layer:

```powershell
py grant_ai_assist_v1.py apply-decisions --full-refresh
```

In import audit CSVs, monitor:

```text
validation_status
validation_error
auto_accept
decision
selected_ein
selected_name
reason_codes_json
explanation
```

The safest production rule remains: import all valid decisions if desired, but only apply rows where the importer marks `auto_accept = 1`.

## Stats And Queue Counts

Stats command:

```powershell
py grant_ai_assist_v1.py stats --csv-out exports\grant_match_stats.csv
```

Refresh the web app's cached Database Statistics page:

```powershell
py refresh_data_stats.py --db db\irs990.db
```

The standard `batch_enhanced_grant_matches.ps1` workflow runs this refresh automatically after writing the grant-match stats CSV.

Exact count of signatures still needing decisions:

```sql
ATTACH DATABASE 'db/grant_matching_work.db' AS grant_work;

SELECT
  COUNT(*) AS signatures_left_for_ai_review,
  COALESCE(SUM(s.grant_count),0) AS grants_represented,
  ROUND(COALESCE(SUM(s.total_amount),0),2) AS total_amount
FROM grant_work.grant_recipient_signature s
WHERE EXISTS (
  SELECT 1
  FROM grant_work.grant_recipient_ai_candidate c
  WHERE c.signature_hash = s.signature_hash
)
AND NOT EXISTS (
  SELECT 1
  FROM grant_recipient_ai_decision d
  WHERE d.signature_hash = s.signature_hash
);
```

## Recovery And Cleanup

After heavy writes, checkpoint the WAL:

```powershell
sqlite3 db\irs990.db "PRAGMA wal_checkpoint(TRUNCATE);"
```

If a dry run is interrupted, usually nothing was written except the CSV.

If a real decision pass is interrupted, previously committed decision rows remain. Re-running without `--regenerate` generally skips signatures that already have decisions.

Use the relevant `--full-refresh` stage when a staging table is partial:

```powershell
py grant_ai_assist_v1.py build-identity --full-refresh
py grant_ai_assist_v1.py build-signatures --full-refresh
py grant_ai_assist_v1.py generate-candidates --full-refresh --candidate-mode fast
```

`apply-decisions` requires the explicit `--full-refresh` flag and has no
incremental mode. Incremental application can retain a match after its decision
is revoked, invalidated, or moved below `--min-confidence`, so the command
refuses to run without a complete staged replacement. It is comparatively
lightweight, but it is still a production cutover step. It refuses a missing or
non-file main/work path and checks the required decision, resolved-grant,
signature, mapping, and candidate objects before rebuilding.

Readiness also merge-walks two index-ordered streams and proves every
adjudicated decision's `candidate_set_hash` against its complete current
candidate rows without per-signature queries, an in-memory all-row structure,
or a temporary grouped sort. A changed candidate ID, EIN, score, rank, or set
fails before the hidden table is created. The sole prefix exception is for the
two audited legacy reported-EIN non-selection repair shapes; those rows must be
`HUMAN_REVIEW`/`NO_MATCH` with `auto_accept=0` and therefore cannot enter the
applied layer. Current selectable, rule-generated, and migrated decisions
require the exact complete candidate-set hash.

The command loads and indexes a hidden applied table, rechecks that it exactly
matches the current accepted decisions, and replaces the visible applied table
and final view in one transaction. `--min-confidence` is inclusive; the default
`0.0` adds no threshold beyond the validated auto-accept policy. A preflight,
load/index, validation, or transactional view-creation failure leaves the prior
visible applied/final layer intact. A hard interruption can leave only the
hidden `grant_recipient_ai_applied__building` table; a rerun removes that stale
build table after readiness passes and starts cleanly.

### Migrate reviewed decisions after a clean rebuild

A clean, versioned main database does not contain reviewed AI/manual decisions
from the prior database. Do not copy `grant_recipient_ai_decision` directly and
do not trust its old `auto_accept` flag against newly generated candidates.

Use this exact order for a repaired pair. Do not run
`batch_enhanced_grant_matches.ps1` for this repair path: that script creates
rules before there is an opportunity to migrate reviewed decisions. Keep the
new main and work DB on the same filesystem.

```powershell
$python = ".\.venv\Scripts\python.exe"
$project = "C:\Projects\irs990-tool"
$source = "db\backup\irs990-before-child-repair-YYYYMMDD-HHMMSS.db"
$main = "db\irs990-repaired-YYYYMMDD-HHMMSS.db"
$work = "db\grant_matching_work-repaired-YYYYMMDD-HHMMSS.db"

& $python resolve_grant_recipients.py --db $main --full-refresh --batch-size 100000
& $python grant_ai_assist_v1.py verify-bmf --project-dir $project
& $python grant_ai_assist_v1.py build-identity --db $main --work-db $work --project-dir $project --full-refresh
& $python grant_ai_assist_v1.py build-signatures --db $main --work-db $work --full-refresh
& $python grant_ai_assist_v1.py generate-candidates --db $main --work-db $work --full-refresh --candidate-mode fast
& $python grant_ai_assist_v1.py generate-candidates --db $main --work-db $work --candidate-mode balanced --queue-status no_candidates
```

The migration readiness check requires every signature to have a
`signature_grant` mapping, every mapping to reference an existing signature and
rebuilt resolved grant, and all required columns to exist. It requires the
latest candidate runs to be an uninterrupted completed current-version
unfiltered fast-full-refresh then balanced-`no_candidates` pair. Both runs must
reference the same exact signature-population fingerprint, use compatible
candidate limits/thresholds, and have equal selected and processed counts.
Every signature must reference one of those completed runs; a zero-candidate
signature specifically needs balanced coverage, so a balanced interruption
cannot masquerade as a valid fast `no_candidates` result.

The check then uses indexed, ordered streams (constant Python memory) to require
every stored `candidate_count` to equal its exact candidate-row count, reject
orphan/blank candidate keys, require `no_candidates` to mean zero rows and
`candidates_ready` to mean at least one, and permit `adjudicated` only with a
matching target decision. A decision represented as currently `adjudicated`
must still reference the exact candidate ID/EIN for `SELECT_CANDIDATE`, while
nonselect decisions cannot retain selected identity fields. Preexisting target
decisions whose signature is no longer marked adjudicated may remain only as
stale/conflict inputs to the migration's row-level revalidation; orphan target
decisions are rejected. Dry runs hold one read snapshot through all checks and
report generation; apply runs hold an exclusive transaction through readiness
and writes. If any readiness check fails, rerun the clean full-refresh fast
command above and then balanced for `--queue-status no_candidates` before
migrating.

Older builds of `reported-ein-triage` could store the filing EIN and/or an
identity name in the selected-output columns of a `HUMAN_REVIEW` or `NO_MATCH`
row even though its `output_json` correctly made no selection. Current code
normalizes all non-selection rule rows and the shared decision writer rejects
selected identity on any non-selection decision. If migration readiness reports
this exact legacy defect, do **not** rerun triage with `--regenerate`: that could
replace an already migrated review. First run the narrow repair in its default
read-only mode:

```powershell
$stamp = Get-Date -Format yyyyMMdd-HHmmss
& $python grant_ai_assist_v1.py repair-rule-nonselect-identities `
  --db $main `
  --work-db $work `
  --audit-csv "exports\rule-nonselect-identity-repair-dry-$stamp.csv"
```

The repair recognizes only the historical
`rule:reported_ein_no_ai_review`/`HUMAN_REVIEW` and
`rule:invalid_reported_ein_no_ai`/`HUMAN_REVIEW|NO_MATCH` producer shapes. It
requires an exact current signature snapshot, canonical stored booleans, clean
validation, prompt/input/output parity, the expected model and branch reasons,
a blank selected candidate ID, an exact ordered current-candidate prefix hash,
retained reported-EIN/name evidence, an `adjudicated` current signature, and no
applied row. An empty stored candidate set is accepted only when the current set
is also empty. The defensive `reported_ein_unhandled` fallback has no
independently reproducible historical producer state, so it is audited and
refused for manual review rather than normalized automatically. The audit
contains every original decision column. Any unexpected malformed
non-selection row refuses the whole operation and remains unchanged.

After reviewing the audit, stop every writer and apply with a new audit path:

```powershell
$stamp = Get-Date -Format yyyyMMdd-HHmmss
& $python grant_ai_assist_v1.py repair-rule-nonselect-identities `
  --db $main `
  --work-db $work `
  --audit-csv "exports\rule-nonselect-identity-repair-apply-$stamp.csv" `
  --apply
```

Apply clears only `selected_candidate_id`, `selected_ein`, and `selected_name`;
it preserves the full rule input/output, explanation, reasons, hashes, model,
timestamps, review state, and queue status. It never updates a non-rule/manual
decision or a `SELECT_CANDIDATE`/`KEEP_REPORTED_EIN` row. The target main/work
pair is checked under one exclusive transaction and the pre-change CSV is
published atomically after commit. Rerun the migration dry run immediately
afterward. The repaired-row count must equal the dry-run eligible count, and a
second repair dry run must report zero rows. Rebuild the applied layer later in
the documented sequence; do not edit it directly.

Run the migration first in its default read-only mode:

```powershell
$stamp = Get-Date -Format yyyyMMdd-HHmmss
& $python grant_ai_assist_v1.py migrate-reviewed-decisions `
  --source-db $source `
  --db $main `
  --work-db $work `
  --audit-csv "exports\reviewed-decision-migration-dry-$stamp.csv" `
  --quarantine-jsonl "exports\reviewed-decision-quarantine-dry-$stamp.jsonl"
```

The command opens the source main DB with SQLite `mode=ro` plus
`query_only=ON`. Without `--apply`, the target main/work connection is also
query-only. Source, target, and work paths must all be different. Audit paths
also cannot be any of those DB files or their `-wal`, `-shm`, or `-journal`
companions.

Only source decisions whose model does **not** start with `rule:` are examined;
this is a mechanical filter, not proof that a row received human review. Confirm
that the source's non-rule model labels are the intended AI, external-review, or
manual cohort before applying. Rows with a blank model are quarantined as
having insufficient provenance. Reported-EIN triage, nonadjudicable-recipient
decisions, and candidate rules must be regenerated from the repaired data. For
every retained decision, the migration requires the current signature, verifies
the stored candidate-set hash (and candidate identity when preserved in
`input_json`), re-runs the current validator, and specifically verifies:

- `SELECT_CANDIDATE`: the same candidate ID and EIN still exist together;
- `KEEP_REPORTED_EIN`: the selected EIN is still the signature's usable
  filing-reported EIN; and
- non-select decisions: no selected identity or auto-accept state is present.

The CSV contains one row for every source decision examined. Every orphan,
changed candidate set, invalid decision, or target conflict is also written to
the JSONL with the complete source row and any complete preexisting target row.
Before an allowed target replacement, the JSONL receives a separate
`preexisting_target_replacement` audit record containing the full old row. A
historical non-auto-accepted decision is never promoted merely because current
policy could auto-accept it.

"Retained provenance" is deliberately narrow. Eligible rows retain the source
model label, model-options JSON, prompt hash, input/output JSON, and original
`created_at`. The current candidate set is independently recomputed; selected
name, candidate-set hash, and validation fields are refreshed. Therefore the
result is a revalidated migration, not a byte-for-byte copy and not an assertion
that the source model label proves human review.

After reviewing and retaining both dry-run artifacts, apply with new output
paths:

```powershell
$stamp = Get-Date -Format yyyyMMdd-HHmmss
& $python grant_ai_assist_v1.py migrate-reviewed-decisions `
  --source-db $source `
  --db $main `
  --work-db $work `
  --audit-csv "exports\reviewed-decision-migration-apply-$stamp.csv" `
  --quarantine-jsonl "exports\reviewed-decision-quarantine-apply-$stamp.jsonl" `
  --apply
```

Stop Flask, SQLite shells, builders, and every other user of the repaired pair
before `--apply`. The command checkpoints WAL, forces both target DBs to rollback
journals with `synchronous=FULL`, and holds one exclusive transaction for the
entire streamed source scan. That transaction can be long even though memory is
bounded. SQLite then crash-atomically writes the decision to the target main DB
and marks the work signature `adjudicated`; the prior journal modes are restored
after commit. The source database remains read-only.

Reports are written to named temporary files and published only after a
successful DB commit. A commit failure leaves no final reports. If publication
fails after commit, the error begins with `DATABASE COMMITTED` and lists the
temporary recovery artifacts; preserve those files and reconcile the committed
rows before rerunning. A regenerated `rule:` target decision is replaced by the
retained reviewed decision. A different existing non-rule target decision is
quarantined unless `--replace-existing-reviewed` is supplied after separate
review. A rerun recognizes a normalized current row and does not rewrite either
the decision or the work `updated_at` timestamp.

Finally, run the deterministic triage/rule commands without `--regenerate` so
they fill only signatures that still lack decisions, and rebuild the applied
layer:

```powershell
& $python grant_ai_assist_v1.py reported-ein-triage --db $main --work-db $work --placeholder-action human_review
& $python grant_ai_assist_v1.py nonadjudicable-recipient-triage --db $main --work-db $work --action human_review --include-blank-recipient-name
& $python grant_ai_assist_v1.py candidate-rule-decisions --db $main --work-db $work --rules exact_name_zip,exact_name_city_state,exact_address_zip_good_name
& $python grant_ai_assist_v1.py candidate-rule-decisions --db $main --work-db $work --rules single_candidate_high_score
& $python grant_ai_assist_v1.py candidate-rule-decisions --db $main --work-db $work --rules exact_name_state_only
& $python grant_ai_assist_v1.py candidate-rule-decisions --db $main --work-db $work --rules large_safe_remaining
& $python grant_ai_assist_v1.py candidate-rule-decisions --db $main --work-db $work --rules address_name_remaining --addr-name-min-name-score 0.70 --high-address-geo-min-name-score 0.70
& $python grant_ai_assist_v1.py candidate-rule-decisions --db $main --work-db $work --rules exact_name_no_geo_distinctive
& $python grant_ai_assist_v1.py apply-decisions --db $main --work-db $work --full-refresh
```

Only after those commands pass should you run `stats`, refresh the web data
statistics cache, checkpoint both DBs, validate representative grant rows, and
cut over the repaired main/work pair together. Pass both paths explicitly to
every command; `apply-decisions` refuses a typo instead of creating an empty
sidecar. For the statistics CSV and web cache, collect the expensive grant
statistics once:

```powershell
$stamp = Get-Date -Format yyyyMMdd-HHmmss
& $python refresh_data_stats.py `
  --db $main `
  --work-db $work `
  --grant-stats-csv "exports\grant-match-stats-final-$stamp.csv"
```

Stop all remaining database users before the final WAL checkpoints and keep
them stopped through integrity/invariant checks. The application opens its
databases with SQLite `immutable=1`, so no post-checkpoint write may occur before
restart. At cutover set both `IRS_DB_PATH` and `IRS_GRANT_WORK_DB_PATH`; changing
only the main path can silently pair the repaired main database with the generic
old `grant_matching_work.db`. Restart every long-lived process because these
paths are resolved when the Python modules are imported.
