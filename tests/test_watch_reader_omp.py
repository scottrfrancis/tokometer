from __future__ import annotations

import json
from pathlib import Path

import pytest

from watch.readers.omp import read
from watch.shell import contacted_hosts

FIX = Path(__file__).parent / "fixtures" / "watch" / "omp"


@pytest.fixture
def fixture_home(monkeypatch):
    monkeypatch.setenv("OMP_SESSIONS_DIR", str(FIX / "sessions"))
    monkeypatch.setenv("OMP_MODELS_YML", str(FIX / "models.yml"))


def test_kinds_and_text(fixture_home):
    calls = list(read({}, "studio"))
    assert {(c.kind, c.text) for c in calls} == {
        ("shell", "curl -s https://x.example/a"),
        ("read", "/w/repo/.env"),
        ("fetch", "https://docs.example.io/p"),
        ("shell", "ls"),
        ("shell", "tail -f /w/log"),
    }


def test_fields_and_subagent(fixture_home):
    calls = list(read({}, "studio"))
    c = next(c for c in calls if c.record_key == "call_fake01")
    assert (c.harness, c.machine, c.session_id, c.cwd, c.model) == (
        "omp", "studio", "sess-0001", "/w/repo", "qwen-fake")
    assert c.ts == "2026-12-01T10:00:02.000Z"
    assert c.source_file.endswith("2026-12-01T10-00-00_sess0001.jsonl")
    sub = next(c for c in calls if c.record_key == "call_fake07")
    assert "sess0001/sub1.jsonl" in sub.source_file and sub.session_id == "sess-0001-sub"


def test_local_model_from_provider(fixture_home):
    by = {c.record_key: c for c in read({}, "studio")}
    assert by["call_fake01"].local_model is True
    assert by["call_fake06"].local_model is False


def test_missing_sessions_dir_yields_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("OMP_SESSIONS_DIR", str(tmp_path / "nope"))
    assert list(read({}, "studio")) == []


def test_partial_line_skipped_and_unchanged_skipped(fixture_home):
    state = {}
    first = list(read(state, "studio"))
    assert first and list(read(state, "studio")) == []
    assert all(c.record_key != "call_fake_partial" for c in first)
    assert all(isinstance(v, list) and len(v) == 2 for v in state["files"].values())


def test_complete_final_line_without_newline_kept(tmp_path, monkeypatch):
    d = tmp_path / "s" / "--p--"
    d.mkdir(parents=True)
    rec = {"type": "message", "id": "m", "timestamp": "2026-12-01T10:00:00Z", "message": {
        "role": "assistant", "provider": "x", "model": "m", "content": [
            {"type": "toolCall", "id": "call_z", "name": "bash",
             "arguments": {"command": "ls"}}]}}
    (d / "t_s1.jsonl").write_text(json.dumps(rec))
    monkeypatch.setenv("OMP_SESSIONS_DIR", str(tmp_path / "s"))
    monkeypatch.setenv("OMP_MODELS_YML", str(tmp_path / "none.yml"))
    assert [c.record_key for c in read({}, "m")] == ["call_z"]


def _eval_call(tmp_path, monkeypatch, language, code):
    d = tmp_path / "s" / "--p--"
    d.mkdir(parents=True)
    rec = {"type": "message", "id": "m", "timestamp": "2026-12-01T10:00:00Z", "message": {
        "role": "assistant", "provider": "x", "model": "m", "content": [
            {"type": "toolCall", "id": "call_e", "name": "eval",
             "arguments": {"language": language, "code": code, "title": "t"}}]}}
    (d / "t_s1.jsonl").write_text(json.dumps(rec) + "\n")
    monkeypatch.setenv("OMP_SESSIONS_DIR", str(tmp_path / "s"))
    monkeypatch.setenv("OMP_MODELS_YML", str(tmp_path / "none.yml"))
    return list(read({}, "m"))


def test_eval_python_becomes_python_dash_c(tmp_path, monkeypatch):
    code = "import urllib.request\nurllib.request.urlopen('https://x.example/a')"
    (c,) = _eval_call(tmp_path, monkeypatch, "python", code)
    assert c.kind == "shell" and c.text.startswith("python3 -c ")
    assert contacted_hosts(c.text) == {"x.example"}


def test_eval_js_becomes_node_dash_e(tmp_path, monkeypatch):
    (c,) = _eval_call(tmp_path, monkeypatch, "js", "console.log(1)")
    assert (c.kind, c.text) == ("shell", "node -e 'console.log(1)'")


def test_eval_other_language_is_language_then_code(tmp_path, monkeypatch):
    (c,) = _eval_call(tmp_path, monkeypatch, "ruby", "puts 1")
    assert (c.kind, c.text) == ("shell", "ruby puts 1")
