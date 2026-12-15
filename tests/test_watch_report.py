"""The Watch section at the top of the daily reports."""
from __future__ import annotations

import datetime as dt
import sqlite3
import time

import pytest

import report_html as rh
import report_morning as rm
from lib import ledger
from watch import store


def _ago(hours):
    t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


RUN = _ago(1)   # a run this morning; one older than 26 h reads as stale


def _hit(con, n, rule, severity, ts="2026-12-16T11:14:00Z", target="example.dev",
         snippet="curl x", harness="omp", local=0, cwd="/w/agent-factory", run_at=RUN,
         backfill=0, machine="h"):
    con.execute(
        "INSERT INTO tool_flags (uid, ts, host, machine, harness, session_id, cwd, model,"
        " local_model, rule, severity, target, snippet, source_file, first_seen, run_at,"
        " backfill) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"u{n}", ts, "h", machine, harness, "s", cwd, "mod", local, rule, severity, target,
         snippet, "f", 0, run_at, backfill))
    con.commit()


@pytest.fixture
def con(tmp_tokometer):
    c = sqlite3.connect(str(tmp_tokometer / "ledger.db"))
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _ran(backfill=False, hits=0):
    store.record_run(RUN, backfill, hits)


def test_no_run_renders_nothing(con):
    assert rh.watch_html(con) == ""
    assert rm.watch(con) == ""


def test_no_run_and_no_table_renders_nothing(tmp_tokometer):
    bare = sqlite3.connect(":memory:")
    assert rh.watch_html(bare) == ""
    assert rm.watch(bare) == ""


def test_a_recorded_run_with_no_table_is_a_failed_report(tmp_tokometer):
    bare = sqlite3.connect(":memory:")
    _ran()
    assert rm.watch(bare) == "## Watch: report failed: OperationalError\n"
    assert "Watch: report failed: OperationalError" in rh.watch_html(bare)


def test_zero_hits_is_the_heading_alone(con):
    _ran()
    assert rm.watch(con) == "## Watch: 0 new since yesterday's report\n"
    out = rh.watch_html(con)
    assert "Watch: 0 new since yesterday&#x27;s report" in out or \
        "Watch: 0 new since yesterday's report" in out
    assert "<table" not in out


def test_high_hit_sorts_first_and_heading_counts_high(con):
    _ran()
    _hit(con, 1, "secret-read", "medium", ts="2026-12-16T10:00:00Z", target=".env")
    _hit(con, 2, "pipe-to-shell", "high", ts="2026-12-16T12:00:00Z")
    md = rm.watch(con)
    assert md.startswith("## Watch: 2 new since yesterday's report, 1 high")
    assert md.index("pipe-to-shell") < md.index("secret-read")
    html = rh.watch_html(con)
    assert html.index("pipe-to-shell") < html.index("secret-read")


def test_new_destinations_counted_not_listed(con):
    _ran()
    _hit(con, 1, "new-destination", "low", target="example.dev", local=1)
    _hit(con, 2, "new-destination", "low", target="example.dev", local=1)
    _hit(con, 3, "new-destination", "low", target="api.example.org", local=1)
    md = rm.watch(con)
    assert md.startswith("## Watch: 3 new since yesterday's report")
    assert "New destinations from local-model sessions: 3 (example.dev 2, api.example.org 1)" in md
    assert "| new-destination |" not in md
    assert "<tr><td>" not in rh.watch_html(con)


def test_top_five_destinations_only(con):
    _ran()
    for i in range(7):
        _hit(con, i, "new-destination", "low", target=f"d{i}.example", local=1)
    md = rm.watch(con)
    assert "7 (" in md and md.count(".example ") + md.count(".example)") == 5


def test_local_time_conversion(con, monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        _ran()
        _hit(con, 1, "pipe-to-shell", "high", ts="2026-12-16T11:14:00Z", local=1)
        assert "12-16 03:14" in rm.watch(con)
        assert "12-16 03:14" in rh.watch_html(con)
        assert "omp (local)" in rm.watch(con)
        assert "agent-factory" in rm.watch(con)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_html_escapes_everything(con):
    _ran()
    _hit(con, 1, "upload", "high", snippet="<script>alert(1)</script>",
         target="<b>x</b>", cwd="/w/<i>r</i>", harness="<u>h</u>")
    out = rh.watch_html(con)
    assert "<script>" not in out and "<b>x</b>" not in out
    assert "<i>r</i>" not in out and "<u>h</u>" not in out
    assert "&lt;script&gt;" in out


def test_only_latest_run_counts(con):
    _ran()
    _hit(con, 1, "upload", "high", run_at="2026-12-15T15:00:00Z", snippet="OLDHIT")
    assert "OLDHIT" not in rm.watch(con)


def test_backfill_heading(con):
    _ran(backfill=True, hits=3)
    _hit(con, 1, "upload", "high", backfill=1)
    _hit(con, 2, "secret-read", "medium", backfill=1)
    _hit(con, 3, "new-destination", "low", backfill=1, local=1)
    assert rm.watch(con).startswith("## Watch: first run, 3 hits across all history")
    assert "first run, 3 hits across all history" in rh.watch_html(con)


def test_latest_hits_shape(con):
    _ran()
    _hit(con, 1, "upload", "high")
    run_at, backfill, rows = store.latest_hits(con)
    assert run_at == RUN and backfill is False and len(rows) == 1


def test_a_run_older_than_26_hours_reads_no_run_since_its_day(con):
    old = _ago(30)
    store.record_run(old, False, 1, {"claude_code": "ok"})
    _hit(con, 1, "upload", "high", run_at=old, snippet="STALEHIT")
    day = dt.datetime.strptime(old, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=dt.timezone.utc).astimezone().strftime("%a")
    assert rm.watch(con) == "## Watch: no run since %s\n" % day
    html = rh.watch_html(con)
    assert "Watch: no run since %s" % day in html and "STALEHIT" not in html


def test_a_run_a_week_old_names_the_date(con):
    old = _ago(24 * 9)
    store.record_run(old, False, 0)
    t = dt.datetime.strptime(old, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).astimezone()
    assert rm.watch(con) == "## Watch: no run since %s %d\n" % (t.strftime("%b"), t.day)


def test_each_failed_reader_is_named_in_the_heading(con):
    store.record_run(RUN, False, 1, {"claude_code": "ok", "omp": "failed", "opencode": "failed"})
    _hit(con, 1, "upload", "high")
    md = rm.watch(con)
    assert md.startswith("## Watch: 1 new since yesterday's report, 1 high "
                         "(omp failed) (opencode failed)\n")
    assert "(omp failed) (opencode failed)" in rh.watch_html(con)


def test_a_stale_run_still_names_its_failed_readers(con):
    old = _ago(30)
    store.record_run(old, False, 0, {"omp": "failed"})
    assert rm.watch(con).rstrip().endswith("(omp failed)")


def test_any_error_renders_one_failure_line(con, monkeypatch):
    _ran()

    def boom(_con):
        raise ValueError("bad row")

    monkeypatch.setattr(store, "latest_hits", boom)
    assert rm.watch(con) == "## Watch: report failed: ValueError\n"
    html = rh.watch_html(con)
    assert "Watch: report failed: ValueError" in html and "bad row" not in html


def test_a_readers_first_read_in_a_later_run_is_not_counted_new(con):
    _ran()
    _hit(con, 1, "upload", "high", harness="claude-code")
    _hit(con, 2, "pipe-to-shell", "high", harness="opencode", backfill=1, snippet="OLD1")
    _hit(con, 3, "secret-read", "medium", harness="opencode", backfill=1, snippet="OLD2")
    md = rm.watch(con)
    assert md.startswith("## Watch: 1 new since yesterday's report, 1 high; "
                         "first read of opencode: 2 hits\n")
    assert "OLD1" in md and "OLD2" in md   # still listed, under the honest heading


def test_a_seat_another_machine_ran_names_that_machine(con):
    _ran()
    _hit(con, 1, "pipe-to-shell", "high", harness="agent-factory", local=1, machine="laptop")
    _hit(con, 2, "upload", "high", harness="agent-factory", local=1)
    md = rm.watch(con)
    assert "| agent-factory seat (laptop) |" in md
    assert "| agent-factory (local) |" in md
    assert "agent-factory seat (laptop)" in rh.watch_html(con)
