"""install.sh must not silently abort, and must actually schedule on Linux.

Regression 1: ``GITAUTHOR="$(git config --global user.email 2>/dev/null)"``
returns a non-zero exit status when no global git email is configured (a
realistic state on a freshly provisioned box). Under `set -e`, a plain
`VAR=$(cmd)` assignment propagates that failure and kills the whole script
right there -- silently, with no error message -- before the intended
`${GITAUTHOR:-you@example.com}` fallback on the next line ever runs.

Regression 2: the README documents "on Linux, add the cron line install.sh
prints", but the scheduling block only has a Darwin branch and a Windows
branch -- Linux falls through and nothing is printed or scheduled.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
INSTALL_SH = REPO_ROOT / "install.sh"


def _run_install(tmp_path, *, uname_override=None, extra_env=None):
    """Run install.sh with an isolated HOME/TOKOMETER_HOME and no global git
    config, optionally with a stubbed `uname` earlier on PATH.

    `launchctl` is ALWAYS stubbed to a no-op: on a real Darwin dev box,
    install.sh's Darwin branch would otherwise call the real `launchctl
    load -w` against a plist under a tmp HOME, registering a real launchd
    job pointing at a directory that vanishes when the test cleans up.
    """
    home = tmp_path / "home"
    home.mkdir()
    tokometer_home = tmp_path / "tokometer_home"

    stub_dir = tmp_path / "stub_bin"
    stub_dir.mkdir()
    launchctl_stub = stub_dir / "launchctl"
    launchctl_stub.write_text("#!/bin/sh\nexit 0\n")
    launchctl_stub.chmod(launchctl_stub.stat().st_mode | stat.S_IEXEC)

    if uname_override:
        uname_stub = stub_dir / "uname"
        uname_stub.write_text(f'#!/bin/sh\necho "{uname_override}"\n')
        uname_stub.chmod(uname_stub.stat().st_mode | stat.S_IEXEC)

    path_entries = [
        str(stub_dir),
        "/usr/bin", "/bin", "/opt/homebrew/bin", "/usr/local/bin",
    ]

    env = {
        "HOME": str(home),
        "TOKOMETER_HOME": str(tokometer_home),
        "TOKOMETER_SKIP_PLAYWRIGHT": "1",
        "PATH": os.pathsep.join(path_entries),
    }
    if extra_env:
        env.update(extra_env)

    result = subprocess.run(
        ["bash", str(INSTALL_SH)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, tokometer_home


def test_survives_missing_global_git_email(tmp_path):
    result, tokometer_home = _run_install(tmp_path)

    assert result.returncode == 0, (
        f"install.sh aborted (rc={result.returncode}) with no global git email set.\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    env_text = (tokometer_home / "tokometer.env").read_text()
    assert 'TOKOMETER_GIT_AUTHOR="you@example.com"' in env_text


def test_linux_prints_cron_line(tmp_path):
    result, tokometer_home = _run_install(tmp_path, uname_override="Linux")

    assert result.returncode == 0, (
        f"install.sh failed on simulated Linux (rc={result.returncode}).\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert "crontab" in result.stdout.lower()
    assert f"{tokometer_home}/daily.sh" in result.stdout
    assert "0 4 * * *" in result.stdout


def test_darwin_path_unaffected_by_linux_fix(tmp_path):
    """Regression guard: adding the Linux branch must not touch the existing
    Darwin (launchd) behavior for machines that actually run this on macOS."""
    import platform

    if platform.system() != "Darwin":
        import pytest

        pytest.skip("only meaningful on a real Darwin host")

    result, tokometer_home = _run_install(tmp_path)
    assert result.returncode == 0
    assert "scheduled daily.sh at 04:00" in result.stdout
    assert "crontab" not in result.stdout.lower()


def test_fresh_install_enables_omp(tmp_path):
    result, tokometer_home = _run_install(tmp_path, uname_override="Linux")
    assert result.returncode == 0, result.stderr

    env_text = (tokometer_home / "tokometer.env").read_text()
    enabled = next(line for line in env_text.splitlines()
                   if line.startswith("export TOKOMETER_HARNESSES="))
    assert " omp " in f" {enabled.split('=', 1)[1].strip(chr(34))} "


def test_installs_without_the_sqlite3_cli(tmp_path):
    """A stock Kubuntu desktop has python3 but not the sqlite3 CLI. install.sh
    stopped at its first `sqlite3` call there (set -e), after copying the
    collectors but before the schema, the push package and the migrations."""
    import shutil
    tools = tmp_path / "only_bin"
    tools.mkdir()
    for name in ("bash", "sh", "dirname", "mkdir", "cp", "chmod", "cat", "grep",
                 "git", "python3", "whoami"):
        found = shutil.which(name)
        assert found, name
        (tools / name).symlink_to(found)
    for name, body in (("uname", 'echo "Linux"'), ("launchctl", "exit 0")):
        stub = tools / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    home = tmp_path / "home"
    home.mkdir()
    tokometer_home = tmp_path / "tokometer_home"

    result = subprocess.run(
        [str(tools / "bash"), str(INSTALL_SH)], cwd=str(REPO_ROOT),
        env={"HOME": str(home), "TOKOMETER_HOME": str(tokometer_home),
             "TOKOMETER_SKIP_PLAYWRIGHT": "1", "PATH": str(tools)},
        capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert (tokometer_home / "push" / "client.py").is_file()
    import sqlite3
    con = sqlite3.connect(str(tokometer_home / "ledger.db"))
    cols = {r[1] for r in con.execute("PRAGMA table_info(usage)")}
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert {"account", "subscription", "org", "cwd", "credits"} <= cols
    assert "session_log_raw" in tables


def test_installed_report_renders(tmp_path):
    """daily.sh runs report_html.py from TOKOMETER_HOME, so every module it
    imports has to be copied there. A missing lib module fails the report at
    04:00 with nothing but "report FAILED" in daily.log."""
    import sys
    result, tokometer_home = _run_install(tmp_path, uname_override="Linux")
    assert result.returncode == 0, result.stderr

    report = subprocess.run(
        [sys.executable, str(tokometer_home / "report_html.py")],
        env={"TOKOMETER_HOME": str(tokometer_home), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, timeout=60)
    assert report.returncode == 0, report.stderr
    assert Path(report.stdout.strip()).is_file()


def test_installed_price_check_runs(tmp_path):
    """daily.sh calls price_check.py from TOKOMETER_HOME; it must be there and
    import lib.pricing from the installed copy. --help-free smoke: a fresh
    state file with a recent good check makes it a no-op, so no network."""
    import json
    import sys
    result, tokometer_home = _run_install(tmp_path, uname_override="Linux")
    assert result.returncode == 0, result.stderr
    import datetime as dt
    (tokometer_home / "state" / "price_check.json").write_text(json.dumps(
        {"ok": True, "checked_at": dt.date.today().isoformat(), "drift": [], "new_claude": []}))

    run = subprocess.run(
        [sys.executable, str(tokometer_home / "price_check.py")],
        env={"TOKOMETER_HOME": str(tokometer_home), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert "0 drifted" in run.stdout


def test_install_records_the_build_it_installed(tmp_path):
    """The push stamps this on every row, so the fleet report can flag a
    machine still running an old build."""
    result, tokometer_home = _run_install(tmp_path, uname_override="Linux")
    assert result.returncode == 0, result.stderr

    expected = subprocess.run(["git", "-C", str(REPO_ROOT), "describe", "--always", "--dirty"],
                              capture_output=True, text=True).stdout.strip()
    assert expected, "the repo should describe itself"
    assert (tokometer_home / "VERSION").read_text().strip() == expected


def test_install_copies_the_fleet_files(tmp_path):
    result, tokometer_home = _run_install(tmp_path, uname_override="Linux")
    assert result.returncode == 0, result.stderr

    for f in ("fleet.py", "fleet.sh", "fleet_open.sh", "kata_tokens.py"):
        assert (tokometer_home / f).is_file(), f


def test_on_a_mac_install_schedules_fleet_open_at_0505(tmp_path):
    result, tokometer_home = _run_install(tmp_path, uname_override="Darwin")
    assert result.returncode == 0, result.stderr

    plist = (tmp_path / "home" / "Library" / "LaunchAgents" / "ai.tokometer.fleet-open.plist")
    text = plist.read_text()
    assert f"<string>{tokometer_home}/fleet_open.sh</string>" in text
    assert "<key>Hour</key><integer>5</integer><key>Minute</key><integer>5</integer>" in text


def test_on_the_hub_install_links_kata_tokens(tmp_path):
    tokometer_home = tmp_path / "tokometer_home"
    tokometer_home.mkdir()
    (tokometer_home / "fleet.env").write_text("FLEET_PG_HOST=db.example\n")

    result, _ = _run_install(tmp_path, uname_override="Linux")
    assert result.returncode == 0, result.stderr

    link = tmp_path / "home" / ".local" / "bin" / "kata-tokens"
    assert link.is_symlink() and Path(os.readlink(link)) == tokometer_home / "kata_tokens.py"
    assert "40 4 * * *" in result.stdout, "prints the fleet.sh cron line"


def test_reinstalling_over_an_older_ledger_adds_the_machine_column(tmp_path):
    """Every machine reinstalls over a ledger it already has. CREATE TABLE IF NOT EXISTS
    leaves that table as it was, so each column added since needs its own migration. The
    fixture is a ledger as every machine had it before the machine column."""
    import sqlite3
    tokometer_home = tmp_path / "tokometer_home"
    tokometer_home.mkdir()
    con = sqlite3.connect(str(tokometer_home / "ledger.db"))
    con.execute("CREATE TABLE usage (id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL UNIQUE,"
                " ts TEXT NOT NULL, harness TEXT NOT NULL, provider TEXT, model TEXT,"
                " session_id TEXT, request_id TEXT, input_tokens INTEGER DEFAULT 0,"
                " output_tokens INTEGER DEFAULT 0, cache_read_tokens INTEGER DEFAULT 0,"
                " cache_write_tokens INTEGER DEFAULT 0, reasoning_tokens INTEGER DEFAULT 0,"
                " cost_usd REAL DEFAULT 0.0, source TEXT NOT NULL,"
                " confidence TEXT NOT NULL DEFAULT 'exact', raw_ref TEXT, credits INTEGER DEFAULT 0,"
                " cwd TEXT, account TEXT, subscription TEXT, org TEXT)")
    con.commit()
    con.close()

    result, _ = _run_install(tmp_path)

    assert result.returncode == 0, result.stderr
    con = sqlite3.connect(str(tokometer_home / "ledger.db"))
    cols = {r[1] for r in con.execute("PRAGMA table_info(usage)")}
    con.close()
    assert {"account", "subscription", "org", "machine"} <= cols, cols


def test_reinstalling_over_a_ledger_from_before_the_account_columns(tmp_path):
    """schema.sql indexes usage.account and usage.org. On a ledger from before
    those columns, the index must come after the migration that adds them."""
    import sqlite3
    tokometer_home = tmp_path / "tokometer_home"
    tokometer_home.mkdir()
    con = sqlite3.connect(str(tokometer_home / "ledger.db"))
    con.execute("CREATE TABLE usage (id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL UNIQUE,"
                " ts TEXT NOT NULL, harness TEXT NOT NULL, provider TEXT, model TEXT,"
                " session_id TEXT, request_id TEXT, input_tokens INTEGER DEFAULT 0,"
                " output_tokens INTEGER DEFAULT 0, cache_read_tokens INTEGER DEFAULT 0,"
                " cache_write_tokens INTEGER DEFAULT 0, reasoning_tokens INTEGER DEFAULT 0,"
                " cost_usd REAL DEFAULT 0.0, source TEXT NOT NULL,"
                " confidence TEXT NOT NULL DEFAULT 'exact', raw_ref TEXT)")
    con.commit()
    con.close()

    result, _ = _run_install(tmp_path)

    assert result.returncode == 0, result.stderr
    con = sqlite3.connect(str(tokometer_home / "ledger.db"))
    cols = {r[1] for r in con.execute("PRAGMA table_info(usage)")}
    indexes = {r[1] for r in con.execute("PRAGMA index_list(usage)")}
    con.close()
    assert {"credits", "cwd", "account", "subscription", "org", "machine"} <= cols, cols
    assert {"idx_usage_account", "idx_usage_org"} <= indexes, indexes


def test_a_python_that_refuses_pip_gets_one_line_not_pips_error(tmp_path):
    """Debian, Ubuntu and Homebrew Pythons refuse pip installs (PEP 668). The
    optional Playwright step must say so in one line, not print pip's page."""
    import shutil
    real = shutil.which("python3")
    stub = tmp_path / "stub_py"
    stub.mkdir()
    py = stub / "python3"
    py.write_text(f"""#!/bin/sh
case "$*" in
  "-m pip"*) echo "error: externally-managed-environment" >&2; echo "  long advice" >&2; exit 1;;
  "-c import playwright") exit 1;;
esac
exec "{real}" "$@"
""")
    py.chmod(0o755)
    path = os.pathsep.join([str(stub), "/usr/bin", "/bin", "/opt/homebrew/bin", "/usr/local/bin"])

    result, _ = _run_install(tmp_path, extra_env={"TOKOMETER_SKIP_PLAYWRIGHT": "0", "PATH": path})

    assert result.returncode == 0, result.stderr
    out = result.stdout + result.stderr
    assert "externally-managed-environment" not in out, out
    assert "playwright unavailable" in out


def test_install_stages_the_watch_package_and_table(tmp_path):
    result, tokometer_home = _run_install(tmp_path, uname_override="Linux")
    assert result.returncode == 0, result.stderr
    for name in ("__init__.py", "model.py", "rules.py", "store.py", "redact.py"):
        assert (tokometer_home / "watch" / name).is_file(), name
    assert (tokometer_home / "watch-domains.example").read_text().count("aliyuncs.com") == 1
    import sqlite3
    con = sqlite3.connect(str(tokometer_home / "ledger.db"))
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert "tool_flags" in tables


def test_install_copies_watch_readers_when_present(tmp_path):
    readers = REPO_ROOT / "watch" / "readers"
    made = not readers.exists()
    readers.mkdir(exist_ok=True)
    probe = readers / "_install_probe.py"
    probe.write_text("")
    try:
        result, tokometer_home = _run_install(tmp_path, uname_override="Linux")
        assert result.returncode == 0, result.stderr
        assert (tokometer_home / "watch" / "readers" / "_install_probe.py").is_file()
    finally:
        probe.unlink()
        if made:
            readers.rmdir()


def test_install_creates_the_watch_list_once_and_never_overwrites_it(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    result, tokometer_home = _run_install(tmp_path / "a", uname_override="Linux")
    assert result.returncode == 0, result.stderr
    watched = tokometer_home / "watch-domains.txt"
    assert watched.read_text() == (REPO_ROOT / "watch-domains.example").read_text()

    watched.write_text("# mine\nexample.org\n")
    result, _ = _run_install(tmp_path / "b", uname_override="Linux",
                             extra_env={"TOKOMETER_HOME": str(tokometer_home)})
    assert result.returncode == 0, result.stderr
    assert watched.read_text() == "# mine\nexample.org\n"
