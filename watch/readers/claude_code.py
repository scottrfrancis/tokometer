"""Claude Code reader: tool calls from the JSONL transcripts.

Finds transcripts the way the usage collector does (shared, realpath'd
projects/ dir, subagent files included). Only files whose [mtime_ns, size]
differ from state["files"] are read. A trailing line with no newline or that
fails to parse is skipped; the file's state is still recorded, so the next
change reads it whole, and the store dedups on the call's uid.
"""
from __future__ import annotations

import json
import os
from typing import Iterator, Optional

from collectors import claude_code as cc
from watch.model import ToolCall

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
    return bool(model) and model != "<synthetic>" and not model.startswith("claude-")


def _lines(path: str) -> Iterator[dict]:
    with open(path, "rb") as fh:
        data = fh.read()
    raw = data.split(b"\n")
    if raw and raw[-1] != b"":
        raw = raw[:-1]  # no final newline: the harness may still be writing it
    for b in raw:
        if not b.strip():
            continue
        try:
            o = json.loads(b.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(o, dict):
            yield o


def _calls(path: str, machine: str) -> Iterator[ToolCall]:
    for o in _lines(path):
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


def read(state: dict, machine: str) -> Iterator[ToolCall]:
    seen = state.setdefault("files", {})
    for pdir in cc.transcript_dirs(cc.config_roots()):
        for path in cc.transcripts(pdir):
            try:
                st = os.stat(path)
                sig = [st.st_mtime_ns, st.st_size]
                if seen.get(path) == sig:
                    continue
                calls = list(_calls(path, machine))
            except OSError:
                continue
            seen[path] = sig
            yield from calls
