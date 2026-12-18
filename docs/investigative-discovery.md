# Investigative Discovery

Open **Investigative Discovery** in the console to search across the indexed filings without an EIN. The module uses local data only. It does not contact agencies, rank organizations by likelihood of fraud, or submit complaints.

## First searches

1. Choose a filer state or leave it blank. The address comes from the selected return for that tax year. A blank state filter includes missing and foreign addresses. It says nothing about where services were delivered.
2. Choose a single tax year in either field, an inclusive range, or all years. These are IRS tax years, which can differ from the year a return was submitted or an audit was published.
3. Choose criteria and **Any** or **All**. Four disclosures are checked initially. Use **Clear** to start over and **Show definitions** to see the conditions. All selected criteria must occur on the same selected filing in **All** mode. Two loan or audit criteria can involve different transactions or findings.
4. **Find filings** shows the total count and up to 500 filings, newest tax year first and then by EIN. **Export all matches CSV** streams the applied search beyond the preview. The page rejects an export if the index was refreshed. Preserve EIN as text in spreadsheets for leading zeros.
5. **View filing** links to ProPublica for recognized public filing IDs. **Analyze EIN** opens the local Fraud & Risk Indicators dashboard. It reviews the organization over time. Some historical windows and individual audit findings will require looking up the exact filing or report ID shown in Discovery.

| Research question | Suggested search | What to verify |
|---|---|---|
| Did a disclosure change even if the latest answer is No? | Clear defaults and select **Diversion answer changed**. | Compare both IDs, the discovery year, Schedule O, any recovery and later corrections. The organization may be a victim. |
| Which large recipients have an audit issue worth reading? | Choose Oregon, then **All**, government grants and **Repeat with costs or weakness**. | Match the report, reference, program, entity and management response. Establish the actual funding source separately. |
| Are the expense totals internally consistent? | **Any**, fees above expenses or fundraising totals disagree. | Inspect both line items, Part IX allocations and amended versions. A discrepancy may be clerical. |

## What is indexed

The builder reads one canonical Form 990 or 990-EZ per EIN and tax year and its stored, versioned filing evidence. Identity, period end, timestamp and import digest are checked where present. Missing or mismatched evidence is skipped. No raw XML fallback runs in Discovery. The number screened includes filings that meet no criterion. Form 990-PF, 990-N, superseded versions as independent results and unfiled periods are outside the search. Missing values do not supply a No or zero. Results count filings, not unique events or organizations.

| Group | Conditions and limits |
|---|---|
| Governance | Full 990 Part VI 5 Yes, or an amended explicit Yes/No reversal against an earlier comparable filing of the same EIN, form, year and exact start/end dates. Part XII 3a Yes and 3b No. Part VI 1a positive and 1b explicitly zero. |
| Interested persons | Part IV 25a or 25b Yes, or EZ 40b Yes. On either form, named Schedule L II loan rows with default Yes, approval No or written agreement No. Placeholder rows are excluded. |
| Spending | Positive grants paid with Schedule I, Part I 1 No. For identified 501(c)(3) full returns, a difference between I 16b and IX 25(D) is a reconciliation issue. Fees on I 16a are compared only when those two nonnegative totals agree. |
| Program share | For three consecutive full 501(c)(3) years ending in the result year, each period must be 350–380 days and contiguous. Each year's three nonnegative functional expense columns must sum to positive I 18. Combined IX 25(B) divided by combined expenses must be strictly below 30%. Prior years may fall outside the search range. This is a research benchmark. |
| Public funding and advocacy | Full 990 VIII 1e at least $1 million and at least half of positive I 12 revenue. This includes state and local support. For identified 501(c)(3) full returns, positive IX 11d with IV 4 No, or IV 3 Yes. Verify Schedule C, elections, related entities and possible classification differences. |
| Federal audits | Local [current-era FAC](https://www.fac.gov/data/download/current/) only. Require a unique most-recent primary auditee EIN and exact fiscal dates. Material weakness in financial controls or a finding, questioned costs, repeat finding, or repeat **on the same finding** as a weakness or questioned costs. One example reference per criterion is shown. Consolidated scope, corrective action, additional EINs, missing references and FAC release lag matter. |

Criteria support triage. They cannot by themselves establish culpability, a false claim, specific losses, or an IRS violation. Follow the [research and evidence guide](investigating-nonprofits.md) before drawing conclusions. The [storage estimates](discovery-storage.md) cover optional future datasets.

## Local validation example

The December 18, 2026 build screened 4,856,471 selected Forms 990 and 990-EZ for tax years 2014–2025 with zero skipped evidence records and FAC data as of December 8. The index used 201,494,528 bytes. There were 693,686 filings with at least one match across all criteria, including broad funding and governance filters. The four default criteria together matched 8,970 filings. These numbers are specific to the source snapshots. The presence of a year does not imply complete coverage of that year.

| Example, all indexed years | US dataset | Oregon filer address |
|---|---:|---:|
| Diversion reported | 2,743 | 35 |
| Diversion answer changed | 51 | 1 |
| Loan in default | 1,285 | 23 |
| Excess benefit disclosed | 1,605 | 21 |
| Repeat finding with costs or weakness | 2,532 | 46 |
| Government grant threshold and repeat finding with costs or weakness | 875 | 20 |

For Oregon tax year 2023 the last combination returned six filings. A separate read of the main evidence and FAC tables verified all six grant amounts and thresholds, unique exact-period report matches and finding references with both required flags. A two-row web preview exported all six rows. This verifies the search logic for that sample. No underlying transactions or allegations were adjudicated.

## Build and refresh

Run from the application root with the same configured databases as the app. No server or API key is required. Use checkpointed, stable snapshots. The main database must include canonical filings, returns, Form 990 root fields and stored risk evidence. The FAC option requires a completed sidecar with current general and finding records. Partial year coverage and unavailable findings can still limit results.

```powershell
python build_discovery_index.py --workers 4
```

For IRS-only operation use `--no-fac`. The four audit criteria will be disabled. For a refresh add `--replace`. The first build refuses to overwrite any existing file. The default is one worker. More workers increase memory and read pressure. The builder uses temporary SQLite space for three-year comparisons, then publishes the validated index in one operation. Allow space for staging, sorting, and the previous index.

| CLI | Setting | Purpose |
|---|---|---|
| `--db` | `IRS_DB_PATH` | Existing main SQLite database opened read-only |
| `--fac` | `FAC_DB_PATH` | Existing local federal audits opened read-only |
| `--output` | `IRS_DISCOVERY_DB_PATH` | Derived index, default `db/investigative_discovery.db` |

Source file identity, size, modification time and SQLite header must still match the build. Rebuild locally after moving or replacing sources. Rebuild after changes in rule semantics or index schema and increment the discovery version in code. The index stores only matching filings plus coverage metadata. Preview and count queries use ordered year or state/year indexes and a criterion bit mask. The web app opens the index read-only. A missing, stale or incompatible index shows setup guidance without running a national scan. Keep generated databases and exports out of Git.
