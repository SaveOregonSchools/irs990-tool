"""Post-selection DAF sponsor warning. Never choose, promote or replace a recipient.

Only an explicit donor-advised fund in the original payee triggers a lookup.
A disclosure contradiction is a reason to review the entire selection. A
missing, malformed or positive filing is not affirmative identity evidence.
"""

from pathlib import Path
import re
from xml.parsers import expat

from grant_evidence_keys import valid_ein
from grant_pilot_headers import _read_header, _text


_DAF = re.compile(r"\b(?:DAF|DONOR[\W_]+ADVISED[\W_]+FUNDS?)\b", re.I)
_SCHEDULE = {"DonorAdvisedFundsHeldCnt", "DonorAdvisedFundsContriAmt",
             "DonorAdvisedFundsGrantsAmt", "DonorAdvisedFundsVlEOYAmt"}
_INDICATOR = "DonorAdvisedFundInd"
_CANONICAL = """
    SELECT r.filing_id,r.source_file FROM canonical_by_ein_year c
    CROSS JOIN returns r ON r.filing_id=c.filing_id AND r.ein=c.ein AND r.tax_year=c.tax_year
    WHERE c.ein=? AND c.tax_year=? LIMIT 2
"""


def _disclosures(stream):
    """Inspect only Part IV and the separate DAF columns on Schedule D.

    Streaming avoids retaining the potentially large Schedule I grant tables.
    The separate 'other similar funds' columns do not describe DAFs.
    """
    parser = expat.ParserCreate(namespace_separator="}")
    stack, values, chunks = [], [], []
    positive = set()

    def start(tag, attrs):
        stack.append(tag.rsplit("}", 1)[-1])
        chunks.clear()

    def text(value):
        if len(stack) == 4 and (stack[-1] == _INDICATOR or stack[-1] in _SCHEDULE):
            chunks.append(value)

    def end(tag):
        if len(stack) == 4 and stack[:2] == ["Return", "ReturnData"]:
            form, name = stack[2:]
            if form == "IRS990" and name == _INDICATOR:
                raw = "".join(chunks).strip().lower()
                values.append({"0": False, "false": False, "1": True, "true": True, "x": True}.get(raw))
            elif form == "IRS990ScheduleD" and name in _SCHEDULE:
                raw = "".join(chunks).strip()
                if re.fullmatch(r"\+?\d+(?:\.\d+)?", raw) and re.search("[1-9]", raw):
                    positive.add(name)
        stack.pop()
        chunks.clear()

    def reject(*args):
        raise ValueError("unexpected_dtd")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.StartDoctypeDeclHandler = reject
    stream.seek(0)
    while block := stream.read(128 * 1024):
        parser.Parse(block, False)
    parser.Parse(b"", True)
    if len(values) != 1 or values[0] is None:
        return None, sorted(positive), "ambiguous_indicator" if values else "missing_indicator"
    return values[0], sorted(positive), ""


def _year(main, root, selected, year):
    rows = main.execute(_CANONICAL, (selected, year)).fetchall()
    result = dict(filing="", year=year, indicator=None, schedule_positive=[], issue="")
    if len(rows) != 1:
        result["issue"] = "ambiguous_return" if rows else "no_canonical_return"
        return result
    filing, source = rows[0]
    result["filing"] = filing
    try:
        if not source:
            raise ValueError("missing_source")
        path = (root / source).resolve(strict=True)
        if root not in path.parents or path.suffix.lower() != ".xml" or path.stem != filing:
            raise ValueError("unexpected_xml_path")
        with path.open("rb") as stream:
            header = _read_header(stream).find("ReturnHeader")
            if len(header.findall("Filer")) != 1 or valid_ein(_text(header, "Filer/EIN")) != selected:
                raise ValueError("ein_mismatch")
            if _text(header, "TaxYr", "TaxYear") != str(year):
                raise ValueError("year_mismatch")
            result["indicator"], result["schedule_positive"], result["issue"] = _disclosures(stream)
    except (OSError, expat.ExpatError, LookupError):
        result["issue"] = "unreadable_xml"
    except ValueError as exc:
        result["issue"] = str(exc)
    return result


def review(main, root, record, original, selected):
    """Check a selected EIN against the specific years of DAF-labeled payments.

    A blank hold means no attributable negative disclosure was found. Preserve
    every upstream hold and the original filed recipient, including on silence.
    """
    empty = dict(hold="", evidence=[])
    item = record["input"]
    if not selected or valid_ein(selected) != selected or not original.get("verified"):
        return empty
    ids = set(item["ids"])
    years = set()
    for row in original["grants"]:
        if (row["id"] not in ids or not row.get("verified") or not row.get("filing")
                or row["filing"] != row.get("canonical") or row["filing"] not in item["filings"]):
            continue
        payee = " ".join(t for t in (row.get("name1"), row.get("name2")) if t)
        if _DAF.search(payee) and type(row.get("year")) is int:
            years.add(row["year"])
    if not years:
        return empty
    root = Path(root).resolve()
    evidence = [_year(main, root, selected, y) for y in sorted(years)]
    negative = [r for r in evidence if r["indicator"] is False]
    hold = ""
    if negative:
        hold = ("daf_disclosure_conflict" if any(r["schedule_positive"] for r in negative)
                else "daf_sponsor_conflict")
    return dict(hold=hold, evidence=evidence)
