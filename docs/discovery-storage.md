# How much additional storage would investigations need?

Planning estimates from public metadata and small samples checked December 18, 2026. [Investigative Discovery](investigative-discovery.md) uses the data already installed. None of the four additions below is enabled by that module. Priorities follow the proposed implementation sequence. The [research guide](investigating-nonprofits.md) lists corporations and advocacy sources separately.

**Recommendation.** Keep small, searchable public datasets locally so a researcher can find organizations without knowing their names. Fetch documents and national detail only after narrowing to a candidate. A 10-year Oregon pilot combining state expenditures, federal grant and subgrant records and projected federal transaction detail fits in roughly **0.49–1.07 GB** before documents, corporate snapshots, the national FAC file, temporary build space and backups. A deliberately limited document cache of 1,000 organizations × 3 years at 1–5 MB each would add **3–15 GB**.

Sizes use decimal MB and GB. Counts describe the public sources as observed, across all recipient types unless stated. Annual data can change. Sample projections are capacity estimates, not measurements of a finished SQLite index. Keep working space for a replacement build alongside the previous version, plus a separate backup. Retaining every full download on every refresh increases these numbers.

## 1 · Oregon DOJ charity files and audit statements

The [Oregon DOJ charity search](https://justice.oregon.gov/charities) displayed 26,510 registered organizations. Its [registry download](https://justice.oregon.gov/Charities/Charity/GetZip) measured 2,991,511 bytes. ZIP metadata showed 8,485,314 bytes of charity data and a 692-byte readme. Retaining one ZIP per month costs about **36 MB/year**. The ZIP has no scanned annual returns or audit reports.

The [CT-12 form](https://www.doj.state.or.us/wp-content/uploads/2026/01/2025_web_ct-12.pdf) asks about financial reports. [Two](https://siuslawvision.org/wp-content/uploads/2025/11/2024-CT-12.pdf) [public examples](https://www.ocpp.org/wp-content/uploads/2024/01/Oregon-DOJ-form-CT-12.pdf) were about 0.28 and 0.36 MB. [One audit](https://api.oregonfoodbank.org/assets/download/Oregon-Food-Bank-2025-Audit-FS-Final-1.pdf) was about 0.73 MB. To see how sensitive capacity is to attachment size, assume one 1–5 MB package per registration per year. That implies **26.5–132.6 GB/year** or **133–663 GB over five years**. Actual reporting, audit availability, scan sizes and duplication with IRS and FAC files vary. This scenario is neither a count of available audits nor an upper limit.

Store the registry and an EIN/period document inventory. Retrieve a selected organization's statements from the filer, existing FAC links or the [DOJ records process](https://www.doj.state.or.us/oregon-department-of-justice/public-records/request-doj-public-records/). Allow for fees and delays. A documented bulk attachment API was not established. Retain source URL, request date, fiscal scope, hash and page references. Deduplicate files already held.

## 2 · Oregon agency expenditures, agreements and grant records

The [current expenditure data](https://data.oregon.gov/Revenue-Expense/Agency-Expenditures-Multi-Year-Report/y9g9-xsxs) and [historical series](https://data.oregon.gov/Revenue-Expense/Historical-Agency-Expenditures-Multi-Year-Report-2/38au-apzn) support fiscal-year counts and filtered downloads through Oregon's open-data portal.

| State fiscal window | Rows | Compressed CSV | Compressed source plus indexed projection |
|---|---:|---:|---:|
| FY 2026 | 89,883 | 1.3–3.6 MB | 28–58 MB |
| FY 2022–26 | 467,512 | 7–19 MB | 147–299 MB |
| FY 2017–26 | 1,055,486 | 16–42 MB | 332–676 MB |

Three 100-row CSV samples at offsets 1,000, 35,000 and 85,000 averaged 105–165 bytes per row raw or 11–22 gzip. Budget 15–40 bytes compressed and 300–600 bytes for the indexed fields and provenance. Keep the whole series locally. Filtering on the nonprofit accounting category alone misses other ways agencies code spending. These are vendor and accounting summaries with omissions, refunds and name ambiguity. They lack the invoice trail and reliable EIN needed to establish that a specific claim was paid.

[OregonBuys](https://data.oregon.gov/d/qyug-f2km) added 122,278 FY 2022–26 procurement rows, approximately 30–35 MB plain CSV or 6.5–8.1 MB gzip by sampling. It excludes identified grants. Use [ODE allocations](https://www.oregon.gov/ode/transparency/pages/grantallocations.aspx) or [program-specific award lists](https://data.oregon.gov/d/8szb-qaae) to locate agreements. Request the actual award conditions, amendments, draw requests, certifications and deliverables from the administering agency for shortlisted awards. For scale, 5,000 agreements at an assumed 2 MB per packet add **10 GB**, excluding invoices. Keep payment, obligation, allocation and ceiling as separate fields.

## 3 · Federal grants, subgrants and transaction history

The existing local FAC database includes federal awards and pass-through amounts. The separate [FAC pass-through file](https://www.fac.gov/data/download/current/) measured **561,746,906 bytes** of CSV from its HTTP range response. Preserve the association with the exact audit report and award row. Confirm direction using the [data dictionary](https://www.fac.gov/data/download/current-dictionary/) before linking entities.

For [USAspending](https://api.usaspending.gov/docs/endpoints), use recipient location for Oregon, then supplement out-of-state primes by UEI or federal award ID. Geography alone misses some Oregon activity. These estimates count all recipient types and exclude contracts, other assistance categories, full responses and attachments.

| Federal fiscal window | Prime grants + subgrants | Gzip source | Source + indexed rows | Additional projected transaction rows | Extra transaction storage |
|---|---:|---:|---:|---:|---:|
| Oregon FY 2026 | 6,780 + 5,013 | 1–6 MB | 13–35 MB | 9,883 | 5–11 MB |
| Oregon FY 2022–26 | 21,871 + 27,694 | 5–25 MB | 55–149 MB | 56,311 | 31–62 MB |
| Oregon FY 2017–26 | 35,287 + 57,451 | 9–46 MB | 102–278 MB | 105,844 | 58–116 MB |
| US FY 2026 | 437,376 + 397,368 | 0.08–0.42 GB | 0.92–2.50 GB | 690,841 | 0.38–0.76 GB |
| US FY 2022–26 | 1,384,915 + 2,292,454 | 0.37–1.84 GB | 4.05–11.03 GB | 3,826,947 | 2.10–4.21 GB |
| US FY 2017–26 | 2,279,579 + 4,777,371 | 0.71–3.53 GB | 7.76–21.17 GB | 7,359,797 | 4.05–8.10 GB |

* Reproduce counts with [award count](https://github.com/fedspendingtransparency/usaspending-api/blob/master/usaspending_api/api_contracts/contracts/v2/search/spending_by_award_count.md) for awards and subawards. Use the grants category over each whole October–September window. Do not sum annual counts of overlapping awards. Use [download count](https://github.com/fedspendingtransparency/usaspending-api/blob/master/usaspending_api/api_contracts/contracts/v2/download/count.md) at transaction level for grant actions.
* Include [Treasury's grant codes](https://github.com/fedspendingtransparency/usaspending-api/blob/master/usaspending_api/awards/v2/lookups/lookups.py#L134-L141) 02–05, F001 and F002. The first four alone returned just 217,173 FY 2026 primes. Six returned 437,376, while the six-code subgrant result of 396,916 still differed from the broader 397,368 category. Reconcile before asserting completeness.
* Three [100-record pages](https://github.com/fedspendingtransparency/usaspending-api/blob/master/usaspending_api/api_contracts/contracts/v2/search/spending_by_award.md) per type in FY 2026 sampled IDs, UEIs, names, descriptions, dates, listing, agency and amount. Gzip averaged 98–497 bytes per prime and 55–119 per subgrant. Budget 100–500 bytes compressed plus 1,000–2,500 indexed. For a thinner transaction projection, use 50–100 compressed plus 500–1,000 indexed. A transaction may modify or deobligate an award. It cannot prove a disbursement.
* Start with local Oregon records and [filtered downloads](https://github.com/fedspendingtransparency/usaspending-api/blob/master/usaspending_api/api_contracts/contracts/v2/download/search.md). Check the current count limit before downloading. The observed limit was 500,000 rows. Look up national detail on demand and cache by award, action ID, modification, date and query scope. Preserve the response vintage and reconcile revisions before aggregating.

## 4 · Corporate relationships, lobbying and professional fundraising

* [Oregon active businesses](https://data.oregon.gov/Business/Active-Businesses-ALL/tckn-sxa6) had 1,601,663 rows for 574,121 registry numbers. [Active nonprofit corporations](https://data.oregon.gov/Business/Active-Nonprofit-Corporations/8kyv-b2kw) had 184,503 rows for 36,847 numbers. Three 1,000-row samples spread across each file imply **548 MB raw or 47 MB gzip** for all businesses and **40 MB raw or 4.1 MB gzip** for nonprofits. Both monthly would cost about **0.61 GB/year compressed** with overlap. Keep all businesses to find for-profit vendors. A shared agent or address carries little evidentiary weight. Use [dated filings](https://sos.oregon.gov/business/register/Pages/ordering-copies-help.aspx) to verify roles and control.
* [Oregon ethics filings](https://apps.oregon.gov/OGEC/EFS/Records) have public search. A [secondary directory](https://signaldata.org/or/lobbying/) counted 973 lobbyists, 1,193 clients and 2,986 pairs. Four quarters per person and client plus one registration snapshot would imply 11,650 records at an assumed 0.5–2 kB each, **6–23 MB/year** before documents. For federal filings use the existing [LDA API](https://lda.gov/api/openapi/v1/) on demand and observe [reuse and rate rules](https://lda.gov/api/tos/). Verify legal entities before connecting campaign or lobbying activity to an IRS filer.
* Six [California campaign CSVs](https://oag.ca.gov/charities/reports) for 2019–24 totaled **3.23 MB** by HTTP headers. That is a comparison point only. [Oregon campaign notices and financial reports](https://www.doj.state.or.us/charitable-activities/for-professional-fundraisers/for-professional-fundraisers/) require separate availability checks. No documented Oregon bulk feed was established.

For every on-demand lookup, distinguish a failed request, a genuine empty response and an unverified match. Store query scope, retrieval time and source identifiers. Send only necessary public identifiers to outside services. Keep investigative notes private.
