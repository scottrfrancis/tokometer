"""Shared JSONL plumbing for the readers.

iter_records yields each parseable JSON object in a file; a blank, unparseable
or non-object line (a partial write at the tail) is skipped, and a complete
final line without a newline is kept. changed_files yields only paths whose
[mtime_ns, size] differ from state["files"], recording the new signature once
the caller has finished with the path.
"""
from __future__ import annotations

import json
import os
from typing import Iterable, Iterator


def iter_records(path: str) -> Iterator[dict]:
    with open(path, "rb") as fh:
        data = fh.read()
    for b in data.split(b"\n"):
        if not b.strip():
            continue
        try:
            o = json.loads(b.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(o, dict):
            yield o


def changed_files(paths: Iterable[str], state: dict) -> Iterator[str]:
    seen = state.setdefault("files", {})
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        sig = [st.st_mtime_ns, st.st_size]
        if seen.get(path) == sig:
            continue
        yield path
        seen[path] = sig
