from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from watch.readers import _jsonl
from watch.readers.agent_factory import read

FIX = Path(__file__).parent / "fixtures" / "watch" / "agent_factory"


@pytest.fixture
def records(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKOMETER_AF_RECORDS", str(FIX))
    monkeypatch.setenv("TOKOMETER_AF_MACHINES", "lab=laptop")
    monkeypatch.delenv("TOKOMETER_AF_MODEL_PROVIDERS", raising=False)
    monkeypatch.setenv("TOKOMETER_PROVIDER_ALIASES", "llama=llama.cpp")
    monkeypatch.setenv("OMP_MODELS_YML", str(tmp_path / "none.yml"))
    return FIX


def _by_key(calls, rig):
    return {c.record_key: c for c in calls if f"/{rig}/" in c.source_file}


def test_pi_stream_yields_shell_and_read_once(records):
    calls = _by_key(read({}, "reader"), "rig-pi")
    assert {k: (c.kind, c.text) for k, c in calls.items()} == {
        "tc-1": ("shell", "curl -s https://x.example/a"),
        "tc-2": ("read", "/work/.env"),
    }
    c = calls["tc-1"]
    assert (c.harness, c.session_id, c.cwd, c.model) == (
        "agent-factory", "sess-pi-rig-pi", "/work", "qwen3.6-35b-a3b-mtp")
    assert c.ts == "2026-12-07T22:17:06.902Z"


def test_claude_code_stream_yields_tool_use(records):
    calls = _by_key(read({}, "reader"), "rig-cc")
    assert {k: (c.kind, c.text) for k, c in calls.items()} == {
        "toolu_fake1": ("shell", "ls -la")}
    c = calls["toolu_fake1"]
    assert (c.session_id, c.cwd, c.model, c.ts) == (
        "sess-cc", "/work", "claude-fake-1", "2026-12-07T22:20:00.000Z")


def test_machine_is_the_seat_host_not_the_reader(records, monkeypatch):
    calls = list(read({}, "reader"))
    assert calls and {c.machine for c in calls} == {"laptop"}
    monkeypatch.delenv("TOKOMETER_AF_MACHINES")
    assert {c.machine for c in read({}, "reader")} == {"lab"}


def test_local_pi_provider_versus_anthropic(records):
    assert all(c.local_model for c in _by_key(read({}, "reader"), "rig-pi").values())
    assert not any(c.local_model for c in _by_key(read({}, "reader"), "rig-pi-cloud").values())


def test_claude_code_model_rule(records):
    assert not any(c.local_model for c in _by_key(read({}, "reader"), "rig-cc").values())


def test_a_model_mapped_to_a_server_is_local(records, monkeypatch):
    monkeypatch.setenv("TOKOMETER_AF_MODEL_PROVIDERS", "claude-fake-1=dev-ai")
    assert all(c.local_model for c in _by_key(read({}, "reader"), "rig-pi-cloud").values())


def test_run_without_remote_json_is_skipped(records):
    assert not any("rig-proxy" in c.source_file for c in read({}, "reader"))


def test_message_update_lines_are_never_parsed(records, monkeypatch):
    real = json.loads
    seen = []

    def spy(s, *a, **k):
        seen.append(s)
        return real(s, *a, **k)

    monkeypatch.setattr(_jsonl.json, "loads", spy)
    assert list(read({}, "reader"))
    assert seen and not any("message_update" in (s.decode() if isinstance(s, bytes) else s)
                            for s in seen)


def test_unchanged_stream_not_read_again(records):
    state = {}
    assert list(read(state, "reader"))
    assert list(read(state, "reader")) == []


def test_changed_stream_is_read_whole_again(records, tmp_path, monkeypatch):
    root = tmp_path / "rec"
    shutil.copytree(FIX, root)
    monkeypatch.setenv("TOKOMETER_AF_RECORDS", str(root))
    state = {}
    assert list(read(state, "reader"))
    stream = root / "day-03-seat" / "rig-cc" / "stream.jsonl"
    with stream.open("a") as fh:
        fh.write(json.dumps({"type": "assistant", "session_id": "sess-cc", "message": {
            "model": "claude-fake-1", "content": [{"type": "tool_use", "id": "toolu_fake3",
                                                    "name": "Bash", "input": {"command": "pwd"}}]}}) + "\n")
    again = list(read(state, "reader"))
    assert {c.record_key for c in again if "rig-cc" in c.source_file} == {"toolu_fake1", "toolu_fake3"}


def test_no_records_dir_yields_nothing(monkeypatch):
    monkeypatch.delenv("TOKOMETER_AF_RECORDS", raising=False)
    assert list(read({}, "reader")) == []
