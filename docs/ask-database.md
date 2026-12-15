# Ask Database

Research is the default. Choose a question or use an EIN with its leading zeros. Quoted legal names can resolve to an organization when the evidence is unambiguous. If several filers share a name, select an EIN before attributing dollars.

## A research session

1. Ask “Show the top 10 Oregon nonprofits receiving more than $5 million in government grants in 2024.”
2. Ask “Narrow that to at least 75% of revenue from government grants.”
3. Ask “Which ones reported no lobbying activity?”
4. Ask “Check those organizations for federal audit findings.”
5. Ask “Show me their highest-paid executives.”

The first ranking selects up to ten filers. “Narrow that” restricts the actual ranked group. Inspect the EINs, period and filters above the follow-up box. Editing the subject or dates changes the next lookup. The latest six questions are shown. An audit lookup checks the selected EINs, including those with no matched audit. A subsequent compensation request keeps that group. An audit year may have a different fiscal period from the IRS tax year. Check period ends before interpreting a comparison.

Use **Start over** or uncheck **Continue** for an independent question. Example buttons start fresh. A source can require a smaller selection. Choose at most 25 organizations for audit, payment and compensation follow-ups, ten for people, and one for network, screening, union and dashboard checks.

## How to interpret results

| Research area | Evidence and limits |
| --- | --- |
| Annual finances and profile | One selected filing per EIN and tax year. Original and amended versions can be compared separately. Government share uses positive total revenue. Activity comes from a filed answer and expense from Schedule C. A blank is unknown or inapplicable. |
| Grants | Donor tax year, reported payee, assigned identity, match method and pending status. Pending matches are separate. Unlinked donor payments remain visible. Itemized rows and annual revenue figures measure different things. |
| Schedule R | Named entities with missing EINs remain visible. Transactions are counted separately. Avoid adding disregarded entity assets to the parent total. |
| People, compensation and contractors | Exact-name searches can span multiple roles. Interpret shared names as leads. Some nationwide lookups need the release-specific name index. Missing sources are flagged. Compensation rankings use payments from the filer and show related compensation separately. |
| Federal audits | Up to 100 reports per EIN before audit year filtering. Check primary or additional EIN, report ID and finding reference. One finding can apply to multiple awards. Program expenditures differ from government grant revenue. A missing report does not establish the absence of awards. |
| OLMS | Uses a unique accepted union match and union reporting periods. Ambiguous links need separate review. |
| Risk, screening and the network | Uses installed records. No live dashboard checks run. Historical revocations can precede reinstatement. Graph results are bounded. Leads and name matches require corroboration. |

The source catalog in `queries/_ask_plan.py` checks local dependencies when the page opens and again for the selected task. Handlers in `_ask_core.py` and `_ask_sources.py` apply fixed joins and bound values. Recognized questions need no model. For less familiar language the configured Ollama server can propose one supported topic or request clarification. The app determines identifiers, periods, evidence and arithmetic. The model does not receive result rows. Keep endpoint configuration appropriate for the sensitivity of the question.

Ask for one research task at a time. Unsupported calculations, external research and conclusions about misconduct require separate work. A valid plan cannot guarantee that every qualifier was understood. Check the scope, source and underlying rows.

## Grant direction and historical questions

Use “payments **to** 59-2885199 awaiting payee review in 2023” to see pending incoming grants. “Payments **from** 59-2885199” selects the donor side when you specify grants, payee review, or continue a grant search. A follow-up such as “Now show pending payments from them” carries the subject and period forward. “All grants received including pending ones” clears the pending-only filter. Ask for one side at a time. Questions about payroll, vendors and officer pay need their own sources.

The database covers reported periods. Forecasts cannot be answered from these filings. Specify the tax years you want to compare. For example, “Show membership dues for 01-0085716 in 2023 and 2024, most recent first” distinguishes blank dues from an explicit zero.

## Advanced settings

**Generate SQL** sends the question and approved IRS guide to Ollama. A repair can also include an invalid draft and SQLite error. **Run existing SQL** uses no model. Select **Validate SQL only** to compile a query plan without running the result query. Inspect the statement before relying on the answer.

Both modes require a single SELECT or WITH statement, approved tables and columns, no prohibited keywords, and an outer numeric LIMIT from 1 to 10,000. SQLite also enforces query-only and authorizer restrictions on the statement. Advanced SQL has a narrower data scope than Research. The grant compatibility view includes provisional recipients and lacks review flags. Use Research to separate those payments.

## Limits and export

Research returns up to 500 detail rows. A summary can describe the entire matching payment set even when details are limited. Use the dedicated module for a larger export. Expand all columns to inspect evidence. Column title tooltips carry the original CSV names. Preview size controls the number shown on screen. Export includes the complete bounded answer with the original column order and unformatted values. No matches produce column headings only.

The app keeps the exact rows in process memory under a random, session-scoped run ID for up to 30 minutes. It limits each result to approximately 8 MiB and keeps at most 64 runs within an estimated 48 MiB cache. Expiry, eviction, a restart, a data release change or a different browser session requires an explicit rerun. Deployment assumes the project's single-process threaded server. Multiple workers would need shared storage and session configuration.

There is a 90-second cooperative budget across interpretation and retrieval. Cancellation stops waiting and discards the result. A model request already in progress can finish on the configured server. Optional sidecar operations may finish their current operation before observing cancellation.

For officer compensation, the Part VII table also contains directors and other employees. For a single-role officer pay question, generated SQL must include a recognized positive officer flag filter. A missing filter or an OR condition can trigger one repair. Use IN for alternatives in generated officer queries. Research uses the built-in role filter. In Advanced SQL, inspect the resulting role, year, and whether the ranking uses compensation from the filer or related organizations. A valid query can still answer the wrong question.

## Testing a model

Keep `qwen3.5:9b` as the local default for this installation. The shared `OLLAMA_MODEL` setting also affects grant AI. A benchmark can choose a different installed tag without editing that setting. Leave the field blank to disable automatic model selection.

From the project root, run `python ask_benchmark.py --sql --models qwen3.5:9b`. With a configured default you can omit `--models qwen3.5:9b`. The CLI sends 18 original and 12 additional synthetic prompts directly to the topic classifier. The regular Research planner handles many of these without a model. The optional `--sql` flag adds 12 answer checks using a fresh query-only SQLite fixture for each attempt. It compares named columns, values and order, including superseded returns, one leading-zero EIN, missing and zero dues, and a director who earns more than the highest-paid officer. A different alias may require review. A missed answer gives a nonzero exit code.

Use an idle Ollama server. The CLI uses only the first configured `/api/chat` endpoint. Space-separated `--models` tags run sequentially. The benchmark checks installed tags, refuses to start on a busy server and requests an unload after each model. If it cannot verify an empty model list, it stops. Avoid simultaneous queries while benchmarking. No model is downloaded.

Run `python -m pytest tests -q` for the offline suite. In staging, check the subject and years, grant direction and pending status, amendments, blank amounts, officer roles, CSV headings and rows, cancellation and session isolation. Recheck the source catalog and release identity after a monthly data update.
