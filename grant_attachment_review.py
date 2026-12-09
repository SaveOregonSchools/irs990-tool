"""Reconcile an itemized attachment against one original paid-grant placeholder.

No file, database or network access. The caller verifies local source bytes and
supplies a trusted filing total for the same section, not a total inferred by
summing these rows. The original parent is always retained. Child rows are
explanatory only, even on a clean reconciliation. Never sum them with originals.
"""

import hashlib
import json
import re
from decimal import Decimal
from pathlib import PureWindowsPath

from grant_evidence_keys import name_key, valid_ein
from grant_review_intake import group_label


_ORIGIN = ("filing", "donor", "year", "xml_sha256", "section", "verified")
_BINDING = _ORIGIN + ("parent_id", "parent_ordinal", "path")
_AMOUNTS = ("cash", "noncash")
_ORIGINAL = _ORIGIN + _AMOUNTS + ("id", "ordinal", "canonical", "name1", "name2", "reported",
                                   "donor_name", "path", "group")
_DETAIL = _BINDING + _AMOUNTS + ("page", "row", "source_sha256", "name", "ein", "reported")
_SOURCE = _BINDING + ("sha256", "complete")
_PARTIAL = {"incomplete_attachment", "unallocated_balance"}
_HASH = re.compile(r"[a-f0-9]{64}")
_MONEY = re.compile(r"([0-9]{1,18})(?:\.([0-9]{1,2}))?")
_SUMMARY = re.compile(r"(?:(?:PAGE \d+|GRAND|PAGE|SUB) )?(?:TOTALS?|SUBTOTALS?)(?: .*)?"
                      r"|(?:GRANTS|CONTRIBUTIONS) PAID|(?:BALANCE )?(?:CARRIED|BROUGHT) FORWARD"
                      r"|OTHER|UNKNOWN|NONE|N A|ANONYMOUS")


def _snapshot(data, fields):
    # Store only facts used for the review. Decimal text survives a JSON trip.
    result = {}
    for field in fields:
        if field in data:
            value = data[field]
            if isinstance(value, (float, Decimal)):
                value = str(value)
            if type(value) not in (str, int, bool, type(None)):
                raise ValueError("Expected scalar attachment fields")
            result[field] = value
    return result


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _positive(value):
    return type(value) is int and value > 0


def _amount(record, holds):
    parts = []
    for key in _AMOUNTS:
        value = record.get(key)
        if value is None:
            parts.append(0)
            continue
        match = _MONEY.fullmatch(str(value))
        if not match:
            holds.add("invalid_amount")
            return None
        parts.append(int(match[1]) * 100 + int((match[2] or "").ljust(2, "0")))
    if not any(parts):
        holds.add("empty_or_zero_amount")
        return None
    return tuple(parts)


def _sum(values):
    if None in values:
        return None
    return tuple(sum(v[k] for v in values) for k in (0, 1))


def _display(value):
    return None if value is None else dict(cash_cents=value[0], noncash_cents=value[1])


def _digest(record):
    data = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _identity(row, name, donor, holds):
    label = name_key(name)
    if not label or not any(c.isalpha() for c in label) or group_label(name) or _SUMMARY.fullmatch(label):
        holds.add("unnamed_detail")
    raw = [_text(row.get(k)) for k in ("ein", "reported") if row.get(k) not in (None, "")]
    eins = {valid_ein(t) for t in raw}
    if "" in eins or len(eins) > 1:
        holds.add("invalid_or_conflicting_ein")
    if donor in eins:
        holds.add("self_link")
    return {("name", label)} | {("ein", ein) for ein in eins if ein}


def reconcile(parent, filing_total, siblings, items, *, source, document_total=None,
              review_rounding=False):
    """Return a JSON-safe, review-only ledger. Input amounts are dollars.

    parent and siblings are verified original grant dictionaries. filing_total
    contains cash/noncash for the *whole* same paid section. A trusted source
    binds filing, parent_id, xml_sha256, sha256, path, verified and complete.
    Each item needs page, row (one-based), name, source_sha256 and at least
    one amount. An EIN is optional. A money or identity collision is held,
    never automatically deduplicated. Non-scalar input fields are rejected.

    For a possible whole-dollar filing, pass the independently transcribed
    document_total (cash/noncash, page, row, source_sha256) and explicitly
    request review_rounding. This only labels the residual for review.
    """
    parent = _snapshot(parent, _ORIGINAL)
    filing_total = _snapshot(filing_total, _AMOUNTS + _ORIGIN)
    siblings = [_snapshot(r, _ORIGINAL) for r in siblings]
    items = [_snapshot(r, _DETAIL) for r in items]
    source = _snapshot(source, _SOURCE)
    if document_total is not None:
        document_total = _snapshot(document_total, _DETAIL)
    holds = set()
    donor = valid_ein(parent.get("donor"))
    filing = _text(parent.get("filing"))
    original_hash = _text(parent.get("xml_sha256"))
    attachment_hash = _text(source.get("sha256"))
    if (not filing or not donor or not _positive(parent.get("year")) or not 1900 <= parent["year"] <= 2200
            or not _HASH.fullmatch(original_hash)):
        holds.add("invalid_parent")
    if parent.get("reported") not in (None, ""):
        holds.add("preserve_reported_ein")
    path = _text(source.get("path"))
    if (source.get("verified") is not True or not _HASH.fullmatch(attachment_hash)
            or not path or "://" in path or path.startswith(("\\\\", "//"))
            or ".." in PureWindowsPath(path).parts):
        holds.add("unverified_source")
    if source.get("complete") is not True or not items:
        holds.add("incomplete_attachment")
    if (source.get("filing") != filing or source.get("xml_sha256") != original_hash
            or not _positive(source.get("parent_id")) or source["parent_id"] != parent.get("id")):
        holds.add("source_mismatch")

    binding = dict(filing=filing, donor=parent.get("donor"), year=parent.get("year"),
                   xml_sha256=original_hash, section=parent.get("section"),
                   parent_id=parent.get("id"), parent_ordinal=parent.get("ordinal"), path=path)

    def check_binding(row):
        if row.get("verified", True) is not True or any(
            k in row and (type(row[k]) is not type(v) or row[k] != v) for k, v in binding.items()
        ):
            holds.add("source_mismatch")

    check_binding(source)
    check_binding(filing_total)
    seen_ids, seen_ordinals, sibling_keys = set(), set(), set()
    original_amounts = []
    for i, row in enumerate([parent, *siblings]):
        gid, ordinal = row.get("id"), row.get("ordinal")
        if (row.get("verified") is not True or row.get("canonical") != filing
                or any(row.get(k) != parent.get(k) for k in _ORIGIN)
                or row.get("group") != parent.get("group")
                or not _positive(gid) or not _positive(ordinal)):
            holds.add("invalid_original")
        if gid in seen_ids or ordinal in seen_ordinals:
            holds.add("duplicate_original")
        seen_ids.add(gid)
        seen_ordinals.add(ordinal)
        amount = _amount(row, holds)
        original_amounts.append(amount)
        name = " ".join(filter(None, (_text(row.get("name1")), _text(row.get("name2")))))
        if not i:
            if not group_label(name):
                holds.add("not_a_placeholder")
        else:
            sibling_keys.update((key, sum(amount) if amount else None)
                                for key in _identity(row, name, donor, holds))

    page_rows, item_keys, amounts = set(), set(), []
    for row in items:
        check_binding(row)
        page, number = row.get("page"), row.get("row")
        if row.get("source_sha256") != attachment_hash:
            holds.add("source_mismatch")
        if not _positive(page) or not _positive(number):
            holds.add("invalid_pointer")
        if (page, number) in page_rows:
            holds.add("duplicate_pointer")
        page_rows.add((page, number))
        amount = _amount(row, holds)
        amounts.append(amount)
        name = _text(row.get("name"))
        if name and name_key(name) == name_key(_text(parent.get("donor_name"))):
            holds.add("self_link")
        # Equal value under the same name or reported EIN remains a possible
        # duplicate even if an extraction mislabeled the cash/noncash channel.
        keys = {(key, sum(amount) if amount else None) for key in _identity(row, name, donor, holds)}
        if keys & sibling_keys:
            holds.add("named_sibling_collision")
        if keys & item_keys:
            holds.add("duplicate_item")
        item_keys.update(keys)

    filed = _amount(filing_total, holds)
    original = _sum(original_amounts)
    if original is not None and filed is not None and original != filed:
        holds.add("filing_total_mismatch")
    parent_amount = original_amounts[0]
    itemized = _sum(amounts)
    printed = None
    if document_total is not None:
        check_binding(document_total)
        page, number = document_total.get("page"), document_total.get("row")
        if (document_total.get("source_sha256") != attachment_hash
                or not _positive(page) or not _positive(number) or (page, number) in page_rows):
            holds.add("invalid_document_total_source")
        printed = _amount(document_total, holds)
        if printed is None or printed != itemized:
            holds.add("document_total_mismatch")
    elif review_rounding is True:
        holds.add("missing_document_total")
    residual = None
    rounding = False
    if itemized is not None and parent_amount is not None:
        residual = tuple(a - b for a, b in zip(parent_amount, itemized))
        # Do not net opposite-sign errors or invent an unreported channel.
        # The attachment must balance to the cent before considering rounding.
        rounding = (review_rounding is True and not holds and printed == itemized
                    and all(v % 100 == 0 for v in parent_amount)
                    and 0 < sum(map(abs, residual)) < 50
                    and (min(residual) >= 0 or max(residual) <= 0)
                    and all(a or not b for a, b in zip(parent_amount, itemized)))
        if rounding:
            holds.add("rounding_review")
        else:
            if min(residual) < 0:
                holds.add("overallocated")
            if max(residual) > 0:
                holds.add("unallocated_balance")

    status = "hold" if holds - _PARTIAL else "partial" if holds else "reconciled_review"
    if rounding:
        status = "rounding_review"
    totals = dict(filing=_display(filed), original_rows=_display(original),
                  parent=_display(parent_amount), named_siblings=_display(_sum(original_amounts[1:])),
                  extracted=_display(itemized), document=_display(printed), residual=_display(residual),
                  net_addition=_display((0, 0)))
    ledger = dict(version=1, review_only=True, status=status, holds=sorted(holds), totals=totals,
                  parent=parent, filing_total=filing_total, siblings=siblings, source=source, rows=items,
                  document_total=document_total, review_rounding=review_rounding is True)
    ledger["sha256"] = _digest(ledger)
    return ledger


def verify(ledger, expected_sha256=None):
    """Check integrity, including a held ledger. Pin an external digest for authenticity.

    This does not attest that a PDF or a return was parsed correctly. A
    self-contained checksum alone cannot detect a rewritten and resealed input.
    """
    try:
        expected = reconcile(ledger["parent"], ledger["filing_total"], ledger["siblings"],
                             ledger["rows"], source=ledger["source"],
                             document_total=ledger["document_total"], review_rounding=ledger["review_rounding"])
        return (_digest(expected) == _digest(ledger)
                and (expected_sha256 is None or expected["sha256"] == expected_sha256))
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
