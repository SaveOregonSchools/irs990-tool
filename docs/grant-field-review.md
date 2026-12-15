# Correcting grant fields before matching

## What is active

The monthly updater supports corrected grants in an opt-in staging release. The production scheduler and live app keep their prior settings. Each reviewed release pairs the IRS source, matching workspace, reference data, reviewed payments and risk network. A separate approval is needed for production.

### What the application reads

| Object | How to use it |
|---|---|
| `main.grants` | Raw imports, including filings superseded by amendments. Keep these rows for research. |
| `temp.grants` | Canonical grants exposed by `common.connect_ro()`. Compare `reported_recipient_ein`, corrected input `recipient_ein` and final `matched_recipient_ein`. An empty final link stays empty. |
| `grant_review.payment` | One record per payment, indexed by recipient and year, grantor and year, filing and recipient signature. This is the authority for financial totals and links. |
| `grant_review.effective` and `grant_review.ledger` | Payment-specific corrections, holds, evidence and prior choices. The effective table has additional name and reason indexes. |
| `grant_recipient_resolved_plus_ai_v1` and `grants_compat_v1` | Connection-local views for the app, query plugins and exports. Use the approved views for natural-language SQL. Retain its existing query restrictions. |
| `risk_network_edge` | Open through the risk network reader. It replaces the base grant layer and retains other relationships. A pending link can appear without contributing to a score. Payments without an organization target still count in grant totals. |

Use the app's reported-data options to examine filed values. Avoid opening the legacy resolution tables directly for corrected reports. Importing from the web form is disabled in reviewed mode.

### Historical review inputs

The historical analysis utility `staging_view.open_stage()` reads the frozen import, the prior payment table, the prior decision plan and the sparse review. These names describe that analysis utility only. Never copy a reviewed database over the live IRS database.

| Read surface | Purpose |
|---|---|
| `raw.grants` | Original imported grant fields, including uncorrected locations. Filter to the canonical payment IDs for financial totals. |
| `staged_grants` | One row per canonical payment. Use corrected names, streets and cities for matching. `reported_recipient_ein` is filed, `recipient_ein` is the corrected input, `matched_recipient_ein` is the final link. |
| `staged_payments` | The same payment IDs, group keys, years, values and final EINs for totals. An empty EIN explicitly means unlinked. |
| `review.effective` and `review.ledger` | Compare requested and applied corrections, prior and current links, old and new groups, disposition and payment-specific evidence. |
| `domestic_match_inputs` | Domestic matching input after explicit exclusions. This view does not grant permission to send any data to AI. |

## Monthly execution

1. Set an isolated `state_dir` and `build_root` on C: in a local staging config. Set `min_free_gib` to 200, `ai_enabled` to false and `field_review` to the absolute seed JSON path. Preserve the previous manifest, XML roots and local archive inventory. Use `monthly_update.py --config <staging-config>` with the project environment. The installed calendar schedule stays separate.
2. The first run validates a seed with `projection`, `projection_sha256`, `network`, `network_sha256` and `graph`. The first two paths to JSON receipts describe the historical payment projection and network verification. Build them with `monthly_grant_fields.bootstrap` and `risk_review_network.build_review_network` after raw source parity. Later runs use the last verified staging head. A reviewed parent cannot silently revert to legacy mode.
3. When IRS filings or BMF change, finish the full append and canonical filing selection in a private database. Then `monthly_field_rules.install` reviews new and replacement filings, past monthly decisions and eligible unlinked organization names found in the person field. Original fields remain intact. Earlier documentary decisions are tied to their original payments. A superseding filing gets a fresh review. Suspected shifted EINs require sequence evidence.
4. The resolver and candidate generator honor the reviewed decisions and holds. `monthly_grant_fields.advance` updates a private copy of the compact payment index, drops superseded payments, checks amounts against canonical filings and reconciles changed links. Conflicts with protected historical choices can reopen for review. Broad rule changes still require a scoped historical replay.
5. The incremental graph update refreshes the base. The reviewed graph replaces its grant edges and verifies them against every payment. The updater checks source identities, receipts and totals. It rehearses the previous release, the candidate and a rollback in separate app processes before advancing the staging pointer. Repeating the calendar month reuses its result.
6. Inspect `run.json`, `candidate.json` and `app-rehearsal.json`. For a failed or paused run, resolve the cause and use `--resume --month YYYY-MM` with the same config. Preserve incomplete files for inspection. A partial build without a receipt may need a clean private destination before retrying. Never change a sealed source or a completed receipt to force a resume.

## Nationwide name-only assignments

The national fallback gives a candidate a fixed rule weight of 0.88. A unique name in the filing index can still refer to several legal entities. The reviewed payment index applies these checks to automatic national assignments, including earlier grants whose donor or recipient evidence has changed.

| Payment reason | Evidence for withholding the assignment |
|---|---|
| `national_hold_before_formation` | The donor's period ended before the assigned EIN's consistent Form 990 formation year. Earlier recipient returns or conflicting years disable the check. |
| `national_hold_different_filed_ein` | The donor supplied a usable different EIN. Preserve it in the original and input fields. |
| `national_hold_competing_site` | At least two other grantors report one different EIN for a compatible name at the same address within two tax years. The assigned recipient lacks independent support there and a nearby return in that state. |
| `national_hold_short_name` | A single two-to-five-letter name crosses state lines with no return history in that state or independent support at the address. |

Address checks include the street, unit, city, state and five-digit ZIP. Witnesses come from donor filings on canonical payments. Inferred recipient IDs never serve as evidence. The standalone resolver checks dates and short names. The monthly resolver defers short names to the payment projection so it can check corroborating donors together with the address rule. Previously reviewed choices and pending rows stay protected. An explicit blank remains searchable on the donor side and cannot contribute to recipient totals or scored grant edges. A potential alternative in the ledger is only a lead.

To replay this policy on a sealed release with a reviewed graph, use a new private staging folder. The following command builds a fresh payment copy and a verified graph overlay. Set the free-space floor for the staging host.

```powershell
python stage_national_grants.py <parent-manifest> <new-staging-directory> --min-free-gib 50
```

Optional `--reviewed <local-file>` accepts a JSON array of approved name-only unlinks. Each object must match the grant `id`, `filing`, `grantor`, `amount`, `previous` EIN, `label` and normalized `site`. It must also fail a safeguard and lack a supplied EIN. A stale, duplicated, missing or protected request stops publication. Keep these local decisions outside version control.

Compare `projection.json` and `network.json` with the parent. Reconcile the unchanged payment count and dollars, the linked deltas, all prior decisions and pending grants. Check donor and recipient exports and risk scores, then rebuild release-bound name and substring indexes. The staging command leaves the app settings, scheduled runtime and production manifest unchanged.

## Rules for future corrections

1. **Extract and preserve.** Keep the original XML, its digest, grantor, filing ID, group and row number. At parse time resolve shared address tags against their own XML parent, including foreign line two. Never guess who a grant was meant for while parsing it.
2. **Finish the batch.** Resolve amended and duplicate returns first. Index all new returns and the current Business Master File (BMF). Use both old and new names, sites, aliases, EINs and dates to find affected historical payments, including those that remain unlinked.
3. **Correct fields once.** Build effective values from the original row with a versioned rule and supporting references. Record each source field, prior value, effective value and reason. A missing correction inherits the original. An explicit empty or null replacement clears the prior value.
4. **Rematch affected payments.** Refresh the old and new recipient groups and recheck any shared evidence. Reuse a prior decision only if identity, group membership, eligibility and evidence still support it. Retain the prior decision and source references when a new decision supersedes it.
5. **Handle the residual queue.** Exclude foreign rows, individual awards, aggregate references, delivery-only identities and unresolved conflicts from automatic domestic matching. Recompute thresholds from unique eligible grants. Keep AI off unless explicitly enabled. A group key never proves the same EIN applies to every payment.
6. **Verify and publish together.** Reconcile every payment and dollar, check changes by reason and amount, test source examples and verify that held links stay empty. Refresh recipient indexes, query and export fields, review queues, statistics and graph edges against the same release before any production cutover.

## Rules and sufficient evidence

- **Foreign address (1).** For older imports move only the fields confirmed inside the foreign container. Preserve both street lines, postal code, province and country. Exclude the payment from ordinary domestic searches and AI. Accept a corroborated filed number or a unique documentary match to the organization at the foreign site. Require evidence against the original owner before overriding a different usable number. A US affiliate at a different site does not establish the overseas payee.
- **Mailing details (2 for address, 16 for name).** Keep attention and care-of text separately. Use the second street only when it is a valid independent address. Preserve legal continuations and ambiguous text, including a legal name that itself begins with Care Of. A named school, bank or administrator in delivery instructions is insufficient evidence.
- **Organization in the person field (32).** Require support for the organizational role. Check both legal-name lines, explicit aliases, usable site, competing organizations, effective dates and explicit individual status. A correction to the role can stand even when the EIN is uncertain.
- **Misaligned EIN (128).** Check the entire local sequence in the original filing, repeat donor years, recipient identities and addresses. Never shift amounts to make a sequence fit. Retain separate notes for uncertain amount attribution. Exclude the grantor's EIN as a recipient.
- Applied masks may overlap. Count each grant ID once. A correction can leave a good match unchanged. Show newly linked, reassigned, reopened, retained and still-open payments separately. A lack of proof does not establish that the old EIN was wrong.

## Adding or changing rules

Keep an inventory of rule versions and input dependencies. For each changed rule, identify every historical grant it could affect, including previous approvals and rejected proposals. Prefer indexed selection. If the affected population is uncertain, scan the necessary columns across the entire history, then apply the expensive checks only to candidates.

Run the new rule against the original fields, compare old and new effective records, and re-evaluate both sides of any split or merged group. Record the rule version even for reviews that make no change. Reprocess a changed donor filing as a unit where line order is evidence. Re-extract historical XML only if required evidence is missing or the old extraction cannot be trusted.

Reserve a full rematch for an unbounded change to identity or grouping, missing dependency history, or a failed reconciliation. A rule change by itself does not require a fresh AI run. Test repeat runs for zero additional changes and keep the previous verified release readable for rollback.

## Verification and handoff

- Run `release_bundle.py <candidate.json> --show-settings` to verify the manifest and see the complete set of paths. A reviewed release needs all eight paths, including `IRS_GRANT_REVIEW_DB_PATH`, `IRS_BASE_GRAPH_DB_PATH` and the reviewed `IRS_RISK_NETWORK_DB_PATH`. Select them together in a fresh process. Restore the previous complete set for rollback and clear both review variables for a legacy release.
- Use `--app-probe --grant <id> --report <new-file>` with the manifest for an isolated app check. Repeat `--grant` for additional witnesses. Use `--rehearse-from <previous.json>` in place of `--app-probe` to verify rollback as well. Keep the previous release readable.
- Inspect held corrections, superseded donors and changes by reason, amount and recipient. Verify dashboard counts, incoming and outgoing CSV results and changed graph targets against payment IDs. Check the first real new batch before approving production.
- Keep supervised AI work in a separate ledger. Bind it to the reviewed source, candidate lists and group membership. If decisions are later approved, rebuild the affected payment projection and graph and repeat verification before promotion.
