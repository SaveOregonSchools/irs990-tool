"""Post-selection conflict check. A tax subsection can trigger a hold, never a new EIN."""
import re

from release_bundle import require

# Bare digits, broad descriptions, 509(a) and grant-purpose fragments are ambiguous.
_SECTION = re.compile(r"501\s*(?:\(\s*C\s*\)|C)\s*(?:\(\s*([1-9][0-9]?)\s*\)|([1-9][0-9]?))", re.I | re.ASCII)


def subsection(raw):
    hit = _SECTION.fullmatch(str(raw or "").strip())
    if hit:
        n = int(hit[1] or hit[2])
        if n <= 29:
            return f"{n:02d}"
    return ""


def review(record, original, selected):
    """Use exact donor declarations and legal registry entries only, with no current-year inference."""
    if not selected:
        return ""
    grants = original["grants"]
    item = record["input"]
    require(selected in item["eids"] and original["verified"] and grants
            and all(g["verified"] and g["canonical"] == g["filing"] for g in grants)
            and sorted(g["id"] for g in grants) == sorted(item["ids"]), "Unverified grant selection")
    filed = {subsection(g.get("irc")) for g in grants} - {""}
    if not filed:
        return ""
    if len(filed) != 1:
        return "inconsistent_filed_subsections"
    bmf = {r["subsection"] for r in record["facts"]["candidates"][selected]["bmf"]
           if r["kind"] == "bmf_name" and re.fullmatch(r"0[1-9]|1[0-9]|2[0-9]", str(r.get("subsection") or ""))
           and isinstance(r["subsection"], str)}
    if bmf and filed != bmf:
        return "check_historical_subsection"
    return ""
