"""Store for watch hits and the first-seen state kept between runs."""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import List, Optional, Tuple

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
    state = ledger.load_state(STATE_KEY)
    return Context(
        allow=load_domain_list(allow_path),
        watched=load_domain_list(watched_path),
        seen_domains=set(state.get("seen_domains", [])),
        seen_secret_reads=set(state.get("seen_secret_reads", [])),
        backfill="seen_domains" not in state,
    )


def save_context(ctx: Context) -> None:
    state = ledger.load_state(STATE_KEY)
    state["seen_domains"] = sorted(ctx.seen_domains)
    state["seen_secret_reads"] = sorted(ctx.seen_secret_reads)
    ledger.save_state(STATE_KEY, state)


def record_run(run_at: str, backfill: bool, hits: int) -> None:
    """Note that a run happened, so a run with no hits still counts as a run."""
    state = ledger.load_state(STATE_KEY)
    state["run_at"] = run_at
    state["run_backfill"] = bool(backfill)
    state["hits"] = int(hits)
    ledger.save_state(STATE_KEY, state)


def latest_run(con: sqlite3.Connection) -> Optional[Tuple[str, bool]]:
    state = ledger.load_state(STATE_KEY)
    if state.get("run_at"):
        return state["run_at"], bool(state.get("run_backfill", False))
    row = con.execute(
        "SELECT run_at, backfill FROM tool_flags ORDER BY run_at DESC LIMIT 1").fetchone()
    if row is None:
        return None
    return row[0], bool(row[1])
