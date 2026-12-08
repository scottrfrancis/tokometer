"""The machine's own report counts worktrees under their parent project, and a
commit seen in two checkouts once."""

from __future__ import annotations

import datetime as dt
import re
import sqlite3

import report_html as rh
import report_morning as rm

MAIN = "/Volumes/workspace/acme-app"
WT = "/Volumes/workspace/acme-wt"
TS = "2026-12-02T18:00:00Z"


def _ledger(home) -> sqlite3.Connection:
    con = sqlite3.connect(str(home / "ledger.db"))
    commit = ("INSERT INTO commit_metric (repo, repo_path, sha, ts, files, code_add, code_del)"
              " VALUES (?,?,?,?,1,?,0)")
    # one commit recorded from both checkouts (the worktree was canonical for a while)
    con.execute(commit, ("acme-app", MAIN, "a1", TS, 100))
    con.execute(commit, ("acme-wt", WT, "a1", TS, 100))
    con.execute(commit, ("acme-wt", WT, "b2", TS, 20))
    con.execute("INSERT INTO checkout_alias VALUES (?, 'acme-app')", (WT,))
    usage = ("INSERT INTO usage (uid, ts, harness, provider, model, output_tokens,"
             " cwd, org, source, confidence) VALUES (?,?,'claude-code','anthropic',"
             "'claude-opus-5-5',?,?,'Personal','session-file','exact')")
    con.execute(usage, ("u1", TS, 3000, MAIN))
    con.execute(usage, ("u2", TS, 1000, f"{WT}/src"))
    con.commit()
    return con


def test_a_commit_seen_in_two_checkouts_counts_once(tmp_tokometer):
    rh.set_window(dt.date(2026, 12, 1), "December")
    html = rh.build_productivity(_ledger(tmp_tokometer))
    assert '<div class="num">120</div><div class="lbl">code LOC touched' in html


def test_worktree_usage_counts_under_the_parent_in_the_sankey(tmp_tokometer):
    rh.set_window(dt.date(2026, 12, 1), "December")
    html = rh.build_productivity(_ledger(tmp_tokometer))
    repos = re.findall(r'<text x="623.0" [^>]*>([^<]+) \(([^)]+)\)</text>', html)
    assert repos == [("acme-app", "4.0K")], repos


def test_the_repo_by_account_check_counts_a_worktree_under_its_parent(tmp_tokometer):
    con = _ledger(tmp_tokometer)
    rh.set_window(dt.date(2026, 12, 1), "December")
    html = rh.repo_accounts(con)
    assert "acme-wt" not in html and "acme-app" in html


def test_the_morning_report_counts_a_worktree_under_its_parent(tmp_tokometer, monkeypatch):
    con = _ledger(tmp_tokometer)
    monkeypatch.setattr(rm, "WHERE_MTD", "WHERE 1=1")
    text = rm.repo_accounts(con)
    assert "acme-wt" not in text and "| acme-app |" in text, text
