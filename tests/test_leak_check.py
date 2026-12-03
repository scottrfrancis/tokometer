"""dev/leak_check.py and .githooks/pre-push: keep private names out of this public repo.

A black/white/gray list control at `git push` (the data-diode pattern):
  black  scrublist terms, email addresses and keys block the push;
  gray   names the ledger knows, LAN hosts and private IPs warn once, for a person to
         promote to black or white;
  white  allowlisted terms stay quiet.

Push tests drive a real `git push` to a local bare remote through the real hook, because
that is the path that has to stop a leak. Every name, address and key below is synthetic,
and the address- and key-shaped strings are assembled at run time so that this file
passes the same gate.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LEAK_CHECK = ROOT / "dev" / "leak_check.py"
HOOKS = ROOT / ".githooks"

AT = "@"
LEAKED_EMAIL = "jane.doe" + AT + "corp-mail.com"


# ---- fixtures

@pytest.fixture
def lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Black, white and gray lists in the scrublist format, and no ledger."""
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    paths = {"black": cfg / "scrublist", "white": cfg / "allowlist", "gray": cfg / "graylist"}
    paths["black"].write_text("# client names\nGlobex      # a client\ninitech[- ]?corp\n")
    paths["white"].write_text("")
    paths["gray"].write_text("")
    monkeypatch.setenv("FIELD_KIT_SCRUBLIST", str(paths["black"]))
    monkeypatch.setenv("FIELD_KIT_ALLOWLIST", str(paths["white"]))
    monkeypatch.setenv("FIELD_KIT_GRAYLIST", str(paths["gray"]))
    home = tmp_path / "tokometer_home"
    home.mkdir()
    monkeypatch.setenv("TOKOMETER_HOME", str(home))
    paths["home"] = home
    return paths


@pytest.fixture
def repo(tmp_path: Path, lists: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clone of a bare `origin` with one pushed commit, using the real pre-push hook."""
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "Test Author")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "test" + AT + "example.com")
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    _git(work, "remote", "add", "origin", str(origin))
    commit(work, "README.md", "a public project\n", "docs: start")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "config", "core.hooksPath", str(HOOKS))
    return work


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def commit(repo: Path, path: str, text: str | bytes, message: str) -> None:
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        f.write_bytes(text)
    else:
        f.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def push(repo: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=repo,
                          capture_output=True, text=True)


def remote_head(repo: Path) -> str:
    return _git(repo, "ls-remote", "origin", "refs/heads/main").split()[0]


def check_files(*paths: Path, record: bool = False) -> subprocess.CompletedProcess:
    args = [sys.executable, str(LEAK_CHECK), *(["--record"] if record else []),
            "--files", *map(str, paths)]
    return subprocess.run(args, capture_output=True, text=True)


def write(tmp_path: Path, text: str, name: str = "body.md") -> Path:
    f = tmp_path / name
    f.write_text(text)
    return f


def ledger(home: Path, *rows: tuple[str, str]) -> None:
    """A ledger whose Claude Code rows carry (org, cwd)."""
    con = sqlite3.connect(home / "ledger.db")
    for schema in sorted(ROOT.glob("schema*.sql")):
        con.executescript(schema.read_text())
    for n, (org, cwd) in enumerate(rows):
        con.execute("INSERT INTO usage (uid, ts, harness, org, cwd, source, confidence)"
                    " VALUES (?, '2026-12-01T10:00:00Z', 'claude-code', ?, ?, 'test', 'exact')",
                    (f"u{n}", org, cwd))
    con.commit()
    con.close()


# ---- the push

def test_a_push_that_adds_a_scrublist_name_is_refused(repo):
    before = remote_head(repo)
    commit(repo, "docs/notes.md", "intro\nwork done for Globex this week\n", "docs: notes")

    out = push(repo)

    assert out.returncode != 0, "the hook should refuse the push"
    assert "docs/notes.md:2" in out.stderr + out.stdout
    assert remote_head(repo) == before, "the remote must not receive the commit"


def test_a_clean_push_goes_through(repo):
    commit(repo, "docs/notes.md", "work done for a client this week\n", "docs: notes")

    out = push(repo)

    assert out.returncode == 0, out.stderr + out.stdout
    assert remote_head(repo) == _git(repo, "rev-parse", "HEAD")


def test_a_name_added_then_removed_in_the_same_push_is_still_refused(repo):
    """The first commit still carries the name into public history."""
    commit(repo, "docs/notes.md", "for Initech Corp\n", "docs: notes")
    commit(repo, "docs/notes.md", "for a client\n", "docs: scrub notes")

    out = push(repo)

    assert out.returncode != 0
    assert "Initech Corp" in out.stderr + out.stdout


def test_a_commit_message_naming_a_client_is_refused(repo):
    commit(repo, "docs/notes.md", "generic\n", "docs: notes from the globex call")

    assert push(repo).returncode != 0


def test_a_file_path_naming_a_client_is_refused(repo):
    commit(repo, "docs/globex-plan.md", "generic\n", "docs: plan")

    out = push(repo)

    assert out.returncode != 0
    assert "docs/globex-plan.md" in out.stderr + out.stdout


def test_a_changed_image_gets_a_reminder_but_passes(repo):
    commit(repo, "docs/shot.png", b"\x89PNG\r\n\x1a\n\x00\x00binary", "docs: screenshot")

    out = push(repo)

    assert out.returncode == 0, out.stderr + out.stdout
    assert "docs/shot.png" in out.stderr + out.stdout, "images cannot be scanned; say so"


# ---- what blocks

@pytest.mark.parametrize("text", [
    LEAKED_EMAIL,
    "login " + "Jane.Doe" + AT + "Corp-Mail.COM",
    "token " + "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "key " + "AK" + "IA" + "ABCDEFGHIJKLMNOP",
    "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
])
def test_addresses_and_keys_are_refused(tmp_path, lists, text):
    assert check_files(write(tmp_path, f"line one\n{text}\n")).returncode == 1


@pytest.mark.parametrize("text", [
    "you" + AT + "example.com",
    "me" + AT + "personal.example",
    "ops" + AT + "example.org",
    "12345+someone" + AT + "users.noreply.github.com",
    "Co-Authored-By: Claude <noreply" + AT + "anthropic.com>",
])
def test_reserved_and_noreply_addresses_pass(tmp_path, lists, text):
    out = check_files(write(tmp_path, text + "\n"))

    assert out.returncode == 0, out.stdout


def test_a_line_matching_two_entries_is_reported_once(tmp_path, lists):
    lists["black"].write_text("Globex\nGlobex-Corp\n")

    out = check_files(write(tmp_path, "notes for Globex-Corp\n"))

    blocks = [l for l in out.stdout.splitlines() if l.startswith("BLOCK")]
    assert len(blocks) == 1, blocks
    assert "Globex-Corp" in blocks[0], "name the longest match"


def test_a_line_marked_public_ok_passes(tmp_path, lists):
    body = write(tmp_path, f"maintainer {LEAKED_EMAIL}  <!-- public-ok: listed on purpose -->\n")

    assert check_files(body).returncode == 0


def test_without_list_files_the_generic_checks_still_run(tmp_path, lists):
    for key in ("black", "white", "gray"):
        lists[key].unlink()

    out = check_files(write(tmp_path, f"{LEAKED_EMAIL}\nGlobex\n"))

    assert out.returncode == 1, "an address still blocks"
    assert "scrublist" in out.stdout, "say that names went unchecked"


def test_a_scrublist_name_inside_a_longer_word_does_not_block(tmp_path, lists):
    """Entries are names, so they match whole words: "Ace" is not in "surface"."""
    lists["black"].write_text("Ace\n")

    assert check_files(write(tmp_path, "surface area\n")).returncode == 0
    assert check_files(write(tmp_path, "met Ace today\n", "b.md")).returncode == 1


# ---- what warns

def test_lan_hosts_and_private_ips_warn_without_blocking(tmp_path, lists):
    out = check_files(write(tmp_path, "server at buildbox.local and 192.168." + "50.7\n"))

    assert out.returncode == 0
    assert "buildbox.local" in out.stdout and "192.168.50.7" in out.stdout


def test_names_the_ledger_knows_warn_when_they_appear(tmp_path, lists):
    ledger(lists["home"], ("Hooli", "/Users/me/workspace/umbrella-app"),
           ("Personal", "/Users/me/workspace/umbrella-app/src"))

    out = check_files(write(tmp_path, "Ported the umbrella-app fix for Hooli; Personal plan.\n"))

    assert out.returncode == 0, "ledger names advise; they do not block"
    gray = [l for l in out.stdout.splitlines() if l.startswith("GRAY")]
    assert any("umbrella-app" in l for l in gray), out.stdout
    assert any("Hooli" in l for l in gray), out.stdout
    assert not any("Personal" in l for l in gray), "generic account labels are not names"


def test_folders_outside_the_workspace_are_not_names(tmp_path, lists):
    """Scratch and system folders are words like src and tmp, not repos."""
    ledger(lists["home"], ("Hooli", "/tmp/scratch-run"),
           ("Hooli", "/Users/me/workspace/umbrella-app/src"))

    out = check_files(write(tmp_path, "scratch-run, src and umbrella-app\n"))

    gray = " ".join(l for l in out.stdout.splitlines() if l.startswith("GRAY"))
    assert "umbrella-app" in gray
    assert "scratch-run" not in gray and '"src"' not in gray


def test_the_hook_warns_about_a_gray_once(repo, lists):
    ledger(lists["home"], ("Hooli", "/Users/me/workspace/umbrella-app"))
    commit(repo, "docs/notes.md", "notes on Hooli\n", "docs: notes")
    first = push(repo)
    commit(repo, "docs/more.md", "more on Hooli\n", "docs: more notes")
    second = push(repo)

    assert first.returncode == 0 and second.returncode == 0
    assert "GRAY" in first.stdout + first.stderr
    assert "GRAY" not in second.stdout + second.stderr


def test_a_recorded_gray_does_not_warn_again(tmp_path, lists):
    ledger(lists["home"], ("Hooli", "/Users/me/workspace/umbrella-app"))
    body = write(tmp_path, "notes on Hooli\n")

    check_files(body, record=True)
    again = check_files(body)

    assert "hooli" in lists["gray"].read_text().lower()
    assert "GRAY" not in again.stdout


def test_an_unwritable_graylist_does_not_stop_the_check(tmp_path, lists, monkeypatch):
    ledger(lists["home"], ("Hooli", "/Users/me/workspace/umbrella-app"))
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    monkeypatch.setenv("FIELD_KIT_GRAYLIST", str(locked / "graylist"))
    try:
        out = check_files(write(tmp_path, "notes on Hooli\n"), record=True)
    finally:
        locked.chmod(0o700)

    assert out.returncode == 0, out.stderr
    assert "GRAY" in out.stdout


def test_an_allowlisted_name_is_quiet(tmp_path, lists):
    ledger(lists["home"], ("Hooli", "/Users/me/workspace/umbrella-app"))
    lists["white"].write_text("umbrella-app\nbuildbox.local\n")

    out = check_files(write(tmp_path, "umbrella-app on buildbox.local\n"))

    assert "GRAY" not in out.stdout


# ---- must not fire on the real thing

def test_this_repository_passes_its_own_block_checks(tmp_path, lists):
    """Every tracked text file, with empty lists: the generic checks must accept them."""
    lists["black"].write_text("")
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                             text=True).stdout.split()
    files = [ROOT / f for f in tracked if (ROOT / f).is_file()]

    out = check_files(*files)

    assert out.returncode == 0, out.stdout
