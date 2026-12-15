from __future__ import annotations

from lib import ledger
from watch.model import Hit, ToolCall
from watch.store import latest_run, load_context, record_run, save_context, write_hits


def make_call(**kw):
    base = dict(ts="2026-12-16T03:00:00Z", machine="studio", harness="claude-code",
                session_id="s1", cwd="/w", model="m", local_model=True, kind="shell",
                text="curl x", source_file="/f.jsonl", record_key="line:1")
    base.update(kw)
    return ToolCall(**base)


def test_rereading_a_call_does_not_duplicate(tmp_tokometer):
    con = ledger.connect()
    c = make_call(record_key="line:7")
    assert write_hits(con, c, [Hit("upload", "high", "x.example")], "studio", "2026-12-16T04:00:00Z", False) == 1
    assert write_hits(con, c, [Hit("upload", "high", "x.example")], "studio", "2026-12-17T04:00:00Z", False) == 0


def test_two_rules_on_one_call_are_two_rows(tmp_tokometer):
    con = ledger.connect()
    n = write_hits(con, make_call(), [Hit("upload", "high", "a"), Hit("metadata", "high", "b")],
                   "studio", "t", False)
    assert n == 2


def test_snippet_is_redacted_and_capped(tmp_tokometer):
    con = ledger.connect()
    write_hits(con, make_call(text="curl -H 'Authorization: Bearer abc123' " + "y" * 400),
               [Hit("upload", "high", "x")], "studio", "t", False)
    (snip,) = con.execute("SELECT snippet FROM tool_flags").fetchone()
    assert "abc123" not in snip and len(snip) <= 301


def test_row_carries_the_call_and_run_fields(tmp_tokometer):
    con = ledger.connect()
    write_hits(con, make_call(), [Hit("upload", "high", "x.example")], "host1", "run1", True)
    row = con.execute("SELECT host, machine, harness, local_model, rule, severity, target,"
                      " run_at, backfill FROM tool_flags").fetchone()
    assert row == ("host1", "studio", "claude-code", 1, "upload", "high", "x.example", "run1", 1)


def test_context_round_trips(tmp_tokometer):
    ctx = load_context(tmp_tokometer / "watch-allow.txt", tmp_tokometer / "watch-domains.txt")
    ctx.seen_domains.add("example.dev")
    ctx.seen_secret_reads.add("/w/.env")
    save_context(ctx)
    again = load_context(tmp_tokometer / "a", tmp_tokometer / "b")
    assert "example.dev" in again.seen_domains
    assert "/w/.env" in again.seen_secret_reads


def test_a_reader_stays_in_backfill_until_its_clean_pass_is_saved(tmp_tokometer):
    ctx = load_context(tmp_tokometer / "a", tmp_tokometer / "b")
    assert ctx.backfilled == set()
    ctx.backfilled.add("claude_code")
    save_context(ctx)
    assert load_context(tmp_tokometer / "a", tmp_tokometer / "b").backfilled == {"claude_code"}


def test_context_reads_allow_and_watch_lists(tmp_tokometer):
    allow = tmp_tokometer / "watch-allow.txt"
    watched = tmp_tokometer / "watch-domains.txt"
    allow.write_text("# c\ngood.example\n")
    watched.write_text("aliyuncs.com\n")
    ctx = load_context(allow, watched)
    assert "good.example" in ctx.allow and "aliyuncs.com" in ctx.watched


def test_latest_run(tmp_tokometer):
    con = ledger.connect()
    assert latest_run(con) is None
    write_hits(con, make_call(record_key="1"), [Hit("upload", "high", "x")], "h", "2026-12-16T04:00:00Z", True)
    write_hits(con, make_call(record_key="2"), [Hit("upload", "high", "x")], "h", "2026-12-17T04:00:00Z", False)
    assert latest_run(con) == ("2026-12-17T04:00:00Z", False)


def test_first_seen_follows_the_rule_and_where_the_session_ran(tmp_tokometer):
    con = ledger.connect()
    cases = [
        ("upload", False, 0),
        ("new-destination", True, 1),
        ("secret-read", False, 1),
        ("secret-read", True, 0),
    ]
    for i, (rule, local, want) in enumerate(cases):
        write_hits(con, make_call(record_key=str(i), local_model=local),
                   [Hit(rule, "low", "t")], "h", "r", False)
        (got,) = con.execute("SELECT first_seen FROM tool_flags ORDER BY rowid DESC LIMIT 1").fetchone()
        assert got == want, (rule, local)


def test_a_run_with_no_hits_is_still_the_latest_run(tmp_tokometer):
    con = ledger.connect()
    record_run("2026-12-18T04:00:00Z", False, 0)
    assert latest_run(con) == ("2026-12-18T04:00:00Z", False)


def test_latest_run_prefers_the_state_record_over_old_rows(tmp_tokometer):
    con = ledger.connect()
    write_hits(con, make_call(), [Hit("upload", "high", "x")], "h", "2026-12-16T04:00:00Z", True)
    record_run("2026-12-17T04:00:00Z", False, 0)
    assert latest_run(con) == ("2026-12-17T04:00:00Z", False)


def test_record_run_and_save_context_keep_each_others_keys(tmp_tokometer):
    ctx = load_context(tmp_tokometer / "a", tmp_tokometer / "b")
    ctx.seen_domains.add("example.dev")
    save_context(ctx)
    record_run("2026-12-17T04:00:00Z", True, 3)
    assert "example.dev" in load_context(tmp_tokometer / "a", tmp_tokometer / "b").seen_domains
    ctx.seen_domains.add("two.dev")
    save_context(ctx)
    con = ledger.connect()
    assert latest_run(con) == ("2026-12-17T04:00:00Z", True)
    assert ledger.load_state("watch")["hits"] == 3


def test_recording_a_run_alone_does_not_end_the_backfill(tmp_tokometer):
    record_run("2026-12-17T04:00:00Z", True, 0, {"claude_code": "ok"})
    assert load_context(tmp_tokometer / "a", tmp_tokometer / "b").backfilled == set()


def test_record_run_keeps_each_readers_status(tmp_tokometer):
    from watch.store import latest_readers
    assert latest_readers() == {}
    record_run("2026-12-17T04:00:00Z", False, 0, {"claude_code": "ok", "omp": "failed"})
    assert latest_readers() == {"claude_code": "ok", "omp": "failed"}


def test_no_run_and_no_table_is_no_run(tmp_tokometer):
    import sqlite3
    assert latest_run(sqlite3.connect(":memory:")) is None
