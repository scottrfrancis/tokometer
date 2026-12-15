"""OpenCode reader: tool calls from opencode.db.

The database comes from collectors.opencode.find_db() (OPENCODE_DB override)
and is opened read-only. A tool call is a `part` row whose JSON data has
type=="tool": {tool, callID, state:{input, time:{start}}}. Provider and model
sit on the part's message (data.providerID / data.modelID); the cwd is the
session's `directory`. The part table is read incrementally by rowid, with the
highest rowid seen kept in state["rowid"][db_path].

A session is local when its provider's baseURL in OpenCode's config
(provider.<id>.options.baseURL; OPENCODE_CONFIG or ~/.config/opencode/
opencode.json) passes collectors.omp.is_self_hosted. A provider with no
baseURL is not local; OpenCode has no built-in local providers.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from typing import Iterator, Optional

from collectors import omp
from collectors import opencode as collector
from watch.model import ToolCall

HARNESS = collector.HARNESS

# tool name -> (kind, input key). Other tools are skipped.
_KEYS = {
    "bash": ("shell", "command"),
    "shell": ("shell", "command"),
    "webfetch": ("fetch", "url"),
    "fetch": ("fetch", "url"),
    "read": ("read", "filePath"),
}
_FALLBACK = (("command", "shell"), ("url", "fetch"))
# Tools that write or search never become reads or fetches.
_NEVER = {"edit", "write", "patch", "multiedit", "apply_patch", "glob", "grep", "list", "task"}
_TERMINAL = ("completed", "error")
STALE_MS = 24 * 3600 * 1000   # a part untouched this long no longer holds the watermark


def _kind_text(tool: str, inp: dict) -> Optional[tuple]:
    spec = _KEYS.get(tool)
    if spec is not None:
        text = inp.get(spec[1])
        return (spec[0], text) if isinstance(text, str) and text else None
    if tool in _NEVER:
        return None
    for key, kind in _FALLBACK:
        text = inp.get(key)
        if isinstance(text, str) and text:
            return kind, text
    return None


def _config_path() -> str:
    if os.environ.get("OPENCODE_CONFIG"):
        return os.path.expanduser(os.environ["OPENCODE_CONFIG"])
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "opencode", "opencode.json")


def _local_providers() -> set:
    try:
        with open(_config_path(), encoding="utf-8") as f:
            providers = (json.load(f) or {}).get("provider") or {}
    except (OSError, ValueError, AttributeError):
        return set()
    out = set()
    for name, p in providers.items():
        url = ((p or {}).get("options") or {}).get("baseURL") if isinstance(p, dict) else None
        if isinstance(url, str) and url and omp.is_self_hosted(url):
            out.add(name)
    return out


def _iso(ms) -> str:
    try:
        dt = datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (dt.microsecond // 1000)


def _json(s) -> dict:
    try:
        o = json.loads(s)
    except (TypeError, ValueError):
        return {}
    return o if isinstance(o, dict) else {}


def read(state: dict, machine: str) -> Iterator[ToolCall]:
    db = collector.find_db()
    if not db or not os.path.exists(db):
        return
    last = state.setdefault("rowid", {}).get(db, 0)
    local = _local_providers()
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=30)
        try:
            con.execute("PRAGMA busy_timeout = 30000;")
            rows = con.execute(
                "SELECT p.rowid, p.id, p.session_id, p.time_created, p.data, p.time_updated, "
                "m.data, s.directory FROM part p "
                "LEFT JOIN message m ON m.id = p.message_id "
                "LEFT JOIN session s ON s.id = p.session_id "
                "WHERE p.rowid > ? ORDER BY p.rowid", (last,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return
    calls = []
    high = last
    now_ms = int(time.time() * 1000)
    held = False
    emitted = set(state.setdefault("emitted", {}).get(db, []))
    new_emitted = set()
    for rowid, pid, sid, created, pdata, updated, mdata, directory in rows:
        part = _json(pdata)
        if part.get("type") != "tool":
            if not held:
                high = rowid
            continue
        st = part.get("state") if isinstance(part.get("state"), dict) else {}
        if st.get("status") not in _TERMINAL:
            if not held and now_ms - int(updated or created or 0) < STALE_MS:
                held = True
            elif not held:
                high = rowid
            continue
        if not held:
            high = rowid
        else:
            new_emitted.add(pid)
        if pid in emitted:
            continue
        inp = st.get("input") if isinstance(st.get("input"), dict) else {}
        kt = _kind_text(str(part.get("tool") or ""), inp)
        if kt is None:
            continue
        msg = _json(mdata)
        start = (st.get("time") or {}).get("start") if isinstance(st.get("time"), dict) else None
        calls.append(ToolCall(
            ts=_iso(start or created), machine=machine, harness=HARNESS,
            session_id=sid, cwd=directory, model=msg.get("modelID") or None,
            local_model=msg.get("providerID") in local, kind=kt[0], text=kt[1],
            source_file=db, record_key=str(pid)))
    state["rowid"][db] = high
    state["emitted"][db] = sorted(new_emitted)
    yield from calls
