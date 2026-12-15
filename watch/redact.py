"""Mask secrets in a command before it is stored."""
from __future__ import annotations

import re

MASK = "****"

_RULES = [
    # Header values: keep the header name, mask the rest up to a quote or line end.
    (re.compile(r"(?i)(authorization:\s*)[^\"'\n]+"), r"\1" + MASK),
    (re.compile(r"(?i)(bearer\s+)[^\s\"']+"), r"\1" + MASK),
    # key=value style assignments, value runs to &, whitespace or a quote.
    (re.compile(r"(?i)\b((?:[a-z0-9_]*)(?:api_key|apikey|key|token|secret|passwd|password)=)[^&\s\"']+"),
     r"\1" + MASK),
    # Known token shapes.
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}"), MASK),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]+"), MASK),
    (re.compile(r"xox[abp]-[A-Za-z0-9-]+"), MASK),
    (re.compile(r"AKIA[A-Z0-9]{16}"), MASK),
    # Any long unbroken token-like run.
    (re.compile(r"[A-Za-z0-9+/=_-]{33,}"), MASK),
]


def redact(text: str) -> str:
    for pattern, repl in _RULES:
        text = pattern.sub(repl, text)
    return text


def snippet(text: str, limit: int = 300) -> str:
    """Redact first, then cut, so no key fragment survives at the cut."""
    out = redact(text)
    if len(out) > limit:
        return out[:limit] + "…"
    return out
