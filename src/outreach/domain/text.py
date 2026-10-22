"""Text rules shared by brief, draft, gate and send. Pure.

STRICT RULE (operator, 2026-10-22): no em dash or en dash in any generated text, ever.
Generated text is sanitized, and the gate + send check reject anything that still has one.
"""

from __future__ import annotations

import re
from typing import Final

FORBIDDEN_DASHES: Final = ("\u2014", "\u2013")  # em dash, en dash
_SPACED = re.compile(r"\s*[\u2014\u2013]\s+|\s+[\u2014\u2013]\s*")
_WORD = re.compile(r"[A-Za-z0-9\u00C0-\u024F]+(?:['\u2019][A-Za-z]+)?")


def find_dashes(text: str) -> list[str]:
    return [d for d in FORBIDDEN_DASHES if d in text]


def sanitize_dashes(text: str) -> str:
    """Spaced dash -> comma; dash between words or numbers -> hyphen. Never leaves one behind."""
    out = _SPACED.sub(", ", text)
    return out.replace("\u2014", "-").replace("\u2013", "-")


def word_count(text: str) -> int:
    return len(_WORD.findall(text))
