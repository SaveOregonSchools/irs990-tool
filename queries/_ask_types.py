"""Shared, bounded evidence returned by the read-only research adapters."""
from dataclasses import dataclass, field


@dataclass
class Answer:
    summary: str
    headers: list[str]
    rows: list[tuple]
    source: str
    notes: list[str] = field(default_factory=list)
    truncated: bool = False
    module: str = ""
    cohort: list[str] = field(default_factory=list)
