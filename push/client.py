"""flightplan push client -- ship bronze-shaped rows to Beaufort's REST ingest.

Per SRS §8.3. Cron-triggered (every FLIGHTPLAN_RETRY_INTERVAL, default 2h)
on each device. Event-driven calls also welcome (e.g. b's after-write hook).

Stdlib only (urllib + sqlite3 + json) -- consistent with tokometer's
dependency posture.

Env:
  FLIGHTPLAN_INGEST_URL    e.g. https://hasami:7321
  FLIGHTPLAN_INGEST_TOKEN  bearer token for this device (write scope)
  TOKOMETER_HOME           default ~/.tokometer
  FLIGHTPLAN_PUSH_BATCH    rows per POST (default 1000)
  FLIGHTPLAN_PUSH_MAX_BATCHES  POSTs per kind per run (default 500); a run
                           keeps sending until a kind is caught up
  TOKOMETER_HOST           pin the canonical host stamped on rows; defaults
                           to the short hostname, minus any mDNS "-N" suffix,
                           lowercased. See _host().
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable

# Allow being run as a script (`python3 client.py`) AND as a module
# (`python3 -m push.client`). When invoked as a script, the package
# context is missing, so a relative `from . import state` fails. Bootstrap
# the parent dir so `import state as state_mod` works either way.
if __package__ in (None, ""):
    _PARENT = os.path.dirname(os.path.realpath(__file__))
    if _PARENT not in sys.path:
        sys.path.insert(0, _PARENT)
    import state as state_mod  # type: ignore[no-redef]
else:
    from . import state as state_mod

TOKOMETER_HOME = Path(os.path.expanduser(
    os.environ.get("TOKOMETER_HOME", "~/.tokometer")
))
DB_PATH = TOKOMETER_HOME / "ledger.db"

DEFAULT_BATCH = int(os.environ.get("FLIGHTPLAN_PUSH_BATCH", "1000"))
DEFAULT_MAX_BATCHES = int(os.environ.get("FLIGHTPLAN_PUSH_MAX_BATCHES", "500"))
SCHEMA_VERSION = 1


# ─── kind -> SQLite table + endpoint path + row column mapping ───────────

# Tables we know how to ship: the b-CLI tables (time_entry, todo, note),
# tokometer's usage, commit_metric and pr_metric tables, and session_log_raw.
# commit_metric and pr_metric have no uid column; ROW_SHAPES builds one, and
# the bronze fields their names differ from. cursor_repo_hour is not shipped;
# see KNOWN_LIMITATIONS at the bottom of this file.
KIND_TABLES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "time_entry": (
        "time_entry", "time-entries",
        ("uid", "host", "start_ts", "end_ts", "duration_sec",
         "customer", "project", "tags", "notes", "cwd", "session_id"),
    ),
    "todo": (
        "todo", "todos",
        ("uid", "host", "created_at", "done_date", "customer", "project",
         "title", "state", "blocker", "due", "tags", "cwd"),
    ),
    "note": (
        "note", "notes",
        ("uid", "host", "ts", "customer", "project",
         "text", "cwd"),
    ),
    "tokometer_usage": (
        "usage", "tokometer-usage",
        ("uid", "ts", "harness", "provider", "model", "account", "session_id",
         "cwd", "input_tokens", "output_tokens", "cache_read_tokens",
         "cache_write_tokens", "cost_usd",
         "subscription", "org", "reasoning_tokens", "credits",
         "source", "confidence", "machine"),
    ),
    "session_log": (
        "session_log_raw", "session-logs",
        ("uid", "scope", "source_project", "rel_filepath", "kind",
         "log_date", "log_time_local", "topic",
         "raw_md", "raw_md_sha256", "mtime", "size_bytes"),
    ),
    "commit_metric": (
        "commit_metric", "commit-metrics",
        ("sha", "repo", "ts", "author", "files",
         "code_add", "code_del", "docs_add", "docs_del", "test_add", "test_del"),
    ),
    "pr_metric": (
        "pr_metric", "pr-metrics",
        ("repo", "number", "title", "state", "created_at", "merged_at"),
    ),
}


# Column renames for non-1:1 mappings between tokometer's SQLite column
# names and the bronze.* Pydantic-model names on the server.
COLUMN_REMAPS: dict[str, dict[str, str]] = {
    "time_entry": {
        # b CLI uses unsuffixed customer/project; bronze uses *_raw
        "customer": "customer_raw",
        "project": "project_raw",
    },
    "todo": {
        "customer": "customer_raw",
        "project": "project_raw",
        "title": "text",             # b stores the todo body in 'title'
        "due": "due_date",
        "created_at": "created_ts",
        "done_date": "done_ts",
    },
    "note": {
        "customer": "customer_raw",
        "project": "project_raw",
        "ts": "created_ts",          # b's note timestamp
    },
    # Beaufort's TokometerUsageRow names these cache_read / cache_write and
    # ignores unknown fields, so the tokometer names would arrive as NULL.
    "tokometer_usage": {
        "cache_read_tokens": "cache_read",
        "cache_write_tokens": "cache_write",
    },
    "commit_metric": {"files": "files_changed"},
    "pr_metric": {"number": "pr_number"},
}

# Columns with no bronze.* counterpart, shipped in the row's `meta` JSON
# instead. NULLs are left out. `machine` names the machine that did the work
# when another one recorded it; the row's host stays the machine that pushed.
META_COLUMNS: dict[str, tuple[str, ...]] = {
    "tokometer_usage": ("subscription", "org", "reasoning_tokens", "credits",
                        "source", "confidence", "machine"),
    # Lines by file role: the fleet report's Sankey splits output tokens by them.
    "commit_metric": ("code_add", "code_del", "docs_add", "docs_del", "test_add", "test_del"),
}

_COMMIT_ADDS = ("code_add", "docs_add", "test_add")
_COMMIT_DELS = ("code_del", "docs_del", "test_del")


def _commit_row(rec: dict) -> dict:
    """A commit's uid names the commit alone, so the copies two machines
    harvest of one repo are one row in Beaufort, which keeps the first."""
    meta = rec["meta"]
    rec["uid"] = f"commit:{rec['sha']}"
    rec["loc_added"] = sum(meta.get(c) or 0 for c in _COMMIT_ADDS)
    rec["loc_removed"] = sum(meta.get(c) or 0 for c in _COMMIT_DELS)
    return rec


def _pr_row(rec: dict) -> dict:
    """A PR's uid names the PR alone: every machine's gh collector sees the
    same account's PRs. Its time is when it merged."""
    rec["uid"] = f"pr:{rec['repo']}#{rec['pr_number']}"
    created, merged = rec.pop("created_at"), rec.pop("merged_at")
    rec["ts"] = merged or created
    return rec


# Last step of turning a ledger row into a bronze row, for tables whose rows
# need fields their columns do not hold as they are.
ROW_SHAPES = {"commit_metric": _commit_row, "pr_metric": _pr_row}


def _installed_build() -> str | None:
    """The build install.sh recorded in TOKOMETER_HOME/VERSION, if any.

    Stamped into each usage row's meta so the fleet report can flag a machine
    still running an old build."""
    home = Path(os.path.expanduser(os.environ.get("TOKOMETER_HOME", "~/.tokometer")))
    try:
        return (home / "VERSION").read_text().strip() or None
    except OSError:
        return None


def host() -> str:
    """Canonical host identity stamped onto every pushed row.

    Warehouse rows are grouped by this string, so it must be stable and
    spelled exactly one way per device. Two things can fragment it:
    casual renaming (one box answering to BladeRunner14 / Razer14 / razer)
    and OS-dependent casing (Windows reports the NetBIOS name in caps).
    Both would silently split one device into several in bronze.*.

    So, in order:
      1. An explicit TOKOMETER_HOST pin wins outright and is used verbatim
         (bar lowercasing) -- never second-guess the operator.
      2. Otherwise take the short hostname and drop any trailing "-<digits>",
         which is the mDNS/Bonjour dedup suffix a Mac invents when it thinks
         its name is taken. That suffix comes and goes with DHCP leases, so
         one machine drifts between `studio` and `studio-3` over time.
         Trailing digits with no hyphen (bladerunner14) are part of the name
         and are kept.
      3. Lowercase, because Windows reports the NetBIOS name in caps.

    Note this is deliberately NOT the ingest device/token name -- those are
    auth identities and are already decoupled upstream.
    """
    pinned = os.environ.get("TOKOMETER_HOST", "").strip()
    if pinned:
        return pinned.lower()
    short = socket.gethostname().split(".")[0]
    return re.sub(r"-\d+$", "", short).lower()


# ─── HTTP ────────────────────────────────────────────────────────────────

class PushResult:
    """A simple result envelope for a single kind's push attempt."""
    def __init__(self, *, kind: str, attempted: int = 0,
                 accepted: int = 0, conflicted: int = 0,
                 quarantined: int = 0, error: str | None = None):
        self.kind = kind
        self.attempted = attempted
        self.accepted = accepted
        self.conflicted = conflicted
        self.quarantined = quarantined
        self.error = error

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "attempted": self.attempted,
            "accepted": self.accepted, "conflicted": self.conflicted,
            "quarantined": self.quarantined, "error": self.error,
        }


_host = host

def _post(url: str, token: str, body: dict, timeout: int = 30) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Server responded; convey status + parsed body if possible.
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except Exception:
            payload = {"detail": exc.reason}
        return exc.code, payload
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
        # Network-level failure: connection refused / DNS / timeout / etc.
        # Return a sentinel 0 status so callers can route this through the
        # "retry next tick" path uniformly with HTTP 5xx handling.
        return 0, {"detail": f"network: {type(exc).__name__}: {exc}"}


# ─── per-kind fetcher ────────────────────────────────────────────────────

def _as_rowid(value: Any) -> int | None:
    """Coerce a stored watermark to an integer rowid, or None.

    The watermark is the source table's ``rowid`` (monotonic insertion order).
    A legacy lexical-uid string left over from the old `uid`-based watermark is
    treated as None -> re-walk from the start. That re-walk is safe: the server
    dedups on each row's `uid` UNIQUE key, so already-shipped rows come back as
    `conflicted`, never duplicated. See KNOWN_LIMITATIONS.
    """
    if isinstance(value, bool):  # bool is an int subclass -- reject explicitly
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _fetch_rows(con: sqlite3.Connection, kind: str, since_rowid: int | None,
                limit: int) -> tuple[list[dict], int | None]:
    """Fetch up to ``limit`` rows after ``since_rowid``, ordered by rowid.

    Returns ``(rows, max_rowid)`` where ``max_rowid`` is the highest rowid in
    the batch (or None when empty) -- the value to advance the watermark to on a
    successful push. The watermark must be insertion order (rowid), NOT the
    lexical uid: uids are ``<harness>:<uuid>`` and not monotonic over time, so a
    ``uid > cursor`` watermark permanently strands later rows whose uid sorts
    below an already-seen one.
    """
    sqlite_table, _, cols = KIND_TABLES[kind]
    remap = COLUMN_REMAPS.get(kind, {})
    meta_cols = META_COLUMNS.get(kind, ())
    shape = ROW_SHAPES.get(kind)
    build = _installed_build() if kind == "tokometer_usage" else None
    col_list = ", ".join(cols)
    if since_rowid is not None:
        sql = (
            f"SELECT rowid, {col_list} FROM {sqlite_table} "
            f"WHERE rowid > ? "
            f"ORDER BY rowid LIMIT ?"
        )
        cur = con.execute(sql, (since_rowid, limit))
    else:
        sql = (
            f"SELECT rowid, {col_list} FROM {sqlite_table} "
            f"ORDER BY rowid LIMIT ?"
        )
        cur = con.execute(sql, (limit,))

    rows: list[dict] = []
    max_rowid: int | None = None
    for row in cur:
        max_rowid = row[0]  # rowid is the first selected column, ascending
        rec = {}
        meta = {}
        for i, c in enumerate(cols):
            value = row[i + 1]  # +1: skip the leading rowid column
            if c in meta_cols:
                if value is not None:
                    meta[c] = value
            else:
                rec[remap.get(c, c)] = value
        if build:
            meta["tokometer_version"] = build
        if meta_cols:
            rec["meta"] = meta
        # Some bronze.* tables require `host`; for usage rows we set it from
        # this device's hostname if missing.
        rec.setdefault("host", _host())
        # Tags stored as comma-separated in some tokometer tables; convert.
        if "tags" in rec and isinstance(rec["tags"], str) and rec["tags"]:
            rec["tags"] = [t.strip() for t in rec["tags"].split(",") if t.strip()]
        elif "tags" in rec and not rec["tags"]:
            rec["tags"] = None
        rows.append(shape(rec) if shape else rec)
    return rows, max_rowid


# ─── per-kind push ───────────────────────────────────────────────────────

def push_kind(con: sqlite3.Connection, *, kind: str, state: dict,
              ingest_url: str, token: str,
              batch: int = DEFAULT_BATCH) -> PushResult:
    if kind not in KIND_TABLES:
        return PushResult(kind=kind, error=f"unknown kind: {kind}")

    sqlite_table, ep_path, _cols = KIND_TABLES[kind]

    # Sanity-check that the source table exists (older tokometer installs may
    # lack newer tables like session_log_raw until install.sh re-applies the
    # additive migration).
    have = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
        (sqlite_table,),
    ).fetchone()
    if not have:
        return PushResult(kind=kind, error=f"missing table {sqlite_table}")

    since = _as_rowid(state_mod.watermark(state, kind))
    rows, max_rowid = _fetch_rows(con, kind, since, batch)
    if not rows:
        return PushResult(kind=kind, attempted=0)

    body = {
        "schema_version": SCHEMA_VERSION,
        "host": _host(),
        "rows": rows,
    }
    url = f"{ingest_url.rstrip('/')}/ingest/{ep_path}"
    status, payload = _post(url, token, body)

    if status == 200:
        # Advance watermark to the highest rowid we just shipped (regardless of
        # accepted vs conflicted -- on-conflict counts still mean "Beaufort
        # has it"). rowid is monotonic insertion order, so the next batch picks
        # up exactly the rows added since, no matter what their uid sorts to.
        state_mod.set_watermark(state, kind, max_rowid)
        return PushResult(
            kind=kind, attempted=len(rows),
            accepted=payload.get("accepted", 0),
            conflicted=payload.get("conflicted", 0),
        )
    if status == 422:
        # Schema mismatch -- rows are quarantined server-side, DO NOT advance.
        return PushResult(
            kind=kind, attempted=len(rows),
            quarantined=payload.get("quarantined", len(rows)),
            error=f"422: {payload.get('reason', 'validation')}",
        )
    return PushResult(kind=kind, attempted=len(rows), error=f"http {status}: {payload}")


# ─── orchestration: push everything ──────────────────────────────────────

def _has_real_failure(results: list[dict]) -> bool:
    """Whether any result represents a genuine failure.

    A missing source table is expected on capture-only nodes (the b-CLI tables
    time_entry/todo/note simply don't exist there), so it must NOT count as a
    failure -- otherwise last_success_at never advances and every run looks
    broken. Real failures (HTTP 5xx, network errors, 422) still count.
    """
    return any(
        r["error"] and not r["error"].startswith("missing table")
        for r in results
    )


def _drain_kind(con: sqlite3.Connection, *, kind: str, state: dict,
                ingest_url: str, token: str, batch: int,
                max_batches: int) -> PushResult:
    """Push batches of one kind until it is caught up, a batch fails, or
    max_batches is reached. One batch per 2-hourly run capped throughput at
    batch x 12 rows a day, below what the collectors write."""
    total = PushResult(kind=kind)
    for _ in range(max_batches):
        res = push_kind(con, kind=kind, state=state, ingest_url=ingest_url,
                        token=token, batch=batch)
        total.attempted += res.attempted
        total.accepted += res.accepted
        total.conflicted += res.conflicted
        total.quarantined += res.quarantined
        total.error = res.error
        if res.error or res.attempted < batch:
            break
    return total


def push_all(*, kinds: Iterable[str] | None = None,
             ingest_url: str | None = None,
             token: str | None = None,
             db_path: Path | None = None,
             batch: int = DEFAULT_BATCH,
             max_batches: int = DEFAULT_MAX_BATCHES) -> dict:
    ingest_url = ingest_url or os.environ.get("FLIGHTPLAN_INGEST_URL")
    token = token or os.environ.get("FLIGHTPLAN_INGEST_TOKEN")
    if not ingest_url or not token:
        raise RuntimeError(
            "FLIGHTPLAN_INGEST_URL and FLIGHTPLAN_INGEST_TOKEN must be set"
        )
    db_path = db_path or DB_PATH
    if not Path(db_path).exists():
        return {"ok": False, "error": f"ledger.db missing: {db_path}"}

    # Source of truth for which kinds we ship is KIND_TABLES, not the
    # state module's KINDS list (which can drift from this file's
    # capability list and would result in "unknown kind" errors).
    selected = tuple(kinds) if kinds else tuple(KIND_TABLES.keys())
    state = state_mod.load()
    results: list[dict] = []

    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        for kind in selected:
            res = _drain_kind(con, kind=kind, state=state,
                              ingest_url=ingest_url, token=token,
                              batch=batch, max_batches=max_batches)
            results.append(res.to_dict())
            # 422 (quarantine) and missing-table (optional source) are not
            # recorded as failures -- the former is server-side validation, the
            # latter is expected on capture-only nodes.
            if (res.error and not res.error.startswith("422")
                    and not res.error.startswith("missing table")):
                state_mod.record_failure(state, kind, res.error)
    finally:
        con.close()

    real_failure = _has_real_failure(results)
    if not real_failure:
        state_mod.record_success(state)
    state_mod.save(state)

    return {"ok": not real_failure, "results": results}


# ─── heartbeat ──────────────────────────────────────────────────────────

def _checkouts(db_path: Path | None = None) -> dict[str, str]:
    """This machine's worktrees and second clones and the project each belongs
    to (checkout_alias, recorded by git_metrics), or {} without a ledger."""
    db_path = db_path or DB_PATH
    if not db_path.exists():
        return {}
    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        return dict(con.execute("SELECT path, project FROM checkout_alias"))
    except sqlite3.OperationalError:
        return {}
    finally:
        con.close()


def heartbeat_row(now: dt.datetime | None = None,
                  checkouts: dict[str, str] | None = None) -> dict:
    """One zero-token usage row per machine per local day.

    The fleet report flags a machine Beaufort has not heard from, and an idle
    machine sends no usage rows, so every push run also sends this one. Its
    uid repeats all day, so only the first run of the day stores it. The
    fleet report keeps rows with source "heartbeat" out of every total.

    It also carries the machine's worktree map, because the hub cannot look
    inside another machine's folders to see which project a worktree is of."""
    now = now or dt.datetime.now(dt.timezone.utc)
    host = _host()
    meta: dict[str, Any] = {"source": "heartbeat", "confidence": "exact",
                            "watch": os.environ.get("TOKOMETER_WATCH") == "1"
                            or _watch_ran_within(now, WATCH_ON_WINDOW)}
    build = _installed_build()
    if build:
        meta["tokometer_version"] = build
    if checkouts:
        meta["checkouts"] = checkouts
    return {
        "uid": f"heartbeat:{host}:{now.astimezone().date().isoformat()}",
        "host": host,
        "ts": now.astimezone(dt.timezone.utc).replace(microsecond=0)
                 .isoformat().replace("+00:00", "Z"),
        "harness": "tokometer",
        "provider": None, "model": None, "account": None, "session_id": None, "cwd": None,
        "input_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_write": 0,
        "cost_usd": 0,
        "meta": meta,
    }


# The heartbeat says the watch is on while a run is recorded within this window, whatever
# the pushing process's environment: a Linux push timer loads only flightplan.env.
WATCH_ON_WINDOW = dt.timedelta(days=2)
_READER_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")


def _watch_ran_within(now: dt.datetime, window: dt.timedelta) -> bool:
    """Whether the watch state records a run within window of now. False on any
    failure: the heartbeat must always go."""
    try:
        from lib import ledger  # lazy, as in watch_row
        run_at = ledger.load_state("watch").get("run_at")
        if not run_at:
            return False
        ran = dt.datetime.fromisoformat(str(run_at).replace("Z", "+00:00"))
        if ran.tzinfo is None:
            ran = ran.replace(tzinfo=dt.timezone.utc)
        return now - ran <= window
    except Exception:
        return False


def watch_row(con: sqlite3.Connection, now: dt.datetime | None = None) -> dict | None:
    """One zero-token row per watch run: counts by rule, the high-severity total and
    each reader's status, so the fleet report and Morning Kata can show a Watch line.

    Nothing a hit said leaves the machine: no command, path, host, session or
    working directory. Reader names pass only when they look like one ("omp",
    "claude_code") and statuses only as "ok" or "failed". In a run that is not a
    first run, rows a reader wrote during its own first read (backfill=1) are not
    counted. The uid names the run, so every run stores; the heartbeat's repeats
    all day. None when the watch has not run."""
    from watch import store  # lazy: `python3 push/client.py` has no repo root on sys.path
    run = store.latest_run(con)
    if run is None:
        return None
    run_at, backfill = run
    counts: dict[str, int] = {}
    high = 0
    for rule, severity in con.execute(
            "SELECT rule, severity FROM tool_flags WHERE run_at = ? AND (backfill = 0 OR ?)",
            (run_at, 1 if backfill else 0)):
        counts[rule] = counts.get(rule, 0) + 1
        high += severity == "high"
    readers = {str(k): v for k, v in store.latest_readers().items()
               if _READER_NAME.fullmatch(str(k)) and v in ("ok", "failed")}
    now = now or dt.datetime.now(dt.timezone.utc)
    host = _host()
    return {
        "uid": f"watch:{host}:{run_at}",
        "host": host,
        "ts": now.astimezone(dt.timezone.utc).replace(microsecond=0)
                 .isoformat().replace("+00:00", "Z"),
        "harness": "tokometer",
        "provider": None, "model": None, "account": None, "session_id": None, "cwd": None,
        "input_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_write": 0,
        "cost_usd": 0,
        "meta": {"source": "watch", "confidence": "exact", "run_at": run_at,
                 "backfill": backfill, "counts": counts, "high": high, "readers": readers},
    }


def _watch_rows(db_path: Path | None, now: dt.datetime | None) -> list[dict]:
    """The latest run's row as a list, or [] when the watch has not run or
    anything about it fails (no tool_flags table yet, a missing watch/ package,
    an unreadable state file). The heartbeat must always go.

    Every push sends it, whatever TOKOMETER_WATCH says in this process: the row
    holds counts and reader names only, and Beaufort keeps one copy per uid."""
    try:
        db_path = db_path or DB_PATH
        if not Path(db_path).exists():
            return []
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
        try:
            row = watch_row(con, now)
        finally:
            con.close()
    except Exception:
        return []
    return [row] if row else []


def send_heartbeat(*, ingest_url: str | None = None, token: str | None = None,
                   now: dt.datetime | None = None, db_path: Path | None = None) -> dict:
    ingest_url = ingest_url or os.environ.get("FLIGHTPLAN_INGEST_URL")
    token = token or os.environ.get("FLIGHTPLAN_INGEST_TOKEN")
    if not ingest_url or not token:
        return {"ok": False, "error": "FLIGHTPLAN_INGEST_URL and FLIGHTPLAN_INGEST_TOKEN unset"}
    _, ep_path, _ = KIND_TABLES["tokometer_usage"]
    body = {"schema_version": SCHEMA_VERSION, "host": _host(),
            "rows": [heartbeat_row(now, _checkouts(db_path))] + _watch_rows(db_path, now)}
    status, payload = _post(f"{ingest_url.rstrip('/')}/ingest/{ep_path}", token, body)
    return {"ok": status == 200, "status": status}


# ─── KNOWN_LIMITATIONS ────────────────────────────────────────────────────
#
# 1. Watermark = source-table rowid (insertion order), persisted per kind in
#    push_state.json. This REPLACES the original lexical `uid > cursor`
#    watermark, which silently stranded rows: uids are `<harness>:<uuid>` (and
#    `sl-<host>-<sha8>-<mtime_ns>` for session logs) -- not monotonic over time
#    -- so once a high-sorting uid advanced the cursor, every later-inserted
#    lower-sorting uid was skipped forever.
#      Migration: a legacy string watermark is coerced to None by `_as_rowid`,
#    triggering a one-time full re-walk by rowid. Re-sent rows dedup on the
#    server's `uid` UNIQUE key (returned as `conflicted`), so the re-walk is
#    safe and idempotent.
#      Caveat: rowid as a watermark assumes append-only source tables (the
#    collectors INSERT OR IGNORE, never DELETE the max row), so rowids never
#    rewind. If a table ever becomes WITHOUT ROWID or starts deleting rows,
#    revisit this.
#
# 2. commit_metric and pr_metric are rewritten for the whole month on every
#    harvest (INSERT OR REPLACE), which gives each row a new rowid, so the run
#    after a harvest sends the month again. Beaufort answers `conflicted` for
#    the rows it has. It keeps a row's first version, so a later change to a
#    commit or PR does not reach it; merged PRs and pushed commits do not change.
#
# 3. cursor_repo_hour is not shipped. Its hits are bronze's edits, and its
#    local-time hour needs the machine's timezone to become hour_ts; no machine
#    in the fleet used Cursor when commits and PRs started shipping.


if __name__ == "__main__":
    import sys
    out = push_all()
    out["heartbeat"] = send_heartbeat()
    json.dump(out, sys.stdout, indent=2)
    print()
    sys.exit(0 if out["ok"] else 1)
