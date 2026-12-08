"""Which project a working folder belongs to.

A worktree, a second clone, or a session's scratchpad is work on its parent
project, and the report counts it there instead of as a line of its own.
"""

from __future__ import annotations

import sqlite3

from lib.projects import Projects

SESSION = "4fcec60f-32b7-41b5-8f81-78bd3c96eaac"
SCRATCH = f"/private/tmp/claude-501/-Volumes-workspace-acme-app/{SESSION}/scratchpad"


def test_a_worktree_in_a_session_scratchpad_counts_under_the_session_project():
    p = Projects(cwds=["/Volumes/workspace/acme-app"])
    assert p.of(f"{SCRATCH}/wt-b55") == "acme-app"


def test_a_scratchpad_of_a_session_in_a_subfolder_counts_under_its_project():
    key = "-Volumes-workspace-acme-app-services-api"
    p = Projects(cwds=["/Volumes/workspace/acme-app/services/api"])
    assert p.of(f"/tmp/claude-1000/{key}/{SESSION}/scratchpad/qc") == "acme-app"


def test_a_scratchpad_of_a_session_in_a_dot_folder_counts_under_that_folder():
    p = Projects(cwds=["/Users/someone/.claude"])
    key = "-Users-someone--claude"
    assert p.of(f"/private/tmp/claude-501/{key}/{SESSION}/scratchpad/spike") == ".claude"


def test_a_scratchpad_whose_session_folder_is_unknown_keeps_its_own_name():
    p = Projects(cwds=[])
    assert p.of(f"{SCRATCH}/wt-b55") == "wt-b55"


def test_a_recorded_worktree_counts_under_its_parent_project():
    p = Projects(checkouts={"/Volumes/workspace/acme-wt": "acme-app"})
    assert p.of("/Volumes/workspace/acme-wt/src/lib") == "acme-app"
    assert p.of("/Volumes/workspace/acme-wt") == "acme-app"


def test_a_recorded_worktree_does_not_claim_a_folder_that_only_shares_its_prefix():
    p = Projects(checkouts={"/Volumes/workspace/acme-wt": "acme-app"})
    assert p.of("/Volumes/workspace/acme-wt2") == "acme-wt2"


def test_an_ordinary_folder_keeps_the_workspace_rule():
    p = Projects()
    assert p.of("/Users/someone/workspace/acme-app/src") == "acme-app"
    assert p.of(None) is None


def test_a_commit_from_a_worktree_counts_under_the_parent_project():
    p = Projects(checkouts={"/Volumes/workspace/acme-wt": "acme-app"})
    assert p.of_commit("acme-wt", "/Volumes/workspace/acme-wt") == "acme-app"
    assert p.of_commit("acme-app", "/Volumes/workspace/acme-app") == "acme-app"


def test_on_the_hub_a_commit_labelled_with_a_worktree_name_counts_under_the_parent():
    # bronze keeps a commit's label, not its folder
    p = Projects(checkouts={"/Volumes/workspace/acme-wt": "acme-app"})
    assert p.of_commit("acme-wt", None) == "acme-app"


def test_a_nested_repo_keeps_its_own_label():
    p = Projects()
    assert p.of_commit("dashboard-bot", "/Volumes/workspace/acme-app/dashboard-bot") == "dashboard-bot"


def test_the_ledger_supplies_its_folders_and_recorded_worktrees():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE usage (cwd TEXT);
        CREATE TABLE checkout_alias (path TEXT PRIMARY KEY, project TEXT NOT NULL);
        INSERT INTO usage VALUES ('/Volumes/workspace/acme-app');
        INSERT INTO checkout_alias VALUES ('/Volumes/workspace/acme-wt', 'acme-app');""")
    p = Projects.from_ledger(con)
    assert p.of(f"{SCRATCH}/wt-b55") == "acme-app"
    assert p.of("/Volumes/workspace/acme-wt") == "acme-app"


def test_a_ledger_without_the_worktree_table_still_resolves():
    con = sqlite3.connect(":memory:")
    con.executescript("CREATE TABLE usage (cwd TEXT);")
    assert Projects.from_ledger(con).of("/Volumes/workspace/acme-app") == "acme-app"
