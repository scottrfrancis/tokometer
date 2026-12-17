#!/usr/bin/env python3
"""agent-factory remote seats: model calls that no proxy meters.

agent-factory's controller seats each rig in a throwaway container. Most rigs
reach their model through a LiteLLM proxy, whose spend log collectors/litellm.py
reads. A rig with a `host` runs on that machine instead, against a model server
beside it (the factory's ADR-0014), so no proxy sees its calls, and its harness
runs with --no-session, so its container keeps no transcript. The only record is
the event stream the controller saves for each run.

Source: TOKOMETER_AF_RECORDS, the controller's records directory, laid out
<seat>/<rig>/stream.jsonl. A run seated on another machine has a remote.json
beside its stream, naming that machine as `host`. Runs without one are skipped:
their calls are in the proxy's log already.

Usage comes from each message_end event whose message is the assistant's, with
message.{provider, model, usage, timestamp, responseId} (omp and pi share this
shape). usage = {input, output, cacheRead, cacheWrite, ...}, input excluding
cacheRead, as in an omp transcript. turn_end and agent_end repeat the messages
and are not read.

A Claude Code seat streams stream-json instead: one `assistant` event per content
block, each repeating message.{id, model, usage} and the event's ISO timestamp,
so a call is counted once per message id. usage = {input_tokens, output_tokens,
cache_read_input_tokens, cache_creation_input_tokens}, input excluding cache
reads. The closing `result` event totals the run and is not read. The stream
names no provider: the seat calls the model server at the endpoint the factory
names "llama" (af_remote.rs, claude_env), the one an omp or pi seat names.

A remote stream that has events but no usage this collector can read is named on
stderr.

The row: harness agent-factory, account = the rig, self-hosted (org Local), and
machine = the remote host, renamed by TOKOMETER_AF_MACHINES ("lab=laptop") to
the name that machine pushes under. The provider is the server that answered.
A stream names the rig's endpoint ("llama"), which the factory can point at a
relay to another machine, so TOKOMETER_AF_MODEL_PROVIDERS ("workhorse=dev-ai")
names the server by model first, then TOKOMETER_PROVIDER_ALIASES
("llama=llama.cpp") by provider.

Rows are keyed agent-factory:<session id>:<response id> and inserted once. A
stream is read again only when its mtime changes, so a run still going is
finished by the next harvest, or when the state was written by an older reader
(READER), which may have skipped calls this one counts.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from lib import ledger  # noqa: E402
from collectors.omp import SELF_HOSTED  # noqa: E402

HARNESS = "agent-factory"
STATE_KEY = "agent_factory"
SOURCE = "remote-stream"
# The reader version kept in the state. A harvest by a newer reader reads every stream again.
# 2: Claude Code seats are counted.
READER = 2
# The provider a Claude Code seat's calls go to: the factory's name for the model server.
CLAUDE_CODE_ENDPOINT = "llama"


def _pairs(env: str) -> dict[str, str]:
    """{name: value} from an env var of space- or comma-separated name=value pairs."""
    out = {}
    for pair in os.environ.get(env, "").replace(",", " ").split():
        name, sep, value = pair.partition("=")
        if not sep or not name or not value:
            raise ValueError(f"{env} entry {pair!r} is not name=value")
        out[name] = value
    return out


class _Names:
    """Server and machine names for a stream's rows, from the environment."""

    def __init__(self) -> None:
        self.models = _pairs("TOKOMETER_AF_MODEL_PROVIDERS")
        self.providers = ledger.provider_aliases()
        self.machines = _pairs("TOKOMETER_AF_MACHINES")

    def provider(self, provider: str | None, model: str | None) -> str | None:
        if model in self.models:
            return self.models[model]
        return self.providers.get(provider, provider) if provider else None

    def machine(self, host: str | None) -> str | None:
        return self.machines.get(host, host) if host else None


def _remote_host(run: Path) -> str | None:
    try:
        return json.loads((run / "remote.json").read_text()).get("host")
    except (OSError, json.JSONDecodeError):
        return None


def _usage_row(msg: dict, session_id: str | None, path: Path, rig: str,
               machine: str | None, names: _Names) -> dict | None:
    u = msg.get("usage") or {}
    if not any(u.get(k) for k in ("input", "output", "cacheRead", "cacheWrite")):
        return None
    ts_ms = msg.get("timestamp")
    if not isinstance(ts_ms, (int, float)):
        return None
    resp = msg.get("responseId") or str(ts_ms)
    sub, org = SELF_HOSTED
    return {
        "uid": f"{HARNESS}:{session_id}:{resp}",
        "ts": ledger.iso_utc(epoch_ms=ts_ms),
        "harness": HARNESS,
        "provider": names.provider(msg.get("provider"), msg.get("model")),
        "model": msg.get("model"),
        "session_id": session_id,
        "request_id": msg.get("responseId"),
        "input_tokens": int(u.get("input") or 0),
        "output_tokens": int(u.get("output") or 0),
        "cache_read_tokens": int(u.get("cacheRead") or 0),
        "cache_write_tokens": int(u.get("cacheWrite") or 0),
        # output already includes any reasoning
        "reasoning_tokens": 0,
        "credits": 0,
        "cost_usd": 0.0,
        "source": SOURCE,
        "confidence": "exact",
        "raw_ref": f"{path}#{resp}",
        "cwd": None,
        "account": rig,
        "subscription": sub,
        "org": org,
        "machine": machine,
    }


def _iso_ms(ts: object) -> int | None:
    """Epoch ms of an ISO-8601 timestamp, None when it is not one."""
    if not isinstance(ts, str):
        return None
    try:
        t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        return None
    return int(t.timestamp() * 1000)


def _claude_code_message(event: dict) -> dict | None:
    """A Claude Code `assistant` event's message in the omp shape _usage_row reads."""
    msg = event.get("message") or {}
    u = msg.get("usage") or {}
    ts_ms = _iso_ms(event.get("timestamp"))
    if not msg.get("id") or ts_ms is None:
        return None
    return {
        "provider": CLAUDE_CODE_ENDPOINT,
        "model": msg.get("model"),
        "timestamp": ts_ms,
        "responseId": msg["id"],
        "usage": {
            "input": u.get("input_tokens"),
            "output": u.get("output_tokens"),
            "cacheRead": u.get("cache_read_input_tokens"),
            "cacheWrite": u.get("cache_creation_input_tokens"),
        },
    }


def read_stream(path: Path, names: _Names) -> tuple[list[dict], int]:
    """(rows, events read) for one remote run's stream."""
    run = path.parent
    machine = names.machine(_remote_host(run))
    session_id = None
    rows: dict[str, dict] = {}
    events = 0
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue  # includes a line still being written
            events += 1
            kind = o.get("type")
            if kind == "session":
                session_id = o.get("id") or session_id
                continue
            if kind == "message_end":
                msg = o.get("message") or {}
                if msg.get("role") != "assistant":
                    continue
                sid = session_id
            elif kind == "assistant":
                msg = _claude_code_message(o)
                if msg is None:
                    continue
                sid = o.get("session_id") or session_id
            else:
                continue
            row = _usage_row(msg, sid or run.parent.name, path, run.name, machine, names)
            if row and not ledger.older_than_retention(row["ts"]):
                rows[row["uid"]] = row  # a Claude Code message repeats once per content block
    return list(rows.values()), events


def harvest() -> int:
    raw = os.environ.get("TOKOMETER_AF_RECORDS", "").strip()
    if not raw:
        print(f"[{STATE_KEY}] no records directory configured (TOKOMETER_AF_RECORDS); skipping",
              file=sys.stderr)
        return 0
    root = Path(raw).expanduser()
    names = _Names()
    state = ledger.load_state(STATE_KEY)
    seen = state.get("file_mtime", {}) if state.get("reader") == READER else {}
    new_seen = dict(seen)

    rows, remote = [], 0
    for path in sorted(root.glob("*/*/stream.jsonl")):
        if not (path.parent / "remote.json").is_file():
            continue
        remote += 1
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if seen.get(str(path)) == mtime:
            continue
        got, events = read_stream(path, names)
        if events and not got:
            print(f"[{STATE_KEY}] {path}: {events} events, no usage this collector reads",
                  file=sys.stderr)
        rows += got
        new_seen[str(path)] = mtime

    con = ledger.connect()
    try:
        inserted = ledger.insert_usage(con, rows)
    finally:
        con.close()
    ledger.save_state(STATE_KEY, {"reader": READER, "file_mtime": new_seen})
    print(f"[{STATE_KEY}] {remote} remote runs, {len(rows)} calls read, {inserted} new",
          file=sys.stderr)
    return inserted


if __name__ == "__main__":
    harvest()
