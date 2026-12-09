# Supervised grant research in staging

These experiments use the review branch and an explicit invocation. They do not start with the app or the monthly updater. Use a fresh output directory under ignored local exports. Keep models, samples, answer keys, copied evidence and receipts there. Never add them to Git. Open source databases with `release_bundle.ro` and bind them with `grant_pilot_packets.check_release`. Check the disk reserve before running. The name index needs a further 3 GiB of headroom above 200 GiB at startup.

## 1. Recover more possible recipients

Build `grant_review_names.build_index(evidence, destination)` once per evidence release. Pass a `NameIndex(evidence, destination)` into `grant_review_stage.enrich` and close the index afterwards. It stores compressed name keys and row pointers. The evidence file stamp must still match. If the evidence changed, create a fresh index. Reusing a pointer against a rebuilt database could refer to a different payment.

To compare an earlier cohort, `grant_history_candidates.refresh` returns a delta keyed by group. Merge the delta with the original audit before assessing coverage. Validate candidate headers again. Changes to the candidate set invalidate prior negative checks on competing identities. An independent donor report can identify a lead that still lacks a legal name. Track that separately from a supported identity.

## 2. Train and evaluate a ranker

Select canonical payments with an actual reported EIN. Reserve samples by grant ID, signature, normalized name and recipient EIN before fitting. Keep the answer key outside every model packet. Generate inputs with `grant_rank_inputs.masked` and pass triples of grant ID, reported EIN and masked record to `grant_rank_training.train`. This excludes invalid or empty lists from fitting, keeps nonempty lists missing the answer as no-link examples and rejects repeated identities. Report empty lists when scoring.

Keep the draw digest, training exclusions, code digests, fit summary and model together. Use `assess_ranks` for a separate diagnostic. Compare the filed EIN at positions one and three with the previous order on the same candidate lists. Measure no-link selections separately. Weights are relative scores within a list. A high score does not independently establish identity. Do not alter the order or reveal scores in a blind comparison.

## 3. Resolve attachment references before assigning identities

Test the whole reported payee for an attachment reference. A real payee with an incidental reference in the purpose must remain eligible. Reconcile the parent to the exact original paid group, including ordinal, donor and period. Check the XML, nearby files and available public return copies. A generic binary attachment description does not prove the referenced list exists in an archive.

Preserve the source file digest, page and row for every item. Reconcile the document, parent, named siblings and return totals with `grant_attachment_review.reconcile`. Check the saved ledger using `verify` and its independently retained digest. Keep duplicate rows and rounding differences visible. Do not treat a matching aggregate as proof of a recipient. A parent breakdown adds zero to the ledger until a separately reviewed replacement is authorized.

## 4. Compare a new instruction set

Use `policy="review-v2"` in `grant_pilot_packets.freeze` or `grant_review_trial.plan` and `execute`. The default remains the original policy. The manifest binds the exact policy text. Unknown versions or a changed prompt fail replay. Never reseal over a previous cohort. The local experiment supplies the policy at request time, leaving the installed model and other applications unchanged.

For Nemotron, use the same tagged model digest, four workers, one case per request, a context of 16,384 and zero credit budget in `grant_pilot_run.trial`. Confirm the installed and resident models before dispatch. An empty list does not produce a call. Do not convert invalid output to a blank vote. Inspect retry records and reject incomplete comparisons. Use `grant_review_metrics.paired_local` with the old and new roots and a separate map of case ID to reported EIN. Pass disputed cases as `exclude` for a second sensitivity calculation only. Keep the literal score as the primary result.

## 5. Compare local and model-directed research

Call `grant_review_research.sweep(evidence, item, names)` to run all five indexed searches without any model. The first result preserves the source rows. The second contains only newly surfaced EINs. For offline rechecking, pass these additions to `grant_history_candidates.refresh` as the map from group to candidate additions in `selected`. Repeat the header, date, document and competing-identity checks. An empty result can reflect a limit or a missing record.

For a controlled experiment only, select independently screened, unresolved groups. Pass their verified group amounts to `investigate` with the sealed records, checks, an explicit credit cap and a local callback to `grant_review_lookups.lookup(evidence, item, action, names)`. The default threshold is $1 million per group. The model chooses a subset of five actions using names alone. It gets at most two turns. A second turn sees up to eight public rows per previous action, without filing IDs or internal answers. Database access is limited to the indexed local callback. Stop on invalid actions, incomplete usage or insufficient space. Preserve any failed reservation and investigate before starting over. Compare distinct new case/EIN pairs, practical value, time and credits with the local sweep.

## 6. Challenge positive selections independently

After a sealed Terra trial, invoke `grant_review_challenge.prepare` with a fresh directory, the primary folder, read-only sources and the same original records and release. Use the private risk screen or request all selections with `all_picks=True`. The screen uses amount, confidence, alternatives, warnings, address and optional ranking conflicts. Its reasons and the digest of the first votes stay local. Abstentions are handled separately from positive selections.

Check the independent public packets before running `grant_review_challenge.execute` with a separate explicit budget. Sol sees the same offered organizations and additional source context. It does not see the prior answer. A financial scale mismatch is an invitation to check accounting periods, payment timing and institutional roles. Even agreement leaves a source review pending. Neither the challenge nor the research worker can apply a match.
