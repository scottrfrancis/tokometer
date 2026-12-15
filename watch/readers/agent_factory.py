"""agent-factory reader: tool calls from the controller's saved seat streams.

Streams, root and machine names come from collectors.agent_factory: each
<records>/<seat>/<rig>/stream.jsonl with a remote.json beside it (a run
without one went through the proxy and is not read). ToolCall.machine is the
seat's remote.json host through TOKOMETER_AF_MACHINES, not the reading host.

Two stream formats share the file layout. A pi/omp stream carries
tool_execution_start events {toolCallId, toolName, args}, mapped by
watch.readers.omp.kind_text; the model comes from the latest assistant
message_end, and the call is local when that provider (through the usage
collector's names, or a model mapped to a server by TOKOMETER_AF_MODEL_PROVIDERS)
is a self-hosted one. A Claude Code stream carries tool_use blocks in assistant
events, mapped by watch.readers.claude_code.kind_text, local by that module's
model-name rule. message_update lines (millions of them) are skipped by a raw
needle test before parsing; the duplicate toolCall in message_end content is
not read. Only streams whose [mtime_ns, size] changed are read; the store
dedups on record_key.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterator, Optional

from collectors import agent_factory as collector
from collectors import omp as omp_collector
from watch.model import ToolCall
from watch.readers import claude_code, omp
from watch.readers._jsonl import changed_files, iter_records
from watch.readers._util import iso_ms

HARNESS = collector.HARNESS

_NEEDLES = (b"tool_execution_start", b"message_end", b'"session"', b'"init"', b'"tool_use"')


def _pi_local(provider: Optional[str], model: Optional[str], names, servers: set) -> bool:
    if model and model in names.models:
        return True
    return provider in servers or names.provider(provider, model) in servers


def _calls(path: Path, machine: str, names, servers: set) -> Iterator[ToolCall]:
    session_id, cwd = path.parent.parent.name, None
    provider = model = None
    ts = ""
    for n, o in enumerate(iter_records(str(path), _NEEDLES)):
        kind = o.get("type")
        if kind in ("session", "system"):
            if kind == "system" and o.get("subtype") != "init":
                continue
            session_id = o.get("id") or o.get("session_id") or session_id
            cwd = o.get("cwd") or cwd
        elif kind == "message_end":
            msg = o.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                provider, model = msg.get("provider"), msg.get("model") or None
                ts = iso_ms(msg.get("timestamp")) or ts
        elif kind == "tool_execution_start":
            args = o.get("args")
            kt = omp.kind_text(str(o.get("toolName") or ""), args if isinstance(args, dict) else {})
            if kt is not None:
                yield ToolCall(
                    ts=ts, machine=machine, harness=HARNESS, session_id=session_id,
                    cwd=cwd, model=model, local_model=_pi_local(provider, model, names, servers),
                    kind=kt[0], text=kt[1], source_file=str(path),
                    record_key=str(o.get("toolCallId") or "line:%d" % n))
        elif kind == "assistant":
            msg = o.get("message")
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                continue
            cmodel = msg.get("model") or None
            for b in msg["content"]:
                if not isinstance(b, dict) or b.get("type") != "tool_use":
                    continue
                inp = b.get("input")
                kt = claude_code.kind_text(str(b.get("name") or ""),
                                           inp if isinstance(inp, dict) else {})
                if kt is None:
                    continue
                yield ToolCall(
                    ts=o.get("timestamp") or "", machine=machine, harness=HARNESS,
                    session_id=o.get("session_id") or session_id, cwd=cwd, model=cmodel,
                    local_model=claude_code.is_local(cmodel), kind=kt[0], text=kt[1],
                    source_file=str(path), record_key=str(b.get("id") or "line:%d" % n))


def read(state: dict, machine: str) -> Iterator[ToolCall]:
    root = collector.records_root()
    if root is None:
        return
    streams = {str(p): p for p in collector.remote_streams(root)}
    if not streams:
        return
    names = collector._Names()
    servers = omp_collector.self_hosted_providers()
    for path in changed_files(streams, state):
        seat = names.machine(collector.remote_host(streams[path].parent)) or machine
        try:
            calls = list(_calls(streams[path], seat, names, servers))
        except OSError:
            continue
        yield from calls
