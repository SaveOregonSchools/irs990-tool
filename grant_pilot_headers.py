"""Verify pilot candidate return identities against local IRS XML headers only."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.parsers import expat

from grant_evidence_keys import name_key, site, valid_ein
from rebuild_irs990_slim_clean import filer_matching_names


class _Complete(Exception):
    """Stop Expat immediately after the first direct ReturnHeader."""


def _read_header(stream):
    parser = expat.ParserCreate(namespace_separator="}")
    tree = ET.TreeBuilder()
    stack = []

    def start(tag, attrs):
        tag = tag.rsplit("}", 1)[-1]
        if (not stack and tag != "Return") or (len(stack) == 1 and tag != "ReturnHeader"):
            raise ValueError("missing_header")
        stack.append(tag)
        tree.start(tag, {})

    def end(tag):
        tree.end(stack.pop())
        if len(stack) == 1:
            tree.end("Return")
            raise _Complete

    def reject(*args):
        raise ValueError("unexpected_dtd")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = tree.data
    parser.StartDoctypeDeclHandler = reject
    try:
        for _ in range(32):
            chunk = stream.read(8192)
            if not chunk:
                raise ValueError("missing_header")
            parser.Parse(chunk, False)
    except _Complete:
        return tree.close()
    raise ValueError("oversized_header")


def _text(parent, *names):
    found = [" ".join((node.text or "").split()) for name in names for node in parent.findall(name)]
    if len(found) > 1:
        raise ValueError("ambiguous_header")
    return found[0] if found else ""


def _verify(job):
    root, filing, source, db_ein, db_year, expected = job
    row = dict(name="", dba="", ein="", year=None, place="", path="", issue="")
    try:
        if not source:
            raise ValueError("missing_source")
        raw = Path(source)
        path = (raw if raw.is_absolute() else root / raw).resolve(strict=True)
        if root not in path.parents or path.suffix.lower() != ".xml" or path.stem != filing:
            raise ValueError("unexpected_xml_path")
        row["path"] = path.relative_to(root).as_posix()
        with path.open("rb") as stream:
            doc = _read_header(stream)
        header = doc.find("ReturnHeader")
        if len(header.findall("Filer")) != 1:
            raise ValueError("ambiguous_filer")
        filer = header.find("Filer")
        year = _text(header, "TaxYr", "TaxYear")
        row["year"] = int(year) if year.isdigit() and len(year) == 4 else None
        row["ein"] = valid_ein(_text(filer, "EIN"))
        if not row["ein"] or row["ein"] != db_ein:
            raise ValueError("ein_mismatch")
        if not row["year"] or row["year"] != db_year:
            raise ValueError("year_mismatch")
        if expected != {(row["ein"], row["year"])}:
            raise ValueError("candidate_mismatch")
        if len(filer.findall("BusinessName") + filer.findall("Name")) != 1:
            raise ValueError("ambiguous_business_name")
        first = _text(filer, "BusinessName/BusinessNameLine1Txt", "Name/BusinessNameLine1Txt")
        if not first:
            raise ValueError("missing_name")
        _text(filer, "BusinessName/BusinessNameLine2Txt", "Name/BusinessNameLine2Txt")
        # Use the importer's distinction between a continuation line and an
        # explicit DBA. Do not trust the database's legacy dba_name column.
        legal, dba = filer_matching_names(doc, first)
        row["name"], row["dba"] = legal, dba or ""
        if len(filer.findall("USAddress")) > 1:
            raise ValueError("ambiguous_address")
        row["place"] = site(
            _text(filer, "USAddress/AddressLine1Txt"),
            _text(filer, "USAddress/AddressLine2Txt"),
            _text(filer, "USAddress/CityNm"),
            _text(filer, "USAddress/StateAbbreviationCd"),
            _text(filer, "USAddress/ZIPCd", "USAddress/ZipCd"),
        )
    except FileNotFoundError:
        row["issue"] = "missing_xml"
    except (OSError, expat.ExpatError, LookupError):
        row["issue"] = "unreadable_xml"
    except ValueError as error:
        row["issue"] = str(error)
    return filing, row


def _refresh(case, verified):
    old = case["input"].get("aliases", {})
    aliases = {}
    for ein, candidate in case["facts"]["candidates"].items():
        kept = []
        seen = set()
        missing = set()
        names = [b["name"] for b in candidate["bmf"] if b["kind"] == "bmf_sort_name"]
        for item in candidate["returns"]:
            filing = item["filing"]
            checked = verified[filing]
            if checked["issue"]:
                missing.add(filing)
                continue
            if filing in seen:
                continue
            seen.add(filing)
            common = dict(filing=filing, year=checked["year"], place=checked["place"])
            kept.append(dict(**common, kind="returns_org_name", name=checked["name"]))
            if checked["dba"]:
                names.append(checked["dba"])
                kept.append(dict(**common, kind="returns_dba_name", name=checked["dba"]))
        candidate["returns"] = kept
        if missing:
            candidate.setdefault("omitted", {})["unverified_headers"] = len(missing)
        if old.get(ein):
            for name in names:
                if name and name_key(name) == name_key(old[ein]):
                    aliases[ein] = name
                    break
    case["input"]["aliases"] = aliases


def confirm_headers(main, xml_root, audit):
    """Correct in-memory audit facts and return filing -> verified header.

    An empty issue confirms the file stem, XML EIN and year against both
    main.returns and every displayed candidate reference. A blank place means
    there is no complete US delivery site. No grant body, decision or key is
    read. Each unique filing is read once, with bounded batches, and there is
    no cache across runs or across roots.
    """
    root = Path(xml_root).resolve(strict=True)
    expected = defaultdict(set)
    for case in audit.values():
        for ein, c in case["facts"]["candidates"].items():
            for item in c["returns"]:
                expected[item["filing"]].add((ein, item["year"]))
    verified = {}
    filings = sorted(expected)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for n in range(0, len(filings), 256):
            batch = filings[n:n + 256]
            marks = ",".join("?" for _ in batch)
            rows = main.execute(
                "SELECT filing_id,source_file,ein,tax_year FROM returns "
                f"WHERE filing_id IN ({marks})", batch,
            )
            lookup = {fid: (source, ein, year) for fid, source, ein, year in rows}
            jobs = [(root, fid, *lookup.get(fid, (None, None, None)), expected[fid]) for fid in batch]
            verified.update(pool.map(_verify, jobs))
    for case in audit.values():
        _refresh(case, verified)
    return verified


def confirm_year_headers(main, xml_root, audit):
    """Verify each candidate's dated evidence before any review or ranking."""
    from grant_year_evidence import expand_years

    expand_years(main, audit)
    return confirm_headers(main, xml_root, audit)
