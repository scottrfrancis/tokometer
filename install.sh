#!/usr/bin/env bash
# Install the tokometer harness from this source repo into ~/.tokometer (local only).
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOKOMETER_HOME="${TOKOMETER_HOME:-$HOME/.tokometer}"

echo "Installing tokometer -> $TOKOMETER_HOME"
mkdir -p "$TOKOMETER_HOME/collectors" "$TOKOMETER_HOME/lib" "$TOKOMETER_HOME/state" "$TOKOMETER_HOME/cursor-exports"

# code
cp "$SRC/lib/ledger.py"            "$TOKOMETER_HOME/lib/"
cp "$SRC/lib/pricing.py"           "$TOKOMETER_HOME/lib/"
cp "$SRC/lib/projects.py"          "$TOKOMETER_HOME/lib/"
cp "$SRC/collectors/"*.py          "$TOKOMETER_HOME/collectors/"
cp "$SRC/harvest.sh"               "$TOKOMETER_HOME/harvest.sh"
cp "$SRC/daily.sh"                 "$TOKOMETER_HOME/daily.sh"
cp "$SRC/report_morning.py"        "$TOKOMETER_HOME/report_morning.py"
cp "$SRC/report_html.py"           "$TOKOMETER_HOME/report_html.py"
cp "$SRC/monthly.py"               "$TOKOMETER_HOME/monthly.py"
cp "$SRC/price_check.py"           "$TOKOMETER_HOME/price_check.py"
# the all-machines report (built on the hub) and its Kata and Mac openers
cp "$SRC/fleet.py"                 "$TOKOMETER_HOME/fleet.py"
cp "$SRC/fleet.sh"                 "$TOKOMETER_HOME/fleet.sh"
cp "$SRC/fleet_open.sh"            "$TOKOMETER_HOME/fleet_open.sh"
cp "$SRC/kata_tokens.py"           "$TOKOMETER_HOME/kata_tokens.py"
chmod +x "$TOKOMETER_HOME/harvest.sh" "$TOKOMETER_HOME/daily.sh" "$TOKOMETER_HOME/fleet.sh" \
  "$TOKOMETER_HOME/fleet_open.sh" "$TOKOMETER_HOME/kata_tokens.py"
# the build being installed: push.client stamps it on every usage row, so the
# fleet report can flag a machine left on an old build
git -C "$SRC" describe --always --dirty > "$TOKOMETER_HOME/VERSION" 2>/dev/null \
  || echo unknown > "$TOKOMETER_HOME/VERSION"

# Run SQL against the ledger, from stdin or from the first argument. Uses the
# sqlite3 CLI when it is installed and python3's sqlite3 module otherwise: a
# stock Linux desktop has python3 but not the CLI, and set -e would stop the
# install at the first call, after the code copy but before the schema.
ledger_sql() {
  if command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 "$TOKOMETER_HOME/ledger.db" "$@"
  else
    python3 -c 'import sqlite3, sys
sql = sys.argv[2] if len(sys.argv) > 2 else sys.stdin.read()
con = sqlite3.connect(sys.argv[1])
con.executescript(sql)
con.close()' "$TOKOMETER_HOME/ledger.db" "$@"
  fi
}

# additive migrations for pre-existing ledgers (ignore "duplicate column" errors, and "no such
# table" on a fresh install). They run before schema.sql, whose indexes need these columns.
ledger_sql \
  "ALTER TABLE usage ADD COLUMN credits INTEGER DEFAULT 0;" 2>/dev/null \
  && echo "migrated: added usage.credits" || true
ledger_sql \
  "ALTER TABLE usage ADD COLUMN cwd TEXT;" 2>/dev/null \
  && echo "migrated: added usage.cwd" || true
ledger_sql \
  "ALTER TABLE usage ADD COLUMN account TEXT;" 2>/dev/null \
  && echo "migrated: added usage.account" || true
ledger_sql \
  "ALTER TABLE usage ADD COLUMN subscription TEXT;" 2>/dev/null \
  && echo "migrated: added usage.subscription" || true
ledger_sql \
  "ALTER TABLE usage ADD COLUMN org TEXT;" 2>/dev/null \
  && echo "migrated: added usage.org" || true
ledger_sql \
  "ALTER TABLE usage ADD COLUMN machine TEXT;" 2>/dev/null \
  && echo "migrated: added usage.machine" || true

# ledger schema (idempotent)
ledger_sql < "$SRC/schema.sql"

# flightplan extensions: session_log_raw + collectors/session_logs.py + push/
if [ -f "$SRC/schema_session_logs.sql" ]; then
  ledger_sql < "$SRC/schema_session_logs.sql" \
    && echo "migrated: session_log_raw table"
fi

# tool-call watch: tool_flags table, the watch package and its example domain list.
if [ -f "$SRC/schema_watch.sql" ]; then
  ledger_sql < "$SRC/schema_watch.sql" \
    && echo "migrated: tool_flags table"
fi
if [ -d "$SRC/watch" ]; then
  mkdir -p "$TOKOMETER_HOME/watch"
  cp "$SRC/watch/"*.py "$TOKOMETER_HOME/watch/"
  if [ -d "$SRC/watch/readers" ]; then
    mkdir -p "$TOKOMETER_HOME/watch/readers"
    cp "$SRC/watch/readers/"*.py "$TOKOMETER_HOME/watch/readers/"
  fi
fi
# The watch list starts as the example and is the machine's own after that: never overwritten.
if [ -f "$SRC/watch-domains.example" ]; then
  cp "$SRC/watch-domains.example" "$TOKOMETER_HOME/watch-domains.example"
  if [ ! -f "$TOKOMETER_HOME/watch-domains.txt" ]; then
    cp "$SRC/watch-domains.example" "$TOKOMETER_HOME/watch-domains.txt" \
      && echo "created: watch-domains.txt from watch-domains.example"
  fi
fi

# also stage the push package + session_logs collector for the flightplan path.
# Existing tokometer installs stay valid without these (no env vars set ->
# push.client refuses to run; session_logs collector is opt-in via cron).
if [ -d "$SRC/push" ]; then
  mkdir -p "$TOKOMETER_HOME/push"
  cp "$SRC/push/__init__.py" "$TOKOMETER_HOME/push/__init__.py"
  cp "$SRC/push/state.py"    "$TOKOMETER_HOME/push/state.py"
  cp "$SRC/push/client.py"   "$TOKOMETER_HOME/push/client.py"
fi
if [ -f "$SRC/collectors/session_logs.py" ]; then
  cp "$SRC/collectors/session_logs.py" "$TOKOMETER_HOME/collectors/session_logs.py"
fi
# Example env (operator copies to ~/.tokometer/flightplan.env and fills in)
if [ -f "$SRC/flightplan.env.example" ]; then
  cp "$SRC/flightplan.env.example" "$TOKOMETER_HOME/flightplan.env.example"
fi


# per-machine config (git scan root + author), auto-detected, never clobbered.
# Edit ~/.tokometer/tokometer.env afterwards to taste; daily.sh sources it.
if [ ! -f "$TOKOMETER_HOME/tokometer.env" ]; then
  # pick the first candidate that actually contains git repos (1-2 levels deep);
  # fall back to the first that merely exists, else ~/workspace.
  GITROOT=""; GITROOT_EXISTS=""
  for cand in "$HOME/workspace" "/Volumes/workspace" "$HOME/src" "$HOME/code" "$HOME/projects"; do
    [ -d "$cand" ] || continue
    [ -z "$GITROOT_EXISTS" ] && GITROOT_EXISTS="$cand"
    if compgen -G "$cand/*/.git" >/dev/null 2>&1 || compgen -G "$cand/*/*/.git" >/dev/null 2>&1; then
      GITROOT="$cand"; break
    fi
  done
  GITROOT="${GITROOT:-${GITROOT_EXISTS:-$HOME/workspace}}"
  GITAUTHOR="$(git config --global user.email 2>/dev/null || true)"
  GITAUTHOR="${GITAUTHOR:-you@example.com}"
  cat > "$TOKOMETER_HOME/tokometer.env" <<ENVEOF
# tokometer per-machine config -- sourced by daily.sh and harvest.sh. Local only; not committed.
# Harnesses to harvest + surface (space-separated). Drop ones you don't use to avoid
# irrelevant errors/advisories. Available: opencode omp openclaw openwebui droid copilot claude_code git_metrics gh_metrics cursor
export TOKOMETER_HARNESSES="opencode omp claude_code git_metrics gh_metrics"
# Repos under TOKOMETER_GIT_ROOT are scanned recursively (TOKOMETER_GIT_DEPTH levels).
export TOKOMETER_GIT_ROOT="$GITROOT"
# Comma-separated author emails to count (your identities); '*' counts everyone.
export TOKOMETER_GIT_AUTHOR="$GITAUTHOR"
export TOKOMETER_GIT_DEPTH="4"
# Claude Code multi-account discovery (defaults shown; usually no need to change):
# export CLAUDE_PROFILES_GLOB="\$HOME/.claude-profiles/*/.claude"
ENVEOF
  echo "wrote $TOKOMETER_HOME/tokometer.env (TOKOMETER_GIT_ROOT=$GITROOT, author=$GITAUTHOR)"
else
  echo "tokometer.env already present; left untouched"
fi

# playwright is OPTIONAL -- only the Cursor dashboard fetch (§3.6) uses it. A failed
# or skipped install must never abort setup. Skip entirely with TOKOMETER_SKIP_PLAYWRIGHT=1.
if [ "${TOKOMETER_SKIP_PLAYWRIGHT:-0}" != "1" ] && ! python3 -c "import playwright" 2>/dev/null; then
  echo "installing playwright (optional; for Cursor harvesting)…"
  # pip's own error is a page of advice (an externally managed Python refuses
  # every install); one line says enough for an optional step
  if python3 -m pip install --quiet playwright >/dev/null 2>&1 \
      && python3 -m playwright install chromium >/dev/null 2>&1; then
    echo "playwright ready"
  else
    echo "playwright unavailable -- Cursor fetch disabled (harmless unless you use Cursor)"
  fi
fi

# schedule daily.sh at 04:00 via launchd (macOS-native; cron is blocked by TCC).
# NOTE: ProgramArguments invokes /bin/bash explicitly (not the daily.sh shebang).
# launchd would otherwise run it via `#!/usr/bin/env bash`, inserting /usr/bin/env
# into TCC's responsible-process chain and severing the /bin/bash Full-Disk grant
# that lets collectors read external volumes (/Volumes/workspace). Grant Full Disk
# Access to /bin/bash (stable, Apple-signed) -- NOT to a versioned Homebrew python.
if [ "$(uname)" = "Darwin" ]; then
  AGENT_DIR="$HOME/Library/LaunchAgents"
  PLIST="$AGENT_DIR/ai.tokometer.daily.plist"
  mkdir -p "$AGENT_DIR"
  cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>ai.tokometer.daily</string>
    <key>ProgramArguments</key><array><string>/bin/bash</string><string>$TOKOMETER_HOME/daily.sh</string></array>
    <key>StartCalendarInterval</key><dict><key>Hour</key><integer>4</integer><key>Minute</key><integer>0</integer></dict>
    <key>StandardOutPath</key><string>$TOKOMETER_HOME/daily.log</string>
    <key>StandardErrorPath</key><string>$TOKOMETER_HOME/daily.log</string>
    <key>RunAtLoad</key><false/>
</dict>
</plist>
PLISTEOF
  launchctl unload "$PLIST" 2>/dev/null || true
  launchctl load -w "$PLIST" && echo "scheduled daily.sh at 04:00 (launchd: ai.tokometer.daily)"
  # 05:05: copy the hub's fleet report and open it (a no-op until fleet.env sets
  # FLEET_HUB; daily.sh then stops opening this machine's own report).
  FLEET_PLIST="$AGENT_DIR/ai.tokometer.fleet-open.plist"
  cat > "$FLEET_PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>ai.tokometer.fleet-open</string>
    <key>ProgramArguments</key><array><string>/bin/bash</string><string>$TOKOMETER_HOME/fleet_open.sh</string></array>
    <key>StartCalendarInterval</key><dict><key>Hour</key><integer>5</integer><key>Minute</key><integer>5</integer></dict>
    <key>StandardOutPath</key><string>$TOKOMETER_HOME/fleet-open.log</string>
    <key>StandardErrorPath</key><string>$TOKOMETER_HOME/fleet-open.log</string>
    <key>RunAtLoad</key><false/>
</dict>
</plist>
PLISTEOF
  launchctl unload "$FLEET_PLIST" 2>/dev/null || true
  launchctl load -w "$FLEET_PLIST" && echo "scheduled fleet_open.sh at 05:05 (launchd: ai.tokometer.fleet-open)"
elif [ -n "${WINDIR:-}" ] || uname -s | grep -qiE 'mingw|msys|cygwin'; then
  # Windows (Git Bash): no launchd/cron. Print the one-time Task Scheduler command;
  # full walkthrough in docs/WINDOWS.md. (We don't auto-register: it needs the user's
  # Git Bash path and a PowerShell call best run/inspected by the operator.)
  echo "Windows detected -- schedule daily.sh once via Task Scheduler (PowerShell):"
  # Git Bash on Windows does not export $USER; under `set -u` referencing it
  # aborted the installer here. Fall back to $USERNAME, then whoami.
  win_user="${USER:-${USERNAME:-$(whoami 2>/dev/null || echo YOU)}}"
  echo '  $b="C:\Program Files\Git\bin\bash.exe"; $h="/c/Users/'"$win_user"'/.tokometer"'
  echo '  Register-ScheduledTask -TaskName tokometer-daily -Force \'
  echo '    -Action  (New-ScheduledTaskAction -Execute $b -Argument "-lc `"$h/daily.sh >> $h/daily.log 2>&1`"") \'
  echo '    -Trigger (New-ScheduledTaskTrigger -Daily -At 4:00AM) \'
  echo '    -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable) \'
  echo '    -Principal (New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive)'
  echo "  (see docs/WINDOWS.md for python3 alias + UTF-8 prerequisites)"
else
  # Linux: no TCC/launchd equivalent blocking cron, but we still don't
  # auto-edit the operator's crontab -- print the line for `crontab -e`.
  echo "Linux detected -- add this line to your crontab (crontab -e) to schedule daily.sh at 04:00:"
  echo "  0 4 * * * $TOKOMETER_HOME/daily.sh >> $TOKOMETER_HOME/daily.log 2>&1"
fi

# the fleet hub (fleet.env names its database): link kata-tokens for Morning Kata
# and print the cron line that builds the fleet report after every 04:00 push.
if grep -qE '^FLEET_PG_HOST=.+' "$TOKOMETER_HOME/fleet.env" 2>/dev/null; then
  mkdir -p "$HOME/.local/bin"
  ln -sfn "$TOKOMETER_HOME/kata_tokens.py" "$HOME/.local/bin/kata-tokens"
  echo "fleet hub: linked $HOME/.local/bin/kata-tokens; schedule the fleet report with:"
  echo "  40 4 * * * $TOKOMETER_HOME/fleet.sh >> $TOKOMETER_HOME/fleet.log 2>&1"
fi

echo "done. run: $TOKOMETER_HOME/harvest.sh"
echo "one-time cursor login: python3 $TOKOMETER_HOME/collectors/cursor_fetch.py --login"
