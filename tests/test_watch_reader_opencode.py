from __future__ import annotations

import json
import sqlite3

import pytest

from watch.readers.opencode import read

SCHEMA = [
    """CREATE TABLE `message` (
          `id` text PRIMARY KEY,
          `session_id` text NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL
        )""",
    """CREATE TABLE `part` (
          `id` text PRIMARY KEY,
          `message_id` text NOT NULL,
          `session_id` text NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL
        )""",
    """CREATE TABLE `session` (
          `id` text PRIMARY KEY,
          `project_id` text NOT NULL,
          `directory` text NOT NULL,
          `title` text NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL
        )""",
]


def _tool(pid, tool, inp, session="ses_fake1", message="msg_fake1", start=1796000000000):
    data = {"type": "tool", "tool": tool, "callID": "call_" + pid,
            "state": {"status": "completed", "input": inp, "output": "x",
                      "time": {"start": start, "end": start + 5}}}
    return (pid, message, session, start, start, json.dumps(data))


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "opencode.db"
    con = sqlite3.connect(str(db))
    for s in SCHEMA:
        con.execute(s)
    con.execute("INSERT INTO session VALUES ('ses_fake1','prj','/w/repo','t',1,1)")
    con.execute("INSERT INTO session VALUES ('ses_fake2','prj','/w/other','t',1,1)")
    for mid, sid, prov in (("msg_fake1", "ses_fake1", "lan"), ("msg_fake2", "ses_fake2", "cloud")):
        con.execute("INSERT INTO message VALUES (?,?,1,1,?)", (mid, sid, json.dumps(
            {"role": "assistant", "providerID": prov, "modelID": "model-fake",
             "path": {"cwd": "/ignored"}})))
    con.executemany("INSERT INTO part VALUES (?,?,?,?,?,?)", [
        _tool("prt_01", "bash", {"command": "curl -s https://x.example/a", "description": "d"}),
        _tool("prt_02", "webfetch", {"url": "https://docs.example.io/p"}),
        _tool("prt_03", "read", {"filePath": "/w/repo/.env"}),
        _tool("prt_04", "glob", {"pattern": "*.py"}),
        _tool("prt_05", "bash", {"command": "ls"}, session="ses_fake2", message="msg_fake2"),
        ("prt_06", "msg_fake1", "ses_fake1", 1, 1, json.dumps({"type": "text", "text": "hi"})),
    ])
    con.commit()
    con.close()
    cfg = tmp_path / "opencode.json"
    cfg.write_text(json.dumps({"provider": {
        "lan": {"options": {"baseURL": "http://box.local:8080/v1"}},
        "cloud": {"options": {"baseURL": "https://api.example.com/v1"}},
        "bare": {"options": {}}}}))
    monkeypatch.setenv("OPENCODE_DB", str(db))
    monkeypatch.setenv("OPENCODE_CONFIG", str(cfg))
    return db


def test_kinds_and_text(env):
    calls = list(read({}, "studio"))
    assert {(c.kind, c.text) for c in calls} == {
        ("shell", "curl -s https://x.example/a"),
        ("fetch", "https://docs.example.io/p"),
        ("read", "/w/repo/.env"),
        ("shell", "ls"),
    }


def test_fields(env):
    c = next(c for c in read({}, "studio") if c.record_key == "prt_01")
    assert (c.harness, c.machine, c.session_id, c.cwd, c.model) == (
        "opencode", "studio", "ses_fake1", "/w/repo", "model-fake")
    assert c.ts == "2026-11-30T00:53:20.000Z"
    assert c.source_file == str(env)


def test_local_model_from_provider_baseurl(env):
    by = {c.record_key: c for c in read({}, "studio")}
    assert by["prt_01"].local_model is True
    assert by["prt_05"].local_model is False


def test_provider_without_baseurl_is_not_local(env):
    con = sqlite3.connect(str(env))
    con.execute("UPDATE message SET data=? WHERE id='msg_fake2'", (json.dumps(
        {"role": "assistant", "providerID": "bare", "modelID": "m"}),))
    con.commit()
    con.close()
    by = {c.record_key: c for c in read({}, "studio")}
    assert by["prt_05"].local_model is False


def test_incremental_on_rowid(env):
    state = {}
    assert len(list(read(state, "studio"))) == 4
    assert state["rowid"][str(env)] > 0
    assert list(read(state, "studio")) == []
    con = sqlite3.connect(str(env))
    con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                _tool("prt_07", "read", {"filePath": "/w/repo/new"}))
    con.commit()
    con.close()
    assert [c.record_key for c in read(state, "studio")] == ["prt_07"]


def test_missing_database_yields_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "nope.db"))
    assert list(read({}, "studio")) == []
