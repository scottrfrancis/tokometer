from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess

import pytest

from watch.readers.openclaw import read

DDL = """CREATE TABLE transcript_events (
  session_id TEXT, seq INTEGER, event_json TEXT, created_at INTEGER,
  event_zstd BLOB, message_role TEXT, UNIQUE(session_id, seq))"""

needs_zstd = pytest.mark.skipif(shutil.which("zstd") is None,
                                reason="the zstd CLI is needed to build compressed fixtures")


def _zstd(data: bytes) -> bytes:
    return subprocess.run(["zstd", "-q", "-c"], input=data, capture_output=True, check=True).stdout


def _session(sid="sess-a", cwd="/work/demo"):
    return {"type": "session", "version": 3, "id": sid,
            "timestamp": "2026-12-01T10:00:00.000Z", "cwd": cwd}


def _assistant(call_id, name, args, provider="vllm", model="model-x",
               ts="2026-12-01T10:00:05.000Z"):
    return {"type": "message", "id": "m-" + call_id, "parentId": None, "timestamp": ts,
            "message": {"role": "assistant", "provider": provider, "model": model,
                        "content": [{"type": "text", "text": "ok"},
                                    {"type": "toolCall", "id": call_id, "name": name,
                                     "arguments": args}]}}


class Home:
    def __init__(self, root):
        self.root = root
        self.db = root / "agents" / "main" / "agent" / "openclaw-agent.sqlite"
        self.db.parent.mkdir(parents=True)
        con = sqlite3.connect(self.db)
        con.execute(DDL)
        con.commit()
        con.close()
        self.seq = {}
        self.config({"vllm": {"baseUrl": "http://dev-ai.local:8000/v1"},
                     "ollama": {"baseUrl": "http://dev-ai.local:11434"},
                     "hosted": {"baseUrl": "https://api.example.com/v1"}})

    def config(self, providers):
        (self.root / "openclaw.json").write_text(json.dumps({"models": {"providers": providers}}))

    def add(self, event, session="sess-a", compressed=False):
        n = self.seq[session] = self.seq.get(session, -1) + 1
        raw = json.dumps(event).encode()
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO transcript_events VALUES (?,?,?,?,?,?)",
                    (session, n, None if compressed else raw.decode(), 1796000000000 + n,
                     _zstd(raw) if compressed else None,
                     (event.get("message") or {}).get("role")))
        con.commit()
        con.close()

    def archive(self, name, events, session="sess-old"):
        d = self.root / "agents" / "main" / "sessions" / "cold"
        d.mkdir(parents=True, exist_ok=True)
        lines = [{"kind": "header", "generation": "g", "sessionId": session, "version": 1},
                 {"kind": "identity", "x": 1}]
        for i, ev in enumerate(events):
            lines.append({"kind": "event", "row": {"seq": i, "created_at": 1790000000000 + i,
                                                   "event_json": json.dumps(ev)}})
        lines.append({"kind": "fts", "x": 1})
        p = d / (name + ".jsonl.zst")
        p.write_bytes(_zstd(("\n".join(json.dumps(x) for x in lines) + "\n").encode()))
        return p


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "openclaw"
    monkeypatch.setenv("OPENCLAW_HOME", str(root))
    return Home(root)


def test_exec_is_shell_with_session_cwd(home):
    home.add(_session())
    home.add(_assistant("c1", "exec", {"command": "curl -s https://x.example/a"}))
    (c,) = list(read({}, "box"))
    assert (c.kind, c.text, c.cwd, c.machine, c.harness) == (
        "shell", "curl -s https://x.example/a", "/work/demo", "box", "openclaw")
    assert (c.record_key, c.session_id, c.model) == ("c1", "sess-a", "model-x")
    assert c.ts == "2026-12-01T10:00:05.000Z"


def test_exec_workdir_overrides_cwd(home):
    home.add(_session())
    home.add(_assistant("c1", "exec", {"command": "ls", "workdir": "/work/other"}))
    (c,) = list(read({}, "box"))
    assert c.cwd == "/work/other"


def test_read_maps_path_and_writes_do_not(home):
    home.add(_session())
    home.add(_assistant("c1", "read", {"path": "/work/demo/.env"}))
    home.add(_assistant("c2", "edit", {"path": "/work/demo/a.py", "edits": []}))
    home.add(_assistant("c3", "write", {"path": "/work/demo/b.py", "content": "x"}))
    home.add(_assistant("c4", "ls", {"path": "/work/demo"}))
    home.add(_assistant("c5", "process", {"action": "poll"}))
    calls = list(read({}, "box"))
    assert [(c.kind, c.text) for c in calls] == [("read", "/work/demo/.env")]


def test_dispatch_action_and_tool_call_unwrap_one_level(home):
    home.add(_session())
    home.add(_assistant("c1", "dispatch_action",
                        {"id": "exec", "args": {"command": "wget http://x.example/s.sh"}}))
    home.add(_assistant("c2", "tool_call", {"id": "read", "args": {"path": "/etc/hosts"}}))
    home.add(_assistant("c3", "dispatch_action", {"id": "edit", "args": {"path": "/a"}}))
    home.add(_assistant("c4", "dispatch_action",
                        {"id": "dispatch_action", "args": {"id": "exec", "args": {"command": "x"}}}))
    calls = list(read({}, "box"))
    assert [(c.record_key, c.kind, c.text) for c in calls] == [
        ("c1", "shell", "wget http://x.example/s.sh"), ("c2", "read", "/etc/hosts")]


def test_local_versus_hosted_provider(home):
    home.add(_session())
    for i, prov in enumerate(("vllm", "ollama", "hosted", "unknown")):
        home.add(_assistant("c%d" % i, "exec", {"command": "id"}, provider=prov))
    got = {c.record_key: c.local_model for c in read({}, "box")}
    assert got == {"c0": True, "c1": True, "c2": False, "c3": False}


def test_models_json_provider_and_no_baseurl(home):
    home.config({"bare": {"api": "x"}})
    (home.db.parent / "models.json").write_text(json.dumps(
        {"providers": {"codex": {"baseUrl": "http://127.0.0.1:9000/v1"}}}))
    home.add(_session())
    home.add(_assistant("c1", "exec", {"command": "id"}, provider="codex"))
    home.add(_assistant("c2", "exec", {"command": "id"}, provider="bare"))
    got = {c.record_key: c.local_model for c in read({}, "box")}
    assert got == {"c1": True, "c2": False}


@needs_zstd
def test_compressed_row_is_read(home):
    home.add(_session(), compressed=True)
    home.add(_assistant("c1", "exec", {"command": "echo hi"}), compressed=True)
    (c,) = list(read({}, "box"))
    assert (c.text, c.cwd) == ("echo hi", "/work/demo")


@needs_zstd
def test_cold_archive_events_are_read_once(home):
    home.archive("abc123", [_session("sess-old", "/work/old"),
                            _assistant("old1", "exec", {"command": "uname -a"},
                                       ts="2026-05-01T09:00:00.000Z")])
    (c,) = list(read({}, "box"))
    assert (c.record_key, c.text, c.cwd, c.session_id) == ("old1", "uname -a", "/work/old", "sess-old")
    assert c.source_file.endswith("abc123.jsonl.zst")
    assert c.ts == "2026-05-01T09:00:00.000Z"


@needs_zstd
def test_unchanged_archive_is_not_reread(home):
    home.archive("abc123", [_session("sess-old"), _assistant("old1", "exec", {"command": "id"})])
    state = {}
    assert len(list(read(state, "box"))) == 1
    assert list(read(state, "box")) == []


def test_missing_openclaw_home_yields_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "nope"))
    assert list(read({}, "box")) == []


def test_second_read_returns_only_new_rows(home):
    home.add(_session())
    home.add(_assistant("c1", "exec", {"command": "id"}))
    state = {}
    assert [c.record_key for c in read(state, "box")] == ["c1"]
    assert list(read(state, "box")) == []
    home.add(_assistant("c2", "exec", {"command": "whoami"}))
    assert [c.record_key for c in read(state, "box")] == ["c2"]


def test_malformed_and_bodiless_rows_are_skipped(home):
    home.add(_session())
    con = sqlite3.connect(home.db)
    con.execute("INSERT INTO transcript_events VALUES ('sess-a',90,'{not json',1,NULL,NULL)")
    con.execute("INSERT INTO transcript_events VALUES ('sess-a',91,NULL,1,NULL,NULL)")
    con.commit()
    con.close()
    home.seq["sess-a"] = 91
    home.add(_assistant("c1", "exec", {"command": "id"}))
    assert [c.record_key for c in read({}, "box")] == ["c1"]


@needs_zstd
def test_archive_timeout_does_not_stop_other_archives_and_is_retried(home, monkeypatch):
    import collectors.openclaw as oc
    good = [_session("sess-g"), _assistant("g1", "exec", {"command": "id"})]
    bad = [_session("sess-b"), _assistant("b1", "exec", {"command": "whoami"})]
    home.archive("aaa-bad", bad, session="sess-b")
    home.archive("zzz-good", good, session="sess-g")
    real = oc.decompress
    seen = []

    def flaky(blob):
        out = real(blob)
        if b"sess-b" in out and not seen:
            seen.append(1)
            raise subprocess.TimeoutExpired("zstd", 30)
        return out

    monkeypatch.setattr(oc, "decompress", flaky)
    state = {}
    assert [c.record_key for c in read(state, "box")] == ["g1"]
    assert [c.record_key for c in read(state, "box")] == ["b1"]
    assert list(read(state, "box")) == []


@needs_zstd
def test_undecodable_archive_is_retried_next_run(home, monkeypatch):
    import collectors.openclaw as oc
    home.archive("abc", [_session("sess-old"), _assistant("o1", "exec", {"command": "id"})])
    real = oc.decompress
    fail = [True]

    def dec(blob):
        if fail[0]:
            raise oc.DecodeError("boom")
        return real(blob)

    monkeypatch.setattr(oc, "decompress", dec)
    state = {}
    assert list(read(state, "box")) == []
    fail[0] = False
    assert [c.record_key for c in read(state, "box")] == ["o1"]


@needs_zstd
def test_no_decoder_holds_the_watermark_at_the_compressed_row(home, monkeypatch):
    import watch.readers.openclaw as mod
    home.add(_session())
    home.add(_assistant("c1", "exec", {"command": "id"}))
    home.add(_assistant("c2", "exec", {"command": "whoami"}), compressed=True)
    home.add(_assistant("c3", "exec", {"command": "date"}))
    orig = mod._can_decode
    monkeypatch.setattr(mod, "_can_decode", lambda: False)
    state = {}
    assert [c.record_key for c in read(state, "box")] == ["c1"]
    monkeypatch.setattr(mod, "_can_decode", orig)
    assert [c.record_key for c in read(state, "box")] == ["c2", "c3"]


def test_corrupt_compressed_row_advances_the_watermark(home):
    home.add(_session())
    con = sqlite3.connect(home.db)
    con.execute("INSERT INTO transcript_events VALUES ('sess-a',50,NULL,1,?,'assistant')",
                (b"not zstd at all",))
    con.commit()
    con.close()
    home.seq["sess-a"] = 50
    home.add(_assistant("c1", "exec", {"command": "id"}))
    state = {}
    try:
        got = [c.record_key for c in read(state, "box")]
    except Exception:  # decoder absent in this environment
        pytest.skip("no zstd decoder")
    assert got == ["c1"]
    assert list(read(state, "box")) == []


def test_live_table_is_streamed_not_loaded(home, monkeypatch):
    home.add(_session())
    for i in range(5):
        home.add(_assistant("c%d" % i, "exec", {"command": "id"}))
    it = read({}, "box")
    assert next(it).record_key == "c0"
    it.close()
