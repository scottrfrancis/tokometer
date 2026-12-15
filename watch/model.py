from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class ToolCall:
    """One tool call read from an agent transcript.

    kind is "shell", "fetch" or "read". record_key is unique within
    source_file."""
    ts: str
    machine: str
    harness: str
    session_id: Optional[str]
    cwd: Optional[str]
    model: Optional[str]
    local_model: bool
    kind: str
    text: str
    source_file: str
    record_key: str


@dataclass(frozen=True)
class Hit:
    rule: str
    severity: str
    target: str
