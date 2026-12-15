"""Store for watch hits and the first-seen state kept between runs."""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from lib import ledger
from watch.model import Hit, ToolCall
from watch.net import load_domain_list
from watch.redact import snippet
from watch.rules import Context

STATE_KEY = "watch"


def _uid(call: ToolCall, rule: str) -> str:
    raw = "|".join((call.machine, call.source_file, call.record_key, rule))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _first_seen(call: ToolCall, hit: Hit) -> int:
    """1 for a new destination or a secret read in a cloud session, else 0."""
    new = hit.rule == "new-destination" or (hit.rule == "secret-read" and not call.local_model)
    return 1 if new else 0


def write_hits(con: sqlite3.Connection, call: ToolCall, hits: List[Hit],
               host: str, run_at: str, backfill: bool) -> int:
    """Insert one row per hit; a call read again inserts nothing."""
    inserted = 0
    snip = snippet(call.text)
    for h in hits:
        cur = con.execute(
            "INSERT OR IGNORE INTO tool_flags (uid, ts, host, machine, harness, session_id,"
            " cwd, model, local_model, rule, severity, target, snippet, source_file,"
            " first_seen, run_at, backfill) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_uid(call, h.rule), call.ts, host, call.machine, call.harness, call.session_id,
             call.cwd, call.model, 1 if call.local_model else 0, h.rule, h.severity,
             h.target, snip, call.source_file, _first_seen(call, h), run_at, 1 if backfill else 0))
        inserted += cur.rowcount
    con.commit()
    return inserted


def load_context(allow_path: Path, watched_path: Path) -> Context:
    """The lists, the first-seen sets and the readers that have finished a clean pass.
    A reader not in ctx.backfilled reads its history as backfill (see watch.run)."""
    state = ledger.load_state(STATE_KEY)
    return Context(
        allow=load_domain_list(allow_path),
        watched=load_domain_list(watched_path),
        seen_domains=set(state.get("seen_domains", [])),
        seen_secret_reads=set(state.get("seen_secret_reads", [])),
        backfilled=set(state.get("backfilled", [])),
    )


def save_context(ctx: Context) -> None:
    state = ledger.load_state(STATE_KEY)
    state["seen_domains"] = sorted(ctx.seen_domains)
    state["seen_secret_reads"] = sorted(ctx.seen_secret_reads)
    state["backfilled"] = sorted(ctx.backfilled)
    ledger.save_state(STATE_KEY, state)


def record_run(run_at: str, backfill: bool, hits: int,
               readers: Optional[Dict[str, str]] = None) -> None:
    """Note that a run happened, so a run with no hits still counts as a run.

    readers maps each reader that ran to "ok" or "failed"; only reader names are kept."""
    state = ledger.load_state(STATE_KEY)
    state["run_at"] = run_at
    state["run_backfill"] = bool(backfill)
    state["hits"] = int(hits)
    state["readers"] = {str(k): ("ok" if v == "ok" else "failed")
                        for k, v in (readers or {}).items()}
    ledger.save_state(STATE_KEY, state)


def latest_readers() -> Dict[str, str]:
    """Each reader's status in the latest recorded run, {} when none is recorded."""
    state = ledger.load_state(STATE_KEY)
    readers = state.get("readers") if state.get("run_at") else None
    return dict(readers) if isinstance(readers, dict) else {}


def failed_readers() -> List[str]:
    return sorted(k for k, v in latest_readers().items() if v != "ok")


def latest_run(con: sqlite3.Connection) -> Optional[Tuple[str, bool]]:
    """The latest run's time and backfill flag, None when the watch has never run.

    The state file is the record; old ledgers without one fall back to the newest
    tool_flags row, and a ledger without that table has had no run."""
    state = ledger.load_state(STATE_KEY)
    if state.get("run_at"):
        return state["run_at"], bool(state.get("run_backfill", False))
    try:
        row = con.execute(
            "SELECT run_at, backfill FROM tool_flags ORDER BY run_at DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return row[0], bool(row[1])


_RANK = {"high": 0, "medium": 1, "low": 2}


def latest_hits(con: sqlite3.Connection) -> Tuple[str, bool, List[sqlite3.Row]]:
    """The latest run's time, its backfill flag and its hits, high severity first.

    Returns ("", False, []) when no run has happened. Raises sqlite3.OperationalError
    when a run is recorded but tool_flags doesn't exist; the reports show that as a
    failed report.
    """
    run = latest_run(con)
    if run is None:
        return "", False, []
    run_at, backfill = run
    cur = con.cursor()
    cur.row_factory = sqlite3.Row
    rows = cur.execute("SELECT * FROM tool_flags WHERE run_at = ? ORDER BY ts", (run_at,)).fetchall()
    rows.sort(key=lambda r: _RANK.get(r["severity"], 3))
    return run_at, backfill, rows


def local_when(ts: str) -> str:
    """A stored UTC timestamp as local `%m-%d %H:%M`; the raw text if it doesn't parse."""
    import datetime as dt
    try:
        t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone().strftime("%m-%d %H:%M")
    except (ValueError, AttributeError):
        return str(ts)


STALE_AFTER_HOURS = 26


def _parse_utc(ts: str):
    import datetime as dt
    try:
        t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _day(t, now) -> str:
    """The weekday within a week, else the month and day, in local time."""
    import datetime as dt
    local = t.astimezone()
    if now - t < dt.timedelta(days=7):
        return local.strftime("%a")
    return "%s %d" % (local.strftime("%b"), local.day)


def summarize(backfill: bool, rows: List[sqlite3.Row], run_at: str = "",
              failed: Tuple[str, ...] = (), now=None):
    """(heading, rows to list, new-destination total, top five (domain, count)).

    A run older than 26 h reads "no run since <day>" and lists nothing. In a run that
    is not a first run, rows a reader wrote during its own first read (backfill=1) are
    not counted as new; the heading names them separately. Each failed reader adds
    " (<reader> failed)"."""
    import datetime as dt
    from collections import Counter
    now = now or dt.datetime.now(dt.timezone.utc)
    ran = _parse_utc(run_at) if run_at else None
    if ran is not None and now - ran > dt.timedelta(hours=STALE_AFTER_HOURS):
        heading = "Watch: no run since %s" % _day(ran, now)
        rows = []
    elif backfill:
        heading = "Watch: first run, %d hits across all history" % len(rows)
    else:
        new = [r for r in rows if not r["backfill"]]
        first_read = [r for r in rows if r["backfill"]]
        high = sum(1 for r in new if r["severity"] == "high")
        heading = "Watch: %d new since yesterday's report" % len(new)
        if high:
            heading += ", %d high" % high
        if first_read:
            names = sorted({str(r["harness"]) for r in first_read})
            heading += "; first read of %s: %d hits" % (", ".join(names), len(first_read))
    for name in failed:
        heading += " (%s failed)" % name
    listed = [r for r in rows if r["rule"] != "new-destination"]
    dests = Counter(r["target"] for r in rows if r["rule"] == "new-destination")
    return heading, listed, sum(dests.values()), dests.most_common(5)


def harness_cell(row: sqlite3.Row) -> str:
    """The harness, marked "(local)" for a local-model session. A session that another
    machine ran (an agent-factory seat whose stream was read here) names that machine:
    "agent-factory seat (laptop)". Its counts stay under this host, which holds the stream."""
    harness = str(row["harness"] or "")
    machine, host = row["machine"], row["host"]
    if machine and host and machine != host:
        return "%s seat (%s)" % (harness, machine)
    return harness + (" (local)" if row["local_model"] else "")


def report_section(con: sqlite3.Connection):
    """What both reports show: None when the watch has never run, else
    (heading, rows to list, new-destination total, top five). Raises on any failure;
    the reports turn that into one line."""
    run_at, backfill, rows = latest_hits(con)
    if not run_at:
        return None
    return summarize(backfill, rows, run_at=run_at, failed=tuple(failed_readers()))


def repo_of(cwd: Optional[str]) -> str:
    return Path(cwd).name if cwd else ""
