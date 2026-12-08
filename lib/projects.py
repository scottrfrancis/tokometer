"""Which project a working folder belongs to.

A Chain of Responsibility, first match wins:

1. A recorded checkout (a git worktree or second clone, see checkout_alias)
   counts under the project it belongs to.
2. A Claude Code scratchpad, /tmp/claude-<uid>/<project-key>/<session>/...,
   counts under the folder the session ran in. The key is that folder with
   every character other than a letter or digit replaced by "-".
3. Anything else: the folder under ".../workspace", else the last folder.

stdlib only.
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Iterable

_SCRATCH = re.compile(r"^(?:/private)?/tmp/claude-[^/]+/(?P<key>-[^/]+)/[0-9a-fA-F-]{36}(?:/|$)")


def repo_of(cwd: str | None) -> str | None:
    """Resolve a working dir to a repo label (basename under ~/workspace)."""
    if not cwd:
        return None
    # normalize Windows backslashes so mixed-separator dirs anchor on "workspace"
    parts = [p for p in cwd.replace("\\", "/").split("/") if p]
    if "workspace" in parts:
        i = parts.index("workspace")
        if i + 1 < len(parts):
            return parts[i + 1]
    return parts[-1] if parts else None


def harness_projects() -> dict[str, str]:
    """{harness: project} from TOKOMETER_HARNESS_PROJECTS, for harnesses whose
    rows name no folder ("agent-factory=agent-factory openclaw=beaufort").

    Their work belongs to that project but wrote none of its commits, so the
    Sankey counts it there as overhead.
    """
    out = {}
    for pair in os.environ.get("TOKOMETER_HARNESS_PROJECTS", "").replace(",", " ").split():
        harness, sep, project = pair.partition("=")
        if not sep or not harness or not project:
            raise ValueError(f"TOKOMETER_HARNESS_PROJECTS entry {pair!r} is not harness=project")
        out[harness] = project
    return out


def project_key(folder: str) -> str:
    """Claude Code's name for a project folder, as used in its scratchpad path."""
    return re.sub(r"[^A-Za-z0-9]", "-", folder)


class Projects:
    """Resolve working folders and commits to the project they belong to."""

    def __init__(self, checkouts: dict[str, str] | None = None, cwds: Iterable[str] = ()):
        norm = {p.replace("\\", "/").rstrip("/"): proj for p, proj in (checkouts or {}).items()}
        self._checkouts = sorted(norm.items(), key=lambda kv: -len(kv[0]))
        self._labels = {repo_of(p): proj for p, proj in norm.items()}
        self._sessions = {project_key(c): c for c in cwds if c and not _SCRATCH.match(c)}

    @classmethod
    def from_ledger(cls, con: sqlite3.Connection) -> Projects:
        """The ledger's recorded checkouts, and every folder its usage names."""
        has = con.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                          " AND name='checkout_alias'").fetchone()
        checkouts = dict(con.execute("SELECT path, project FROM checkout_alias")) if has else {}
        cwds = [c for (c,) in con.execute("SELECT DISTINCT cwd FROM usage WHERE cwd IS NOT NULL")]
        return cls(checkouts, cwds)

    def of(self, cwd: str | None) -> str | None:
        if not cwd:
            return None
        path = cwd.replace("\\", "/").rstrip("/")
        for folder, project in self._checkouts:
            if path == folder or path.startswith(folder + "/"):
                return project
        m = _SCRATCH.match(path)
        if m and m.group("key") in self._sessions:
            return self.of(self._sessions[m.group("key")])
        return repo_of(path)

    def of_commit(self, repo: str, repo_path: str | None) -> str:
        """A commit's project: by its checkout folder, or on the hub (which keeps
        only the label) by the label of a recorded checkout."""
        path = (repo_path or "").replace("\\", "/").rstrip("/")
        for folder, project in self._checkouts:
            if path and (path == folder or path.startswith(folder + "/")):
                return project
        return self._labels.get(repo, repo)
