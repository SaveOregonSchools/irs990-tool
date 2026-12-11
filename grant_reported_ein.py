"""One definition of a usable grantor-supplied EIN. Raw filings remain untouched."""
import re
from functools import lru_cache

PLACEHOLDER_EINS = {str(i) * 9 for i in range(10)} | {"123456789", "987654321"}


@lru_cache(maxsize=131072)
def reported_ein_validity_reason(value):
    text = str(value or "").strip()
    if not text:
        return "reported_ein_blank"
    if not re.fullmatch(r"[0-9]{2}-?[0-9]{7}", text):
        length = sum(c in "0123456789" for c in text)
        return f"reported_ein_invalid_length_{length}" if length != 9 else "reported_ein_invalid_format"
    digits = text.replace("-", "")
    if digits in PLACEHOLDER_EINS:
        return "reported_ein_placeholder_value"
    if digits.startswith("00"):
        return "reported_ein_invalid_00_prefix"
    return "ok"


@lru_cache(maxsize=131072)
def valid_ein(value):
    if not value or reported_ein_validity_reason(value) != "ok":
        return ""
    return str(value).strip().replace("-", "")
