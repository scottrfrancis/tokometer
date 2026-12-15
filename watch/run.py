"""Runner: read every enabled harness, evaluate the rules, write hits.

Order of calls per run: load_context once, then each reader in turn (its
state is saved only after its calls are fully consumed and written), then
record_run, then save_context. A reader that raises is reported and skipped;
the others still run and the exit code is 1.

Backfill is per reader. Until a reader finishes one clean pass, its calls are
backfill: they seed the first-seen sets, raise no new-destination hit, and
their rows are marked backfill=1. A reader enabled later, or one that failed on
its first run, so reads its history as backfill rather than as new. The run is
a first run when every reader that ran was in backfill. Each reader's status
("ok" or "failed") is recorded with the run.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional

from lib import ledger
from watch import rules, store
from watch.model import ToolCall
from watch.readers import agent_factory, claude_code, omp, openclaw, opencode

READERS: Dict[str, Callable[[dict, str], Iterator[ToolCall]]] = {
    "claude_code": claude_code.read,
    "omp": omp.read,
    "opencode": opencode.read,
    "openclaw": openclaw.read,
    "agent_factory": agent_factory.read,
}


def _host() -> str:
    from push.client import host  # same identity as pushed rows
    return host()


def _enabled() -> List[str]:
    raw = os.environ.get("TOKOMETER_HARNESSES")
    if raw is None or not raw.strip():
        return list(READERS)
    wanted = raw.split()
    return [name for name in READERS if name in wanted]


def main(argv: Optional[List[str]] = None) -> int:
    home = Path(os.path.expanduser(os.environ.get("TOKOMETER_HOME", "~/.tokometer")))
    host = _host()
    run_at = _now()
    ctx = store.load_context(home / "watch-allow.txt", home / "watch-domains.txt")
    con = ledger.connect()
    total = high = 0
    failed = 0
    in_backfill: Dict[str, bool] = {}
    status: Dict[str, str] = {}
    for name in _enabled():
        key = "watch-reader-" + name
        state = ledger.load_state(key)
        backfill = ctx.backfill = in_backfill[name] = name not in ctx.backfilled
        n = 0
        try:
            for call in READERS[name](state, host):
                hits = rules.evaluate(call, ctx)
                if hits:
                    store.write_hits(con, call, hits, host, run_at, backfill)
                    n += len(hits)
                    high += sum(1 for h in hits if h.severity == "high")
        except Exception as e:  # one reader never stops the others
            failed += 1
            total += n
            status[name] = "failed"
            print("watch %s FAILED: %s" % (name, e))
            continue
        ledger.save_state(key, state)
        ctx.backfilled.add(name)
        status[name] = "ok"
        total += n
        print("watch %s: %d hits%s" % (name, n, " (backfill)" if backfill else ""))
    first_run = bool(in_backfill) and all(in_backfill.values())
    store.record_run(run_at, first_run, total, status)
    store.save_context(ctx)
    print("watch: %d hits (%d high)" % (total, high))
    return 1 if failed else 0


def _now() -> str:
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


if __name__ == "__main__":
    sys.exit(main())
