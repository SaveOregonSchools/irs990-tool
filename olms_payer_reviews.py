"""Check locally retained LM-2 name-and-address cells for reviewed bulk rows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re


def _text(value):
    return " ".join(value.split())


class _ReportCells(HTMLParser):
    """Read leaf table cells in document order, preserving address line breaks."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.open_cells = []
        self.cells = []
        self.titles = []
        self.title = ""
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.title = ""
            self.in_title = True
        elif tag == "table" and self.open_cells:
            self.open_cells[-1][0] = True
        elif tag in ("td", "th"):
            self.open_cells.append([False, [""]])
        elif tag == "br" and self.open_cells:
            self.open_cells[-1][1].append("")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        if self.open_cells:
            self.open_cells[-1][1][-1] += data

    def handle_endtag(self, tag):
        if tag == "title":
            self.titles.append(_text(self.title))
            self.in_title = False
        elif tag in ("td", "th") and self.open_cells:
            nested, lines = self.open_cells.pop()
            if not nested:
                self.cells.append(tuple(_text(v) for v in lines))


def _receipt_payers(cells):
    labels = ("Type or Classification (B)", "Total Itemized Transactions with this Payee/Payer",
              "Total Non-Itemized Transactions with this Payee/Payer",
              "Total of All Transactions with this Payee/Payer for This Schedule")
    payers = set()
    other_receipts = False
    address = None
    fields = {}
    for cell, following in zip(cells, cells[1:]):
        text = _text(" ".join(cell))
        if re.match(r"^SCHEDULE \d+\b", text, re.I):
            other_receipts = text.upper() == "SCHEDULE 14 - OTHER RECEIPTS"
            address = None
        if not other_receipts:
            continue
        if text == "Name and Address (A)":
            address = following if len(following) == 6 else None
            fields = {}
        elif address and text in labels:
            # Repeated labels or an unrecognized dollar notation need source review.
            if text in fields or len(following) != 1:
                address = None
                continue
            value = following[0]
            if text != labels[0]:
                if not re.fullmatch(r"\$-?(?:\d+|\d{1,3}(?:,\d{3})+)", value):
                    address = None
                    continue
                value = int(value[1:].replace(",", ""))
            fields[text] = value
            if len(fields) == len(labels):
                payers.add((*address, *(fields[label] for label in labels)))
                address = None
    return frozenset(payers)


@dataclass(frozen=True)
class FiledAddressReview:
    report_id: int
    file_number: int
    period_end: str
    payers: frozenset
    reason: str


def load_reviews(path: Path | None) -> dict:
    if path is None:
        return {}
    path = Path(path)
    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    if manifest.get("format") != "olms_filed_payer_addresses_v1" or not isinstance(manifest.get("reviews"), list):
        raise ValueError("Invalid filed payer address review manifest.")
    reviews = {}
    for item in manifest["reviews"]:
        raw_sha, schema_sha, report_sha = (item[k] for k in ("raw_sha256", "schema_sha256", "report_sha256"))
        if not all(isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v) for v in (raw_sha, schema_sha, report_sha)):
            raise ValueError("Invalid checksum in a filed payer address review.")
        key = (int(item["source_year"]), schema_sha, raw_sha)
        if key in reviews:
            raise ValueError("Two filed payer address reviews specify the same original record.")
        report_id = int(item["report_id"])
        file_number = str(item["file_number"])
        if report_id <= 0 or not re.fullmatch(r"\d{3}-\d{3}", file_number):
            raise ValueError("Invalid LM-2 filing identifiers.")
        date_text = date.fromisoformat(item["period_end"]).strftime("%m/%d/%Y")
        report = (path.parent / item["report_file"]).read_bytes()
        if hashlib.sha256(report).hexdigest() != report_sha:
            raise ValueError(f"Filed payer report checksum changed for report {report_id}.")
        parser = _ReportCells()
        try:
            html = report.decode("utf-8-sig")
        except UnicodeDecodeError:
            html = report.decode("cp1252")
        parser.feed(html)
        parser.close()
        payers = _receipt_payers(parser.cells)
        if set(parser.titles) != {f"{file_number} (LM2) {date_text}"} or not payers:
            raise ValueError(f"Filed payer report {report_id} has the wrong filing or lacks Schedule 14 payer details.")
        url = f"https://olmsapps.dol.gov/query/orgReport.do?rptForm=LM2Form&rptId={report_id}"
        reason = f"Address fields confirmed in {url}. Report SHA-256 {report_sha}. Original row SHA-256 {raw_sha}."
        reviews[key] = FiledAddressReview(report_id, int(file_number.replace("-", "")), item["period_end"],
                                         payers, reason)
    return reviews
