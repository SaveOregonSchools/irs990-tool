"""Read-only inventory of unresolved Form 990-PF grant statement references.

Only filed payments count. A nearby file, a binary reference or an inline
explanation is a review lead, never a replacement recipient or allocation.
"""

from collections import defaultdict
import hashlib
import os
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from grant_review_intake import group_label
from scan_xml_sources import resolve_relative_path

_MAX_SOURCE = 32 * 1024 * 1024
_MAX_ENTRIES = 1_500_000
_MAX_FILES = 32
_PAID = "GrantOrContributionPdDurYrGrp"
_TOTAL = "TotalGrantOrContriPdDurYrAmt"
_GENERIC = re.compile(r"\b(?:GRANTS?|GRANTEES?|CONTRIBUTIONS? PAID|642\W*C)\b", re.I)
_INLINE = re.compile(r"(?:Statement|Election|Grants?Schedule|ExplanationAttachment)$", re.I)
_BINARY = re.compile(r"BinaryAttach|BinaryContent|AttachmentFile|PDFFile|AttachmentData", re.I)
_COMPANION = re.compile(r"\.(?:pdf|xml|tiff?|html?|txt|jpe?g|png|zip|gz|bin|xlsx?)$", re.I)


def _tag(node):
    return node.tag.rsplit("}", 1)[-1]


def _child(node, tag):
    return next((child for child in node if _tag(child) == tag), None)


def _text(node, tag):
    child = _child(node, tag)
    return (child.text or "").strip() if child is not None else ""


def _payee(node):
    name = _child(node, "RecipientBusinessName")
    if name is None:
        return _text(node, "RecipientPersonNm")
    return " ".join(filter(None, (_text(name, "BusinessNameLine1Txt"),
                                  _text(name, "BusinessNameLine2Txt"))))


def _indicators(root, header):
    declared = header.get("binaryAttachmentCnt")
    binary, references, inline = [], [], []
    for node in root.iter():
        tag = _tag(node)
        if _BINARY.search(tag):
            binary.append(tag)
        for attr, value in node.attrib.items():
            if "reference" in attr.lower() and _BINARY.search(value):
                references.append(dict(field=tag, ids=value.split()))
        document = node.get("documentId") and _INLINE.search(tag)
        if document or (tag in {"ExplanationTxt", "SupplementalInformationTxt", "StatementTxt"}
                        and _GENERIC.search(node.text or "")):
            inline.append(dict(field=tag, document_id=node.get("documentId", "")))
    return dict(binary_declared=int(declared) if declared and declared.isdigit() else None,
                binary_elements=binary, binary_references=references, inline_indicators=inline)


def _inspect(root, row):
    path = resolve_relative_path(root, row["path"])
    if path.stem != row["filing"] or path.suffix.lower() != ".xml":
        raise ValueError("filing_path_mismatch")
    with path.open("rb") as stream:
        raw = stream.read(_MAX_SOURCE + 1)
    if len(raw) > _MAX_SOURCE:
        raise ValueError("xml_limit")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != row["xml_sha256"]:
        raise ValueError("xml_hash_mismatch")
    if re.search(br"<!DOCTYPE|<!ENTITY", raw, re.I):
        raise ValueError("xml_declaration_blocked")
    tree = ET.fromstring(raw)
    header = _child(tree, "ReturnHeader")
    data = _child(tree, "ReturnData")
    if header is None or data is None or _child(header, "Filer") is None:
        raise ValueError("missing_header_or_return")
    if (_text(_child(header, "Filer"), "EIN") != row["donor"]
            or _text(header, "TaxYr") != str(row["year"])):
        raise ValueError("header_mismatch")
    forms = [node for node in data if _tag(node) == "IRS990PF"]
    if len(forms) != 1:
        raise ValueError("expected_one_990pf")
    sections = [n for n in forms[0] if _tag(n) == "SupplementaryInformationGrp"]
    if len(sections) != 1:
        raise ValueError("expected_one_paid_schedule")
    section = sections[0]
    payments = []
    for node in section:
        if _tag(node) != _PAID:
            continue
        name = _payee(node)
        kind = group_label(name) or ("named" if name else "unnamed")
        amount = _text(node, "Amt")
        payments.append(dict(ordinal=len(payments)+1, name=name, kind=kind,
                             amount=int(amount) if re.fullmatch(r"-?\d+", amount) else None,
                             purpose=_text(node, "GrantOrContributionPurposeTxt")))
    totals = [(n.text or "").strip() for n in section if _tag(n) == _TOTAL]
    stated = int(totals[0]) if len(totals) == 1 and re.fullmatch(r"-?\d+", totals[0]) else None
    total = sum(p["amount"] for p in payments) if all(p["amount"] is not None for p in payments) else None
    flags = []
    if total is None or stated is None:
        flags.append("incomplete_totals")
    elif total != stated:
        flags.append("paid_total_mismatch")
    indicators = _indicators(tree, header)
    if indicators["binary_declared"] or indicators["binary_elements"]:
        flags.append("binary_review")
    if indicators["inline_indicators"]:
        flags.append("inline_review")
    return dict(filing=row["filing"], donor=row["donor"], year=row["year"],
                period_end=_text(header, "TaxPeriodEndDt"),
                source_path=row["path"], source_sha256=digest,
                payment_rows=payments, stated_paid_total=stated, calculated_paid_total=total,
                totals_reconcile=None if stated is None or total is None else stated == total,
                flags=flags, companion_files=[], **indicators)


def _companions(root, filings, extra_dirs):
    # Never resolve a filename or URL supplied in the XML. Search only the
    # local source folders and caller-selected directories, one level deep.
    folders = {root, *(Path(p).resolve() for p in extra_dirs)}
    originals = set()
    for doc in filings.values():
        source = resolve_relative_path(root, doc["source_path"])
        folders.add(source.parent)
        originals.add(source)
    for folder in tuple(folders):
        for suffix in ("attachments", "statements", "pdf"):
            child = folder / suffix
            if child.is_dir() and child.resolve().parent == folder:
                folders.add(child.resolve())
    errors, scanned = [], 0
    by_id = {doc["filing"].split("_", 1)[0]: doc for doc in filings.values()}
    by_donor = defaultdict(list)
    for doc in filings.values():
        by_donor[doc["donor"]].append(doc)
    for folder in sorted(folders):
        try:
            with os.scandir(folder) as entries:
                for n, entry in enumerate(entries):
                    if n >= _MAX_ENTRIES:
                        errors.append(dict(folder=str(folder), flag="directory_limit"))
                        break
                    scanned += 1
                    if not _COMPANION.search(entry.name):
                        continue
                    filename = re.sub(r"(?<!\d)(\d{2})-(\d{7})(?!\d)", r"\1\2", entry.name)
                    digits = re.findall(r"\d{9,}", filename)
                    hits = [by_id[key] for key in digits if key in by_id]
                    for key in digits:
                        hits.extend(d for d in by_donor.get(key, ()) if str(d["year"]) in filename
                                    or (d["period_end"] and d["period_end"][:7].replace("-", "") in filename))
                    if not hits or not entry.is_file(follow_symlinks=False):
                        continue
                    path = Path(entry.path).resolve()
                    if path in originals or path.parent != folder:
                        continue
                    for doc in hits:
                        files = doc["companion_files"]
                        if len(files) >= _MAX_FILES:
                            errors.append(dict(folder=str(folder), flag="companion_limit"))
                            break
                        record = dict(path=str(path), size=path.stat().st_size)
                        if record["size"] <= _MAX_SOURCE:
                            with path.open("rb") as stream:
                                data = stream.read(_MAX_SOURCE + 1)
                            if len(data) == record["size"]:
                                record["sha256"] = hashlib.sha256(data).hexdigest()
                        if record not in files:
                            files.append(record)
        except OSError as error:
            errors.append(dict(folder=str(folder), flag=type(error).__name__))
    for doc in filings.values():
        if doc["companion_files"]:
            doc["flags"].append("companion_review")
            doc["companion_files"].sort(key=lambda r: r["path"])
    return dict(folders=sorted(map(str, folders)), entries_checked=scanned, limitations=errors)


def inventory(xml_root, cohorts, *, attachment_dirs=()):
    """Inventory originals.json mappings keyed by cohort. Return JSON-compatible data.

    Processing failures retain the unresolved reference. Named rows and return
    totals are counted once per filing even when several lines are on hold.
    """
    root = Path(xml_root).resolve()
    filings, refs, seen = {}, [], set()
    for cohort, records in sorted(cohorts.items()):
        for case, record in sorted(records.items()):
            for row in record["grants"]:
                label = " ".join(filter(None, (row.get("name1"), row.get("name2"))))
                if group_label(label) != "attachment":
                    continue
                fid, ordinal = row["filing"], row["ordinal"]
                if (fid, ordinal) in seen:
                    raise ValueError("duplicate_attachment_target")
                seen.add((fid, ordinal))
                ref = dict(cohort=cohort, case=case, grant_id=row["id"], filing=fid,
                           ordinal=ordinal, placeholder=label, amount=row["cash"], purpose=row.get("purpose"),
                           source_path=row["path"], source_sha256=row["xml_sha256"],
                           source_flags=row.get("flags", []), unresolved=True, verified=False, flags=[])
                refs.append(ref)
                try:
                    if not row["verified"] or row["canonical"] != fid:
                        raise ValueError("unverified_or_superseded")
                    if fid not in filings:
                        filings[fid] = _inspect(root, row)
                    doc = filings[fid]
                    if (doc["source_path"] != row["path"] or doc["source_sha256"] != row["xml_sha256"]
                            or doc["donor"] != row["donor"] or doc["year"] != row["year"]):
                        raise ValueError("inconsistent_filing")
                    if not 1 <= ordinal <= len(doc["payment_rows"]):
                        raise ValueError("missing_payment")
                    paid = doc["payment_rows"][ordinal-1]
                    if (paid["name"] != label or paid["amount"] is None or paid["amount"] != row["cash"]
                            or paid["purpose"] != (row.get("purpose") or "")):
                        raise ValueError("payment_mismatch")
                    ref["verified"] = True
                except (OSError, ET.ParseError, ValueError) as error:
                    ref["flags"].append(str(error) if isinstance(error, ValueError) else type(error).__name__)
    search = _companions(root, filings, attachment_dirs)
    documents = list(filings.values())
    named = [r for doc in documents for r in doc["payment_rows"] if r["kind"] == "named"]
    summary = dict(groups=len({(r["cohort"],r["case"]) for r in refs}), payments=len(refs),
                   verified=sum(r["verified"] for r in refs), unresolved=len(refs),
                   verified_placeholder_dollars=sum(r["amount"] for r in refs if r["verified"]),
                   filings=len(documents), donors=len({doc["donor"] for doc in documents}),
                   named_rows=len(named), named_dollars=sum(r["amount"] for r in named)
                   if all(r["amount"] is not None for r in named) else None,
                   reconciled=sum(doc["totals_reconcile"] is True for doc in documents),
                   zero_binary_declared=sum(doc["binary_declared"] == 0 for doc in documents),
                   binary_references=sum(bool(doc["binary_references"]) for doc in documents),
                   binary_documents=sum(bool(doc["binary_elements"]) for doc in documents),
                   inline_indicators=sum(bool(doc["inline_indicators"]) for doc in documents),
                   local_companions=sum(len(doc["companion_files"]) for doc in documents))
    return dict(summary=summary, search=search, unresolved_refs=refs, filings=filings)
