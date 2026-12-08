#!/usr/bin/env python3
"""LiteLLM proxy harvester: every call a LiteLLM proxy makes, with its cost.

Source: LiteLLM_SpendLogs in the proxy's Postgres database, read with
`docker exec -i <container> psql` (TOKOMETER_LITELLM_CONTAINER names the
database container; TOKOMETER_LITELLM_DB and TOKOMETER_LITELLM_USER default to
"litellm"). Only ids, times, model, key alias and usage fields leave it: the
query never selects the messages or responses LiteLLM may also store.

A proxy that holds a provider's API key bills that key for every call, so the
row's `spend` (the proxy's cost at the prices in its config) is real money and
goes to cost_usd, with subscription=api and the organization that owns the
key in TOKOMETER_LITELLM_ORG (as the Accounts table names it, e.g. "Personal";
none when unset). A call to a local model server has no
cost; it is recorded as self-hosted (org Local) under the server's name, the
host of the call's api_base unless TOKOMETER_PROVIDER_ALIASES renames it
("10.0.0.9=dev-ai").

Rows are keyed litellm:<request id>, and the account is the client's virtual
key alias. The harness defaults to "litellm"; set TOKOMETER_LITELLM_HARNESS
when the proxy serves one client, so the report names that client. Each run
re-reads calls from a day before the newest one seen, since LiteLLM writes its
spend log in batches; the uid keeps each call to one row.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from urllib.parse import urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from lib import ledger  # noqa: E402
from collectors.omp import SELF_HOSTED  # noqa: E402

STATE_KEY = "litellm"
OVERLAP_S = 86400

# psql reads this from stdin; :since is the epoch-second lower bound. startTime is
# a UTC timestamp without a zone, so its epoch is the call's real time.
QUERY = """
SELECT json_build_object(
  'id', request_id, 'start', extract(epoch FROM "startTime"), 'model', model,
  'model_group', model_group, 'provider', custom_llm_provider, 'api_base', api_base,
  'key_alias', metadata->>'user_api_key_alias', 'session_id', session_id, 'status', status,
  'spend', spend, 'prompt_tokens', prompt_tokens, 'completion_tokens', completion_tokens,
  'usage', metadata->'usage_object')
FROM "LiteLLM_SpendLogs"
WHERE "startTime" >= TIMESTAMP 'epoch' + :since * INTERVAL '1 second'
ORDER BY "startTime";
"""


def harness() -> str:
    return os.environ.get("TOKOMETER_LITELLM_HARNESS", "").strip() or "litellm"


def command(since: int) -> list[str] | None:
    """The argv that runs QUERY on stdin, or None if no proxy is configured."""
    container = os.environ.get("TOKOMETER_LITELLM_CONTAINER", "").strip()
    if not container:
        return None
    db = os.environ.get("TOKOMETER_LITELLM_DB", "litellm")
    user = os.environ.get("TOKOMETER_LITELLM_USER", "litellm")
    return ["docker", "exec", "-i", container, "psql", "-U", user, "-d", db, "-At",
            "-v", "ON_ERROR_STOP=1", "-v", f"since={since}", "-f", "-"]


def _tokens(rec: dict) -> tuple[int, int, int, int]:
    """(uncached input, cache read, cache write, output) for one call."""
    u = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
    prompt = int(u.get("prompt_tokens", rec.get("prompt_tokens")) or 0)
    output = int(u.get("completion_tokens", rec.get("completion_tokens")) or 0)
    details = u.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0)
    written = int(details.get("cache_creation_tokens") or details.get("cache_write_tokens") or 0)
    return max(prompt - cached - written, 0), cached, written, output


def _usage_row(rec: dict, aliases: dict[str, str], name: str) -> dict | None:
    inp, cached, written, out = _tokens(rec)
    spend = float(rec.get("spend") or 0)
    if not (inp or cached or written or out or spend):
        return None
    model = (rec.get("model") or rec.get("model_group") or "").split("/", 1)[-1] or None
    if rec.get("provider") == "anthropic":
        provider, sub = "anthropic", "api"
        org = os.environ.get("TOKOMETER_LITELLM_ORG", "").strip() or None
    else:
        host = urlparse(rec.get("api_base") or "").hostname or rec.get("provider")
        provider = aliases.get(host, host)
        sub, org = SELF_HOSTED
    return {
        "uid": f"litellm:{rec['id']}",
        "ts": ledger.iso_utc(epoch_s=float(rec["start"])),
        "harness": name,
        "provider": provider,
        "model": model,
        "session_id": rec.get("session_id"),
        "request_id": rec["id"],
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_tokens": cached,
        "cache_write_tokens": written,
        # completion tokens already include any reasoning
        "reasoning_tokens": 0,
        "credits": 0,
        "cost_usd": spend,
        "source": "litellm-spend-log",
        "confidence": "exact",
        "raw_ref": f"LiteLLM_SpendLogs#{rec['id']}",
        "cwd": None,
        "account": rec.get("key_alias") or name,
        "subscription": sub,
        "org": org,
    }


def harvest() -> int:
    state = ledger.load_state(STATE_KEY)
    mark = int(state.get("start", 0))
    since = max(mark - OVERLAP_S, 0)
    cutoff = ledger.collect_since()
    if cutoff:
        since = max(since, ledger.local_midnight_epoch_ms(cutoff) // 1000)
    argv = command(since)
    if argv is None:
        print("[litellm] no proxy database configured (TOKOMETER_LITELLM_CONTAINER); skipping")
        return 0
    done = subprocess.run(argv, input=QUERY, capture_output=True, text=True,
                          timeout=120, check=True)
    recs = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    aliases = ledger.provider_aliases()
    name = harness()
    rows = [r for r in (_usage_row(rec, aliases, name) for rec in recs) if r]
    con = ledger.connect()
    try:
        inserted = ledger.insert_usage(con, rows)
    finally:
        con.close()
    top = max([mark] + [int(float(rec["start"])) for rec in recs])
    ledger.save_state(STATE_KEY, {"start": top})
    print(f"[litellm] {len(recs)} calls read, {len(rows)} with usage, {inserted} new")
    return inserted


if __name__ == "__main__":
    harvest()
