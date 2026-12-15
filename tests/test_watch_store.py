from __future__ import annotations

from lib import ledger
from watch.model import Hit, ToolCall
from watch.store import latest_run, load_context, save_context, write_hits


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


def test_backfill_until_first_save(tmp_tokometer):
    ctx = load_context(tmp_tokometer / "a", tmp_tokometer / "b")
    assert ctx.backfill is True
    save_context(ctx)
    assert load_context(tmp_tokometer / "a", tmp_tokometer / "b").backfill is False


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
