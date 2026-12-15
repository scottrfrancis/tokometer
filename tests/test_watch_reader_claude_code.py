from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from watch.readers.claude_code import read

FIX = Path(__file__).parent / "fixtures" / "watch" / "claude_code"


@pytest.fixture
def fixture_home(monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_ROOTS", str(FIX))


def test_reads_tool_uses_with_kinds(fixture_home):
    calls = list(read({}, "studio"))
    assert {(c.kind, c.text) for c in calls} >= {
        ("shell", "curl -s https://x.example/a"),
        ("fetch", "https://docs.example.io/p"),
        ("fetch", "https://nav.example/page"),
        ("read", "/w/repo/.env"),
    }
    assert {c.kind for c in calls if c.text.startswith("tail -f")} == {"shell"}
    assert not any(c.text.endswith("a.txt") and c.kind != "read" for c in calls)


def test_fields_and_subagent(fixture_home):
    c = next(c for c in read({}, "studio") if c.record_key == "toolu_fake01")
    assert (c.harness, c.machine, c.session_id, c.cwd) == (
        "claude-code", "studio", "sess-0001", "/w/repo")
    assert c.ts == "2026-12-01T10:00:02.000Z"
    assert c.source_file.endswith("sess-0001.jsonl")
    assert any(c.record_key == "toolu_fake08" and "subagents" in c.source_file
               for c in read({}, "studio"))


def test_local_model_from_model_name(fixture_home):
    calls = list(read({}, "studio"))
    assert any(c.local_model and c.model == "qwen3.6-35b-a3b-mtp" for c in calls)
    assert all(not c.local_model for c in calls if (c.model or "").startswith("claude-"))
    assert not next(c for c in calls if c.model == "<synthetic>").local_model


def test_partial_last_line_skipped_and_state_skips_unchanged(fixture_home):
    state = {}
    first = list(read(state, "studio"))
    assert first and list(read(state, "studio")) == []
    assert all(c.record_key != "toolu_fake_partial" for c in first)
    assert all(isinstance(v, list) and len(v) == 2 for v in state["files"].values())


def test_partial_line_read_whole_once_complete(tmp_path, monkeypatch):
    root = tmp_path / "cfg"
    proj = root / "projects" / "p"
    proj.mkdir(parents=True)
    f = proj / "s.jsonl"
    line = ('{"type":"assistant","timestamp":"2026-12-01T10:00:00Z","sessionId":"s",'
            '"message":{"model":"claude-x","content":[{"type":"tool_use","id":"t1",'
            '"name":"Bash","input":{"command":"echo hi"}}]}}')
    f.write_text(line + "\n" + line[:40])
    monkeypatch.setenv("CLAUDE_CONFIG_ROOTS", str(root))
    state = {}
    assert [c.record_key for c in read(state, "m")] == ["t1"]
    f.write_text(line + "\n" + line.replace("t1", "t2") + "\n")
    assert [c.record_key for c in read(state, "m")] == ["t1", "t2"]


def test_no_claude_dir_yields_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_ROOTS", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert list(read({}, "studio")) == []


_LINE = ('{"type":"assistant","timestamp":"2026-12-01T10:00:00Z","sessionId":"s",'
         '"message":{"model":"claude-x","content":[{"type":"tool_use","id":"t1",'
         '"name":"Bash","input":{"command":"echo hi"}}]}}')


def _one_file(tmp_path, monkeypatch, body):
    proj = tmp_path / "cfg" / "projects" / "p"
    proj.mkdir(parents=True)
    (proj / "s.jsonl").write_text(body)
    monkeypatch.setenv("CLAUDE_CONFIG_ROOTS", str(tmp_path / "cfg"))


def test_complete_last_line_without_newline_is_kept(tmp_path, monkeypatch):
    _one_file(tmp_path, monkeypatch, _LINE)
    assert [c.record_key for c in read({}, "m")] == ["t1"]


def test_truncated_last_line_is_skipped(tmp_path, monkeypatch):
    _one_file(tmp_path, monkeypatch, _LINE + "\n" + _LINE.replace("t1", "t2")[:60])
    assert [c.record_key for c in read({}, "m")] == ["t1"]


@pytest.mark.parametrize("model,local", [
    ("us.anthropic.claude-opus-x", False), ("Anthropic.Claude-3", False),
    ("qwen3.6-35b-a3b-mtp", True)])
def test_local_model_names(tmp_path, monkeypatch, model, local):
    _one_file(tmp_path, monkeypatch, _LINE.replace("claude-x", model) + "\n")
    assert [c.local_model for c in read({}, "m")] == [local]
