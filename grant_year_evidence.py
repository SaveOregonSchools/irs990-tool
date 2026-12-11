"""Collect recipient filing references for every payment year before XML verification."""

from release_bundle import require


def _canonical_refs(main, pairs):
    """Read only the requested (EIN, year) keys, once per batch of cases."""
    keys = sorted(pairs)
    found = {}
    for start in range(0, len(keys), 256):
        chunk = keys[start:start + 256]
        values = ",".join("(?,?)" for _ in chunk)
        # Force the small list of keys to drive lookups on the composite primary key.
        rows = main.execute(
            f"""WITH requested(ein, yr) AS (VALUES {values})
                SELECT c.ein, c.tax_year, c.filing_id
                FROM requested r CROSS JOIN canonical_by_ein_year c
                WHERE c.ein=r.ein AND c.tax_year=r.yr""",
            [part for key in chunk for part in key],
        )
        for ein, year, filing in rows:
            require(filing and (ein, year) not in found, "Ambiguous canonical filing")
            found[ein, year] = filing
    return found


def expand_years(main, records):
    """Add unsampled canonical references in place and return the number added.

    Call confirm_headers on these records before evaluating or displaying any
    candidate. Only that step may supply names, addresses and DBA evidence from
    the original XML. Keep sampled references (including potential conflicts),
    omission flags and aliases intact. Input filings cover targets and holdouts.
    """
    requests = []
    pairs = set()
    for record in records.values():
        item = record["input"]
        excluded = set(item["filings"])
        years = sorted({year + offset for year in item["years"] for offset in (-1, 0, 1)})
        for ein, candidate in record["facts"]["candidates"].items():
            refs = candidate["returns"]
            seen = {r["filing"] for r in refs}
            require(not seen.intersection(excluded), "Excluded filing in sampled evidence")
            requests.append((ein, years, excluded, refs, seen))
            pairs.update((ein, year) for year in years)

    found = _canonical_refs(main, pairs)
    added = 0
    for ein, years, excluded, refs, seen in requests:
        for year in years:
            filing = found.get((ein, year))
            if filing and filing not in excluded and filing not in seen:
                refs.append(dict(filing=filing, year=year))
                seen.add(filing)
                added += 1
    return added
