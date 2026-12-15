"""OpenClaw reader: tool calls from the agent event stores and cold archives.

Databases come from collectors.openclaw.agent_dbs() and are opened read-only.
Each transcript_events row holds one event as JSON (event_json) or zstd
(event_zstd); both go through collectors.openclaw.decompress, which only
decodes. An assistant event's content holds type=="toolCall" blocks
{id, name, arguments}; provider and model sit on the message, and the cwd on
the session's own type=="session" event. The table is read incrementally by
rowid, kept in state["rowid"][db_path].

Older sessions have no body in the table: their events sit in
agents/<agent>/sessions/cold/<name>.jsonl.zst, one {"kind": ...} object a line;
kind=="event" lines carry row.event_json. An archive is read whole when its
[mtime_ns, size] differ from state["files"]. The store dedups on the call id.

Mapping: exec.command is shell, read.path is read. dispatch_action and
tool_call carry the real tool as `id` and its arguments as `args`; they are
unwrapped one level and mapped the same way. exec's workdir overrides the cwd.

A session is local when its provider's baseUrl, from openclaw.json
models.providers or the agent's models.json providers, passes
collectors.omp.is_self_hosted. A provider with no baseUrl is not local.
"""
from __future__ import annotations

import glob
import importlib.util
import json
import os
import shutil
import sqlite3
from typing import Iterator, Optional

from collectors import omp
from collectors import openclaw as collector
from watch.model import ToolCall
from watch.readers._util import iso_ms
from watch.readers._jsonl import changed_files

HARNESS = collector.HARNESS

# the decoder shells out to zstd with a timeout; the exception is reached through
# its module so watch/ imports no subprocess
_TIMEOUT = collector.subprocess.TimeoutExpired
_WRAPPERS = ("dispatch_action", "tool_call")
_KEYS = {"exec": ("shell", "command"), "read": ("read", "path")}


def _load(path) -> dict:
    try:
        with open(str(path), encoding="utf-8") as f:
            o = json.load(f)
    except (OSError, ValueError):
        return {}
    return o if isinstance(o, dict) else {}


def _local_providers(db_dir) -> set:
    out = set()
    sources = (_load(collector.openclaw_home() / "openclaw.json").get("models"),
               _load(os.path.join(str(db_dir), "models.json")))
    for src in sources:
        providers = src.get("providers") if isinstance(src, dict) else None
        if not isinstance(providers, dict):
            continue
        for name, p in providers.items():
            url = p.get("baseUrl") if isinstance(p, dict) else None
            if isinstance(url, str) and url and omp.is_self_hosted(url):
                out.add(name)
    return out


def _unwrap(name: str, args: dict) -> tuple:
    if name in _WRAPPERS:
        inner = args.get("args")
        return str(args.get("id") or ""), inner if isinstance(inner, dict) else {}
    return name, args


def _kind_text(name: str, args: dict) -> Optional[tuple]:
    name, args = _unwrap(name, args)
    spec = _KEYS.get(name)
    if spec is None:
        return None
    text = args.get(spec[1])
    if not isinstance(text, str) or not text:
        return None
    workdir = args.get("workdir") if name == "exec" else None
    return spec[0], text, workdir if isinstance(workdir, str) and workdir else None


def _event(raw) -> dict:
    try:
        o = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return o if isinstance(o, dict) else {}


def _calls(event: dict, created_ms, cwd: Optional[str], session_id: Optional[str],
           machine: str, local: set, source: str) -> Iterator[ToolCall]:
    msg = event.get("message")
    if (event.get("type") != "message" or not isinstance(msg, dict)
            or msg.get("role") != "assistant" or not isinstance(msg.get("content"), list)):
        return
    for blk in msg["content"]:
        if not isinstance(blk, dict) or blk.get("type") != "toolCall" or not blk.get("id"):
            continue
        args = blk.get("arguments")
        kt = _kind_text(str(blk.get("name") or ""), args if isinstance(args, dict) else {})
        if kt is None:
            continue
        yield ToolCall(
            ts=event.get("timestamp") or iso_ms(created_ms), machine=machine, harness=HARNESS,
            session_id=session_id, cwd=kt[2] or cwd, model=msg.get("model") or None,
            local_model=msg.get("provider") in local, kind=kt[0], text=kt[1],
            source_file=source, record_key=str(blk["id"]))


def _can_decode() -> bool:
    return importlib.util.find_spec("zstandard") is not None or shutil.which("zstd") is not None


def _body(event_json, event_zstd, can_decode: bool):
    """The event text, "" for a bodiless row, None when it needs a decoder we lack."""
    if event_json is not None:
        return event_json
    if event_zstd is None:
        return ""
    if not can_decode:
        return None
    try:
        return collector.decompress(bytes(event_zstd))
    except collector.DecodeError:
        return ""
    except _TIMEOUT:
        return None          # transient: hold the watermark and retry


def _read_db(db: str, state: dict, machine: str) -> Iterator[ToolCall]:
    rowids = state.setdefault("rowid", {})
    last = rowids.get(db, 0)
    local = _local_providers(os.path.dirname(db))
    can_decode = _can_decode()
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=30)
    except sqlite3.Error:
        return
    cwds: dict = {}
    try:
        con.execute("PRAGMA busy_timeout = 30000;")
        cur = con.execute(
            "SELECT rowid, session_id, event_json, event_zstd, created_at "
            "FROM transcript_events WHERE rowid > ? ORDER BY rowid", (last,))
        for rowid, sid, ej, ez, created in cur:
            raw = _body(ej, ez, can_decode)
            if raw is None:      # no decoder: hold the watermark for a later run
                break
            ev = _event(raw) if raw else {}
            if sid not in cwds:
                cwds[sid] = _session_cwd(con, sid, can_decode)
            yield from _calls(ev, created, cwds[sid], sid, machine, local, db)
            rowids[db] = rowid   # advanced once the row's calls are handed over
    except sqlite3.Error:
        return
    finally:
        con.close()


def _session_cwd(con, sid, can_decode: bool) -> Optional[str]:
    row = con.execute("SELECT event_json, event_zstd FROM transcript_events "
                      "WHERE session_id = ? ORDER BY seq LIMIT 1", (sid,)).fetchone()
    if row is None:
        return None
    raw = _body(row[0], row[1], can_decode)
    ev = _event(raw) if raw else {}
    cwd = ev.get("cwd") if ev.get("type") == "session" else None
    return cwd if isinstance(cwd, str) and cwd else None


def _archive_calls(path: str, machine: str, local: set) -> Iterator[ToolCall]:
    with open(path, "rb") as fh:
        blob = fh.read()
    text = collector.decompress(blob).decode("utf-8", "replace")
    session_id = os.path.basename(path).split(".")[0]
    cwd = None
    for line in text.split("\n"):
        o = _event(line) if line.strip() else {}
        kind = o.get("kind")
        if kind == "header":
            session_id = o.get("sessionId") or session_id
            continue
        row = o.get("row")
        if kind != "event" or not isinstance(row, dict):
            continue
        ev = _event(row.get("event_json"))
        if ev.get("type") == "session":
            cwd = ev.get("cwd") or cwd
            session_id = ev.get("id") or session_id
            continue
        yield from _calls(ev, row.get("created_at"), cwd, session_id, machine, local, path)


def read(state: dict, machine: str) -> Iterator[ToolCall]:
    dbs = [str(p) for p in collector.agent_dbs()]
    for db in dbs:
        yield from _read_db(db, state, machine)
    root = str(collector.openclaw_home())
    archives = sorted(glob.glob(os.path.join(root, "agents", "*", "sessions", "cold", "*.jsonl.zst")))
    if not archives:
        return
    failed = []
    for path in changed_files(archives, state):
        agent_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(path))), "agent")
        try:
            calls = list(_archive_calls(path, machine, _local_providers(agent_dir)))
        except (OSError, collector.DecodeError, _TIMEOUT):
            failed.append(path)
            continue
        yield from calls
    for path in failed:        # retry next run
        state.get("files", {}).pop(path, None)
