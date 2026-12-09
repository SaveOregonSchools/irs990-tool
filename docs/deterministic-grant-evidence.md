# Recipient evidence in staging

The evidence run reads the main and grant databases from **one sealed release**. It builds a separate review database under an ignored exports directory. It has no model calls, downloads, import option or production switch. The scheduled updater and the archived candidate ranks keep their current behavior.

## Build and verify

Run from a checkout of this branch with the project Python environment. Use the configured database paths and the XML root for that release. Supply the directory containing the corresponding four IRS BMF regional files and their download manifest. Use a new, private run directory for each release or rule revision.

~~~powershell
python stage_grant_evidence.py --step verify --db $env:IRS_DB_PATH --work-db $env:IRS_GRANT_WORK_DB_PATH --run-dir .\exports\evidence-run --xml-root $env:IRS_XML_ROOT --bmf-dir $bmfDirectory --workers 4 --min-free-gib 200
~~~

If the paths are only in the local configuration file, pass their absolute values as arguments. Both SQLite inputs are opened read-only and must be checkpointed. The run uses an exclusive lock inside the output directory. It checks space before chunks, reserves additional space before sorting indexes and stops if free space approaches the requested floor. Allow room for one compact evidence database and temporary sorting space. No copy of the main or grant database is needed.

The steps are cumulative. **collect** projects the payment identities, **index** builds dated legal names, BMF and direct donor evidence, **match** screens open payments and **verify** performs the remaining checks against original documents. Repeat the same command to resume. Checkpointed phases bind to their input files and logic. Verification rechecks XML bytes, duplicate counts and BMF file hashes. A completed run has a receipt in the evidence database and a verification.json file. Verify that the command succeeded and the input paths and timestamps in collection.json match the intended release before using any output. Keep the databases and all reports local.

## What qualifies

The unit of decision is a single organization payment. Only an unresolved deterministic payment with no filed or assigned EIN can enter the staging view. It must belong to a canonical filing and map to one legacy signature. Prior decisions, review histories, quarantine, exclusions, nonspecific labels, existing applied matches and contradictory siblings veto additions. A match on one payment never assigns an EIN to other members of a group.

| Rule | Positive evidence required |
|---|---|
| donor_and_return | Another donor reports the EIN for the same name and delivery point, and the recipient's own return supports the identity there. Both must be within one tax year. Ambiguous abbreviations require two other donors. |
| two_dated_returns | The recipient reports the same exact normalized legal name and address in the grant year and an adjacent year. A competing legal name elsewhere can veto this path. |
| two_donors_and_register | Two distinct nearby donor EINs confirm the same address and exact name of a single active BMF legal entry. A BMF alternate name alone never qualifies. |
| dated_delivery | The recipient's current-year legal name is exact. Two other donors corroborate a missing suite or equivalent unit notation. A street versus PO box requires three. City, state and ZIP must agree. At least one donor must be in the grant year. |
| second_office | Two recipient returns show the same legal address. Three independent donors across those two years report an exact payee name at a different numbered street address in the same city and ZIP. Conflicting suites and related legal entities can veto the result. |

The payment donor cannot vote for itself. Donor evidence comes from originally reported EINs. An inferred or model-generated EIN cannot supply a vote. The checks distinguish corporate suffixes from entity roles such as a hospital, its foundation, a chapter and its parent. The office checks exclude different stated units. Even a high name score cannot resolve an affiliate conflict. Ambiguous, overfull or incomplete blocks stay open.

Every proposed link requires the original target grant, its paid-group ordinal and raw-field fingerprint. Each supporting donor must pass the same checks. Recipient returns are checked against their own XML. The BMF path rechecks the legal name, status and address against the regional records. Missing or inconsistent evidence prevents the affected award. A deterministic control sample masks the reported EIN when generating nominations. Controls never enter the output view. Agreement with a reported EIN measures agreement with the donor, which can itself make a mistake.

## Check for additional support

After verification, the runner looks for evidence that played no part in selecting that payment. It checks for another donor EIN with a canonical original grant within two years for the same normalized recipient name, address and EIN. The original donor and every donor already used for that decision are excluded. A separate check looks within three years for another return with an exact normalized legal name and the same address or compatible suite. Each new document must pass XML verification.

The corroboration.json report lists each payment once. The groups are an additional donor, another return only, and original checks only. When both sources exist, both appear under the payment and the donor takes precedence in the totals. A repeated return is further evidence from the same organization. It does not constitute another independent donor. Missing extra support leaves the original proposal in place for review.

Repeat just this check with **--step corroborate** and the same input paths. Check the receipt against the completed verification before using a report. This step reads the staged links without modifying the overlay.

## Inspect the evidence

Open evidence.sqlite read-only. The link view includes the matching method and a JSON record containing filing IDs, hashes, grant ordinals and supporting returns or BMF rows. The originals.sqlite cache maps filing IDs to relative XML paths. The release databases remain the authority for the original payment and prior decision.

~~~sql
SELECT method, count(*) AS grants, sum(amount) AS dollars
FROM staged_grant_links GROUP BY method ORDER BY dollars DESC;

SELECT grant_id, label, amount, donor, recipient_ein, method, evidence
FROM staged_grant_links ORDER BY amount DESC, grant_id LIMIT 25;

SELECT grant_id, label, amount, reason, reported, live, live_name, competing_ein, witness
FROM staged_grant_review
WHERE reason IN ('self_link','reported_identity_conflict','contrary_donor_ein','historical_donor_ein')
ORDER BY amount DESC, grant_id LIMIT 50;
~~~

Review flags can overlap. A payment may have multiple competing EINs. Count each payment once when totaling exposure. Separate self-links where the donor explicitly reported its own EIN from inferences with a blank field. Near-date conflicts cover two years on either side of the grant. Older donor discrepancies cover three through five years and can indicate a merger or a name change. The reported-identity warning looks for an inconsistent legal name plus a conflicting direct report from another donor within one year. Check for fiscal sponsors, restricted funds and aggregate assistance before drawing a conclusion. No warning rewrites a prior adjudication.

The self_disclosure table isolates high-priority self-links where a missing EIN and the label suggest a privacy notice, a list, a group of recipients or a schedule reference. A verified ordinal confirms what the filing says. It does not prove that the filer paid itself or identify individual beneficiaries. Check the filing and its attachments before attributing any such amount to an organization.

### Handle aggregate payments in the resolver

The audit flags possible disclosures for inspection. The first pass and the final recipient view use a narrower rule. They recognize complete group descriptions, privacy notices, attachment references, and annual grant lists that repeat the grantor's name. The two verified program headings require the corresponding grantor name. A number followed by a plural noun can be a real organization name, so numeric descriptions have a separate, limited grammar.

When a disclosure lacks a usable third-party EIN, retain the filed name, any reported EIN, the original amounts (including missing amounts), and previous decisions. The first pass records `nonspecific_recipient`. In the final view, `filed_recipient_group` and `filed_attachment_reference` have no assigned recipient, even if an older applied decision or the donor's address suggested one. If the filer reported a usable third-party EIN, only an assignment agreeing with that EIN can survive this guard.

The v5 resolver policy rechecks the affected descriptions and changed aliases during an incremental upgrade. A v4 baseline needs only the newly covered descriptions. Older supported baselines also revisit earlier categories. Before promotion, compare old and new links by grant ID, inspect each lost named recipient against the filing, and check that downstream graph inputs agree with the final view. Keep the original records and adjudication history available for review.

For independent validation, read the original payment and each explicit donor report at its filed position. Compare both name and address lines, EIN, year, amounts and purpose. Count a donor only once per target. Search for contrary reports before picking a representative per donor. Distinguish previously unused evidence for that payment from sources unused across the entire batch. Separate a new exact match from a historical address, abbreviation or related entity that needs interpretation. A missing payee EIN limits what even a corroborated match can prove.

## Expand candidate lists for review

All screened payments can use the postcode search during matching. For a more expensive search of the held groups, run the separate review step after verification. The optional dollar filter applies to the full original signature amount, including any already resolved siblings. It has no effect on match eligibility. Omit the filter to include all eligible open groups. The optional limit selects the largest groups first.

~~~powershell
python stage_grant_candidate_review.py --work-db $env:IRS_GRANT_WORK_DB_PATH --run-dir .\exports\evidence-run --review-dir .\exports\evidence-review --min-group-dollars 100000 --workers 4 --min-free-gib 200
~~~

For a specific archived group, pass one or more **--signature** values in a separate review directory without a value filter. This mode can inspect prior decisions without changing them. A repeat run skips completed packets. Use a new review directory after the evidence or candidate search code changes. The summary distinguishes newly processed groups from cumulative counts.

The candidates.sqlite packets table retains the original order and records additional EINs separately. A weak list, an alias-only list, competing legal owners or an empty list triggers broader lookup. The search checks chartered university names and same-name overflow where the original list may have filled up. Packet details show legal owners next to the candidates and indicate when further leads were omitted. These are suggestions for investigation. Nothing in this command approves a link, changes the original ranking or triggers AI.

The optional legal_name_order field sorts the first page by legal-name agreement, retaining all 20 slots and the full overflow. The original order remains available for comparison. Prefer examining both lists when name and location point to different organizations. Never treat the first suggested EIN as an approval.

## Release boundary

Review the largest concentrations, check a fresh sample against independently obtained records, and track false assignments separately from abstentions. The staging overlay is deliberately outside the application views, monthly job and network graph. Promotion would require a separate reviewed change, provenance retention and downstream reconciliation.
