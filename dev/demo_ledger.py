#!/usr/bin/env python3
"""A synthetic tokometer ledger for the README's screenshots.

Every name in it is made up: three Claude accounts (Personal, Employer, Client) with
reserved example logins, a self-hosted model, and repos such as acme-app. One repo is
worked under two accounts so the repo x account check has something to flag. The data
is seeded, so the same month always produces the same pictures.

  demo_ledger.py PATH [--month YYYY-MM]    writes a ledger and prints the month
"""

from __future__ import annotations

import argparse
import datetime as dt
import random
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MONTH = "2026-06"
WORKSPACE = "/home/dev/workspace"

# (harness, provider, org, login, plan, models, repos, share of the month's work)
ACCOUNTS = [
    ("claude-code", "anthropic", "Personal", "me@personal.example", "max",
     ["claude-opus-5-5", "claude-sonnet-5-5"], ["side-project", "blog", "dotfiles"], 0.35),
    ("claude-code", "anthropic", "Employer", "me@employer.example", "team",
     ["claude-opus-5-5", "claude-sonnet-5-5"], ["acme-app", "acme-api", "dotfiles"], 0.40),
    ("claude-code", "anthropic", "Client", "me@client.example", "team",
     ["claude-sonnet-5-5"], ["client-portal"], 0.15),
    ("opencode", "local", "Local", "opencode", "self-hosted",
     ["qwen3-coder:30b"], ["side-project"], 0.10),
]
# Lines added per commit by class; the blog is mostly prose, the api mostly code.
LOC_MIX = {"side-project": (60, 15, 25), "blog": (5, 120, 0), "dotfiles": (30, 10, 0),
           "acme-app": (90, 20, 40), "acme-api": (120, 10, 50), "client-portal": (70, 30, 20)}
HOUR_WEIGHT = [0, 0, 0, 0, 0, 1, 2, 5, 8, 9, 10, 7, 4, 7, 9, 8, 7, 5, 2, 1, 2, 3, 1, 0]


def _utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build(db: Path, month: str = MONTH) -> str:
    """Write the ledger at db and return the month it covers."""
    rnd = random.Random(month)
    con = sqlite3.connect(db)
    for schema in sorted(ROOT.glob("schema*.sql")):
        con.executescript(schema.read_text())
    y, m = (int(x) for x in month.split("-"))
    days = [dt.date(y, m, d) for d in range(1, 29) if dt.date(y, m, d).weekday() < 5
            or rnd.random() < 0.3]
    uid = 0
    for day in days:
        for _ in range(rnd.randint(6, 14)):     # sessions that day
            harness, provider, org, login, plan, models, repos, _ = rnd.choices(
                ACCOUNTS, weights=[a[-1] for a in ACCOUNTS])[0]
            hour = rnd.choices(range(24), weights=HOUR_WEIGHT)[0]
            start = dt.datetime(day.year, day.month, day.day, hour, rnd.randint(0, 40)).astimezone()
            repo = rnd.choice(repos)
            cwd = f"{WORKSPACE}/{repo}"
            for turn in range(rnd.randint(4, 12)):
                uid += 1
                out = rnd.randint(2_000, 30_000)
                con.execute(
                    "INSERT INTO usage (uid, ts, harness, provider, model, session_id,"
                    " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
                    " cost_usd, source, confidence, cwd, account, subscription, org)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,0,'demo','exact',?,?,?,?)",
                    (f"demo-{uid}", _utc(start + dt.timedelta(minutes=2 * turn)), harness,
                     provider, rnd.choice(models), f"s-{day}-{hour}-{repo}",
                     rnd.randint(200, 3_000), out, out * rnd.randint(20, 60),
                     out * rnd.randint(1, 4), cwd, login, plan, org))
            if rnd.random() < 0.7:              # most sessions end in a commit
                code, docs, test = (int(n * rnd.uniform(0.3, 1.7)) for n in LOC_MIX[repo])
                con.execute(
                    "INSERT INTO commit_metric (repo, repo_path, sha, ts, author, files,"
                    " code_add, code_del, docs_add, docs_del, test_add, test_del)"
                    " VALUES (?,?,?,?,'demo',?,?,?,?,?,?,?)",
                    (repo, cwd, f"{uid:040x}", _utc(start + dt.timedelta(minutes=25)),
                     rnd.randint(1, 8), code, code // 4, docs, docs // 5, test, test // 6))
    for n in range(1, 31):
        merged = dt.datetime(y, m, rnd.choice(days).day, rnd.randint(9, 17)).astimezone()
        repo = rnd.choice(list(LOC_MIX))
        con.execute("INSERT INTO pr_metric (repo, number, title, state, created_at, merged_at,"
                    " additions, deletions) VALUES (?,?,?,'merged',?,?,?,?)",
                    (f"example/{repo}", n, f"change {n}", _utc(merged - dt.timedelta(hours=3)),
                     _utc(merged), rnd.randint(10, 400), rnd.randint(0, 120)))
    con.commit()
    con.close()
    return month


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("path", type=Path)
    ap.add_argument("--month", default=MONTH)
    args = ap.parse_args()
    print(build(args.path, args.month))


if __name__ == "__main__":
    main()
