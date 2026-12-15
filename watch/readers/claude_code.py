"""Claude Code reader: tool calls from the JSONL transcripts.

Finds transcripts the way the usage collector does (shared, realpath'd
projects/ dir, subagent files included). Only files whose [mtime_ns, size]
differ from state["files"] are read. A trailing line that fails to parse
(a partial write) is skipped; the file's state is still recorded, so the next
change reads it whole, and the store dedups on the call's uid.
"""
from __future__ import annotations

from typing import Iterator, Optional

from collectors import claude_code as cc
from watch.model import ToolCall
from watch.readers._jsonl import changed_files, iter_records

HARNESS = cc.HARNESS


def _kind_text(name: str, inp: dict) -> Optional[tuple]:
    if name in ("Bash", "Monitor"):
        text, kind = inp.get("command"), "shell"
    elif name == "WebFetch" or name.endswith("navigate"):
        text, kind = inp.get("url"), "fetch"
    elif name == "Read":
        text, kind = inp.get("file_path"), "read"
    else:
        return None
    if not isinstance(text, str) or not text:
        return None
    return kind, text


def _is_local(model: Optional[str]) -> bool:
    if not model or model == "<synthetic>":
        return False
    low = model.lower()
    return "claude" not in low and "anthropic" not in low


def _calls(path: str, machine: str) -> Iterator[ToolCall]:
    for o in iter_records(path):
        if o.get("type") != "assistant":
            continue
        msg = o.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        model = msg.get("model") or None
        for b in msg["content"]:
            if not isinstance(b, dict) or b.get("type") != "tool_use" or not b.get("id"):
                continue
            inp = b.get("input")
            kt = _kind_text(str(b.get("name") or ""), inp if isinstance(inp, dict) else {})
            if kt is None:
                continue
            yield ToolCall(
                ts=o.get("timestamp") or "", machine=machine, harness=HARNESS,
                session_id=o.get("sessionId"), cwd=o.get("cwd"), model=model,
                local_model=_is_local(model), kind=kt[0], text=kt[1],
                source_file=path, record_key=str(b["id"]))


def _paths() -> Iterator[str]:
    for pdir in cc.transcript_dirs(cc.config_roots()):
        yield from cc.transcripts(pdir)


def read(state: dict, machine: str) -> Iterator[ToolCall]:
    for path in changed_files(_paths(), state):
        try:
            calls = list(_calls(path, machine))
        except OSError:
            continue
        yield from calls
