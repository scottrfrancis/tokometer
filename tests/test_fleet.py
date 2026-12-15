"""fleet.py: one report for every machine, built from Beaufort's bronze table.

Every machine pushes its ledger rows to bronze.tokometer_usage. On the hub,
fleet.py reads them back into an in-memory ledger (same columns, plus host,
arrival time and build), renders the morning report over all of them, and
writes a summary that Morning Kata prints verbatim.

Records below have the types psycopg2 returns for bronze rows: aware
datetimes, Decimal cost, JSONB meta as a dict. Expected values are worked out
by hand from lib/pricing.py rates, not by the code under test.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import pytest

import fleet
from lib import pricing

M = 1_000_000
NOW = dt.datetime(2026, 12, 3, 4, 40).astimezone()          # report time, local
TODAY = NOW.date()
YDAY = dt.datetime(2026, 12, 2, 10, 0).astimezone()          # inside "yesterday"
HUB_BUILD = "0d06d72"
EXPECTED = ["studio", "bladerunner14", "dev", "dev-ai", "hasami", "mini"]


def rec(host, ts, *, harness="claude-code", provider="anthropic", model="claude-opus-5-5",
        i=0, o=0, cr=0, cw=0, org="Personal", sub="max", build=HUB_BUILD,
        source="session-file", arrived=None, uid=None, **meta):
    m = {"source": source, "confidence": "exact", **meta}
    if org is not None:
        m["org"] = org
    if sub is not None:
        m["subscription"] = sub
    if build is not None:
        m["tokometer_version"] = build
    return {"uid": uid or f"{host}:{harness}:{ts.isoformat()}:{model}", "host": host, "ts": ts,
            "harness": harness, "provider": provider, "model": model, "account": "a",
            "session_id": "s", "cwd": "/w/repo", "input_tokens": i, "output_tokens": o,
            "cache_read": cr, "cache_write": cw, "cost_usd": Decimal("0"), "meta": m,
            "arrived_at": arrived or ts}


def heartbeat(host, at, build=HUB_BUILD):
    return rec(host, at, harness="tokometer", provider=None, model=None, org=None, sub=None,
               build=build, source="heartbeat", uid=f"heartbeat:{host}:{at.date()}")


def fleet_rows():
    """Yesterday: studio and dev on Opus, hasami's OpenClaw on dev-ai.
    Earlier this month: bladerunner14 on Sonnet. Before the month: studio."""
    return [
        rec("studio", YDAY, i=M),                                             # $4.00
        rec("dev", YDAY, i=M, org="Acme", sub="team", build="4d43908"),     # $4.00
        rec("hasami", YDAY, harness="openclaw", provider="dev-ai", model="workhorse",
            i=M, org="Local", sub="self-hosted"),                             # $0.1875
        rec("bladerunner14", dt.datetime(2026, 12, 1, 9, 0).astimezone(),
            model="claude-sonnet-5-5", i=M,
            arrived=dt.datetime(2026, 12, 1, 9, 30).astimezone()),            # $2.00, Tue
        rec("studio", dt.datetime(2026, 11, 30, 12, 0).astimezone(), i=M),    # before Dec 1
        heartbeat("studio", dt.datetime(2026, 12, 3, 0, 10).astimezone()),
        heartbeat("dev", dt.datetime(2026, 12, 3, 0, 20).astimezone(), build="4d43908"),
        heartbeat("hasami", dt.datetime(2026, 12, 3, 0, 5).astimezone()),
        heartbeat("dev-ai", dt.datetime(2026, 12, 3, 1, 0).astimezone()),
    ]


@pytest.fixture
def con():
    return fleet.load(fleet_rows())


def _report(con, since=dt.date(2026, 11, 28)):
    return fleet.Report(con, expected=EXPECTED, since=since, now=NOW, hub_build=HUB_BUILD,
                        last_seen={})


# ---- loading bronze rows

def test_bronze_columns_and_meta_become_ledger_columns():
    r = rec("studio", YDAY, i=10, o=5, cr=None, cw=None, provider=None, reasoning_tokens=7)
    r["meta"]["provider"] = "omlx"
    con = fleet.load([r])

    row = con.execute("SELECT host, provider, input_tokens, cache_read_tokens, cache_write_tokens,"
                      " reasoning_tokens, org, subscription, build FROM usage").fetchone()

    assert row == ("studio", "omlx", 10, 0, 0, 7, "Personal", "max", HUB_BUILD)


def test_heartbeats_stay_out_of_the_usage_table(con):
    (n,) = con.execute("SELECT COUNT(*) FROM usage WHERE harness = 'tokometer'").fetchone()
    assert n == 0


# ---- the numbers Kata prints

def test_yesterday_counts_every_machine_that_did_work(con):
    s = _report(con).summary()

    assert s["yesterday"]["tokens"] == 3 * M
    assert s["yesterday"]["value"] == pytest.approx(4.00 + 4.00 + 0.1875)
    assert s["yesterday"]["machines"] == 3


def test_month_to_date_value_is_split_by_account(con):
    s = _report(con).summary()

    assert s["period"]["start"] == "2026-12-01", "the month start is after the start date"
    assert s["period"]["value"] == pytest.approx(4 + 4 + 0.1875 + 2), "Nov 30 is excluded"
    assert s["period"]["by_account"] == [
        ["Personal max", pytest.approx(6.00)],
        ["Acme team", pytest.approx(4.00)],
        ["Local", pytest.approx(0.1875)],
    ]


def test_the_summary_matches_the_price_table_row_by_row(con):
    """Independent check: price each row with lib.pricing directly."""
    expected = sum(pricing.value_usd(r["model"], r["input_tokens"], 0, 0, 0, 0, r["provider"])
                   for r in fleet_rows()
                   if r["harness"] != "tokometer" and r["ts"].date() >= dt.date(2026, 12, 1))

    assert _report(con).summary()["period"]["value"] == pytest.approx(expected)


def test_kata_lines(con):
    lines = _report(con).summary()["kata_lines"]

    assert lines == [
        ":bar_chart: Tokens yesterday: 3.0M on 3 machines, $8.19 list value",
        "   MTD $10: Personal max $6.00 · Acme team $4.00 · Local $0.19",
        ":warning: bladerunner14: no data since Tue",
        ":warning: mini: no data yet",
        ":warning: dev: build 4d43908, hub runs 0d06d72",
    ]


# ---- flags

def test_a_machine_heard_from_today_is_not_flagged_even_when_idle(con):
    by_host = {m.host: m for m in _report(con).machines()}

    assert by_host["dev-ai"].flags == [], "dev-ai did no work but its heartbeat arrived"
    assert by_host["studio"].flags == []


def test_last_arrival_comes_from_all_of_bronze_when_older_than_the_window(con):
    r = fleet.Report(con, expected=EXPECTED, since=dt.date(2026, 11, 28), now=NOW,
                     hub_build=HUB_BUILD,
                     last_seen={"mini": dt.datetime(2026, 11, 20, 8, 0).astimezone()})

    mini = next(m for m in r.machines() if m.host == "mini")

    assert mini.flags == ["no data since Nov 20"]


# ---- the start date

def test_before_the_first_full_day_kata_says_when_counting_starts():
    con = fleet.load([rec("studio", dt.datetime(2026, 11, 28, 2, 0).astimezone(), i=M)])
    r = fleet.Report(con, expected=["studio"], since=dt.date(2026, 11, 28),
                     now=dt.datetime(2026, 11, 28, 4, 40).astimezone(), hub_build=HUB_BUILD,
                     last_seen={"studio": dt.datetime(2026, 11, 28, 2, 0).astimezone()})

    assert r.summary()["kata_lines"] == [
        ":bar_chart: Tokens: the all-machines count starts today, Nov 28"]


def test_in_the_start_month_the_period_reads_since_the_start_date():
    con = fleet.load([rec("studio", dt.datetime(2026, 11, 28, 10, 0).astimezone(), i=M)])
    r = fleet.Report(con, expected=["studio"], since=dt.date(2026, 11, 28),
                     now=dt.datetime(2026, 11, 29, 4, 40).astimezone(), hub_build=HUB_BUILD,
                     last_seen={"studio": dt.datetime(2026, 11, 29, 0, 10).astimezone()})

    s = r.summary()

    assert s["period"]["start"] == "2026-11-28"
    assert s["kata_lines"][1].startswith("   Since Nov 28 $4.00: Personal max $4.00")


# ---- the HTML

def test_the_page_covers_every_machine(con):
    html = _report(con).html()

    assert "tokometer fleet report" in html
    assert '$10.19</div><div class="lbl">list value' in html, "Nov 30 is before the period"
    for host in EXPECTED:
        assert f"<td>{host}</td>" in html, host


# ---- outputs

def test_write_puts_the_page_and_summary_where_kata_and_studio_read_them(con, tmp_path):
    paths = _report(con).write(tmp_path)

    assert (tmp_path / "fleet-2026-12-03.html").is_file()
    assert (tmp_path / "fleet-latest.html").read_text() == (tmp_path / "fleet-2026-12-03.html").read_text()
    summary = json.loads((tmp_path / "fleet-summary.json").read_text())
    assert summary["date"] == "2026-12-03"
    assert paths["summary"] == tmp_path / "fleet-summary.json"


def test_recent_rows_that_name_no_build_are_flagged():
    """A client older than the build stamp sends rows without one."""
    con = fleet.load([rec("dev", YDAY, i=M, build=None)])
    r = fleet.Report(con, expected=["dev"], since=dt.date(2026, 11, 28), now=NOW,
                     hub_build=HUB_BUILD, last_seen={})

    (dev,) = r.machines()

    assert dev.flags == ["build unknown, hub runs 0d06d72"]


# ---- work one machine records for another (a remote agent seat)

LAPTOP_BUILD = "91e2806"


def _for_laptop(arrived):
    """dev's collector recorded a call the laptop's model served; dev pushed it."""
    return rec("dev", YDAY, harness="agent-factory", provider="llama.cpp",
               model="qwen3.6-35b-a3b-mtp", i=M, org="Local", sub="self-hosted",
               arrived=arrived, machine="bladerunner14")


def _machines(rows, last_seen=None):
    r = fleet.Report(fleet.load(rows), expected=EXPECTED, since=dt.date(2026, 11, 28),
                     now=NOW, hub_build=HUB_BUILD, last_seen=last_seen or {})
    return {m.host: m for m in r.machines()}


def test_work_pushed_for_another_machine_counts_where_it_ran():
    at = dt.datetime(2026, 12, 3, 0, 30).astimezone()
    by_host = _machines([_for_laptop(at), heartbeat("dev", at),
                         heartbeat("bladerunner14", at, build=HUB_BUILD)])

    assert by_host["bladerunner14"].tokens_yesterday == M
    assert by_host["bladerunner14"].last_activity == YDAY
    assert by_host["dev"].tokens_yesterday == 0


def test_rows_pushed_for_a_machine_do_not_say_it_was_heard_from():
    """The laptop roams. dev pushing its seats' calls must not hide that the laptop itself
    has gone quiet, nor flag a build the laptop never reported."""
    at = dt.datetime(2026, 12, 3, 0, 30).astimezone()
    by_host = _machines([_for_laptop(at), heartbeat("dev", at)],
                        last_seen={"bladerunner14": dt.datetime(2026, 11, 20, 8, 0).astimezone()})

    assert by_host["bladerunner14"].flags == ["no data since Nov 20"]


def test_rows_pushed_for_a_machine_do_not_give_it_the_pushers_build():
    own = dt.datetime(2026, 12, 3, 0, 30).astimezone()
    by_host = _machines([heartbeat("bladerunner14", own, build=LAPTOP_BUILD),
                         _for_laptop(own + dt.timedelta(minutes=30)), heartbeat("dev", own)])

    assert by_host["bladerunner14"].build == LAPTOP_BUILD
    assert by_host["bladerunner14"].flags == [f"build {LAPTOP_BUILD}, hub runs {HUB_BUILD}"]


def test_the_machine_that_pushed_is_heard_from_by_those_rows():
    at = dt.datetime(2026, 12, 3, 0, 30).astimezone()
    by_host = _machines([_for_laptop(at), heartbeat("bladerunner14", at)])

    assert by_host["dev"].last_seen == at
    assert by_host["dev"].flags == []


# ---- the Sankey: commits and PRs every machine pushed

def commit(sha, ts, *, repo="acme-app", host="studio", code=(0, 0), docs=(0, 0), tests=(0, 0),
           split=True):
    """A bronze.commit_metric row; meta holds its lines by file role."""
    m = {"code_add": code[0], "code_del": code[1], "docs_add": docs[0], "docs_del": docs[1],
         "test_add": tests[0], "test_del": tests[1]}
    return {"uid": f"commit:{sha}", "host": host, "repo": repo, "branch": None, "sha": sha,
            "ts": ts, "author": "dev@example.com", "loc_added": code[0] + docs[0] + tests[0],
            "loc_removed": code[1] + docs[1] + tests[1], "files_changed": 3, "message": None,
            "meta": m if split else None, "arrived_at": ts}


def pr(number, ts, repo="acme/acme-app", state="merged"):
    return {"uid": f"pr:{repo}#{number}", "host": "studio", "repo": repo, "pr_number": number,
            "ts": ts, "state": state, "title": "feat: something", "author": None,
            "branch": None, "arrived_at": ts}


def test_commits_from_bronze_become_ledger_commits_split_by_file_role():
    at = dt.datetime(2026, 12, 2, 18, 0, tzinfo=dt.timezone.utc)
    con = fleet.load([], commits=[commit("a1", at, code=(90, 10), docs=(5, 0), tests=(20, 4))])

    row = con.execute("SELECT repo, sha, ts, files, code_add, code_del, docs_add, docs_del,"
                      " test_add, test_del FROM commit_metric").fetchone()

    assert row == ("acme-app", "a1", "2026-12-02T18:00:00Z", 3, 90, 10, 5, 0, 20, 4)


def test_a_commit_pushed_without_its_split_has_no_lines_by_role():
    con = fleet.load([], commits=[commit("a1", YDAY, code=(90, 10), split=False)])

    row = con.execute("SELECT code_add, code_del, docs_add, test_add FROM commit_metric").fetchone()

    assert row == (0, 0, 0, 0)


def _at(r, cwd):
    r["cwd"] = cwd
    return r


def test_the_page_draws_the_output_token_sankey_for_every_machine():
    """Two machines worked in one repo, whose commits were all code; OpenClaw
    on the hub worked in no repo."""
    rows = [_at(rec("studio", YDAY, o=3000), "/Users/someone/workspace/acme-app"),
            _at(rec("dev", YDAY, o=1000, build="4d43908"), "/home/someone/workspace/acme-app"),
            _at(rec("hasami", YDAY, harness="openclaw", provider="dev-ai", model="workhorse",
                    o=500, org="Local", sub="self-hosted"), None)]
    con = fleet.load(rows, commits=[commit("a1", YDAY, code=(90, 10)),
                                    commit("b2", YDAY, host="dev", code=(30, 0))])

    html = _report(con).html()

    assert "Productivity" in html
    assert '<div class="num">130</div><div class="lbl">code LOC touched' in html
    assert '>acme-app (4.0K)</text>' in html, "both machines' tokens reach the repo"
    assert '>code (4.0K)</text>' in html
    assert '>unattributed (500)</text>' in html


def _repo_nodes(html: str) -> dict[str, str]:
    """Sankey repo-column labels: name -> shown token count."""
    import re
    return dict(re.findall(r'<text x="623.0" [^>]*>([^<]+) \(([^)]+)\)</text>', html))


def test_worktrees_and_scratchpads_count_under_their_parent_project():
    scratch = ("/private/tmp/claude-501/-Users-someone-workspace-acme-app/"
               "4fcec60f-32b7-41b5-8f81-78bd3c96eaac/scratchpad/wt-b55")
    hb = heartbeat("studio", YDAY)
    hb["meta"]["checkouts"] = {"/Users/someone/workspace/acme-wt": "acme-app"}
    rows = [hb,
            _at(rec("studio", YDAY, o=3000), "/Users/someone/workspace/acme-app"),
            _at(rec("studio", YDAY, o=1000, uid="u2"), "/Users/someone/workspace/acme-wt"),
            _at(rec("studio", YDAY, o=500, uid="u3"), scratch)]
    con = fleet.load(rows, commits=[commit("a1", YDAY, code=(90, 10)),
                                    commit("b2", YDAY, repo="acme-wt", code=(30, 0))])

    nodes = _repo_nodes(_report(con).html())

    assert nodes == {"acme-app": "4.5K"}, nodes


def _output_nodes(html: str) -> dict[str, str]:
    import re
    return dict(re.findall(r'<text x="[0-9.]+" [^>]*text-anchor="end" class="sk-lab">'
                           r'([^<]+) \(([^)]+)\)</text>', html))


def test_a_harness_with_no_folder_counts_under_its_project_as_overhead(monkeypatch):
    # OpenClaw's mail work names no folder and writes no commits: it belongs to
    # its project, but none of that project's code, docs or tests.
    monkeypatch.setenv("TOKOMETER_HARNESS_PROJECTS", "openclaw=acme-bot")
    rows = [_at(rec("studio", YDAY, o=1000), "/Users/someone/workspace/acme-bot"),
            _at(rec("hasami", YDAY, harness="openclaw", provider="dev-ai", model="workhorse",
                    o=500, org="Local", sub="self-hosted"), None)]
    con = fleet.load(rows, commits=[commit("a1", YDAY, repo="acme-bot", code=(90, 10))])

    html = _report(con).html()

    assert _repo_nodes(html) == {"acme-bot": "1.5K"}
    assert _output_nodes(html) == {"overhead": "500", "code": "1.0K"}


def test_a_folder_names_the_project_even_for_a_mapped_harness(monkeypatch):
    monkeypatch.setenv("TOKOMETER_HARNESS_PROJECTS", "openclaw=acme-bot")
    rows = [_at(rec("hasami", YDAY, harness="openclaw", o=500), "/Users/someone/workspace/acme-app")]
    con = fleet.load(rows, commits=[commit("a1", YDAY, code=(90, 10))])

    assert _repo_nodes(_report(con).html()) == {"acme-app": "500"}


def test_the_page_counts_merged_prs_in_the_period():
    con = fleet.load([rec("studio", YDAY, o=10)],
                     prs=[pr(50, YDAY), pr(51, YDAY, repo="acme/acme-api"),
                          pr(52, YDAY, state="opened"),
                          pr(49, dt.datetime(2026, 11, 30, 12, 0).astimezone())])

    html = _report(con).html()

    assert '<div class="num">2</div><div class="lbl">PRs merged' in html


# ---- the tool-call watch
#
# The watch tests use machines of their own, gpu and mac, which push nothing but heartbeats
# and watch rows; the fleet fixtures above stay as they are.

def _local(*a):
    return dt.datetime(*a).astimezone()


def hb_watch(host, at, on):
    r = heartbeat(host, at)
    r["meta"]["watch"] = on
    return r


def watch_row(host, run_at, counts, *, high=0, backfill=False, ts=None, **meta):
    """What push.client sends per run: zero tokens, ts is the push time, meta.run_at the run."""
    return rec(host, ts or run_at, harness="tokometer", provider=None, model=None, org=None,
               sub=None, build=HUB_BUILD, source="watch", uid=f"watch:{host}:{run_at.isoformat()}",
               run_at=run_at.isoformat(), backfill=backfill, counts=counts, high=high, **meta)


WATCH_AT = _local(2026, 12, 3, 3, 0)        # 1h40 before NOW
HB_AT = _local(2026, 12, 3, 4, 0)


def _watch_report(rows):
    return fleet.Report(fleet.load(fleet_rows() + rows), expected=EXPECTED,
                        since=dt.date(2026, 11, 28), now=NOW, hub_build=HUB_BUILD, last_seen={})


def _by(r):
    return {m.host: m for m in r.machines()}


def _watch_lines(r):
    return [l for l in r.summary()["kata_lines"] if "Watch" in l]


def test_a_watch_row_adds_nothing_to_the_ledger(con):
    before = _report(con).summary()
    rows = [watch_row("gpu", WATCH_AT, {"pipe-to-shell": 1}, high=1, ts=NOW)]

    con2 = fleet.load(fleet_rows() + rows)
    after = _report(con2).summary()

    assert con2.execute("SELECT COUNT(*) FROM usage").fetchone() == con.execute(
        "SELECT COUNT(*) FROM usage").fetchone()
    assert con2.execute("SELECT COUNT(*) FROM usage WHERE harness='tokometer'").fetchone() == (0,)
    assert after["yesterday"] == before["yesterday"]
    assert after["period"] == before["period"]
    assert _by(_report(con2))["gpu"].last_activity is None


def test_watch_rows_land_in_their_own_table_once_per_run():
    run = watch_row("gpu", WATCH_AT, {"upload": 2}, high=2)
    resent = dict(run, ts=NOW, arrived_at=NOW)

    con = fleet.load([run, resent])

    rows = con.execute("SELECT host, run_at, backfill, counts_json, high FROM watch").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "gpu" and rows[0][2] == 0 and rows[0][4] == 2
    assert json.loads(rows[0][3]) == {"upload": 2}


def test_two_machines_with_hits_make_one_kata_line_naming_both():
    r = _watch_report([
        hb_watch("gpu", HB_AT, True), hb_watch("mac", HB_AT, True),
        watch_row("mac", WATCH_AT, {"new-destination": 2, "pipe-to-shell": 1}, high=1),
        watch_row("gpu", WATCH_AT, {"secret-read": 4}),
    ])

    assert _watch_lines(r) == [":mag: Watch: 7 new, 1 high (gpu: secret-read 4; "
                               "mac: pipe-to-shell 1, new-destination 2)"]   # table order
    assert _by(r)["mac"].watch == "3 new, 1 high"
    assert _by(r)["gpu"].watch == "4 new"


def test_the_watch_line_follows_the_token_lines_and_precedes_the_flags():
    r = _watch_report([hb_watch("gpu", HB_AT, True), watch_row("gpu", WATCH_AT, {})])

    lines = r.summary()["kata_lines"]

    assert lines[2] == ":mag: Watch: 0 new"
    assert lines[3].startswith(":warning:")


def test_only_the_latest_run_counts_as_new():
    earlier = _local(2026, 12, 2, 3, 0)
    r = _watch_report([hb_watch("gpu", HB_AT, True),
                       watch_row("gpu", earlier, {"upload": 5}, high=5),
                       watch_row("gpu", WATCH_AT, {"upload": 1}, high=1)])

    assert _by(r)["gpu"].watch == "1 new, 1 high"
    assert ":mag: Watch: 1 new, 1 high (gpu: upload 1)" in r.summary()["kata_lines"]


def test_the_run_time_orders_runs_not_the_push_time():
    older, newer = _local(2026, 12, 2, 3, 0), WATCH_AT
    r = _watch_report([hb_watch("gpu", HB_AT, True),
                       watch_row("gpu", newer, {"upload": 1}, high=1, ts=_local(2026, 12, 3, 3, 5)),
                       watch_row("gpu", older, {"upload": 5}, high=5, ts=_local(2026, 12, 3, 4, 0))])

    assert _by(r)["gpu"].watch == "1 new, 1 high"


def test_a_backfill_run_is_a_first_run_and_not_new():
    r = _watch_report([hb_watch("mac", HB_AT, True),
                       watch_row("mac", WATCH_AT, {"upload": 40}, high=40, backfill=True),
                       hb_watch("gpu", HB_AT, True),
                       watch_row("gpu", WATCH_AT, {"namespace": 2})])

    assert _by(r)["mac"].watch == "first run"
    assert ":mag: Watch: 2 new (gpu: namespace 2; mac: first run)" in r.summary()["kata_lines"]


def test_a_machine_with_the_watch_off_is_left_out():
    r = _watch_report([hb_watch("mac", HB_AT, True), watch_row("mac", WATCH_AT, {}),
                       hb_watch("gpu", HB_AT, False)])

    by = _by(r)

    assert by["gpu"].watch == "off"
    assert by["gpu"].flags == []
    assert by["mac"].watch == "0 new"
    assert ":mag: Watch: 0 new" in r.summary()["kata_lines"]


def test_a_heartbeat_without_the_flag_is_off_and_no_line_appears_when_nobody_watches(con):
    assert {m.watch for m in _report(con).machines()} == {"off"}
    assert not any("Watch" in l for l in _report(con).summary()["kata_lines"])


def test_a_watch_on_machine_with_no_run_for_30_hours_is_flagged_silent():
    old = _local(2026, 12, 2, 0, 0)          # Wed, 28h40 before NOW (Thu 04:40)
    r = _watch_report([hb_watch("gpu", HB_AT, True), watch_row("gpu", old, {"upload": 1}, high=1)])

    m = _by(r)["gpu"]

    assert "watch silent since Wed" in m.flags
    assert "gpu: watch silent since Wed" in r.summary()["flags"]


def test_a_watch_on_machine_with_no_run_at_all_is_flagged_silent():
    r = _watch_report([hb_watch("gpu", _local(2026, 12, 1, 4, 0), True),
                       hb_watch("gpu", HB_AT, True)])

    m = _by(r)["gpu"]

    assert m.watch == "no run yet"
    assert "watch silent since Tue" in m.flags


def test_a_recent_run_or_a_watch_off_machine_is_not_flagged_silent():
    r = _watch_report([hb_watch("mac", HB_AT, True), watch_row("mac", WATCH_AT, {}),
                       hb_watch("gpu", HB_AT, False)])

    assert not any("watch silent" in f for m in r.machines() for f in m.flags)


def test_the_page_has_a_watch_column():
    r = _watch_report([hb_watch("gpu", HB_AT, True),
                       watch_row("gpu", WATCH_AT, {"upload": 2}, high=2)])

    html = r.html()

    assert "<th>watch</th>" in html
    assert "<td>2 new, 2 high</td>" in html


# A Linux machine's 2-hourly push timer loads only flightplan.env, so its heartbeat says the
# watch is off, and as the day's first heartbeat it is the one Beaufort keeps.

def test_a_timer_heartbeat_saying_off_does_not_hide_a_fresh_run():
    r = _watch_report([hb_watch("gpu", _local(2026, 12, 3, 2, 0), False),
                       watch_row("gpu", WATCH_AT, {"pipe-to-shell": 1}, high=1)])

    assert _by(r)["gpu"].watch == "1 new, 1 high"
    assert _watch_lines(r) == [":mag: Watch: 1 new, 1 high (gpu: pipe-to-shell 1)"]


def test_any_heartbeat_in_the_last_two_days_saying_on_keeps_the_watch_on():
    r = _watch_report([hb_watch("gpu", _local(2026, 12, 2, 4, 50), True),
                       hb_watch("gpu", _local(2026, 12, 3, 2, 0), False)])

    m = _by(r)["gpu"]

    assert m.watch == "no run yet"
    assert "watch silent since Wed" in m.flags


def test_a_heartbeat_saying_on_more_than_two_days_ago_does_not():
    r = _watch_report([hb_watch("gpu", _local(2026, 11, 30, 4, 0), True),
                       hb_watch("gpu", HB_AT, False)])

    m = _by(r)["gpu"]

    assert m.watch == "off"
    assert not any("watch" in f for f in m.flags)


def test_a_stale_run_reads_no_run_since_and_its_counts_are_not_new():
    old = _local(2026, 12, 2, 0, 0)          # Wed, 28h40 before NOW
    r = _watch_report([hb_watch("gpu", HB_AT, True), watch_row("gpu", old, {"upload": 3}, high=3),
                       hb_watch("mac", HB_AT, True), watch_row("mac", WATCH_AT, {"namespace": 1})])

    gpu = _by(r)["gpu"]

    assert gpu.watch == "no run since Wed"
    assert (gpu.watch_hits, gpu.watch_high) == ({}, 0)
    assert _watch_lines(r) == [":mag: Watch: 1 new (mac: namespace 1)"]
    assert "<td>no run since Wed</td>" in r.html()


def test_failed_readers_show_in_the_column_and_the_kata_line():
    r = _watch_report([watch_row("gpu", WATCH_AT, {"upload": 1}, high=1,
                                 readers={"claude_code": "ok", "omp": "failed"}),
                       watch_row("mac", WATCH_AT, {}, readers={"opencode": "failed"})])

    assert _by(r)["gpu"].watch == "1 new, 1 high (omp failed)"
    assert _by(r)["mac"].watch == "0 new (opencode failed)"
    assert _watch_lines(r) == [":mag: Watch: 1 new, 1 high (gpu: upload 1, omp failed; "
                               "mac: opencode failed)"]


def test_a_first_run_with_a_failed_reader_is_one_part_of_the_kata_line():
    r = _watch_report([watch_row("gpu", WATCH_AT, {"upload": 9}, high=9, backfill=True,
                                 readers={"claude_code": "ok", "omp": "failed"})])

    assert _by(r)["gpu"].watch == "first run (omp failed)"
    assert _watch_lines(r) == [":mag: Watch: 0 new (gpu: first run, omp failed)"]


def test_a_watch_row_with_malformed_readers_still_reports():
    r = _watch_report([watch_row("gpu", WATCH_AT, {"upload": 1}, high=1, readers=["omp"])])

    assert _by(r)["gpu"].watch == "1 new, 1 high"
