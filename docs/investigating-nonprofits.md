# Investigating nonprofit filings and public payments

Research review · December 18, 2026 · United States, with a proposed Oregon pilot

**Start with a statement someone made, then look for a record created by someone else that could disprove it.** A filer’s return can point to a transaction. The other party’s books, an auditor’s note, an award condition or an agency’s payment file can change the interpretation. Two websites displaying the same IRS XML are one source.

The best next investment for this app is to **connect federal audit findings to actual grant records**. For an Oregon pilot, combine the charity’s state audit attachments with the awarding agency’s agreement, payment requests and monitoring decisions. What did the grantee say it delivered when it asked for payment? A 990 alone rarely answers that question.

## What you can do in the dashboard

Open **Fraud & Risk Indicators**, start with one EIN in local mode, check **Filing history** and **Coverage**, then review all four groups in the investigator queue. The print view and CSV preserve evidence that a group filter may hide. Use the lead ID to compare exports and the evidence version to detect changed supporting material.

| Where to look | What changed in rules 2.2 | First independent check |
|---|---|---|
| Research | An amended full 990 changes the Part VI line 5 diversion answer relative to an available earlier version for the same period. Compare the actual answers and matching Schedule O excerpts. | Obtain the amendment explanation, incident chronology, insurance or restitution record and corrective-action evidence. |
| Data quality | Part I line 16b differs from Part IX line 25(D). The dashboard skips the professional fee comparison for that return. | Compare the source XML and rendered filing with the accounting workpapers. |
| Research | Part I line 16a professional fundraising fees exceed the agreed fundraising total. | Match fee contracts, solicitation reports and allocation worksheets for that year. |
| Research | Program expenses are below 30% of combined expenses across three comparable years. | Check operating model, affiliate payments, audited statements and actual service delivery. |
| Federal Audit leads | A finding can now identify the program, the flags on that particular record and the documents suggested by the requirement code. | Confirm the entity in the full audit and obtain the agency’s management decision. |

These are comparisons and reading aids. They add no points. A selected Yes on diversion retains its existing priority even when an amendment is also shown. Existing recurrence points count **years with observations**. They cannot tell how many incidents occurred. Missing source material can suppress a comparison. An empty queue provides no assurance of compliance.

### Why keep the rules separate?

[GAO’s review of IRS examination selection](https://www.gao.gov/products/gao-20-454) found that 87% of examined returns selected by the model resulted in a change. Higher scores did not predict a higher change rate, and the approach did not outperform prior selection methods on that measure. The IRS subsequently reported suspending those assigned points and evaluating individual queries. A change to an examined return is a different outcome from a proven fraud, and examined returns are a selected sample.

[HHS OIG’s review of HRSA monitoring](https://oig.hhs.gov/documents/audit/5917/A-01-21-01503-Complete%20Report.pdf) illustrates a better use of multiple signals. A financial review brought together returns, Single Audits and agency records. Higher-risk grantees supplied more detailed spending reports. OIG also examined 33 lower-rated recipients alongside the 37 rated high. Follow that example by testing unflagged controls and seeking more specific records when a lead merits work. Going-concern uncertainty, weak controls, inaccurate reporting and intentional deception are distinct questions.

## Methods worth repeating

### 1. Track disclosures across versions and years

[The Washington Post’s diversion investigation](https://www.washingtonpost.com/investigations/behind-the-posts-analysis-of-nonprofits-losses/2013/10/26/11ac38d8-254f-11e3-ad0d-b7c8d2a594b9_story.html) used the checkbox to locate organizations, then followed up with records and interviews. [Harris, Petrovits and Yetman, Table 1](https://journals.sagepub.com/doi/full/10.1177/08997640231179752) explain why that follow-up matters. Their sample construction excluded 47 apparent non-events and 98 repeated reports of the same incident. Of the final 928 observations, 516 gave an amount. These counts come from a selected research sample.

* Use [Part VI, line 5 and Schedule O](https://www.irs.gov/instructions/i990) to establish **discovery year**. Event dates can be earlier. In the 2025 instructions significance depends on gross diversions discovered, before recovery, exceeding the smallest of 5% of gross receipts, 5% of year-end assets or $250,000. Apply the correct year’s instructions and check group-return rules. The filer may be the victim.
* Compare available versions only within the same EIN, form, tax year and both period dates. Separate the selected return from earlier statements. A correction can remove an erroneous Yes or add a previously omitted disclosure. A missing answer stays unknown. The app only excerpts text it can associate with the line. Read the original even when no excerpt appears.
* Compare adjacent years using the event dates, mechanism, amount and case reference. Keep the gross amount, recoveries, outstanding balance and control changes separate. Avoid attributing conduct to a named officer from a title or a tenure overlap.
* Look in the **other direction**. [IRS expenditure-responsibility reports](https://www.irs.gov/charities-non-profits/private-foundations/reports-to-the-internal-revenue-service-expenditure-responsibility) on applicable private-foundation grants can describe what the grantor knows about diversion. Review the actual attachment. The same grant can appear in multiple years and the word “diversion” can appear in an explicit denial. Record the grant amount separately from any amount alleged to have been misused.

### 2. Follow the grant, the insider and the vendor separately

[ProPublica’s Project Six reporting](https://www.propublica.org/article/watchdogging-a-nonprofit-watchdog-project-six-chicago) compared a $623,789 grant on the donor’s return with $634,341 of total revenue on the recipient’s return. The ratio is about 98.3%. This is a funding-dependence question. It does not establish control, tracing of particular dollars or any impermissible purpose.

1. In **Grants Received**, inspect the original donor, filed payee and how the recipient was identified. Retain the filed text beside any reviewed identity. Exclude unresolved names and aggregate assistance from quantitative comparisons.
2. Compare the donor’s **Grants Paid** with recipient **Core Data Lookup** for matching start and end dates. Separate cash, noncash, future-year commitments and accounting method. Only divide by positive revenue. [Schedule I instructions](https://www.irs.gov/instructions/i990si) allow certain grants payable in future years to be reported at present value. A ratio above 100% can signal a timing or scope problem. Do not cap it or automatically call it unreported income.
3. Follow officers, contractors and Schedule R connections at the time of the payment. [ProPublica and the Chicago Sun-Times](https://www.propublica.org/article/illinois-policy-institute-john-tillman-transactions) traced transactions across organizations to a private business using financial audit disclosures about control. Test ownership with dated corporate filings, agreements and audit notes. Shared mailing addresses often identify a service firm. Reciprocating grants may reflect fiscal sponsorship. A network path shows a sequence to check.
4. Compare [Schedule L](https://www.irs.gov/instructions/i990sl) with approvals, recusal minutes, bids, valuation evidence and subsequent repayment. A useful next reconciliation would group Part II column (f) **ending balances** by direction against Part X column (B) lines 5 plus 6 for amounts owed to the filer and line 22 for amounts owed by it. Require complete direction and balance fields. Original principal and a sum across years both give misleading results.
5. For pay, compare duties, hours, geography, scale, related employers, severance and deferred compensation. [The IRS explains](https://www.irs.gov/charities-non-profits/exempt-organizations-annual-reporting-requirements-form-990-part-viii-ix-and-schedule-d-financial-information) why Parts VII and IX can cover different periods. Look for contemporaneous comparisons and independent approval under the [applicable compensation guidance](https://www.irs.gov/instructions/i990). Pay above the median alone is weak evidence.

### 3. Reconstruct a fundraising campaign and its promises

[The Tampa Bay Times and Center for Investigative Reporting](https://businessjournalism.org/2013/11/gold-how-we-reported-on-americas-worst-charities/) combined multi-state campaign disclosures with years of returns, complaints and interviews. They required at least five campaigns and persistent high costs in at least 75% of campaigns among other selection criteria. Those were editorial choices. A costly first campaign may bring repeat donors later.

For a full 501(c)(3) return, check [Parts I and IX](https://www.irs.gov/instructions/i990) against the [form itself](https://www.irs.gov/pub/irs-pdf/f990.pdf). The app checks the two explicit total fundraising amounts before comparing professional fees. A blank allocation cannot be treated as zero. Part I line 16a can include professional fees reported on other compensation lines. Review Part IX lines 5, 6, 11e, 24 and 26 and any negative offsets. Inspect direct event costs in Part VIII separately.

Use [Schedule G Part I](https://www.irs.gov/instructions/i990sg) where applicable. The filing trigger uses specific Part IX professional services amounts above $15,000. The list in line 2b covers up to ten highest paid parties meeting the $5,000 threshold. Neither the summary fee line nor the names alone establish the number or economics of campaigns.

**Pilot calculation.** For each distinct completed cash campaign, compare the amount retained by the charity with gross receipts where positive. Sum dollars before dividing across comparable campaigns. Keep in-kind campaigns separate. Deduplicate the same national campaign filed in multiple states and reconcile interim and closing statements. Check the actual solicitation against restricted-fund accounting and delivery of the service promised. [California publishes campaign files](https://oag.ca.gov/charities/reports) and [New York describes its campaign reporting](https://ag.ny.gov/charities-nonprofits/2024-pennies).

### 4. Examine spending patterns without treating ratios as verdicts

An [Oregon Attorney General order, page 2](https://www.doj.state.or.us/wp-content/uploads/2017/06/dakota_indian_foundation_inc.pdf#page=2) gives a reproducible worked example. The combined share differs from the simple mean of the annual percentages.

| Years | Program services | Expenses | Calculated | Order |
|---|---:|---:|---:|---:|
| 2011–2013 | $783,361 | $3,968,420 | 19.74% | 19.7% |
| 2012–2014 | $677,767 | $2,991,576 | 22.66% | 22.7% |

The dashboard calculation reproduced both published percentages at the order’s precision using the published program and total expenses and a synthetic split of the remaining costs. This checks arithmetic only. It says nothing about the organization’s present status or the accuracy of any live database.

The app applies the calculation as a **national research benchmark** for the latest three selected, consecutive annual full 990s with explicit 501(c)(3) status. It requires complete nonnegative Part IX line 25 functional allocations that sum to positive Part I line 18 expenses in each period. It does not skip a missing recent return or combine amendments. The comparison uses unrounded dollars.

[ORS 128.760](https://www.oregonlegislature.gov/bills_laws/ors/ors128.html) addresses a discretionary state process based on reports held by the Attorney General. Its exceptions include some foundations, organizations younger than four years and organizations below the contribution and grant revenue test. Affiliate payments and reserves for specific purposes can matter. An Oregon mailing address does not establish jurisdiction. Verify reporting obligations, exemptions, the relevant years, mitigation and any [actual order](https://www.doj.state.or.us/charitable-activities/wise-giving/disqualified-oregon-charities/) separately. This benchmark has no power to determine federal tax status.

The opposite pattern can also invite scrutiny. [Ling and Roberts](https://link.springer.com/article/10.1007/s11142-023-09814-4) studied almost unchanged program shares despite spending changes. A change below half a percentage point occurred in 4,022 of 17,451 selected nonprofit-years in their analysis. Use it as an exploratory comparison, especially when specific expense lines move in opposite directions. Stable operations and consistent allocation rules are plausible. Ask for cost drivers, joint-cost allocations and audit reclassifications before giving this pattern any weight.

### 5. Compare different regulatory systems

* **Lobbying.** [Prentice’s North Carolina study, Table 2](https://www.degruyterbrill.com/document/doi/10.1515/npf-2018-0018/pdf) found state-reported spending with no corresponding IRS lobbying report in 38 of 143 registered public charities studied. To adapt this to [Oregon reports](https://www.oregon.gov/ogec/pages/lobby-reporting-requirements.aspx), start with positive client expenditures, align quarters to fiscal dates and compare Part IV line 4, Part IX line 11d and [Schedule C](https://www.irs.gov/instructions/i990sc). Distinguish employees from outside fees, a 501(h) election from current activity, and the state definition from the federal one. Registration alone can coexist with zero spending. [Some lobbying is permitted](https://www.irs.gov/charities-non-profits/lobbying). Test any funding restriction against the specific cost charged.
* **Election spending.** [ProPublica’s methodology](https://www.propublica.org/article/dark-money-methodology) examined 106 groups using election filings and expressly earmarked grants. Resolve the committee and legal entity, preserve ad text, dates, payor, election and capacity of the speaker, and avoid counting the same ad twice. An officer’s personal contribution does not establish organizational intervention. [GAO’s lobbying disclosure work](https://www.gao.gov/products/gao-26-108486) offers a model for reviewing sampled disclosures, supporting documents and amendments.
* **Labor organizations.** [OLMS field investigators’ experience](https://www.govinfo.gov/content/pkg/FR-2026-06-01/html/2026-10849.htm) supports using LM-2 itemizations, category changes and affiliate transfers as starting points. Use **OLMS Grantee / Vendor Explorer** with the original union filing and the nonprofit’s own records. Compare recurring payees by functional category across consistent periods. Separate summaries from itemizations and preserve unitemized coverage. Where relevant, follow up through [LM-10 and LM-30 reports](https://www.dol.gov/agencies/olms/public-disclosure-room) and [authorization records](https://www.dol.gov/agencies/olms/regs/compliance/union-audit-guide). A union disbursement and an IRS disclosure can describe the same transfer.

### 6. Test an exclusion or revocation against a dated event

Compare the event date, list effective date, reinstatement date and snapshot date. Keep the identity evidence and the reason a restriction would apply to this transaction. A name in the current data cannot answer all four timing questions.

* The [IRS automatic-revocation list](https://www.irs.gov/charities-non-profits/search-for-tax-exempt-organizations) retains historical events even after reinstatement. Compare determination letters, effective dates, Pub. 78 and the exempt organizations master file before assessing a dated representation to a donor.
* The [HHS exclusion list](https://oig.hhs.gov/faqs/exclusions-faq/) removes reinstated parties. Verify entity matches through the official service. The downloadable file lacks EINs. Never copy private verification identifiers into a case export.
* For a possible [OFAC name match](https://ofac.treasury.gov/faqs/5), compare entity type, aliases, registration details and locations. Record disconfirming evidence. Even a confirmed identity requires checking the specific program, dates and any authorization or exemption.

## From an audit finding to a payment record

[ProPublica’s audit search](https://www.propublica.org/article/propublica-nonprofit-explorer-audits-financial-health-tools) shows why auditors’ observations belong beside the 990. The app already reads a local [Federal Audit Clearinghouse (FAC) database](fac-offline.md) when available. Its optional USAspending lookup identifies recipients. These sources do not provide a complete ledger of submitted claims.

### Follow the identifiers

1. **Find the auditee.** Match primary EIN, reporting entity and fiscal period. Check the scope note and schedule of expenditures of federal awards (SEFA). A primary EIN may cover a consolidated entity. An additional EIN stays in Research. Review the latest accepted submission and preserve earlier versions. Never treat a missing [Single Audit](https://support.fac.gov/hc/en-us/articles/18792372809101-Is-my-organization-required-to-conduct-a-Single-Audit) as proof of noncompliance. For recent applicable fiscal years the federal expenditure threshold rose from $750,000 to $1 million for years beginning October 1, 2024 or later. Form 990 government grants include nonfederal funding and measure revenue. Check the rules for the year being investigated.
2. **Read each finding.** Use the [FAC data dictionary](https://www.fac.gov/data/download/current-dictionary/) and [migration notes](https://www.fac.gov/data/migration/table-transforms/). Within a single report, join finding reference number to the auditor’s narrative and management’s plan. A single finding may involve several programs. An unnumbered finding cannot safely inherit another row’s plan. A plan records an intended response. Look for completion evidence.
3. **Resolve the program.** Within that same report, match the finding’s award reference to exactly one loaded federal award row. The branch recognizes the documented AWARD- prefix and four or five digits. It leaves missing, ambiguous and historic links unresolved. Inspect the highlighted combination of a repeat finding and questioned costs or a material weakness **on that same record**. Two unrelated flags in a report do not create that combination. The app loads bounded detail. Check the complete audit and subsequent reports even if the table lacks a match.
4. **Identify the award.** An Assistance Listing Number identifies a program. A FAC award reference is local to the report. Seek the actual Federal Award Identification Number (FAIN), awarding agency, recipient Unique Entity ID (UEI), dates and, where relevant, subaward number and pass-through entity. [Subaward notices](https://www.law.cornell.edu/cfr/text/2/200.332) can supply the missing bridge. [Migrated FAC records](https://www.fac.gov/data/download/migration/) may lack usable UEIs.
5. **Follow the money.** Reconcile [USAspending transactions](https://www.usaspending.gov/federal-spending-guide) to original awards, modifications, deobligations and outlays. Keep obligations, cash payments, SEFA expenditures and recognized revenue in separate columns. Never add a prime grant and its subgrants as independent funding. [USAspending documents duplication and gaps](https://www.usaspending.gov/data/about-the-data-download.pdf#page=11) in subaward reports. Follow up with the awarding agency for the payment request.
6. **Check disposition.** The FAC questioned-cost flag supplies no dollar figure. Read the [finding and calculation](https://www.law.cornell.edu/cfr/text/2/200.516), then obtain the [agency or pass-through management decision](https://www.law.cornell.edu/cfr/text/2/200.521). Distinguish amounts questioned, sustained, disallowed, repaid and still unresolved. The program’s entire budget is never a substitute.

### What to request for a targeted review

| Pattern | Records to compare | What could resolve it |
|---|---|---|
| Repeated cost finding, payroll or split staffing | Grant budget, draw detail, payroll allocation by date and project, work records, general ledger and subsequent adjustments | Paid leave, separate hours, shared costs allocated on a documented basis, approved corrections |
| Procurement concern plus a 990 insider or vendor link | Applicable conflict clause, signed disclosure, dated ownership record, bids, recusal, waiver, executed agreement, invoices and acceptance | Unrelated namesake, disclosed and authorized relationship, independent pricing or lawful procurement exception |
| Program claimed at an inactive site | Agreement and amendments, service vs capacity terms, site authorization and opening dates, aggregate service counts and payment approvals | Authorized startup period, approved relocation, advance, reservation of capacity or alternate delivery |
| Similar expenses under two awards | Match invoice number, vendor, service date, units and allocation line to each actual draw. Net reversals and credits. | Repeated public reporting, distinct units, different dates, authorized split, voided or corrected claim |
| Loss or control failure followed by a plan | Finding, dated response, management decision, revised controls and subsequent testing | A later decision rejecting the finding, completed remediation or documented repayment |

Use the rules incorporated into the particular award. Current federal references include [cost allocation](https://www.law.cornell.edu/cfr/text/2/200.405), [compensation records](https://www.law.cornell.edu/cfr/text/2/200.430) and [certifications](https://www.law.cornell.edu/cfr/text/2/200.415). Prefer de-identified service totals and redacted financial records. Avoid collecting student, patient or beneficiary identifiers.

**Example of a bounded records request.** Adapt this to the record holder and applicable public-records law. Obtain legal advice first if confidentiality could matter.

> For award [ID], recipient [legal entity] and service period [dates], please provide the executed agreement and amendments, approved budget, payment requests and certifications, transaction-level expense schedules, adjustment or recovery entries, monitoring correspondence and any management decision on finding [reference]. Please include existing records identifying the funding source, service sites and aggregate units delivered for the period. Electronic records with existing field definitions are preferred. Please omit personal identifiers and provide segregable portions where practicable.

### What actual cases teach

* In [Oregon’s Preschool Promise investigation](https://sos.oregon.gov/audits/pages/audit-588-2025-07-01-delc.aspx), auditors separated about $1.4 million they considered wasteful from over $1.5 million in improper payments where services were provided. The [underlying report](https://sos.oregon.gov/audits/Documents/588-2025-07-01.pdf#page=10) illustrates checks on enrollment, sites, draws and overlapping programs. For a capacity grant, dividing the award by attendance can raise an efficiency question. A false billing allegation would require evidence about what the payor was actually told and what the agreement allowed.
* In the [NASCIO and AMR settlement](https://www.justice.gov/usao-edky/pr/nonprofit-organization-and-its-management-company-agree-pay-over-500000-resolve), DOJ alleged that undisclosed conflicts affected whether it would approve grant funding. Identify the actual disclosure requirement and decision, then look for waivers or prior knowledge. The resolution was a settlement of allegations without a determination of liability.
* A [Greater Lawrence grant settlement](https://www.justice.gov/usao-ma/pr/lawrence-non-profit-settles-resolve-allegations-federal-grant-fraud) involved allegations about hours charged to grants and overlapping paid work. Multiple positions on Part VII are a reason to reconstruct schedules only. The decisive comparison is the claimed work against contemporaneous payroll and service evidence.

## Decide which question the evidence supports

### Tax-exempt organization referrals

For an apparent tax issue, identify the legal entity, tax period, applicable exemption and exact conduct. Illustrations include an unexplained benefit to an insider, undisclosed compensation or organizational campaign activity. Describe the economic benefit, what the charity received in return, who approved it, the applicable rule, the strongest contrary explanation and what remains unknown. Preserve source pages and any response. A diversion from a charity can be a loss suffered by the charity.

Check the [IRS exempt-organization complaint process](https://www.irs.gov/charities-non-profits/irs-complaint-process-tax-exempt-organizations) and the [IRS reporting selector for Form 13909](https://www.irs.gov/help/report-fraud/report-tax-fraud-a-scam-or-law-violation) before any referral. A [Form 211 whistleblower award claim](https://www.irs.gov/help/submit-a-whistleblower-claim-for-award) is a separate process with eligibility, identification and evidence requirements. The app does not submit information, determine reportability or predict an award.

### Federal False Claims Act review

[31 USC § 3729(d)](https://www.law.cornell.edu/uscode/text/31/3729) excludes claims, records and statements made under the Internal Revenue Code. A suspect 990 alone cannot supply a federal False Claims Act case. It may point to a separate payment transaction. For a conventional affirmative false-claim theory, prepare a confidential chronology for counsel.

| Question | Record both supporting and contrary evidence |
|---|---|
| Which federal money? | Agency, program, award, recipient, pass-through chain and how the request meets the statutory definition of a claim. |
| Which submission? | Actual invoice, draw, certification or grant application connected to a payment request. Keep actor, date, amount and exact representation. |
| What was inaccurate? | Compare that representation with the controlling terms and same-period source records. Identify a specific discrepancy and any correction, waiver or interpretive dispute. |
| Why could it matter? | Eligibility or payment decision, actual agency practice, what the agency knew and whether it continued paying. [Escobar](https://www.law.cornell.edu/supremecourt/text/15-7) sets a demanding materiality standard. A technical breach or a condition-of-payment label alone is insufficient. |
| What was known when submitted? | Contemporaneous instructions, warnings, responses and reasonable contrary explanations. Consider actual knowledge, deliberate ignorance or reckless disregard. [Schutte](https://www.law.cornell.edu/supremecourt/text/21-1326) focuses on the submitter’s actual state of mind. |
| What is the source of each fact? | Distinguish original knowledge, independently obtained documents, analysis, public reports and news. Preserve dates of discovery and any government disclosure. |

If considering a private **qui tam** suit on behalf of the government, seek confidential advice from experienced counsel **before publishing allegations, approaching subjects or deciding the sequence of disclosures**. [31 USC § 3730(b) and (e)](https://www.law.cornell.edu/uscode/text/31/3730) covers prior pending actions, filing under seal and disclosures to the government. Substantially similar allegations or transactions previously disclosed through specified public channels can lead to dismissal, subject to exceptions including original-source rules and government opposition. Do not assume that combining public datasets makes someone an original source, or that every public record automatically bars an action.

**A caution from data-driven litigation.** In the unpublished [Ninth Circuit memorandum in Integra v. Providence](https://cdn.ca9.uscourts.gov/datastore/memoranda/2021/03/31/19-56367.pdf#page=2), a higher rate of lucrative diagnosis codes left open the possibility of more accurate coding. The panel found the allegations inadequate at the pleading stage. Use this as a practical illustration. For every outlier, state the strongest innocent explanation and identify the record that could distinguish it from a false claim.

Identify state-only funding separately. For example, [ORS 180.750–180.785](https://www.oregonlegislature.gov/bills_laws/ors/ors180.html) provides an Oregon Attorney General enforcement route. Do not project federal private-suit procedures onto state law. This guide supports fact development and cannot decide an individual case.

## Proposed data additions in priority order

These are proposed additions. No state records, award transactions or case files are imported by this branch. The app already supports [IRS and exclusions screening](screening-data.md), [grant and relationship searches](risk-network.md), [labor filings](olms.md), FAC, and optional bounded federal lookups. Availability and freshness depend on the installation.

| Priority and source | What to store and join | Limits and why it matters |
|---|---|---|
| 1 · [Oregon DOJ charity files](https://www.doj.state.or.us/charitable-activities/about-us/) and [CT-12](https://www.doj.state.or.us/wp-content/uploads/2026/01/2025_web_ct-12.pdf) | Start manually with registry ID, EIN, period, Q2 audit and notes or pending date, Q3 professional firms, Q4 explanations and document pages. | Audit notes can identify related-party arrangements outside the FAC population. Check consolidated scope, availability and later corrections. A pending action is not an adjudication. |
| 2 · [Oregon education grant allocations](https://www.oregon.gov/ode/transparency/pages/grantallocations.aspx), [agency expenditures](https://data.oregon.gov/Revenue-Expense/Agency-Expenditures-Multi-Year-Report/y9g9-xsxs) and [OregonBuys](https://data.oregon.gov/Revenue-Expense/OregonBuys-Purchases-and-Contracts-Multi-Year-Repo/qyug-f2km) | Resolve vendor and grantee by agency, agreement ID, registry evidence and period. Keep allocation, procurement ceiling, fiscal-year net cash and draw records distinct. | Only some allocations are published. Vendor totals include refunds and lack invoice detail. Target agency files to fill the gap. |
| 3 · [FAC pass-through files](https://www.fac.gov/data/download/current/) and [USAspending award transactions](https://www.usaspending.gov/federal-spending-guide) | Add agency, FAIN, UEI, award action, subaward number, dates, modification and reporting vintage to the existing recipient search. | High national reach. Require independent confirmation of ambiguous bridges and reconcile duplicates before aggregation. |
| 4 · [Oregon corporations](https://data.oregon.gov/Business/Active-Nonprofit-Corporations/8kyv-b2kw) and dated business records | Registry number, legal names, roles, effective dates, historical filings and match basis. | A monthly active snapshot has survivorship bias. An agent for service is weak evidence of control. Check historical ownership. |
| 5 · [Oregon ethics filings](https://apps.oregon.gov/OGEC/EFS/Records), [California campaign data](https://oag.ca.gov/charities/reports) and [OpenFEC](https://api.open.fec.gov/developers/) | Preserve client, registration ID, campaign, committee, role, dates, original filing and amendment ID. | Resolve affiliates and scopes manually before connecting activities to the filer. The existing FEC name lookup alone cannot do this. |
| 6 · Additional IRS fields and attachments | Extract Schedule G, joint costs, Schedule L balance-sheet counterparts, 990-PF expenditure-responsibility text and attachment locators. | Targeted XML work can improve precision with no new vendor. Version the schema and test old and new forms before any rebuild. |

### How to evaluate the next release

* Start with a small stratified pilot. Sample flagged and eligible unflagged organizations by size, sector, funding model and year. Include corrected filings, known disclosures, consolidated audits, missing-source cases and cases independently reconciled as benign. Use separate organizations and later periods for validation. Do not tune and evaluate on the same organizations.
* For each rule, record eligible returns, skipped returns by reason, hits, distinct events, independently corroborated issues, explained differences, source errors and unresolved leads. Have two reviewers assess the same subset independently. Resolve disagreements and retain rebuttals. A settlement, an audit observation, a source correction and an adjudicated violation are different outcomes.
* Measure time to first primary document, useful leads among the first three, false identity links and missed known disclosures. Report unresolved cases alongside any success rate. A selected pilot cannot estimate population fraud prevalence. Compare each rule against the existing queue before changing priority.
* If single-EIN checks prove useful, build an indexed, versioned discovery table offline. Keep the source release, document ID, line, period, value, extraction version, match basis, review state and source digest. Preserve amendments and superseded hits. Filter by state, sector, years, source coverage and rule. Index new evidence during staged imports, never by scanning all filings on a web request. Keep private case notes and legal work outside shared reports and Git.

For operational details see the [dashboard runbook](fraud-risk-operations.md).
