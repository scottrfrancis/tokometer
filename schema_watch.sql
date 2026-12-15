-- Tool-call watch: one row per rule hit. Applied idempotently by install.sh.
CREATE TABLE IF NOT EXISTS tool_flags (
  uid          TEXT PRIMARY KEY,   -- sha256(machine|source_file|record_key|rule)[:24]
  ts           TEXT,
  host         TEXT,
  machine      TEXT,
  harness      TEXT,
  session_id   TEXT,
  cwd          TEXT,
  model        TEXT,
  local_model  INTEGER,
  rule         TEXT,
  severity     TEXT,
  target       TEXT,
  snippet      TEXT,               -- redacted, cut to 300 characters
  source_file  TEXT,
  first_seen   INTEGER,
  run_at       TEXT,
  backfill     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tool_flags_run_at ON tool_flags(run_at);
CREATE INDEX IF NOT EXISTS idx_tool_flags_rule ON tool_flags(rule);
