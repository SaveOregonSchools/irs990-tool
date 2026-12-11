"""Verify a single recipient row in large, plain IRS Schedule I documents.

Use read-only file mappings instead of allocating a complete XML document tree.
Unusual markup or ambiguous matches are outside this optional evidence source.
"""
from functools import lru_cache
from hashlib import sha256
import mmap
from xml.etree import ElementTree as ET
from xml.parsers.expat import ExpatError, ParserCreate

from grant_pilot_headers import _read_header
from grant_review_documents import _name, _address
from grant_evidence_keys import name_key

_MAX_FILE = 256 * 1024 * 1024
_OPEN, _CLOSE = b"<RecipientTable>", b"</RecipientTable>"


def _matching_row(node, row, amounts, amount):
    """Reject ambiguous fields, even when the first value agrees."""
    ids = node.findall("RecipientEIN")
    if not any((tag.text or "").strip() == row["ein"] for tag in ids):
        return False
    if (len(ids) != 1 or ids[0].text != row["ein"] or len(ids[0])
            or len(node.findall("RecipientBusinessName")) > 1
            or len(node.findall("USAddress")) > 1):
        raise ValueError("ambiguous recipient")
    for field in ("CashGrantAmt", "NonCashAssistanceAmt", "RecipientBusinessName/BusinessNameLine1Txt",
                  "RecipientBusinessName/BusinessNameLine2Txt", "USAddress/AddressLine1Txt",
                  "USAddress/AddressLine2Txt", "USAddress/CityNm", "USAddress/StateAbbreviationCd",
                  "USAddress/ZIPCd"):
        values = node.findall(field)
        if len(values) > 1 or any(len(value) for value in values):
            raise ValueError("ambiguous payment field")
    return (name_key(_name(node.find("RecipientBusinessName"))) == row["label"]
            and _address(node.find("USAddress")) == row["place"]
            and tuple(amount(node.findtext(k)) for k in ("CashGrantAmt", "NonCashAssistanceAmt")) == amounts)


def _schedule(data):
    """Check ancestry and plain EIN syntax once per file, without a DOM."""
    parser = ParserCreate()
    stack, seen = [], set()
    begin = end = None

    def start(tag, attrs):
        nonlocal begin
        if tag in ("ReturnHeader", "ReturnData", "IRS990ScheduleI"):
            parent = ["Return", "ReturnData"] if tag == "IRS990ScheduleI" else ["Return"]
            if stack != parent or tag in seen:
                raise ValueError("ambiguous schedule")
            seen.add(tag)
            if tag == "IRS990ScheduleI":
                begin = parser.CurrentByteIndex
        elif begin is not None and end is None:
            if ":" in tag:
                raise ValueError("unsupported schedule prefix")
            if tag == "RecipientTable" and len(stack) != 3:
                raise ValueError("nested recipient")
            if tag == "RecipientEIN":
                i = parser.CurrentByteIndex
                # The later byte search must not skip a duplicate serialized
                # with whitespace, attributes or numeric character references.
                if (len(stack) != 4 or stack[-1] != "RecipientTable"
                        or data[i:i+14] != b"<RecipientEIN>" or not data[i+14:i+23].isdigit()
                        or data[i+23:i+38] != b"</RecipientEIN>"):
                    raise ValueError("noncanonical recipient EIN")
        stack.append(tag)

    def finish(tag):
        nonlocal end
        stack.pop()
        if tag == "IRS990ScheduleI":
            end = parser.CurrentByteIndex

    parser.StartElementHandler, parser.EndElementHandler = start, finish
    for offset in range(0, len(data), 1048576):
        parser.Parse(data[offset:offset+1048576], False)
    parser.Parse(b"", True)
    if begin is None or end is None:
        raise ValueError("missing schedule")
    return begin, end


@lru_cache(maxsize=4096)
def _bound(path, size, digest):
    if not 0 < size <= _MAX_FILE:
        return None
    with path.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        try:
            header = _read_header(f).find("ReturnHeader")
        except (ValueError, ET.ParseError, ExpatError):
            return None
        if (header is None or len(header.findall("Filer")) != 1
                or len(header.findall("Filer/EIN")) != 1 or len(header.findall("TaxYr")) != 1
                or any(data.find(token) >= 0 for token in (b"<!", b"\0"))):
            return None
        try:
            begin, end = _schedule(data)
        except (ValueError, ExpatError, LookupError):
            return None
        if sha256(data).hexdigest() != digest:
            return None
        return begin, end, header.findtext("Filer/EIN"), header.findtext("TaxYr")


def verify_large(path, root, row, amounts, amount):
    """Only recognize a unique, complete paid row. Keep its XML location private."""
    stat = path.stat()
    stamp = stat.st_size, stat.st_mtime_ns
    if not 0 < stat.st_size <= _MAX_FILE:
        return None
    token = b"<RecipientEIN>" + row["ein"].encode("ascii") + b"</RecipientEIN>"
    matches = []
    with path.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        # NTFS writes can share both length and modified time. Bind cached
        # schedule boundaries and the donor to the bytes being searched.
        if len(data) != stat.st_size:
            return None
        digest = sha256(data).hexdigest()
        meta = _bound(path, len(data), digest)
        if not meta:
            return None
        start, end, donor, yr = meta
        if donor != row["donor"] or yr != str(row["year"]):
            return None
        pos = start
        for _ in range(129):
            i = data.find(token, pos, end)
            if i < 0:
                break
            pos = i + len(token)
            lo = data.rfind(_OPEN, max(start, i - 16384), i)
            hi = data.find(_CLOSE, pos, min(end, pos + 16384))
            if lo < 0 or hi < 0:
                return None
            node = ET.fromstring(data[lo:hi + len(_CLOSE)])
            if _matching_row(node, row, amounts, amount):
                matches.append(lo)
        else:
            return None
        if len(matches) != 1:
            return None
        # The byte offset is authoritative. Only plain, nonempty rows contribute
        # to this ordinal, so with additional tag forms omit the ordinal entirely.
        stop = matches[0]
        ordinal = 1
        for offset in range(start, stop, 1048576):
            edge = min(stop, offset + 1048576)
            block = data[offset:edge + len(_OPEN) - 1]
            ordinal += block.count(_OPEN)
        if data.find(b"<RecipientTable ", start, stop) != -1 or data.find(b"<RecipientTable/", start, stop) != -1:
            ordinal = None
    current = path.stat()
    if (current.st_size, current.st_mtime_ns) != stamp:
        return None
    return dict(row, ordinal=ordinal, offset=stop, path=path.relative_to(root).as_posix(), sha256=digest)
