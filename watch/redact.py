"""Mask secrets in a command before it is stored.

Hosts survive: URL credentials are masked between the scheme and the `@`, and option
values are masked without touching the arguments around them.
"""
from __future__ import annotations

import re

MASK = "****"

# One shell word as an option value: quoted, or a bare run up to whitespace or an
# operator. A bare value never starts with "-", so `sort -u -r` keeps its flags.
_VALUE = r"""(?:'[^'\n]*'|"[^"\n]*"|(?!-)[^\s'";&|<>()]+)"""
_NOT_IN_WORD = r"(?<![\w-])"


def _mask_header(m: "re.Match[str]") -> str:
    """Keep a header's name and mask its value: `'X-Key: abc'` becomes `'X-Key: ****'`."""
    value = m.group(3)
    quote = value[0] if value[:1] in ("'", '"') else ""
    inner = value[1:-1] if quote else value
    name, colon, _ = inner.partition(":")
    masked = name + ": " + MASK if colon else MASK
    return m.group(1) + m.group(2) + quote + masked + quote


_HEADER = re.compile(_NOT_IN_WORD + r"(-H|--header)(\s+|=|(?=['\"]))(" + _VALUE + ")")

_RULES = [
    # URL credentials (scheme://user:pw@host, postgres://user:pw@host): keep scheme and host.
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/\s@'\"]+@"), r"\1" + MASK + "@"),
    # -u/--user and -b/--cookie values, and --password given as its own word.
    (re.compile(_NOT_IN_WORD + r"(-u|--user|-b|--cookie|--password|--passwd)(\s+|=)" + _VALUE),
     r"\1\2" + MASK),
    # mysql and friends take the password glued to -p: `mysql -pS3cret`.
    (re.compile(r"(?i)(\b(?:mysql|mysqldump|mysqladmin|mariadb(?:-dump)?)\b[^\n;&|]*?\s-p)"
                r"(?:'[^'\n]*'|\"[^\"\n]*\"|[^\s'\";&|<>()]+)"), r"\1" + MASK),
    # JSON-style "Authorization": "..." and "api_key": "..." pairs.
    (re.compile(r"(?i)([\"'](?:authorization|[a-z0-9_-]*(?:api[_-]?key|token|secret|passw(?:or)?d))"
                r"[\"']\s*:\s*[\"'])[^\"'\n]*"), r"\1" + MASK),
    # Header values: keep the header name, mask the rest up to a quote or line end.
    (re.compile(r"(?i)(authorization:\s*)[^\"'\n]+"), r"\1" + MASK),
    (re.compile(r"(?i)(bearer\s+)[^\s\"']+"), r"\1" + MASK),
    # key=value style assignments; the value is quoted or runs to &, whitespace or a quote.
    (re.compile(r"(?i)\b((?:[a-z0-9_]*)(?:api_key|apikey|key|token|secret|passwd|password)=)"
                r"(?:'[^'\n]*'|\"[^\"\n]*\"|[^&\s\"']+)"), r"\1" + MASK),
    # Known token shapes.
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}"), MASK),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]+"), MASK),
    (re.compile(r"glpat-[A-Za-z0-9_-]+"), MASK),
    (re.compile(r"xox[abp]-[A-Za-z0-9-]+"), MASK),
    (re.compile(r"AKIA[A-Z0-9]{16}"), MASK),
    # Any long unbroken token-like run.
    (re.compile(r"[A-Za-z0-9+/=_-]{33,}"), MASK),
]


def redact(text: str) -> str:
    text = _HEADER.sub(_mask_header, text)
    for pattern, repl in _RULES:
        text = pattern.sub(repl, text)
    return text


def snippet(text: str, limit: int = 300) -> str:
    """Redact first, then cut, so no key fragment survives at the cut."""
    out = redact(text)
    if len(out) > limit:
        return out[:limit] + "…"
    return out
