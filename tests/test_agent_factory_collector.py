"""collectors/agent_factory.py counts the model calls of agent-factory seats run on another machine.

agent-factory's controller seats each rig in a throwaway container. Most rigs reach their model
through a LiteLLM proxy, whose spend log collectors/litellm.py reads. A rig with a `host` in the
factory's rigs.toml runs on that machine instead, against a model server beside it (the
factory's ADR-0014), so no proxy sees its calls and its container keeps no transcript: its
harness runs with --no-session. The only record is the event stream the controller saves in
the run's records directory, <records>/<seat>/<rig>/stream.jsonl, with a remote.json beside it.

Events follow a remote omp seat's stream on the factory's controller (2026-12-08): a session
header, message_start with zero usage, message_end with the call's usage, turn_end and
agent_end repeating the messages. Hosts, ids and counts are made up.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from collectors import agent_factory

SEAT = "day-07-part-2-i1-1796681763"
SESSION = "01a25294-0000-7000-8000-000000000001"
T0 = 1796681826902  # epoch ms, 2026-12-07T22:17:06.902Z


def _assistant(resp: str, ts: int, *, i: int, o: int, cr: int = 0, cw: int = 0,
               provider: str = "llama", model: str = "qwen3.6-35b-a3b-mtp") -> dict:
    usage = {"input": i, "output": o, "cacheRead": cr, "cacheWrite": cw,
             "totalTokens": i + o + cr + cw,
             "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}
    return {"role": "assistant", "content": [], "api": "openai-completions",
            "provider": provider, "model": model, "usage": usage, "stopReason": "toolUse",
            "timestamp": ts, "responseId": resp, "duration": 19548.5, "ttft": 17622.0}


def _call(resp: str, ts: int, **kw) -> list[dict]:
    """The events of one model call: start, streamed updates, end, then the turn's end."""
    end = _assistant(resp, ts, **kw)
    start = {**end, "usage": {k: 0 for k in ("input", "output", "cacheRead", "cacheWrite",
                                             "totalTokens")}}
    tool_result = {"role": "toolResult", "toolCallId": f"tc-{resp}", "toolName": "read",
                   "content": [], "isError": False, "timestamp": ts + 1}
    return [{"type": "turn_start"},
            {"type": "message_start", "message": start},
            {"type": "message_update", "message": start},
            {"type": "message_end", "message": end},
            {"type": "tool_execution_start", "toolCallId": f"tc-{resp}", "toolName": "read"},
            {"type": "tool_execution_end", "toolCallId": f"tc-{resp}", "toolName": "read"},
            {"type": "message_start", "message": tool_result},
            {"type": "message_end", "message": tool_result},
            {"type": "turn_end", "message": end, "toolResults": [tool_result]}]


def _stream(*calls: list[dict], session: str = SESSION) -> list[dict]:
    head = [{"type": "session", "version": 3, "id": session,
             "timestamp": "2026-12-07T22:16:21.616Z", "cwd": "/work"},
            {"type": "agent_start"}]
    events = [e for c in calls for e in c]
    done = [e["message"] for e in events if e["type"] == "message_end"]
    return head + events + [{"type": "agent_end", "messages": done, "isTerminal": True}]


def _seat(records: Path, rig: str, events: list[dict], *, remote: dict | None,
          seat: str = SEAT) -> Path:
    d = records / seat / rig
    d.mkdir(parents=True, exist_ok=True)
    (d / "stream.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    if remote is not None:
        (d / "remote.json").write_text(json.dumps(remote))
    return d / "stream.jsonl"


REMOTE = {"container_wall_seconds": 2117.1, "dropout": None, "harness_version": "omp/19.1.1",
          "host": "lab", "llama_image": "ghcr.io/ggml-org/llama.cpp@sha256:00",
          "model_sha256": "00"}


@pytest.fixture
def records(tmp_tokometer, tmp_path, monkeypatch) -> Path:
    root = tmp_path / "records"
    root.mkdir()
    monkeypatch.setenv("TOKOMETER_AF_RECORDS", str(root))
    monkeypatch.setenv("TOKOMETER_PROVIDER_ALIASES", "llama=llama.cpp")
    monkeypatch.delenv("TOKOMETER_AF_MODEL_PROVIDERS", raising=False)
    monkeypatch.delenv("TOKOMETER_AF_MACHINES", raising=False)
    monkeypatch.delenv("TOKOMETER_COLLECT_SINCE", raising=False)
    return root


def _rows(home: Path) -> list[dict]:
    con = sqlite3.connect(str(home / "ledger.db"))
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM usage ORDER BY ts")]
    con.close()
    return rows


# ---- what counts

def test_a_remote_seat_counts_each_model_call_once(records, tmp_tokometer):
    """message_start, turn_end and agent_end repeat a call's message; only message_end counts."""
    _seat(records, "rig-g", _stream(_call("chatcmpl-a", T0, i=5449, o=103),
                                    _call("chatcmpl-b", T0 + 30_000, i=200, o=50, cr=5400)),
          remote=REMOTE)

    assert agent_factory.harvest() == 2
    rows = _rows(tmp_tokometer)
    assert [r["request_id"] for r in rows] == ["chatcmpl-a", "chatcmpl-b"]
    assert sum(r["total_tokens"] for r in rows) == 5449 + 103 + 200 + 50 + 5400


def test_a_seat_without_remote_json_is_left_to_the_proxy_log(records, tmp_tokometer):
    """A rig on the controller's own machine calls through the proxy, which the LiteLLM
    collector counts. Reading its stream as well would count every call twice."""
    _seat(records, "rig-b", _stream(_call("msg-local", T0, i=100, o=10)), remote=None)

    assert agent_factory.harvest() == 0
    assert _rows(tmp_tokometer) == []


def test_a_call_with_no_tokens_is_not_a_row(records, tmp_tokometer):
    _seat(records, "rig-g", _stream(_call("chatcmpl-0", T0, i=0, o=0),
                                    _call("chatcmpl-1", T0 + 1000, i=9, o=1)), remote=REMOTE)

    agent_factory.harvest()

    assert [r["request_id"] for r in _rows(tmp_tokometer)] == ["chatcmpl-1"]


# ---- the row

def test_a_row_names_the_rig_the_server_and_the_machine_that_did_the_work(
        records, tmp_tokometer, monkeypatch):
    monkeypatch.setenv("TOKOMETER_AF_MACHINES", "lab=laptop")
    path = _seat(records, "rig-g", _stream(_call("chatcmpl-a", T0, i=5449, o=103, cr=7, cw=3)),
                 remote=REMOTE)

    agent_factory.harvest()

    (row,) = _rows(tmp_tokometer)
    assert {k: row[k] for k in (
        "uid", "ts", "harness", "provider", "model", "session_id", "request_id",
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
        "reasoning_tokens", "cost_usd", "source", "confidence", "raw_ref", "cwd",
        "account", "subscription", "org", "machine")} == {
        "uid": f"agent-factory:{SESSION}:chatcmpl-a",
        "ts": "2026-12-07T22:17:06Z",
        "harness": "agent-factory",
        "provider": "llama.cpp",
        "model": "qwen3.6-35b-a3b-mtp",
        "session_id": SESSION,
        "request_id": "chatcmpl-a",
        "input_tokens": 5449, "output_tokens": 103,
        "cache_read_tokens": 7, "cache_write_tokens": 3,
        "reasoning_tokens": 0,
        "cost_usd": 0.0,
        "source": "remote-stream",
        "confidence": "exact",
        "raw_ref": f"{path}#chatcmpl-a",
        "cwd": None,
        "account": "rig-g",
        "subscription": "self-hosted",
        "org": "Local",
        "machine": "laptop",
    }


def test_the_machine_is_the_host_remote_json_names_when_no_alias_renames_it(
        records, tmp_tokometer):
    _seat(records, "rig-g", _stream(_call("chatcmpl-a", T0, i=1, o=1)), remote=REMOTE)

    agent_factory.harvest()

    assert [r["machine"] for r in _rows(tmp_tokometer)] == ["lab"]


@pytest.mark.parametrize("provider, model, model_map, expected", [
    # The laptop's own llama.cpp: the provider alias names the server.
    ("llama", "qwen3.6-35b-a3b-mtp", "workhorse=dev-ai", "llama.cpp"),
    # The same endpoint relayed to another machine's vLLM: the model names the server.
    ("llama", "workhorse", "workhorse=dev-ai", "dev-ai"),
    # Nothing configured for this provider: it keeps the stream's name.
    ("relay", "other-model", "", "relay"),
])
def test_the_server_comes_from_the_model_first_then_the_provider(
        records, tmp_tokometer, monkeypatch, provider, model, model_map, expected):
    """A rig's endpoint name ("llama") says how the rig reached a model, not which server
    answered: the factory has pointed that endpoint at a relay to another machine's vLLM."""
    monkeypatch.setenv("TOKOMETER_AF_MODEL_PROVIDERS", model_map)
    _seat(records, "rig-g", _stream(_call("chatcmpl-a", T0, i=1, o=1, provider=provider,
                                          model=model)), remote=REMOTE)

    agent_factory.harvest()

    assert [r["provider"] for r in _rows(tmp_tokometer)] == [expected]


# ---- reading again

def test_a_second_harvest_adds_nothing_and_a_grown_stream_adds_only_its_new_calls(
        records, tmp_tokometer):
    first = _call("chatcmpl-a", T0, i=10, o=1)
    path = _seat(records, "rig-g", _stream(first), remote=REMOTE)
    assert agent_factory.harvest() == 1
    assert agent_factory.harvest() == 0

    _seat(records, "rig-g", _stream(first, _call("chatcmpl-b", T0 + 5000, i=20, o=2)),
          remote=REMOTE)
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    assert agent_factory.harvest() == 1
    assert [r["request_id"] for r in _rows(tmp_tokometer)] == ["chatcmpl-a", "chatcmpl-b"]


# ---- a Claude Code seat
#
# Events follow a remote Claude Code seat's stream-json on the factory's controller
# (2026-12-15): an init event, then one `assistant` event per content block, each repeating
# its message's id and usage, tool results as `user` events, and a closing `result` that
# totals the run. Ids and counts are made up.

CC_SESSION = "5c1f0e2a-0000-4000-8000-000000000002"


def _cc_message(mid: str, blocks: list[dict], *, i: int, o: int, cr: int = 0, cw: int = 0,
                model: str = "qwen3.6-35b-a3b-mtp",
                ts: str = "2026-12-07T22:17:06.902Z") -> list[dict]:
    """The `assistant` events of one model call: one per content block, same id and usage."""
    usage = {"input_tokens": i, "output_tokens": o, "cache_read_input_tokens": cr}
    if cw:
        usage["cache_creation_input_tokens"] = cw
    return [{"type": "assistant",
             "message": {"id": mid, "type": "message", "role": "assistant", "content": [b],
                         "model": model, "stop_reason": None, "stop_sequence": None,
                         "usage": usage, "context_management": None},
             "parent_tool_use_id": None, "session_id": CC_SESSION, "uuid": f"u-{mid}-{n}",
             "timestamp": ts}
            for n, b in enumerate(blocks)]


def _cc_stream(*messages: list[dict]) -> list[dict]:
    init = {"type": "system", "subtype": "init", "cwd": "/work", "session_id": CC_SESSION,
            "model": "qwen3.6-35b-a3b-mtp", "tools": ["Bash", "Read", "Edit"],
            "uuid": "u-init"}
    result = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok", "is_error": False}]},
        "parent_tool_use_id": None, "session_id": CC_SESSION, "uuid": "u-result",
        "timestamp": "2026-12-07T22:17:30.000Z"}
    total = {"type": "result", "subtype": "success", "session_id": CC_SESSION,
             "usage": {"input_tokens": 999, "output_tokens": 999,
                       "cache_read_input_tokens": 999, "cache_creation_input_tokens": 0}}
    return [init] + [e for m in messages for e in m] + [result, total]


TEXT = {"type": "text", "text": "Reading the input."}
TOOL = {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "/work/a"}}


def test_a_remote_claude_code_seat_counts_each_message_once(records, tmp_tokometer):
    """A message with a text block and a tool call arrives as two `assistant` events with the
    same usage; it is one model call. The closing `result` totals the run and is not a call."""
    path = _seat(records, "rig-c", _cc_stream(
        _cc_message("msg_a", [TEXT, TOOL], i=4000, o=120, cr=1000),
        _cc_message("msg_b", [TEXT], i=300, o=40, cr=5000, ts="2026-12-07T22:17:40.000Z")),
        remote=REMOTE)

    # The harvest's "calls read" count comes from this list, before the ledger's own dedupe.
    assert len(agent_factory.read_stream(path, agent_factory._Names())[0]) == 2
    assert agent_factory.harvest() == 2
    rows = _rows(tmp_tokometer)
    assert [r["request_id"] for r in rows] == ["msg_a", "msg_b"]
    assert sum(r["total_tokens"] for r in rows) == 4000 + 120 + 1000 + 300 + 40 + 5000


def test_a_claude_code_row_names_the_rig_the_server_and_the_machine(
        records, tmp_tokometer, monkeypatch):
    """A Claude Code seat calls the same model server as an omp or pi seat beside it, at the
    endpoint the factory names `llama` (af_remote.rs, claude_env), and its stream names no
    provider, so the row takes the server from the model map, then the `llama` alias."""
    monkeypatch.setenv("TOKOMETER_AF_MACHINES", "lab=laptop")
    path = _seat(records, "rig-c", _cc_stream(
        _cc_message("msg_a", [TOOL], i=4000, o=120, cr=1000, cw=8)), remote=REMOTE)

    agent_factory.harvest()

    (row,) = _rows(tmp_tokometer)
    assert {k: row[k] for k in (
        "uid", "ts", "harness", "provider", "model", "session_id", "request_id",
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
        "reasoning_tokens", "cost_usd", "source", "confidence", "raw_ref", "cwd",
        "account", "subscription", "org", "machine")} == {
        "uid": f"agent-factory:{CC_SESSION}:msg_a",
        "ts": "2026-12-07T22:17:06Z",
        "harness": "agent-factory",
        "provider": "llama.cpp",
        "model": "qwen3.6-35b-a3b-mtp",
        "session_id": CC_SESSION,
        "request_id": "msg_a",
        "input_tokens": 4000, "output_tokens": 120,
        "cache_read_tokens": 1000, "cache_write_tokens": 8,
        "reasoning_tokens": 0,
        "cost_usd": 0.0,
        "source": "remote-stream",
        "confidence": "exact",
        "raw_ref": f"{path}#msg_a",
        "cwd": None,
        "account": "rig-c",
        "subscription": "self-hosted",
        "org": "Local",
        "machine": "laptop",
    }


def test_a_claude_code_seat_relayed_to_another_server_takes_the_model_map(
        records, tmp_tokometer, monkeypatch):
    monkeypatch.setenv("TOKOMETER_AF_MODEL_PROVIDERS", "workhorse=dev-ai")
    _seat(records, "rig-c", _cc_stream(_cc_message("msg_a", [TEXT], i=1, o=1,
                                                   model="workhorse")), remote=REMOTE)

    agent_factory.harvest()

    assert [r["provider"] for r in _rows(tmp_tokometer)] == ["dev-ai"]


def test_claude_code_synthetic_messages_are_not_calls(records, tmp_tokometer):
    """Claude Code writes its own error notices as `<synthetic>` messages with zero usage."""
    _seat(records, "rig-c", _cc_stream(
        _cc_message("msg_x", [TEXT], i=0, o=0, model="<synthetic>"),
        _cc_message("msg_a", [TEXT], i=9, o=1)), remote=REMOTE)

    agent_factory.harvest()

    assert [r["request_id"] for r in _rows(tmp_tokometer)] == ["msg_a"]


def test_streams_seen_before_claude_code_was_read_are_read_again(records, tmp_tokometer):
    """An earlier harvest recorded each stream's mtime, Claude Code seats included, and would
    skip them for good. A harvest by this reader reads every stream once more; rows are keyed,
    so an omp stream read twice adds nothing."""
    cc = _seat(records, "rig-c", _cc_stream(_cc_message("msg_a", [TEXT], i=9, o=1)),
               remote=REMOTE)
    omp = _seat(records, "rig-g", _stream(_call("chatcmpl-a", T0, i=10, o=1)), remote=REMOTE)
    from lib import ledger
    con = ledger.connect()
    try:
        ledger.insert_usage(con, agent_factory.read_stream(omp, agent_factory._Names())[0])
    finally:
        con.close()
    ledger.save_state(agent_factory.STATE_KEY, {"file_mtime": {
        str(cc): cc.stat().st_mtime, str(omp): omp.stat().st_mtime}})

    assert agent_factory.harvest() == 1
    assert agent_factory.harvest() == 0
    assert sorted(r["request_id"] for r in _rows(tmp_tokometer)) == ["chatcmpl-a", "msg_a"]


# ---- saying so

def test_a_remote_stream_with_events_but_no_usage_it_can_read_is_named(
        records, tmp_tokometer, capsys):
    """A remote seat of a harness whose stream this collector does not know (here a Codex
    exec stream) must not lose its calls without a word."""
    codex = [{"type": "thread.started", "thread_id": "t1"},
             {"type": "turn.started"},
             {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}]
    path = _seat(records, "rig-x", codex, remote=REMOTE)

    assert agent_factory.harvest() == 0
    assert str(path) in capsys.readouterr().err


@pytest.mark.parametrize("events", [
    [],                                             # the seat failed before the model was up
    _stream(_call("chatcmpl-a", T0, i=1, o=1)),     # an ordinary omp stream
    _cc_stream(_cc_message("msg_a", [TEXT], i=1, o=1)),  # a Claude Code stream
])
def test_an_empty_or_readable_stream_raises_no_warning(records, tmp_tokometer, capsys, events):
    path = _seat(records, "rig-g", events, remote=REMOTE)

    agent_factory.harvest()

    assert str(path) not in capsys.readouterr().err


def test_without_a_records_directory_the_collector_skips(tmp_tokometer, monkeypatch, capsys):
    monkeypatch.delenv("TOKOMETER_AF_RECORDS", raising=False)

    assert agent_factory.harvest() == 0
    assert "TOKOMETER_AF_RECORDS" in capsys.readouterr().err
