# Blind review of grant recipients

These modules run a local staging experiment. Nothing registers a scheduled job, modifies an application database, imports a decision or releases an assignment. Keep inputs, source maps, proofs, model receipts and answer keys in private, ignored staging directories. Use a separate directory for each immutable cohort and each provider.

## Prepare the comparison

1. Open a matched pair of main and grant work databases with `release_bundle.ro` and set both row factories to `sqlite3.Row`. Open a completed [grant evidence run](deterministic-grant-evidence.md) the same way. Check its release stamps with `grant_pilot_packets.check_release` before collecting.
2. Prepare an ordered sequence of dictionaries. Each has an `ids` list with one or more grant IDs. For archived unreported groups an optional `signature` requires every member. To blind an explicit report, omit the signature. An optional `withhold` list excludes other payment examples used to establish the reference, including their donors and filings. Keep recipient EINs and expected outcomes in a separate file unavailable to the providers.
3. Call `stage_grant_pilot.build(evidence, main, work, specs)`. This reads a narrow target projection without the reported or resolved EIN. For masked grants the candidate search starts from the name and address with a blank EIN. Archived candidate rows may be reused only for signatures without a reported EIN. The search adds geographic fallback, chartered names, overflow and independent donor leads. There is no first-page cutoff on the final model input. Individual search queries have bounded retrieval limits. The underlying identity directory can be incomplete.
4. Call `stage_grant_pilot.seal(folder, xml_root, evidence, main, work, audit)` with the resulting audit. It requires a new directory. The original XML headers establish legal name continuations, explicit DBA fields and both address lines. A header check alone cannot verify a payment in the body. Bind each reference case separately to its source filing and paid group. Inspect repeated or amended filings before counting dollars.
5. Review `preflight.json` and the sealed checks. Compare candidate count, order, case identity and serialized fields for all providers. Empty lists do not go to a model. Evaluate them as retrieval failures. Do not substitute a simpler case when a difficult one lacks a candidate.

## Invoke one provider explicitly

Use `grant_pilot_run.trial(folder, dest, model, workers=..., budget=..., ollama_url=...)` only for an authorized experiment. Models are enumerated in `grant_pilot_transport`. Never include private notes, adjudication history, raw XML, answer keys or secrets in payloads. Cloud inputs contain public organization names, addresses, filing years, candidate EINs and summary counts. Cloud access requires the native CLI with ChatGPT sign-in. Keep the operational Ollama and Codex defaults separate from these trials.

Use one case per local request and a private native Ollama endpoint. The transport checks the loaded context size. If the server is busy, leave unrelated models alone. For cloud requests the default width is five. The runner separates overlapping candidate lists and checks the complete prompt size before submission. Reject unknown or reordered case IDs, missing answers and out-of-list choices. A conservative byte estimate guards against prompt overflow.

The credit budget is a local planning limit using rate assumptions from the original comparison. Confirm the rates before using estimates for planning. It is not a billing limit. Each attempt reserves budget before submission. Measured input includes cached input, which is billed separately in the estimate. Keep unknown attempts reserved. A session interrupted after provider acceptance can be charged even if no usable output arrived. Check the ledger before resuming. Reuse only the same sealed evidence, prompt, provider settings, transport version and budget. The disk check preserves at least 200 GiB plus a working margin.

## Interpret and audit

`review_grant_pilot.review(folder, results)` replays the prompts and validates saved responses, usage and candidate choices. Compare the resulting rows against independently stored references with `review_grant_pilot.compare`. Report selection errors, abstentions, unknown attempts, accuracy conditional on selecting, and missing candidate rates separately. A filed EIN is a reference that can itself be erroneous. Preserve the original score when later evidence calls a label into question.

Three separate outcomes matter.

- The model suggestion measures choices and abstentions before the evidence checks.
- The blind check requires a high-confidence identity selection and independent support without competing owners. Every represented tax year must qualify. It ignores prior adjudications for counterfactual measurement only.
- The operational check protects the source assignment, filed EIN, applied decisions, prior reviews, incomplete signatures and previous adjudications. Its strongest outcome, `verify_originals`, is a request to inspect the supporting documents. It conveys no authority to write an EIN.

Compare model outcomes with the same independent rules run without a model. Repeated legal filings may all describe the wrong organization when two entities share an address. Treat ambiguous affiliations, missing legal identities, contradictory evidence, different units and unresolved name continuations as review cases. Verify any proposed change against the target and supporting original filings, and reconcile affected graph inputs before proposing deployment.
