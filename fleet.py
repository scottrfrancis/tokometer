#!/usr/bin/env python3
"""Fleet report: the morning report over every machine, built on the hub.

Every machine pushes its ledger rows to Beaufort's bronze.tokometer_usage,
and its commits and merged PRs to bronze.commit_metric and bronze.pr_metric.
fleet.py reads them back (read-only Postgres role), loads them into an
in-memory ledger with the usual columns plus host, arrival time and build,
renders report_html's report over all of them with a Machines table and the
output-token Sankey, and writes for Morning Kata a summary whose lines
kata_tokens.py prints verbatim.

Outputs, in $TOKOMETER_HOME/reports: fleet-<date>.html, fleet-latest.html
(the copy Studio fetches and opens) and fleet-summary.json.

Period: month to date, or from FLEET_SINCE when that is later (the fleet
count starts on the day every machine runs the same build). Rows with source
"heartbeat" (see push.client.heartbeat_row) are not usage: they only tell
when a machine was last heard from and which build it runs.

Flags, shown in the page and in Kata:
  * a machine in FLEET_HOSTS Beaufort has not heard from for more than 26 h;
  * a machine on a different build from the hub's own;
  * a machine whose tool-call watch is on but whose latest watch row is older than 26 h or
    missing.

Watch rows (meta.source "watch", one counts-only row per run, see push.client) go to their
own table and stay out of every usage total. A machine's watch is on when its latest run is
within 26 h, or when any heartbeat of the last two days says so; the heartbeat flag only
detects silence. (A Linux push timer's environment lacks TOKOMETER_WATCH, and its
heartbeat is often the day's first, the one Beaufort keeps.) Kata gets one line,
":mag: Watch: ...", over each machine's latest run: a backfill run reads "first run", and
neither it nor a stale run counts as new. Readers that failed in the latest run are named.

Config (fleet.env, sourced by fleet.sh): FLEET_PG_HOST, FLEET_PG_PORT,
FLEET_PG_DB, FLEET_PG_USER, FLEET_PG_PASSWORD, FLEET_SINCE (YYYY-MM-DD),
FLEET_HOSTS (space-separated). Needs psycopg2, imported only to fetch.
"""
from __future__ import annotations

import datetime as dt
import html as htmllib
import json
import os
import sqlite3
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from lib import pricing  # noqa: E402
import report_html as rh  # noqa: E402

UTC = dt.timezone.utc
STALE_AFTER = dt.timedelta(hours=26)
WATCH_HEARTBEAT_WINDOW = dt.timedelta(days=2)
# Watch rules by severity, high (0) first; an unlisted rule sorts as medium.
_SEVERITY = {"metadata": 0, "watched-domain": 0, "pipe-to-shell": 0, "upload": 0,
             "secret-read": 1, "namespace": 1, "new-destination": 2}
FETCH_DAYS_BEFORE = 8        # claude_limits looks back 7 days

DDL = """
CREATE TABLE usage (
  id INTEGER PRIMARY KEY, uid TEXT UNIQUE, ts TEXT NOT NULL, harness TEXT NOT NULL,
  provider TEXT, model TEXT, session_id TEXT, request_id TEXT,
  input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
  cache_read_tokens INTEGER DEFAULT 0, cache_write_tokens INTEGER DEFAULT 0,
  reasoning_tokens INTEGER DEFAULT 0, credits INTEGER DEFAULT 0,
  total_tokens INTEGER GENERATED ALWAYS AS
    (input_tokens+output_tokens+cache_read_tokens+cache_write_tokens+reasoning_tokens) STORED,
  cost_usd REAL DEFAULT 0.0, source TEXT NOT NULL, confidence TEXT NOT NULL DEFAULT 'exact',
  raw_ref TEXT, cwd TEXT, account TEXT, subscription TEXT, org TEXT,
  host TEXT NOT NULL, pushed_by TEXT NOT NULL, arrived_at TEXT, build TEXT);
CREATE TABLE heartbeat (host TEXT NOT NULL, ts TEXT, arrived_at TEXT, build TEXT,
  watch INTEGER);
CREATE TABLE watch (host TEXT NOT NULL, run_at TEXT NOT NULL, arrived_at TEXT,
  backfill INTEGER NOT NULL DEFAULT 0, counts_json TEXT NOT NULL, high INTEGER NOT NULL DEFAULT 0,
  readers_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (host, run_at));
CREATE TABLE checkout_alias (path TEXT PRIMARY KEY, project TEXT NOT NULL);
CREATE TABLE commit_metric (
  repo TEXT NOT NULL, repo_path TEXT, sha TEXT PRIMARY KEY, ts TEXT NOT NULL, author TEXT,
  files INTEGER DEFAULT 0, code_add INTEGER DEFAULT 0, code_del INTEGER DEFAULT 0,
  docs_add INTEGER DEFAULT 0, docs_del INTEGER DEFAULT 0, test_add INTEGER DEFAULT 0,
  test_del INTEGER DEFAULT 0, is_merge INTEGER DEFAULT 0, host TEXT);
CREATE TABLE pr_metric (
  repo TEXT NOT NULL, number INTEGER NOT NULL, title TEXT, state TEXT, created_at TEXT,
  merged_at TEXT, additions INTEGER DEFAULT 0, deletions INTEGER DEFAULT 0,
  PRIMARY KEY (repo, number));
CREATE TABLE cursor_repo_hour (hour TEXT NOT NULL, repo TEXT NOT NULL, hits INTEGER NOT NULL,
  PRIMARY KEY (hour, repo));
"""
USAGE_INSERT = (
    "INSERT OR IGNORE INTO usage (uid, ts, harness, provider, model, session_id, input_tokens,"
    " output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, credits, cost_usd,"
    " source, confidence, cwd, account, subscription, org, host, pushed_by, arrived_at, build)"
    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
SPLIT = ("code_add", "code_del", "docs_add", "docs_del", "test_add", "test_del")
COMMIT_INSERT = (
    f"INSERT OR IGNORE INTO commit_metric (repo, sha, ts, author, files, {', '.join(SPLIT)}, host)"
    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
PR_INSERT = ("INSERT OR IGNORE INTO pr_metric (repo, number, title, state, merged_at)"
             " VALUES (?,?,?,?,?)")


def _iso(t) -> str | None:
    if t is None:
        return None
    if isinstance(t, str):
        t = dt.datetime.fromisoformat(t.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return t.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _when(iso: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")) if iso else None


def _json(v) -> dict:
    if isinstance(v, str):
        return json.loads(v)
    return v or {}


def load(records: Iterable[dict], *, commits: Iterable[dict] = (),
         prs: Iterable[dict] = ()) -> sqlite3.Connection:
    """Bronze rows -> an in-memory ledger: usage rows plus a heartbeat table,
    and the commits and PRs the Sankey reads.

    A usage row's host is the machine that did the work: meta.machine when the
    machine that pushed it recorded another's work (a remote agent seat), else
    the pushing machine. pushed_by keeps the pushing machine, which is the one
    heard from and the one whose build stamped the row.

    A commit's lines by file role are in its meta; one pushed without them
    counts none. A heartbeat's meta names the machine's worktrees and the
    project each belongs to (checkout_alias).
    """
    con = sqlite3.connect(":memory:")
    con.executescript(DDL)
    for c in commits:
        split = _json(c.get("meta"))
        con.execute(COMMIT_INSERT, (c["repo"], c["sha"], _iso(c["ts"]), c.get("author"),
                                    int(c.get("files_changed") or 0),
                                    *(int(split.get(k) or 0) for k in SPLIT), c["host"]))
    for p in prs:
        merged = _iso(p["ts"]) if p.get("state") == "merged" else None
        con.execute(PR_INSERT, (p["repo"], p["pr_number"], p.get("title"), p.get("state"), merged))
    for r in records:
        meta = _json(r.get("meta"))
        build = meta.get("tokometer_version")
        if meta.get("source") == "heartbeat":
            flag = meta.get("watch")
            con.execute("INSERT INTO heartbeat VALUES (?,?,?,?,?)",
                        (r["host"], _iso(r["ts"]), _iso(r.get("arrived_at")), build,
                         None if flag is None else int(bool(flag))))
            # each machine's worktrees, so their work counts under the parent project
            con.executemany("INSERT OR REPLACE INTO checkout_alias VALUES (?, ?)",
                            (meta.get("checkouts") or {}).items())
            continue
        if meta.get("source") == "watch":
            # one counts-only row per run; the run's own time orders runs, not the push time
            readers = meta.get("readers")
            readers = {str(k): str(v) for k, v in readers.items()} if isinstance(readers, dict) else {}
            con.execute("INSERT OR IGNORE INTO watch VALUES (?,?,?,?,?,?,?)",
                        (r["host"], _iso(meta.get("run_at") or r["ts"]), _iso(r.get("arrived_at")),
                         int(bool(meta.get("backfill"))),
                         json.dumps(meta.get("counts") or {}, sort_keys=True),
                         int(meta.get("high") or 0),
                         json.dumps(readers, sort_keys=True)))
            continue
        con.execute(USAGE_INSERT, (
            r["uid"], _iso(r["ts"]), r["harness"], r.get("provider") or meta.get("provider"),
            r.get("model"), r.get("session_id"),
            int(r.get("input_tokens") or 0), int(r.get("output_tokens") or 0),
            int(r.get("cache_read") or 0), int(r.get("cache_write") or 0),
            int(meta.get("reasoning_tokens") or 0), int(meta.get("credits") or 0),
            float(r.get("cost_usd") or 0), meta.get("source") or "unknown",
            meta.get("confidence") or "exact", r.get("cwd"), r.get("account"),
            meta.get("subscription"), meta.get("org"), meta.get("machine") or r["host"],
            r["host"], _iso(r.get("arrived_at")), build))
    con.commit()
    pricing.register(con)
    return con


def kmoney(v: float | None) -> str:
    """Compact dollars for a chat line: $0.19, $8.19, $86, $1.9K."""
    v = v or 0.0
    if v >= 1000:
        return f"${v / 1000:.1f}K"
    if v >= 10:
        return f"${v:,.0f}"
    return f"${v:.2f}"


def _account_label(org: str | None, sub: str | None) -> str:
    org = org or "unattributed"
    return f"{org} {sub}" if sub and sub != "self-hosted" else org


@dataclass
class Machine:
    host: str
    last_activity: dt.datetime | None
    last_seen: dt.datetime | None
    build: str | None
    tokens_yesterday: int
    value_yesterday: float | None
    value_period: float | None
    flags: list[str] = field(default_factory=list)
    watch: str = "off"
    watch_hits: dict[str, int] = field(default_factory=dict)   # the latest run's new hits by rule
    watch_high: int = 0
    watch_first_run: bool = False
    watch_failed: list[str] = field(default_factory=list)   # readers that failed in the latest run


class Report:
    def __init__(self, con: sqlite3.Connection, *, expected: list[str], since: dt.date,
                 now: dt.datetime, hub_build: str | None,
                 last_seen: dict[str, dt.datetime]):
        self.con, self.expected, self.since, self.now = con, expected, since, now
        self.hub_build, self.db_last_seen = hub_build, last_seen
        self.today = now.date()
        self.yesterday = self.today - dt.timedelta(days=1)
        self.start = self.period_start(self.today, since)
        self.label = ("month-to-date" if self.start == self.today.replace(day=1)
                      else f"since {since:%b %-d}")

    @staticmethod
    def period_start(today: dt.date, since: dt.date) -> dt.date:
        return max(today.replace(day=1), since)

    def _one(self, sql: str, params: tuple = ()):
        return self.con.execute(sql, params).fetchone()

    # ---- per machine

    def _last_seen(self, host: str) -> dt.datetime | None:
        (a,) = self._one("SELECT MAX(t) FROM (SELECT arrived_at t FROM usage WHERE pushed_by=? "
                         "UNION ALL SELECT arrived_at FROM heartbeat WHERE host=?)", (host, host))
        seen = [x for x in (_when(a), self.db_last_seen.get(host)) if x]
        return max(seen) if seen else None

    def _build(self, host: str) -> str | None:
        r = self._one("SELECT build FROM (SELECT build, arrived_at FROM usage WHERE pushed_by=? "
                      "UNION ALL SELECT build, arrived_at FROM heartbeat WHERE host=?) "
                      "WHERE build IS NOT NULL ORDER BY arrived_at DESC LIMIT 1", (host, host))
        return r[0] if r else None

    def _since_text(self, seen: dt.datetime) -> str:
        local = seen.astimezone(self.now.tzinfo)
        return f"{local:%a}" if self.now - seen < dt.timedelta(days=7) else f"{local:%b %-d}"

    def _watch(self, host: str, m: Machine) -> None:
        """Fill m.watch from the latest run's row and the last two days of heartbeats, and
        flag a machine whose watch is on but silent.

        On: the latest run is within STALE_AFTER, or any heartbeat in the window says on.
        The column reads "N new[, H high]", "first run", "no run yet" or "no run since
        <day>", then " (<reader> failed)" for each reader that failed in that run. Only a
        fresh run that is not a first run has new counts."""
        run = self._one("SELECT run_at, backfill, counts_json, high, readers_json FROM watch "
                        "WHERE host=? ORDER BY run_at DESC LIMIT 1", (host,))
        (hb_on,) = self._one("SELECT MAX(watch) FROM heartbeat WHERE host=? AND ts >= ?",
                             (host, _iso(self.now - WATCH_HEARTBEAT_WINDOW)))
        ran = _when(run[0]) if run else None
        fresh = ran is not None and self.now - ran <= STALE_AFTER
        if not (fresh or hb_on):
            return
        if run is None:
            m.watch = "no run yet"
        elif not fresh:
            m.watch = f"no run since {self._since_text(ran)}"
        elif run[1]:
            m.watch = "first run"
            m.watch_first_run = True
        else:
            m.watch_hits = json.loads(run[2])
            m.watch_high = run[3]
            m.watch = f"{sum(m.watch_hits.values())} new" + (
                f", {m.watch_high} high" if m.watch_high else "")
        if run is not None:
            m.watch_failed = sorted(k for k, v in json.loads(run[4] or "{}").items()
                                    if v != "ok")
            m.watch += "".join(f" ({r} failed)" for r in m.watch_failed)
        if not fresh:
            since = ran or _when(self._one(
                "SELECT MIN(ts) FROM heartbeat WHERE host=? AND watch=1", (host,))[0])
            m.flags.append(f"watch silent since {self._since_text(since)}" if since
                           else "watch silent")

    def machines(self) -> list[Machine]:
        seen_hosts = {r[0] for r in self.con.execute(
            "SELECT host FROM usage UNION SELECT host FROM heartbeat UNION SELECT host FROM watch")}
        pushers = {r[0] for r in self.con.execute(
            "SELECT pushed_by FROM usage UNION SELECT host FROM heartbeat")}
        hosts = list(self.expected) + sorted(seen_hosts - set(self.expected))
        out = []
        for h in hosts:
            (act,) = self._one("SELECT MAX(ts) FROM usage WHERE host=?", (h,))
            tok_y, val_y = self._one(
                f"SELECT COALESCE(SUM(total_tokens),0), {pricing.SUM_VALUE} FROM usage "
                "WHERE host=? AND date(ts,'localtime') = ?", (h, self.yesterday.isoformat()))
            (val_p,) = self._one(f"SELECT {pricing.SUM_VALUE} FROM usage WHERE host=? "
                                 "AND date(ts,'localtime') >= ?", (h, self.start.isoformat()))
            m = Machine(h, _when(act), self._last_seen(h), self._build(h), tok_y, val_y, val_p)
            if m.last_seen is None:
                m.flags.append("no data yet")
            elif self.now - m.last_seen > STALE_AFTER:
                m.flags.append(f"no data since {self._since_text(m.last_seen)}")
            # A build that differs from the hub's, or recent rows it pushed that
            # name none (a client older than the build stamp). A machine that
            # pushed nothing in the window has no known build, which is not a
            # build problem, even when another machine pushed work it did.
            recent = h in pushers
            if self.hub_build and recent and m.build != self.hub_build:
                m.flags.append(f"build {m.build or 'unknown'}, hub runs {self.hub_build}")
            self._watch(h, m)
            out.append(m)
        return out

    @staticmethod
    def watch_line(machines: list[Machine]) -> str | None:
        """The Kata line: new hits in each machine's latest run, a first run, and readers
        that failed. None when no machine has the watch on. Machines run in table order,
        rules high severity first, then by count."""
        on = [m for m in machines if m.watch != "off"]
        if not on:
            return None
        new = sum(sum(m.watch_hits.values()) for m in on)
        high = sum(m.watch_high for m in on)
        head = f":mag: Watch: {new} new" + (f", {high} high" if high else "")
        parts = []
        for m in on:
            items = ["first run"] if m.watch_first_run else [
                f"{rule} {n}" for rule, n in sorted(
                    m.watch_hits.items(), key=lambda kv: (_SEVERITY.get(kv[0], 1), -kv[1], kv[0]))
                if n]
            items += [f"{r} failed" for r in m.watch_failed]
            if items:
                parts.append(f"{m.host}: " + ", ".join(items))
        return head + (f" ({'; '.join(parts)})" if parts else "")

    # ---- summary for Kata

    def summary(self) -> dict:
        tok, val, n = self._one(
            f"SELECT COALESCE(SUM(total_tokens),0), {pricing.SUM_VALUE}, "
            "COUNT(DISTINCT CASE WHEN total_tokens > 0 THEN host END) FROM usage "
            "WHERE date(ts,'localtime') = ?", (self.yesterday.isoformat(),))
        by: dict[str, float] = {}
        for org, sub, v in self.con.execute(
                f"SELECT org, subscription, {pricing.SUM_VALUE} FROM usage "
                "WHERE date(ts,'localtime') >= ? GROUP BY org, subscription",
                (self.start.isoformat(),)):
            if v:
                label = _account_label(org, sub)
                by[label] = by.get(label, 0.0) + v
        by_account = sorted(([k, v] for k, v in by.items()), key=lambda kv: -kv[1])
        period_value = sum(v for _, v in by_account)
        machines = self.machines()
        flags = ([f"{m.host}: {f}" for m in machines for f in m.flags if f.startswith("no data")]
                 + [f"{m.host}: {f}" for m in machines for f in m.flags
                    if not f.startswith("no data")])

        if self.yesterday < self.since:
            when = f"today, {self.since:%b %-d}" if self.since == self.today else f"{self.since:%b %-d}"
            lines = [f":bar_chart: Tokens: the all-machines count starts {when}"]
        else:
            lead = "MTD" if self.label == "month-to-date" else f"Since {self.since:%b %-d}"
            lines = [
                f":bar_chart: Tokens yesterday: {rh.human(tok)} on {n} machine"
                f"{'' if n == 1 else 's'}, {kmoney(val)} list value",
                f"   {lead} {kmoney(period_value)}: "
                + " · ".join(f"{k} {kmoney(v)}" for k, v in by_account[:4]),
            ]
        wl = self.watch_line(machines)
        if wl:
            lines.append(wl)
        lines += [f":warning: {f}" for f in flags]
        return {
            "date": self.today.isoformat(),
            "generated_at": self.now.isoformat(timespec="seconds"),
            "since": self.since.isoformat(),
            "yesterday": {"date": self.yesterday.isoformat(), "tokens": tok, "value": val,
                          "machines": n},
            "period": {"start": self.start.isoformat(), "label": self.label,
                       "value": period_value, "by_account": by_account},
            "machines": [{"host": m.host, "last_seen": _iso(m.last_seen), "build": m.build,
                          "watch": m.watch, "flags": m.flags} for m in machines],
            "flags": flags,
            "kata_lines": lines,
        }

    # ---- the page

    def machines_html(self, machines: list[Machine]) -> str:
        def when(t):
            return f"{t.astimezone(self.now.tzinfo):%a %b %-d %H:%M}" if t else "never"
        trs = "".join(
            f"<tr><td>{htmllib.escape(m.host)}</td><td>{when(m.last_activity)}</td>"
            f"<td>{when(m.last_seen)}</td><td>{htmllib.escape(m.build or '?')}</td>"
            f'<td class="r">{rh.human(m.tokens_yesterday)}</td>'
            f'<td class="r">{rh.money(m.value_yesterday)}</td>'
            f'<td class="r">{rh.money(m.value_period)}</td>'
            f"<td>{htmllib.escape(m.watch)}</td>"
            f"<td>{htmllib.escape('; '.join(m.flags))}</td></tr>" for m in machines)
        return ('<table class="stats"><thead><tr><th>machine</th><th>last activity</th>'
                '<th>last heard from</th><th>build</th><th class="r">tokens yesterday</th>'
                f'<th class="r">value yesterday</th><th class="r">value ({self.label})</th>'
                "<th>watch</th><th>flags</th>"
                f"</tr></thead><tbody>{trs}</tbody></table>")

    def html(self) -> str:
        machines = self.machines()
        hosts_by_flag: dict[str, list[str]] = {}
        for m in machines:
            for f in m.flags:
                hosts_by_flag.setdefault(f, []).append(m.host)
        flags_html = ("" if not hosts_by_flag else
                      '<div class="advisory flags">'
                      + "<br>".join(htmllib.escape(f"{', '.join(hosts)}: {f}")
                                    for f, hosts in hosts_by_flag.items())
                      + "</div>")
        # report_html keeps its period in module globals; put them back after.
        saved = (rh.PERIOD_START, rh.PERIOD_END, rh.IS_MONTH, rh.PERIOD_LABEL)
        rh.set_window(self.start, self.label)
        try:
            return rh.build_fleet(self.con, self.machines_html(machines), flags_html)
        finally:
            rh.PERIOD_START, rh.PERIOD_END, rh.IS_MONTH, rh.PERIOD_LABEL = saved

    def write(self, out_dir: Path) -> dict[str, Path]:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        page = self.html()
        paths = {"html": out_dir / f"fleet-{self.today.isoformat()}.html",
                 "latest": out_dir / "fleet-latest.html",
                 "summary": out_dir / "fleet-summary.json"}
        for key in ("html", "latest"):
            tmp = paths[key].with_suffix(".tmp")
            tmp.write_text(page)
            tmp.replace(paths[key])
        tmp = paths["summary"].with_suffix(".tmp")
        tmp.write_text(json.dumps(self.summary(), indent=2))
        tmp.replace(paths["summary"])
        return paths


def fetch_start(today: dt.date, start: dt.date) -> dt.date:
    """The first day to fetch: the period's start, the week claude_limits looks back over,
    or the API credit cycle's start (report_html.api_credit), whichever is earliest."""
    first = min(start, today - dt.timedelta(days=FETCH_DAYS_BEFORE))
    try:
        cfg = rh.api_credit_config()
    except ValueError:
        cfg = None      # the page reports the bad setting
    if cfg:
        first = min(first, rh.credit_cycle(today, cfg[1])[0])
    return first


# ---- Postgres (only on the hub)

@dataclass
class Bronze:
    """What the report reads from Beaufort: rows from the first day fetched on,
    and every host's last arrival."""
    usage: list[dict]
    last_seen: dict[str, dt.datetime]
    commits: list[dict]
    prs: list[dict]


def fetch(from_day: dt.date) -> Bronze:
    """Bronze rows from local midnight of from_day, and every host's last arrival."""
    import psycopg2
    import psycopg2.extras
    env = os.environ
    con = psycopg2.connect(host=env["FLEET_PG_HOST"], port=int(env.get("FLEET_PG_PORT", "5432")),
                           dbname=env["FLEET_PG_DB"], user=env["FLEET_PG_USER"],
                           password=env["FLEET_PG_PASSWORD"], connect_timeout=20)
    try:
        cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        start = dt.datetime.combine(from_day, dt.time()).astimezone()
        cur.execute(
            "SELECT uid, host, ts, harness, COALESCE(provider, meta->>'provider') AS provider,"
            " model, account, session_id, cwd, input_tokens, output_tokens, cache_read,"
            " cache_write, cost_usd, meta, arrived_at"
            " FROM bronze.tokometer_usage WHERE ts >= %s", (start,))
        records = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT host, MAX(arrived_at) AS seen FROM bronze.tokometer_usage GROUP BY host")
        last_seen = {r["host"]: r["seen"] for r in cur.fetchall()}
        cur.execute("SELECT host, repo, sha, ts, author, files_changed, meta"
                    " FROM bronze.commit_metric WHERE ts >= %s", (start,))
        commits = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT repo, pr_number, ts, state, title"
                    " FROM bronze.pr_metric WHERE ts >= %s", (start,))
        prs = [dict(r) for r in cur.fetchall()]
    finally:
        con.close()
    return Bronze(records, last_seen, commits, prs)


def main() -> int:
    os.environ.pop("TOKOMETER_HARNESSES", None)   # the hub's own harness list is not the fleet's
    home = Path(os.path.expanduser(os.environ.get("TOKOMETER_HOME", "~/.tokometer")))
    since = dt.date.fromisoformat(os.environ["FLEET_SINCE"])
    expected = os.environ.get("FLEET_HOSTS", "").split()
    try:
        hub_build = (home / "VERSION").read_text().strip() or None
    except OSError:
        hub_build = None
    now = dt.datetime.now().astimezone()
    start = Report.period_start(now.date(), since)
    bronze = fetch(fetch_start(now.date(), start))
    report = Report(load(bronze.usage, commits=bronze.commits, prs=bronze.prs),
                    expected=expected, since=since, now=now, hub_build=hub_build,
                    last_seen=bronze.last_seen)
    paths = report.write(home / "reports")
    print(paths["html"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
