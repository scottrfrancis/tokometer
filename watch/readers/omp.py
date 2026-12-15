"""oh-my-pi reader: tool calls from the session JSONL files.

Finds sessions the way the usage collector does (sessions_dir(), the main
transcript and a subagent's one folder down). A session's cwd and id come from
its type=="session" header; each assistant message carries provider and model,
and its content holds type=="toolCall" blocks {id, name, arguments}. A session
is local when the message's provider is in collectors.omp.self_hosted_providers().
Only files whose [mtime_ns, size] differ from state["files"] are read. An
unparseable line (a partial write) is skipped; the store dedups on the call id.
"""
from __future__ import annotations

import glob
import os
import shlex
from typing import Iterator, Optional

from collectors import omp as collector
from watch.model import ToolCall
from watch.readers._jsonl import changed_files, iter_records

HARNESS = collector.HARNESS

_KEYS = {
    "bash": ("shell", "command"),
    "read": ("read", "path"),
    "fetch": ("fetch", "url"),
    "web_fetch": ("fetch", "url"),
}

_RUNNERS = {"python": "python3 -c", "python3": "python3 -c", "py": "python3 -c",
            "js": "node -e", "javascript": "node -e", "node": "node -e"}


def _eval_text(args: dict) -> Optional[str]:
    """The shell line that would run an eval call's code."""
    code, lang = args.get("code"), str(args.get("language") or "python").strip()
    if not isinstance(code, str) or not code:
        return None
    runner = _RUNNERS.get(lang.lower())
    if runner:
        return "%s %s" % (runner, shlex.quote(code))
    return "%s %s" % (lang, code)


def _kind_text(name: str, args: dict) -> Optional[tuple]:
    if name == "eval":
        text = _eval_text(args)
        return ("shell", text) if text else None
    spec = _KEYS.get(name)
    if spec is None:
        return None
    text = args.get(spec[1])
    if not isinstance(text, str) or not text:
        return None
    return spec[0], text


def _files(root: str) -> list:
    return sorted(glob.glob(os.path.join(root, "*", "*.jsonl"))
                  + glob.glob(os.path.join(root, "*", "*", "*.jsonl")))


def _calls(path: str, machine: str, local: set) -> Iterator[ToolCall]:
    session_id = os.path.basename(path).rsplit("_", 1)[-1][:-len(".jsonl")]
    cwd = None
    for o in iter_records(path):
        if o.get("type") == "session":
            session_id = o.get("id") or session_id
            cwd = o.get("cwd") or cwd
            continue
        msg = o.get("message")
        if (o.get("type") != "message" or not isinstance(msg, dict)
                or msg.get("role") != "assistant"
                or not isinstance(msg.get("content"), list)):
            continue
        provider, model = msg.get("provider"), msg.get("model") or None
        for blk in msg["content"]:
            if not isinstance(blk, dict) or blk.get("type") != "toolCall" or not blk.get("id"):
                continue
            args = blk.get("arguments")
            kt = _kind_text(str(blk.get("name") or ""), args if isinstance(args, dict) else {})
            if kt is None:
                continue
            yield ToolCall(
                ts=o.get("timestamp") or "", machine=machine, harness=HARNESS,
                session_id=session_id, cwd=cwd, model=model,
                local_model=provider in local, kind=kt[0], text=kt[1],
                source_file=path, record_key=str(blk["id"]))


def read(state: dict, machine: str) -> Iterator[ToolCall]:
    files = _files(collector.sessions_dir())
    if not files:
        return
    local = collector.self_hosted_providers()
    for path in changed_files(files, state):
        try:
            calls = list(_calls(path, machine, local))
        except OSError:
            continue
        yield from calls
