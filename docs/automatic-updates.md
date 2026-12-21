# Automatic updates and grant matching

For staging with corrected recipient fields, follow the [monthly field correction guide](grant-field-review.md#monthly-execution). This mode runs after the XML batch and before matching, keeps AI off and verifies the reviewed payment index and graph together. The legacy release instructions below apply to the original six-file configuration.

The grant stage can update a versioned staging pair using the prior release as a read-only reference. Scheduled discovery checks the IRS indexes, BMF, screening sources, FAC and OLMS and records the result for each provider. The IRS coverage report tracks object IDs across the published database and extracted XML directories. The existing web import keeps its established full-refresh workflow.

## Source inventory and update boundaries

After the staged main database is sealed, `build_risk_network.py update-release`
can prepare its matching risk graph from the prior main and sidecar. It covers
changed grant evidence, amended filings, people, contractors, addresses and
Schedule R relationships. The graph has its own resumable change ledger and
verification receipt. [Incremental graph update](risk-network.md#incremental-update-between-releases)

The filing review checks a campus-specific BMF ambiguity. A fraternity, sorority or honor society can have the college name and street address as a chapter alias. For a grant naming the college without a reported EIN, the updater checks the BMF legal owner and the actual paid entry. It links the college when multiple independent canonical donors name its EIN at the same campus address and the institution evidence distinguishes it from every other claimant. A government institution can be established by the donor's explicit public status and independent government-classified payments. Open comparisons retain the rejected EIN and source evidence. Each run rechecks the relevant originals and reuses parsed entries only when the file and paid-row hashes still agree.

| Data used by the app | Existing record of what we have | Proposed check and work triggered by a change |
|---|---|---|
| IRS Forms 990, 990-EZ and 990-PF XML, including schedules, grants, officers and contractors | Main `returns.filing_id` and `source_file`, plus the XML inventory's `source_files`, `loaded_filings`, scan time, relative paths and duplicate hashes. An inventory scan date alone cannot establish when a ZIP was obtained. | Compare IRS year indexes and posted monthly batches against loaded object IDs and the extracted XML tree. Record archive coverage even after intentional ZIP disposal. Preflight and append genuinely new members. Review a changed payload under an existing ID as a correction. Recalculate canonical filings, grant matching and dependent statistics. [IRS XML indexes and batches](https://www.irs.gov/charities-non-profits/form-990-series-downloads) |
| IRS Exempt Organizations Business Master File | Four local region files in `eo-bmf`. The grant workspace records identities, aliases and sources. The new runner records all four input SHA-256s per run. | Check the published snapshot date and four regional files as a set. Compare old and new EIN, legal/alternate name and location evidence, including removals. Refresh BMF attributes even when the change affects no grant matches. [IRS EO BMF extracts](https://www.irs.gov/charities-non-profits/exempt-organizations-business-master-file-extract-eo-bmf) |
| DOL OLMS annual labor-organization reports and payment schedules | Unpacked annual data and metadata files under `OLMS_DATA_ROOT`. The sidecar records import runs, source and schema hashes, row counts and combined year fingerprints. | Compare annual packages, including older years that DOL republishes. Refresh affected years with the existing importer and validate its filing, detail and orphan audits. Revisit OLMS-to-IRS crosswalks when relevant IRS data changes. OLMS payment matching has its own rules. [DOL yearly data](https://olmsapps.dol.gov/olpdr/) and [local importer](olms.md) |
| FAC Single Audits, current and historical | The FAC sidecar records source era, file URL, snapshot date, hashes, coverage and rejected rows. The builder has resumable checkpoints. | Compare the current multi-table release as a group. Check the historical archive's published checksum separately and reuse the local archive when it agrees. Rebuild the affected FAC release in staging and validate report, award, finding and identifier joins. [Current FAC data](https://www.fac.gov/data/download/current/), [historical FAC data](https://www.fac.gov/data/download/historic/) and [local importer](fac-offline.md) |
| IRS Publication 78 eligibility and automatic revocations | The screening cache and sidecar record source URLs, retrieval/source dates, checksums and counts for the two lists. | Compare both current IRS snapshots, validate EINs and date fields, and carry additions, removals and reinstatements into screening. [IRS TEOS bulk downloads](https://www.irs.gov/charities-non-profits/tax-exempt-organization-search-bulk-data-downloads) |
| OFAC SDN and consolidated non-SDN sanctions | Cached source groups include primary, alias and address files and their provenance. | Check both groups for replacements, then validate primary/alias/address relationships and removals. [OFAC Sanctions List Service](https://ofac.treasury.gov/sanctions-list-service) |
| HHS-OIG List of Excluded Individuals/Entities | The screening sidecar records the active exclusion snapshot, dates, checksums and counts. | Compare the full active list. Validate its schema and reconcile additions and removals, including reinstatements. Build the complete screening sidecar from the changed and previously verified groups together. A single-family build produces a single-family output. [HHS-OIG downloads](https://oig.hhs.gov/exclusions/leie-database-supplement-downloads/) and [screening runbook](screening-data.md) |
| Live FAC, SAM.gov entity and exclusion searches, USAspending recipient lookup, OpenFEC committees and federal LDA clients, registrants and filings | The query plugins make on-demand requests. FAC also has the offline release above. | Keep provider health, credentials, rate-limit and cache-expiry checks separate from bulk imports. A failed lookup stays unavailable. These calls do not start NGO grant matching. [External lookups](../queries/_risk_external.py) and [federal lobbying query](../queries/federal_lobbying.py) |
| Derived grant work, applied decisions, risk network, XML inventory and app statistics | Each has its own local tables, source stamps, build metadata or manifests. The risk network tracks the main database identity and revision. | Refresh downstream artifacts from the same validated release. Check network coverage before advancing its source stamp. [Risk network](risk-network.md) and [XML inventory](database-build.md) |

## Grant matching on a staged release

1. Prepare one consistent staged main database from the published version, then append validated local XML to that stage. Keep the published main/work pair accessible. A fresh staging work filename is sufficient. Use a SQLite-consistent checkpoint or backup when preparing the main stage. Reserve room for this **one** stage, temporary indexes, journals and the free-space floor before creating it.
2. The first certified run uses `--bootstrap`. This performs a full deterministic resolver pass and full fast/balanced candidate generation with repeatable ordering for tied lookups. Earlier runs recorded counts and signature coverage but did not bind the exact identity/token snapshot, tied rankings and candidate evidence to that release. The published version continues serving queries during bootstrap.
3. Subsequent runs compare ordered streams of previous and current resolver inputs. New grants are matched. A changed or removed return contributes its old and new EIN, name, DBA and address lookup keys. Previously successful and unsuccessful matches whose lookup keys intersect are revisited. Raw-grant edits, deletes and changed canonical filing information are also detected. The remaining resolved rows keep their original processing timestamps. BMF changes alone require zero first-pass scoring.
4. Rebuild enhanced identities and grant-recipient signatures on the stage. Compare actual identity profiles and token geography, including deletions, to the certified prior work database. Reuse unaffected fast positives, balanced positives and proven misses. Re-score new signatures and any signature that could gain or lose a candidate through an exact or geographical token lookup. Map copied candidates to current identity IDs through stable identity keys and preserve rank, scores, reasons and evidence. Changed scoring settings or an incomplete prior run prevent reuse.
5. Revalidate historical non-rule decisions before running the reported-EIN, unidentifiable-recipient and candidate rules. The staged migration accepts an empty target decision layer or verifies that its rows exactly match the read-only source before replacing the staged copies. A current independent edit stops the migration. Eligible reviews retain their original input/output, model, options, prompt hash, timestamp and acceptance history. The staged policy also compares the evidence presented to the reviewer. Grant count, aggregate dollars and frequencies of otherwise identical first-pass statuses/methods can change. A changed ranked candidate, EIN, identity evidence, warning or missing review context sends the complete former decision to `held-reviews.jsonl`. The CSV accounts for every prior non-rule decision. The source release retains every original decision. Rule decisions are regenerated using current evidence.
6. Apply the deterministic results and compare locally saved batch outputs against the current queue. `archive-reconciliation.csv` records each archived signature, its current disposition, output variants and original file and line. Set `--archive-root` to the decision directory or its parent containing `ai_decisions_*` folders. The default is `imports`. Supply the prior **applied** migration CSV with `--prior-review-audit`. The migration can restore a preserved adjudication when the original candidates and full review evidence return. An archived batch output by itself requires original-packet reconciliation. A previously quarantined case with materially changed candidates can enter the optional fresh-AI queue.
7. With `--ai`, export eligible undecided groups, send them to the chosen provider and validate all results. Review mode stops at the audit. Apply mode imports the decisions, reconciles accepted matches and rechecks documentary evidence. On an incremental update, a group enters the queue if it is new, a prior decision has reopened, its member grants have changed, or its packet evidence or ranked candidates have changed. The comparison uses the preceding main and grant-work databases. Regenerated timestamps and identity row numbers do not trigger a review. The first certified build considers the whole eligible queue when AI is enabled.

   `--ai-min-total-amount` is inclusive and uses all grants grouped under the recipient signature. For example, two grants of $60,000 and $45,000 cross a $100,000 threshold together. To catch up after leaving AI off or lowering the threshold, use `--ai --ai-include-backlog` with the desired minimum. Archive holds, existing decisions and deterministic shortcuts still apply. An empty queue skips the worker. A model failure leaves the packet open for retry. Late results must match the SHA-256 of the entire current input, including amounts and ranked candidates.
8. Review the retained/held decisions and grant statistics. The runner checks both SQLite files, the candidate run ledger, exact counts, signature-to-grant coverage, adjudicated decision references and the final query view. `run-state.json` records inputs, settings, timing and completion. `matching.log` reports the counts re-scored and reused. Publication is a separate operation.

The read-only preview accepts `--xml-dir` repeatedly and/or `--bmf-before` and `--bmf-after`. It handles a BMF-only check, skips unchanged regions by hash and reports historical work that may be affected. XML estimates assume an append. The local XML inventory's conflict review handles changed bytes under an existing object ID.

The preview also checks historical filings with verified legal or DBA names against the prior first-pass policy and stored candidate identities. It includes both the old and corrected name lookups. The `historical_filed_name_changes` counts drop independently as each matching pass adopts the filed names.

When the proposed filings have already been extracted into a separate database, pass `--staged-filings-db` with that file. The preview reads its grant counts and filed legal names and DBAs directly. It skips object IDs already installed, including historical filename variants. An extract with duplicate object IDs or grants missing their parent filing requires review. The original local XML path remains available for extracts that predate filed-name provenance.

```powershell
python plan_grant_update.py --db $publishedMain --work-db $publishedWork --xml-dir $newXml
python plan_grant_update.py --db $publishedMain --work-db $publishedWork --staged-filings-db $extractedFilings --bmf-before $oldBmf --bmf-after $newBmf
python plan_grant_update.py --db $publishedMain --work-db $publishedWork --bmf-before $oldBmf --bmf-after $newBmf
python audit_grant_review_archive.py --db $publishedMain --work-db $publishedWork --archive-root imports --prior-review-audit $previousMigrationCsv

$grantStage = @('--prior-db', $publishedMain, '--prior-work-db', $publishedWork,
               '--db', $stagedMain, '--work-db', $stagedWork, '--bmf-dir', $newBmf,
               '--run-dir', $newRunDirectory, '--prior-review-audit', $previousMigrationCsv)
python stage_grant_update.py @grantStage
```

The last command prints the plan. Add `--execute --bootstrap` to build the first certified stage, or `--execute` for later staged updates. AI defaults off. Add `--ai --ai-min-total-amount 100000` for the example threshold. Supply `--model` and `--ollama-url` for the grant worker, or use `IRS_GRANT_AI_MODEL` and `IRS_GRANT_AI_OLLAMA_URL`. Use `--omit-system-message` for a grant Modelfile that embeds the system prompt. Keep the same frozen inputs and run directory for `--resume`. If a review migration reports that its database transaction committed before its reports were published, recover the named audit artifacts before resuming. [Decision migration recovery](grant-matching.md)

### Optional grant adjudication

AI remains off unless `--ai` or monthly `ai_enabled: true` is explicit. The local provider is Ollama. Existing Ollama commands, including the custom grant model, remain supported. With AI enabled, Ollama defaults to apply mode and Codex defaults to review mode. Choose the mode explicitly for repeatable deployments. No failure switches providers.

For an isolated Codex review, append these flags to the staging command. The amounts and concurrency are examples.

```text
--ai --ai-provider codex --ai-mode review --ai-min-total-amount 100000
--ai-groups-per-request 5 --ai-workers 2 --ai-credit-budget 25
--ai-reasoning-effort low
```

The corresponding monthly configuration fragment keeps AI **disabled**.

```json
{
  "ai_enabled": false,
  "ai_provider": "codex",
  "ai_mode": "review",
  "ai_min_total_amount": 100000,
  "ai_groups_per_request": 5,
  "ai_workers": 2,
  "ai_reasoning_effort": "low",
  "ai_credit_budget": 25
}
```

Use the native Codex CLI with a ChatGPT sign-in on a trusted local machine. Only the Codex option sends grant evidence to OpenAI. It requires a positive estimated credit budget. It pins GPT-6 Luna at standard speed, excludes API credentials, disables shell, plugins, apps, web search and memories, and runs ephemeral read-only sessions from temporary folders. The CLI receives recipient evidence and candidate fields. Database paths, answer keys and prior adjudication results stay local. Check the account's data settings before using this provider.

The worker defaults to low reasoning. Choose `low`, `medium` or `high` with the staging option above or standalone `--reasoning-effort`. Higher effort increases the credit reservation and can increase latency. Use a separate output directory for each effort. The manifest preserves that setting and prevents mixing outputs on resume.

Each export file contains up to 250 packets. Codex sends 1–20 groups per request with 1–8 simultaneous processes. These are local operating limits. Each case has distinct candidate IDs. Reordered, missing, foreign or repeated IDs stop validation. The CLI uses ordinary Codex billing. The OpenAI Batch API discount does not apply.

`decisions/codex-usage.sqlite` records each request's prompt hash, reported tokens, elapsed time, group count and estimated credits. Each dispatch reserves estimated usage, including pending requests. A timeout without usage retains the reservation. A response can exceed its reservation, so this setting cannot guarantee an exact billing cap. Check the [credit rates](https://learn.chatgpt.com/docs/pricing?codex-pricing-plans=individual#token-rates) before a large new run. The worker rejects API-key fallback. A failed batch can be resumed with the same settings. Keep the decisions, usage ledger and manifest together. Resume checks the original file hashes, including groups waiting to be sent. A missing ledger stops the job. A standalone worker can be rerun with an explicitly increased budget. The monthly job checks its saved configuration on resume.

Review mode generates `review-audits` against read-only databases. It never imports or applies model decisions. Application requires `--ai-mode apply` or the monthly equivalent. Before import the staging job checks coverage and input hashes. A new selection must have an explicit candidate ID, or keep a listed, usable reported EIN. Automatic acceptance requires at least 0.90 confidence, no human review flag, strong name and ZIP evidence, and either an exact address or a matching reported EIN. A competing supported EIN, a BMF sort name, a conflicting filing or a documented exclusion holds the selection for review. Existing reviewed decisions retain their previous acceptance state when the historical evidence checks still pass. This does not change deterministic matching rules or the Ask Database provider.

To compare AI workloads before enabling the worker, run the batch exporter in estimate mode against a verified staging pair. It prints the eligible recipient groups, represented grant rows and dollars at each inclusive cutoff. Supply the archive reconciliation from the same run so held historical decisions stay out of the queue.

```powershell
python grant_ai_assist_v1.py export-adjudication-batches --db $stagedMain --work-db $stagedWork `
  --review-holds-csv "$runDirectory/archive-reconciliation.csv" --changed-since $priorMain $priorWork `
  --estimate-thresholds 0 100000 1000000
```

Omit `--changed-since` to estimate the entire eligible backlog. Either estimate reads the databases without exporting packets or contacting Ollama.

The staged runner defaults to a 200 GiB free-space reserve, estimates workspace growth before execution, and checks available space while subprocesses run with an additional 5 GiB buffer. The resolver and candidate verification read the complete key streams. Identities and signature aggregates still use bulk builds.

The first release builds the applied grant table in full. Later releases reconcile the existing staged table against the current accepted decisions and grant mappings in one transaction. New links are inserted, changed links are replaced and revoked or removed links are deleted. Unaffected grants retain their application timestamps. Before committing, the runner checks the complete row count and every grant ID, signature, selected EIN, recipient name, confidence, decision and model. The same reconciliation runs after optional AI adjudication.

A reviewed case with a previously verified original grant can survive a change in the example shown in the current packet. Its receipt binds the original decision, the filed grant and its signature, the verified candidate and first-pass evidence, and any independently corroborating records. The staged migration checks those records again. A missing or amended example or a material change to the evidence returns the decision to review. Filed payee conflicts can also exclude a specific EIN for a particular recipient signature. The updater archives any superseded selection and checks both the applied result and the first-pass fallback before certifying the release.

The staged database also retains a complete copy of each quarantined original adjudication in `grant_review_quarantined_original`, keyed by its signature and decision hash. The original prompt, candidate evidence, output, model and timestamps remain available across subsequent releases. The migration CSV and quarantine JSONL explain each run's outcome. A wrong or unsupported first-pass EIN is archived before withdrawal. A later release that lifts that exclusion rechecks the affected grants.

If a ranked candidate set changes and later returns, the updater can revalidate an eligible archived adjudication without calling a model. Both the candidate fingerprint and the complete original review evidence must agree, including the donor, purpose, recipient, first-pass evidence and candidate details. The ordinary decision validator then checks the original output. A newer decision, competing original, explicit evidence hold or separate filed-source receipt keeps the case outside this replay path. Selections relying on a legacy filing's second name line require independent evidence. The migration report identifies restored archive rows with `decision_origin=archived_original`.

For newly imported XML, both grant matchers read the two lines of the filer's legal name together. A separate alias requires a DBA filing field or an explicit DBA label in the filed name. Older rows keep their recorded names until their XML establishes the distinction. The first incremental update from a legacy checkpoint compares the names that actually produced the old matches with the newly verified names. Changes to either name bring affected historical grants back into matching.

The staging runner reads a filer's own DBA from the header and the face of the return. It records the source XML SHA-256 and any explicit federal 501(c) subsection. It leaves missing and conflicting designations unknown. With `IRS_XML_ROOT` or `--filed-review-xml-root`, the runner reads retained returns for previously competing EINs before matching. It reuses filings already certified in the staging release. The step logs the numbers of original returns verified, previously verified and missing. The read uses local files.

The first update from either older resolver policy revisits known two-EIN conflicts once. A small table retains the reported identity, full address, competing EIN and an example grant and filing. A grant with the same reported details can use those leads on a later update. The grant maker's description, year, and the competing organizations' own names, location and tax class determine the outcome separately for each payment. For example, two grants to a shared address can support a charity and an affiliated advocacy organization when the grant maker specifies different tax classes. The resolver holds competing identities when its evidence is insufficient, including self-payments, fiscal sponsorships and competing claimants at the same address. Generic candidate rules cannot publish a weak selection for a held grant. The grant update's ordinary matching and review thresholds still apply to other work.

The matcher can also use a grant maker's own Schedule A or R when the schedule names both competing organizations separately. The paid-grant name must identify exactly one of them, and both identities need corroboration from their own dated returns. Historical declarations are checked against the retained original XML and the grant rows actually installed for that filing. The source digest and named disclosures form part of the release certificate.

Imports and donor verification share a paid-grant extractor that reads each payment's XML fields in one pass. It preserves the filed order of repeated fields, duplicate payments, missing and zero amounts, and the source element for a named person or unidentified payee.

The source checks distinguish changes in legal names and addresses, which can affect any grant using those lookup keys, from changes in tax class used for disputed or previously unresolved reported EINs. A dated trustee name, explicit DBA, or qualifying foundation short name can confirm an otherwise unresolved recorded EIN when the filing supports the address. A release verifies the previous certificates, source inputs and affected grant mapping. The impact preview reports the one-time policy cohort separately. Reading previously unparsed original returns can expose more name or DBA changes, so the final number rescored comes from the stage run.

When a newly imported paid-grant group supplies a person-name field, the raw grant retains the filed label, its XML tag, the group type and its ordinal within the filing. A paid group with neither a reported EIN nor a business name receives a grant-specific organization-matching hold. This includes unnamed paid groups. Its amount and purpose stay available, and the person label stays separate from the business name. A shared address cannot assign an organization EIN to that grant. The enhanced matcher also leaves it out of the AI queue. A different grant at the same address can still qualify. Older records acquire this protection when their filed payee evidence is populated. The incremental checkpoint detects additions, changes and removal of that evidence.

### Review recipient EIN changes before publication

After matching finishes, compare the completed stage to the prior published grant database. This read-only audit lists grants in groups with an archived review where the grantor's reported EIN still agrees with the formerly applied non-rule decision and staging assigns a different EIN. The CSV includes both organizations, the grant amount, filing ID and matching method. The command also reports the grant count, distinct recipient groups and total dollars.

~~~text
python audit_grant_recipient_conflicts.py --db STAGED_MAIN.db --prior-db PRIOR_MAIN.db --csv recipient-ein-conflicts.csv
~~~

Review grants in descending dollar order against the original paid-grant entries, recipient filings, explicit DBAs, and separate grantor disclosures. The audit includes unresolved or stale documentary decisions, even when the effective EIN is blank. It excludes confirmed corrections, including documented corrections to the reported EIN. Unreviewed blank recipients and newly filed grants fall outside this comparison.

Grant-specific documentary reviews can be supplied to `stage_grant_update.py` with `--filed-recipient-reviews REVIEWS.jsonl --filed-review-xml-root XML_DIRECTORY`. To apply a reviewed file to an existing staging pair, use its `review-filed-recipients` subcommand with the same two options, the staged and prior main/work paths, and `--execute`. Set `IRS_XML_ROOT` or pass the XML directory on future runs so the updater can recheck source material. Each record binds the grant ID, raw grant hash, XML ordinal and hash, archived original decision digest, competing EINs, documentary witnesses, and the conclusion. Supported matches appear under `filed_recipient_confirmed`. An unresolved review clears the effective EIN for that grant. Later changes to its original source, organization identities, candidates, exclusions or underlying outcome trigger `filed_recipient_needs_review`. Prior model decisions and signature exclusions retain their own histories. Documentary reviews run with AI disabled and remain effective across subsequent AI-enabled updates when their evidence still agrees.

On an AI-enabled run, documentary reviews are checked before creating model packets. Groups with a current, confirmed result for every member are skipped. A group with an unresolved or uncovered grant remains eligible under the configured threshold and archive rules. After model application the stage checks documentary bindings again. A resolver-method change can keep a previously verified review when both releases have identical original evidence, party identities, candidate rankings and exclusions and the new underlying results are consistent with that review.

A previously confirmed grant can also carry forward after an identity or ranking changes. The updater reopens the donor's original payment and supporting filings. It requires a fresh deterministic comparison of the disputed EINs, a recipient return filed for the grant year or the previous five tax years, and a payment to that EIN in a separate donor's return. The selected EIN must still rank first. A newly unreviewed rival, changed canonical witness, exclusion, or relevant identity for another candidate returns the grant to review. A documented grant-specific exception to a shared exclusion requires the exact first-pass result withdrawn during this update. The updater saves the original review hash, old and new evidence hashes, and supporting filing references in `grant_recipient_filed_reconfirmation`. Other grants sharing the same recipient description retain their own outcomes.

The stage also tracks additional EINs cited in the documentary review and other filers claiming the same exact name, street and ZIP. An affecting third-party filing or BMF identity change sends that grant back for review. When a new payment first exposes competing EINs, the resolver can read their retained returns and the donor's disclosures during the same update. It records the disagreement and recalculates the affected grants before optional AI adjudication. When local XML is unavailable, the updater still preserves a competing identity and its original payment details. An absent filer in the next release keeps a documented disagreement open until other evidence settles it.

During an incremental update, the first-pass resolver compares the complete prior and staged grant inputs once. If a retained filing reveals another recipient, it follows the affected EINs, filed names, addresses and donor disclosures within the same transaction. It builds a temporary in-memory index of grant ranges only when an organization profile changes. The log gives the number of grants examined in each additional round and the number whose stored match changed. A failed source check rolls back the provisional matches and evidence together. The resolver writes its final certificate after all rounds finish.

An entry such as “See Attached” points to another part of the filing. “Various needy patients” describes a group of beneficiaries. The updater records these labels and shows the payment and amount with an empty organization EIN unless a usable, separately reported recipient EIN agrees with the match or a grant-specific documentary review identifies the payee. The original filing and earlier adjudications keep their evidence. The first-pass and candidate indexes also skip attachment references entered as a DBA. On the next incremental upgrade, the resolver revisits affected labels, filer EINs and addresses. A completed staging pair can first apply the visibility correction with `stage_grant_update.py refresh-recipient-references`, the staged and prior database paths, and `--execute`.

If available space reaches the reserve buffer, the staging runner stops the active step and its nested workers before returning the disk error.

For a shorter grant label, the resolver can verify the principal name in an explicit DBA or former-name annotation on the recipient's own dated return. It checks the filed address and retains suite numbers. A matching grant-maker disclosure can distinguish affiliates at one office or confirm a named campus building. Conflicting EINs in the disclosures and co-located claimants using the same payee name keep the grant open.

For disputed payments, a donor's separate filing schedule can confirm a university's parent EIN when the grant specifies a school and the competing trust files under a different tax class. A university foundation's explicit payment for the university can match its statutory trustees at the same numbered campus street when the competitor files under another name at other premises. A correction to a reported EIN can also use the donor's explicit identification of that EIN under a different legal name, together with the actual payee's own filed name and payment address.

### Backfill older grant records

Historical grants can acquire the same payee protection from retained XML before matching. Supply `--payee-evidence` and `--payee-xml-root` to the staging runner. It verifies the reviewed source rows and fills the missing raw fields in one transaction before the first-pass resolver runs. The file remains local. The evidence database hash is part of the resumable run's input record.

The evidence database has a `files` table keyed by `filing_id`, with `xml_relative` and `sha256`. Its `evidence` table is keyed by `grant_id` and includes `filing_id`, `xml_ordinal`, `raw_sha256`, `group_name`, `source_field`, `filed_label`, `assessment` and `other_fields`. The ordinal starts at one among all paid groups in that filing. Approved assessments are `filed_person_field_only` and `no_filed_identity_field`, with empty `other_fields`. The verifier checks the filed bytes, group type, label and source ordinal against the original grant, including amount, purpose and recipient address. A conflict rolls back the staging step. A read-only check can be run separately.

```powershell
python backfill_grant_payees.py --db $stagedMain --prior-db $publishedMain --evidence-db $payeeEvidence --xml-root $existingIrsFiles
```

## Check the annual IRS index

`check_irs_filing_index.py` compares an existing annual CSV or a changed provider index with the selected release, the XML inventory and an optional scan of extracted filenames. The check reads the source databases in read-only mode. It records the result in a separate discovery ledger.

```powershell
python check_irs_filing_index.py --year 2026 --index $localAnnualIndex --check-remote `
  --db $publishedMain --inventory-db $xmlInventory --xml-root $extractedRoot --ledger $discoveryLedger
```

For an offline check, omit `--check-remote`. The provider check requests metadata for the annual CSV. It reuses a previously verified index when the provider validators agree. If the local index has the advertised size and its relationship to the provider revision is unknown, the check compares the local file and reports that uncertainty. A demonstrably different provider index can be read directly into the ledger. Filing archives and individual XML payloads are outside this operation.

The ledger records check attempts and failures, the full index SHA-256, its first verified time, provider validators, object IDs, batch membership and corrections between successive observations. Coverage distinguishes loaded filings, loaded metadata conflicts, files found on disk, historical inventory records, unlocated objects and forms outside the loader's scope. The initial observation establishes a comparison point. Previously loaded object IDs still count when a ZIP was discarded or an index batch label differs from the extraction directory. Investigate a changed or removed member before altering an existing filing. The report's `archive_downloads` and `index_transfer_bytes` show what the check transferred.

When a grant's filed tax class, donor schedule or independently identified counterparty corrects the donor-supplied EIN, a generic reported-EIN lookup cannot override that correction. This applies to each payment separately even when several payments share a signature. Full and incremental decision application enforce the same precedence. On a completed staging pair, `refresh-recipient-references` removes superseded derived links while retaining the original decision packets.

## Stage new IRS monthly batches

The monthly batch checker compares the actual ZIP directory with the annual index and rechecks the published returns, XML inventory and local filenames. Supply roots covering the existing extracted XML and archive collections. A fully covered batch requires zero archive requests. For a new batch the checker can inspect the ZIP central directory using bounded HTTP range requests. An unexpected member or unmapped batch label goes to review.

```powershell
python stage_irs_filing_batches.py --ledger $discoveryLedger --db $publishedMain --inventory-db $xmlInventory `
  --xml-root $existingIrsFiles --archive-dir $oldZipDirectory --staging-root $newFilingDirectory `
  --batch 2026_TEOS_XML_07A
```

Add `--execute` to extract staged XML and run the existing loader preflight on each file. Repeat `--batch` for multiple releases. An existing local ZIP takes precedence. A network transfer requires a completely unlocated batch with verified membership. A partially obtained batch with a discarded ZIP stays in the discovery report for individual recovery. Interrupted transfers resume against the recorded IRS revision. The run keeps its own complete temporary ZIP until extraction and verification finish, then discards it.

Each batch receipt in `.acquisition` records the source, archive checksum, member CRCs, XML hashes, original filenames and per-filing preflight results. Inspect `review` rows and the recorded caveats before selecting XML for an append. A repeat run validates the saved files. When the extractor changes, it reruns preflight from local XML and records the new verification time. The old results stay available while the new checks run. After verification, `preflight_versions` retains the earlier dispositions and warnings. The acquisition date stays tied to the original download. The prepared inputs can then feed the grant impact preview and the staged append as a separate release.

## Check the reference datasets

Run discovery against the installed sidecars and the local source directories used to build them.

```powershell
python check_reference_updates.py --db-dir $installedDatabaseDirectory --screening-cache $screeningCache `
  --bmf-dir $installedBmf --olms-zips $localDolArchives --report-dir $sourceChecks
```

The dated report records the provider, the installed evidence, the comparison result and the bytes read for each asset. Use `--screening-db`, `--fac-db` and `--olms-db` for sidecars in other locations. The checker validates a BMF group manifest when present and uses the versioned screening-cache manifest and the installed component's checksum for conditional requests. It checks the seven current FAC inputs and compares the published historical checksum with the verified import receipt. A `--fac-revision` report can supply provider validators tied to the imported file hashes.

For DOL, discovery checks the public annual-download form, including newly listed years and years missing from the catalog. It compares the data and schema member hashes in local ZIPs with the installed import. After archive disposal, `--olms-receipts` can identify the saved per-year acquisition reports. Each report supplies the year, DOL URL, ZIP size and SHA-256, and the member-to-SHA-256 mapping. The installed year must match the member receipts before its archive metadata is used.

A different byte length or a different verified prefix establishes an asset change. A complete checksum or a provider validation tied to the installed receipt can establish equivalence. A matching prefix on a large file leaves the comparison open. A provider error or missing sidecar is recorded in the report so the other checks can finish. After obtaining a changed DOL ZIP, compare the individual data and metadata hashes with the imported year before deciding which tables need revisiting.

If an OLMS bulk payer row has an ambiguous address delimiter, the original filed LM-2 Schedule 14 can resolve it. Pass the saved `--payer-address-reviews` manifest to the OLMS importer on subsequent releases. It rechecks the original row, report, receipt totals and filing identity before including the payer. [OLMS filed repair evidence](olms.md#parsing-repairs-and-quarantine)

## Scheduling and publication

Run the same discovery command interactively or from Windows Task Scheduler. Supply the existing IRS ledger and include each retained or staged XML tree. The command opens the installed data for reading. It writes the annual-index ledger and a small history database.

```powershell
python check_source_updates.py --state-dir $sourceChecks --irs-ledger $discoveryLedger `
  --db $publishedMain --inventory-db $xmlInventory --xml-root $existingIrsFiles --xml-root $newFilingDirectory `
  --db-dir $installedDatabaseDirectory --screening-cache $screeningCache --bmf-dir $installedBmf `
  --olms-zips $localDolArchives
```

The default checks the current and preceding IRS index years. Set `--since-year` to the earliest year to keep watching for revisions. Reference sources accept the same sidecar and acquisition-receipt overrides as the individual checker. A shared state directory permits one active discovery run. Completed source observations survive a later provider failure or an interrupted run.

For standalone discovery, a monthly trigger can invoke the same command. When using the monthly staging job described below, its discovery step already covers these sources. Use the full virtual-environment Python path as the program, the absolute script path as the first argument and a quoted `"@C:\path to\discovery.args"` as the second. Put one option or value per line in the arguments file and use absolute paths. Enable “Run task as soon as possible after a scheduled start is missed” and “Do not start a new instance.” Task Scheduler receives exit code 2 if a provider was unavailable and code 0 after a completed check, including one that found pending changes or evidence requiring review.

`source-checks.sqlite` records each run and each provider's check time, status and original observations. The FAC observation includes its current downloads and its historical archive. The screening observation includes the individual IRS, OFAC and HHS files. Each asset retains its own dataset name, status and source evidence. This read-only query retrieves each monitored source's latest observation.

```sql
SELECT o.source, o.checked_at, o.status, o.details_json
FROM observations o
WHERE o.run_id = (SELECT max(i.run_id) FROM observations i WHERE i.source = o.source)
ORDER BY o.source;
```

The IRS annual index has a discovery ledger and each acquired XML batch has a member receipt. The other bulk sources have discovery reports and importer-specific receipts. The monthly staging job binds six database files and verification receipts in a release manifest. Reviewed releases also bind the payment index and base graph. Publication remains an operator decision. An extracted batch receipt can establish coverage after deliberate archive disposal. Backfill existing holdings from the XML tree, inventory and database before enabling acquisition.

At each check, compare provider metadata with the ledger, stage only changed assets, validate schemas and member counts, and review unexplained corrections, large deletions and conflicting identities. Rebuild only dependent products. Retain the last published version and separate failure state if a provider, extraction or verification fails. Publish a verified main/work pair together, refresh dependent caches and the risk network for that revision, smoke-test representative web queries, and retain the prior version for the rollback window. Track changed rows, represented dollars, held reviews, remaining AI workload, elapsed time and peak disk use in the release report.

FAC can publish another snapshot during a long import. Record that revision separately from the one being verified. A local rehearsal reconstructed two revised CSVs by combining the cached prefixes with small HTTP byte ranges requested with `If-Match`. It checked the multipart ETag across each complete reconstructed file, using the part size already verified against the original download, and recorded a new SHA-256. Use this approach only when the provider returns the requested range and the complete reconstruction matches the pinned validator. The ordinary discovery command records pending revisions.

### Package and verify a future runtime

Keep the installed monthly runtime, interpreter, settings, task definition and schedule unchanged when updating the web console. Older frozen code can continue its own disposable account checks. Do not replace individual modules inside it, point its imports at the web checkout, or share a virtual environment with the new web service.

1. For a separately approved upgrade, record the existing task XML, current code revision, Python path, working directory, configuration and staging head privately. Retain the entire previous runtime for rollback. Build from a reviewed commit in a fresh directory. For example, set `$revision` to its full commit ID and `$archive` to a new private ZIP path.

   ```powershell
   git ls-tree -r --name-only $revision
   git archive --format=zip --output=$archive $revision
   Get-FileHash -Algorithm SHA256 -LiteralPath $archive
   ```

2. Inspect the file list before packaging. Include the full `access/` package, `research_access.py`, `navigation.py`, `app.py`, `release_bundle.py`, monthly scripts, query plugins, templates, static assets, schemas and reviewed configuration examples from the same commit. Keep live settings, credentials, migration reports, data files, caches and decisions outside the archive. Extract into an empty directory and install `requirements.txt` in a new virtual environment. Use the [protected installation instructions](accounts.md) for the separate web environment.
3. Run the following in the extracted runtime with its own Python. Use a private test configuration with separate scratch and state directories, verified staged paths, a known witness grant and fresh report destinations. Keep the real staging head and scheduled task untouched.

   ```powershell
   python -B monthly_update.py --config $testConfig --self-test
   python -B release_bundle.py $candidate --full --app-probe --grant $witness --report $probe
   python -B release_bundle.py $candidate --rehearse-from $prior --grant $witness --report $rehearsal
   ```

4. Check exit codes, the dated `self-test.json`, manifest IDs, witness grants, CSV digests, dashboard counts, graph edges and `rollback_equal`. The self-test checks the sealed base, required paths and IRS network access. The app checks use fresh processes with the web mode and service credentials excluded. Each verifies that unconfigured web access stays closed, then exercises an isolated Flask User with real CSRF tokens. The mounted module link and form must work. Each grant search must redirect once with HTTP 303, show the witness on a GET and match the expected CSV. Bad tokens, imports, directory browsing and plugin refresh must fail. This requires no UserMgr client, SSO session or production account. Verify real proxy authentication and revalidation separately before any protected web cutover.
5. Only switch the scheduled task after the new runtime passes these checks under the intended account and the change is approved. Confirm the next run, interpreter, arguments and working directory. If verification fails, retain or restore the prior task and complete runtime. Preserve newer receipts, staged files and reviewed work for reconciliation.

### Monthly staging job

Run `monthly_update.py --config <absolute-settings.json>` from the release runtime. Each local calendar month has one attempt, a source observation, a run receipt and a log under `state_dir`. A second successful invocation in the same month reuses that result. After correcting an interrupted run, use `--resume` and, for an earlier attempt, `--month YYYY-MM`. A lock prevents overlapping builds. Before acquiring bulk files, the job estimates the required space using the affected databases in the previous release and credits existing private outputs on resume. A shortfall above the configured reserve and 2 GiB buffer records `paused_for_space`, the byte estimate and exit code 3. Free space on the staging drive and resume the same month to reuse its observations. The runtime guard also watches temporary work and growth during a build. Retain the verified release directories, extracted sources and the prior review CSV through the rollback period.

Set `initial_manifest` to a sealed staging release. Its inputs identify the four-region BMF, FAC current revision and historical ZIP, grouped screening cache, OLMS source and receipt directories, reviewed payer evidence, override files, grant archive and previous grant review CSV. Set `state_dir`, `xml_roots`, `acquisition_root`, `archive_dir`, `irs_ledger`, `inventory_db`, `since_year`, `olms_zips`, `bmf_cache`, `workers`, `witness_grants`, `min_free_gib`, `ai_enabled` and `ai_min_total_amount` in the settings. Use absolute paths. An optional `build_root` moves new release databases and SQLite scratch to another volume while the control ledger and logs stay under `state_dir`. Each affected volume is checked against the reserve. A `historical_index_baseline` can identify retained older index CSVs, their SHA-256 values, and the provider headers observed at installation. The scheduler verifies the local files, watches the prior years with HEAD requests, and compares their membership when a different provider file is established. A same-length file with an ambiguous validator change stays under review. The monthly runner accepts an explicit reserve of at least 50 GiB and adds a 2 GiB buffer. Existing settings continue to apply. Reviewed updates require AI off. With AI enabled, the inclusive dollar threshold applies to changed recipient groups.

For an IRS or BMF change, the runner prepares one private main database, stages grant matching against its prior work database, and verifies the incremental graph. IRS filing changes also refresh DOL-to-IRS matches. Reference-only changes reuse the certified grant and graph files. Unavailable families and ambiguous source observations appear in the run receipt. An index correction keeps its review ID across months. After reconciling the original source and release, record the reviewed ID under `resolved_xml_holds`. File and provider errors leave the last verified staging head in place.

A candidate must pass the app's HTML, CSV, statistics, grant, graph and reference lookups and a prior → candidate → prior rehearsal before it becomes the next staging base. `staging-head.json` points only to that base. For a cutover, verify the candidate and rollback manifests and print the complete set of app settings with `python release_bundle.py <manifest> --full --show-settings`. For moves, follow the [data migration guide](migrating-data.md), including physical binding verification for reviewed releases. Run a destination smoke check with `--app-probe --grant <witness-id> --report <destination-check.json>` before activating the service. Apply all six or eight settings together at the approved cutover, restart the web workers and run the normal queries. The rollback manifest supplies the preceding set.

Keep the verified source files available to original-filing lookups. Set the app's `IRS_XML_ACQUISITION_ROOT` to the absolute monthly `acquisition_root`, including its `.acquisition` receipts. When the historical XML inventory has no entry for an object, filing downloads and governance checks verify its completed acquisition, filing ID, EIN, form type, byte length and SHA-256. Existing inventory and quarantine decisions take precedence.

The Windows task runs once a month on the **23rd at 4 a.m. Pacific**, with catch-up after a missed start. Nine of the ten January–October 2026 XML batch labels had official archive modification dates on the third Wednesday of their posting month. The February posting fell on Thursday the 19th. The 23rd leaves time for that observed pattern and schedule changes. The publisher can post later. [IRS annual indexes and monthly XML archives](https://www.irs.gov/charities-non-profits/form-990-series-downloads)

For a new installation or approved task replacement, run `register_monthly_update.ps1 -Python <venv-python> -Runner <release-runtime/monthly_update.py> -Config <settings.json>` as the intended Windows account. The script uses one calendar trigger and least privilege. **Registration replaces an existing monthly task, including when using `-TestAction`.** Use the direct self-test above for isolated rehearsals. On a new installation, pass `-TestAction`, manually start that same task, verify its dated `self-test.json` and exit code, then re-register without the test switch. On Windows accounts restricted to an interactive token, use `-Interactive`. The task then requires a signed-in user.

The OLMS annual download can return a ZIP without an ETag or modification date and can ignore a byte-range request. A matching prefix and length leave the release inconclusive. When a package does change, compare its member hashes and records. When only the filing member differs, the staging job compares complete parsed records and their multiplicities, including embedded line breaks. For an order-only revision, it keeps the original source row numbers and stores the observed member digest in `equivalent_provider_members` alongside the archive digest. Changed records, schemas or counts still trigger a new import.
