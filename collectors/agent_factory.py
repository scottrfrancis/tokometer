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
and are not read. A remote stream that has events but no usage this collector
can read (a Claude Code seat, say) is named on stderr.

The row: harness agent-factory, account = the rig, self-hosted (org Local), and
machine = the remote host, renamed by TOKOMETER_AF_MACHINES ("lab=laptop") to
the name that machine pushes under. The provider is the server that answered.
A stream names the rig's endpoint ("llama"), which the factory can point at a
relay to another machine, so TOKOMETER_AF_MODEL_PROVIDERS ("workhorse=dev-ai")
names the server by model first, then TOKOMETER_PROVIDER_ALIASES
("llama=llama.cpp") by provider.

Rows are keyed agent-factory:<session id>:<response id> and inserted once. A
stream is read again only when its mtime changes, so a run still going is
finished by the next harvest.
"""
from __future__ import annotations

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


def records_root() -> Path | None:
    """The controller's records directory from TOKOMETER_AF_RECORDS, None when unset."""
    raw = os.environ.get("TOKOMETER_AF_RECORDS", "").strip()
    return Path(raw).expanduser() if raw else None


def remote_streams(root: Path) -> list[Path]:
    """Each stream.jsonl under root whose run has a remote.json beside it, sorted."""
    return [p for p in sorted(root.glob("*/*/stream.jsonl"))
            if (p.parent / "remote.json").is_file()]


def remote_host(run: Path) -> str | None:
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


def read_stream(path: Path, names: _Names) -> tuple[list[dict], int]:
    """(rows, events read) for one remote run's stream."""
    run = path.parent
    machine = names.machine(remote_host(run))
    session_id = None
    rows, events = [], 0
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue  # includes a line still being written
            events += 1
            if o.get("type") == "session":
                session_id = o.get("id") or session_id
                continue
            if o.get("type") != "message_end":
                continue
            msg = o.get("message") or {}
            if msg.get("role") != "assistant":
                continue
            row = _usage_row(msg, session_id or run.parent.name, path, run.name, machine, names)
            if row and not ledger.older_than_retention(row["ts"]):
                rows.append(row)
    return rows, events


def harvest() -> int:
    root = records_root()
    if root is None:
        print(f"[{STATE_KEY}] no records directory configured (TOKOMETER_AF_RECORDS); skipping",
              file=sys.stderr)
        return 0
    names = _Names()
    state = ledger.load_state(STATE_KEY)
    seen = state.get("file_mtime", {})
    new_seen = dict(seen)

    rows, remote = [], 0
    for path in remote_streams(root):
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
    ledger.save_state(STATE_KEY, {"file_mtime": new_seen})
    print(f"[{STATE_KEY}] {remote} remote runs, {len(rows)} calls read, {inserted} new",
          file=sys.stderr)
    return inserted


if __name__ == "__main__":
    harvest()
