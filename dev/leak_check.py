#!/usr/bin/env python3
"""Keep private names out of this public repository: a black/white/gray list check.

This is the data-diode list control from the pattern library. Content leaving the
trusted side passes three lists:

  black  blocks the push: each line of the scrublist (a case-insensitive regex), email
         addresses outside the reserved example domains, and private keys and tokens.
  gray   warns once: names the tokometer ledger knows (orgs, repos, session-log
         projects), LAN hostnames and private IPs. Promote each to black or white;
         --record adds new ones to the graylist so they do not repeat.
  white  quiet: an allowlisted term never warns.

The lists are the field kit's, so one entry protects every repo that reads them, and
entity-advisory.py --promote moves a gray to either side:

  FIELD_KIT_SCRUBLIST   default ~/.config/field-kit.scrublist
  FIELD_KIT_ALLOWLIST   default ~/.config/field-kit.allowlist
  FIELD_KIT_GRAYLIST    default ~/.config/field-kit.graylist

They name what they hide, so they stay on this machine and are never committed.
A line containing `public-ok` is a reviewed exception and is skipped.

Usage:
  leak_check.py --push REMOTE       pre-push refs on stdin; checks every outgoing commit
  leak_check.py --range A..B        checks every commit in a range
  leak_check.py --files F [F ...]   checks whole files: a PR body, a doc, the tree
  --record                          adds new grays to the graylist

Exit status 1 when anything blocks, otherwise 0. Standard library only.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.projects import repo_of  # noqa: E402  (after the path is set)

ZERO = "0" * 40
EXCEPTION_MARK = "public-ok"

EMAIL = re.compile(r"(?<![\w.%+-])([\w.%+-]+)@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})\b")
RESERVED_DOMAIN = re.compile(
    r"(?:^|\.)(?:example(?:\.(?:com|org|net))?|test|invalid|localhost)$"
    r"|(?:^|\.)noreply\.github\.com$", re.I)
SAFE_LOCAL_PART = {"noreply", "no-reply", "git"}
KEYS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "a private key"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "an AWS access key id"),
    (re.compile(r"\b(?:gh[pousr]|xox[baprs])[_-][A-Za-z0-9-]{20,}"), "an API token"),
]
LAN_HOST = re.compile(r"(?<![\w.-])[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*"
                      r"\.(?:local|lan|internal|home\.arpa|tailnet|ts\.net)(?![\w-])", re.I)
PRIVATE_IP = re.compile(r"(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))"
                        r"\.\d{1,3}\.\d{1,3}(?![\d.])")
# Account labels and folders that every ledger has and that identify no one.
GENERIC_NAMES = {"personal", "local", "client", "employer", "team", "(unattributed)",
                 "(no cwd)", "workspace", "tokometer", "-"}


@dataclass
class Line:
    where: str          # "path:line", or "commit abc1234 message:line"
    text: str


@dataclass
class Findings:
    blocks: list[str] = field(default_factory=list)
    grays: dict[str, str] = field(default_factory=dict)    # term -> first place seen
    notes: list[str] = field(default_factory=list)


# ---- the lists

def list_path(env: str, name: str) -> Path:
    return Path(os.environ.get(env) or Path.home() / ".config" / name)


def read_list(path: Path) -> list[str]:
    """Entries in the field-kit format: one per line, # comments, trailing ' # note'."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    entries = []
    for line in lines:
        entry = re.split(r"\s+#", line.strip(), maxsplit=1)[0].strip()
        if entry and not entry.startswith("#"):
            entries.append(entry)
    return entries


def compile_scrublist(entries: list[str]) -> list[re.Pattern]:
    """Each entry as a whole word: a name is never the middle of a longer word."""
    out = []
    for entry in entries:
        try:
            re.compile(entry)
        except re.error:
            entry = re.escape(entry)
        out.append(re.compile(rf"(?<![A-Za-z0-9])(?:{entry})(?![A-Za-z0-9])", re.I))
    return out


def ledger_names(home: Path, own_repo: str | None) -> list[str]:
    """Orgs, repos and session-log projects the ledger has recorded. A repo is a folder
    under the workspace root, the anchor repo_of uses; scratch and system folders
    elsewhere are words such as src and tmp."""
    db = home / "ledger.db"
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    names: set[str] = set()
    try:
        names |= {r[0] for r in con.execute(
            "SELECT DISTINCT org FROM usage WHERE org IS NOT NULL")}
        names |= {repo_of(r[0]) for r in con.execute(
            "SELECT DISTINCT cwd FROM usage WHERE cwd IS NOT NULL")
                  if "workspace" in r[0].replace("\\", "/").split("/")}
        try:
            names |= {r[0] for r in con.execute(
                "SELECT DISTINCT source_project FROM session_log_raw"
                " WHERE source_project IS NOT NULL")}
        except sqlite3.OperationalError:
            pass   # a ledger from before session logs were collected
    finally:
        con.close()
    skip = GENERIC_NAMES | ({own_repo.lower()} if own_repo else set())
    return sorted(n for n in names if n and len(n) >= 3 and n.lower() not in skip)


# ---- what leaves

def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def outgoing_commits(remote: str, refs: str) -> list[str]:
    """Commits a push would send, from the refs git hands the pre-push hook."""
    shas: list[str] = []
    for line in refs.splitlines():
        parts = line.split()
        if len(parts) != 4 or parts[1] == ZERO:
            continue    # malformed, or a branch deletion
        local, remote_sha = parts[1], parts[3]
        try:
            span = [f"{remote_sha}..{local}"] if remote_sha != ZERO else []
            listed = git("rev-list", *span) if span else ""
        except subprocess.CalledProcessError:
            listed, span = "", []    # the remote's tip is not here; fall back below
        if not span:
            listed = git("rev-list", local, "--not", f"--remotes={remote}")
        shas += [s for s in listed.split() if s not in shas]
    return shas


def commit_lines(sha: str, findings: Findings) -> list[Line]:
    """A commit's message, its added lines, and the paths it adds or changes."""
    short = sha[:7]
    lines = [Line(f"commit {short} message:{n}", t)
             for n, t in enumerate(git("log", "-1", "--format=%B", sha).splitlines(), 1)]
    status = git("diff-tree", "-r", "--root", "--no-renames", "--no-commit-id",
                 "--name-status", sha)
    numstat = git("diff-tree", "-r", "--root", "--no-renames", "--no-commit-id",
                  "--numstat", sha)
    binary = {row.split("\t", 2)[2] for row in numstat.splitlines()
              if row.startswith("-\t-\t")}
    for row in status.splitlines():
        kind, path = row.split("\t", 1)
        if kind == "D":
            continue
        lines.append(Line(f"{path} (file name)", path))
        if path in binary:
            findings.notes.append(f"{path}: a binary file in commit {short}; "
                                  "check by eye that it shows no real names")
    diff = git("diff-tree", "-p", "-U0", "--no-color", "--no-ext-diff", "--root",
               "--no-renames", "--no-commit-id", sha)
    path, n = None, 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            path = None if raw == "+++ /dev/null" else raw[6:]
        elif raw.startswith("@@"):
            m = re.match(r"@@ -\S+ \+(\d+)", raw)
            n = int(m.group(1)) if m else 0
        elif raw.startswith("+") and path:
            lines.append(Line(f"{path}:{n}", raw[1:]))
            n += 1
    return lines


def file_lines(path: Path, findings: Findings) -> list[Line]:
    data = path.read_bytes()
    if b"\0" in data[:8192]:
        findings.notes.append(f"{path}: a binary file; check by eye that it shows no real names")
        return []
    return [Line(f"{path}:{n}", t)
            for n, t in enumerate(data.decode("utf-8", "replace").splitlines(), 1)]


# ---- the check

def scan(lines: list[Line], scrub: list[re.Pattern], names: list[str],
         allow: set[str], gray_seen: set[str]) -> Findings:
    findings = Findings()
    name_re = (re.compile(r"(?<![\w-])(" + "|".join(map(re.escape, names)) + r")(?![\w-])",
                          re.I) if names else None)
    for line in lines:
        text = line.text
        if EXCEPTION_MARK in text:
            continue
        hits = [m.group(0) for p in scrub if (m := p.search(text))]
        if hits:
            findings.blocks.append(f"{line.where}: a scrublist name, \"{max(hits, key=len)}\"")
        for m in EMAIL.finditer(text):
            local, domain = m.group(1).lower(), m.group(2)
            if local not in SAFE_LOCAL_PART and not RESERVED_DOMAIN.search(domain):
                findings.blocks.append(f"{line.where}: an email address, {m.group(0)}")
        for pattern, what in KEYS:
            if pattern.search(text):
                findings.blocks.append(f"{line.where}: {what}")
        candidates = [m.group(0) for m in LAN_HOST.finditer(text)]
        candidates += [m.group(0) for m in PRIVATE_IP.finditer(text)]
        if name_re:
            candidates += [m.group(1) for m in name_re.finditer(text)]
        for term in candidates:
            key = term.lower()
            if key in allow or key in gray_seen or key in findings.grays:
                continue
            if any(p.search(term) for p in scrub):
                continue    # already a block
            findings.grays[key] = f"{line.where}: \"{term}\""
    return findings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--push", metavar="REMOTE")
    mode.add_argument("--range", metavar="A..B")
    mode.add_argument("--files", nargs="+", type=Path)
    ap.add_argument("--record", action="store_true")
    args = ap.parse_args(argv)

    scrub_path = list_path("FIELD_KIT_SCRUBLIST", "field-kit.scrublist")
    gray_path = list_path("FIELD_KIT_GRAYLIST", "field-kit.graylist")
    scrub = compile_scrublist(read_list(scrub_path))
    allow = {a.lower() for a in read_list(list_path("FIELD_KIT_ALLOWLIST", "field-kit.allowlist"))}
    gray_seen = {g.lower() for g in read_list(gray_path)}
    try:
        own_repo = Path(git("rev-parse", "--show-toplevel").strip()).name
    except (subprocess.CalledProcessError, FileNotFoundError):
        own_repo = None
    home = Path(os.path.expanduser(os.environ.get("TOKOMETER_HOME", "~/.tokometer")))
    names = ledger_names(home, own_repo)

    pre = Findings()
    if args.files:
        lines = [l for f in args.files for l in file_lines(f, pre)]
        what = f"{len(args.files)} file(s)"
    else:
        shas = (outgoing_commits(args.push, sys.stdin.read()) if args.push
                else git("rev-list", args.range).split())
        lines = [l for sha in shas for l in commit_lines(sha, pre)]
        what = f"{len(shas)} commit(s)"
    found = scan(lines, scrub, names, allow, gray_seen)

    for b in found.blocks:
        print(f"BLOCK {b}")
    for term, where in found.grays.items():
        print(f"GRAY  {where}  (promote to black or white)")
    for note in pre.notes:
        print(f"NOTE  {note}")
    if not scrub:
        print(f"NOTE  no scrublist at {scrub_path}: names were not checked, "
              "only addresses and keys")
    if args.record and found.grays:
        try:
            gray_path.parent.mkdir(parents=True, exist_ok=True)
            with gray_path.open("a") as f:
                f.writelines(f"{term}\n" for term in found.grays)
            print(f"recorded {len(found.grays)} gray(s) in {gray_path}; "
                  "they will not warn again")
        except OSError as e:
            print(f"NOTE  could not record grays in {gray_path} ({e.strerror}); "
                  "they will warn again")
    print(f"leak check: {what}, {len(found.blocks)} blocked, {len(found.grays)} gray")
    if found.blocks:
        print("Remove these from the commits (amend or rebase), or mark a reviewed line "
              f"with {EXCEPTION_MARK}. Nothing was pushed.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
