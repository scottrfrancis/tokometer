"""Shared helpers for the tokometer ledger: connection, idempotent upsert, high-water state.

Local-only. stdlib only. Imported by every collector.
"""
import os
import sys
import json
import sqlite3
import datetime as dt

TOKOMETER_HOME = os.path.expanduser(os.environ.get("TOKOMETER_HOME", "~/.tokometer"))
DB_PATH = os.path.join(TOKOMETER_HOME, "ledger.db")
STATE_DIR = os.path.join(TOKOMETER_HOME, "state")

USAGE_COLS = (
    "uid", "ts", "harness", "provider", "model", "session_id", "request_id",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens", "credits", "cost_usd", "source", "confidence", "raw_ref",
    "cwd", "account", "subscription", "org", "machine",
)


def connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA journal_mode = WAL;")
    con.execute("PRAGMA busy_timeout = 30000;")
    return con


def collect_since():
    """The local date this machine starts counting from, or None.

    TOKOMETER_COLLECT_SINCE (YYYY-MM-DD) is set when a machine moves to a new
    build or a collector is first switched on, so re-reading old files cannot
    add rows for days that have already been reported.
    """
    raw = os.environ.get("TOKOMETER_COLLECT_SINCE", "").strip()
    if not raw:
        return None
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"TOKOMETER_COLLECT_SINCE={raw!r} is not a YYYY-MM-DD date") from None


def provider_aliases():
    """{name a client uses: name the ledger uses} from TOKOMETER_PROVIDER_ALIASES.

    A client that calls a model server by a generic name ("vllm") is recorded
    under the server's own provider name ("dev-ai"), so its rows group and price
    with OMP's rows for the same server. Format: "vllm=dev-ai other=studio".
    """
    pairs = os.environ.get("TOKOMETER_PROVIDER_ALIASES", "").replace(",", " ").split()
    out = {}
    for pair in pairs:
        name, sep, target = pair.partition("=")
        if not sep or not name or not target:
            raise ValueError(f"TOKOMETER_PROVIDER_ALIASES entry {pair!r} is not name=provider")
        out[name] = target
    return out


def local_midnight_epoch_ms(day):
    """Epoch ms of local midnight at the start of a date."""
    return int(dt.datetime.combine(day, dt.time()).astimezone().timestamp() * 1000)


def _local_date(iso_ts):
    try:
        return dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).astimezone().date()
    except (AttributeError, ValueError):
        return None


def insert_usage(con, rows, on_conflict="ignore"):
    """Insert usage rows keyed by USAGE_COLS.

    on_conflict='ignore'  -> append-only, dedupe by uid (immutable records).
    on_conflict='replace' -> upsert by uid, refreshing mutable totals (e.g. a
                             Droid session whose token counts grow during use).
    Rows dated before TOKOMETER_COLLECT_SINCE are dropped (see collect_since).
    Returns the net change in row/field count.
    """
    since = collect_since()
    if since is not None:
        rows = list(rows)
        kept = [r for r in rows if (_local_date(r.get("ts")) or since) >= since]
        dropped = len(rows) - len(kept)
        if dropped:
            print(f"[ledger] skipped {dropped} row{'s' if dropped != 1 else ''} before "
                  f"TOKOMETER_COLLECT_SINCE={since.isoformat()}", file=sys.stderr)
        rows = kept
    cols = ",".join(USAGE_COLS)
    placeholders = ",".join("?" for _ in USAGE_COLS)
    if on_conflict == "replace":
        updates = ",".join(f"{c}=excluded.{c}" for c in USAGE_COLS if c != "uid")
        sql = (f"INSERT INTO usage ({cols}) VALUES ({placeholders}) "
               f"ON CONFLICT(uid) DO UPDATE SET {updates}")
    else:
        sql = f"INSERT OR IGNORE INTO usage ({cols}) VALUES ({placeholders})"
    before = con.total_changes
    con.executemany(sql, [tuple(r.get(c) for c in USAGE_COLS) for r in rows])
    con.commit()
    return con.total_changes - before


def _state_dir():
    """Resolve from the CURRENT env — TOKOMETER_HOME may be set after import
    (tests monkeypatch it; the module-level STATE_DIR keeps the import-time
    value for callers that still reference it)."""
    home = os.path.expanduser(os.environ.get("TOKOMETER_HOME", "~/.tokometer"))
    return os.path.join(home, "state")


def load_state(harness):
    path = os.path.join(_state_dir(), f"{harness}.json")
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(harness, state):
    os.makedirs(_state_dir(), exist_ok=True)
    path = os.path.join(_state_dir(), f"{harness}.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def iso_utc(epoch_ms=None, epoch_s=None):
    """Normalize a timestamp to ISO-8601 UTC (seconds precision, 'Z')."""
    if epoch_ms is not None:
        t = dt.datetime.fromtimestamp(epoch_ms / 1000, tz=dt.timezone.utc)
    elif epoch_s is not None:
        t = dt.datetime.fromtimestamp(epoch_s, tz=dt.timezone.utc)
    else:
        t = dt.datetime.now(tz=dt.timezone.utc)
    return t.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def retention_cutoff_date():
    """First day of the previous month (local). Collectors must NOT re-introduce
    rows older than this, matching monthly.py's prune horizon (keep current + prev
    month); otherwise re-scanning collectors would resurrect pruned history."""
    today = dt.date.today()
    first_this = today.replace(day=1)
    return (first_this - dt.timedelta(days=1)).replace(day=1)


def older_than_retention(iso_ts):
    """True if an ISO-8601 'Z' timestamp falls before the retention cutoff."""
    if not iso_ts:
        return False
    try:
        d = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).astimezone().date()
    except ValueError:
        return False
    return d < retention_cutoff_date()


def normalize_iso(s):
    """Coerce an arbitrary ISO string to UTC 'Z' form; passthrough on failure."""
    if not s:
        return iso_utc()
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except ValueError:
        return s
