"""collectors/litellm.py counts the calls a LiteLLM proxy makes, with the proxy's cost.

A LiteLLM proxy holds the real provider key and hands each client a virtual key, so the
clients' own logs (Claude Code in a throwaway container, say) never reach this machine.
The proxy writes one row per call to LiteLLM_SpendLogs in its Postgres database, with
the key's alias, the token counts in metadata.usage_object, and `spend`: the dollar cost
at the prices in the proxy's config. For a call billed to an API key that cost is real
money, so it goes to cost_usd.

Fixture rows follow the collector's query output on dev (2026-12-04): an Anthropic call
under key alias rig-b, and a local smoke-test call that went to a vLLM server by address.
Ids and counts are made up.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess

import pytest

from collectors import litellm

ANTHROPIC_CALL = {
    "id": "msg_01TestTestTestTestTestTe", "start": 1796425710.549, "model": "anthropic/claude-opus-5-5",
    "model_group": "claude-opus-5-5", "provider": "anthropic",
    "api_base": "https://api.anthropic.com/v1/messages", "key_alias": "rig-b",
    "session_id": "5c856f7a-0000-0000-0000-000000000001", "status": "success",
    "spend": 0.0146872, "prompt_tokens": 15630, "completion_tokens": 528,
    "usage": {"cost": 0.0146872, "speed": "standard", "total_tokens": 16158,
              "inference_geo": "global", "prompt_tokens": 15630, "completion_tokens": 528,
              "prompt_tokens_details": {"text_tokens": 2, "audio_tokens": None, "image_tokens": None,
                                        "video_tokens": None, "cached_tokens": 15421,
                                        "cache_write_tokens": 207, "cache_creation_tokens": 207,
                                        "initial_prompt_tokens": None,
                                        "cache_creation_token_details": {
                                            "ephemeral_1h_input_tokens": 0,
                                            "ephemeral_5m_input_tokens": 207,
                                            "ephemeral_12h_input_tokens": None,
                                            "ephemeral_30m_input_tokens": None}},
              "cache_read_input_tokens": 15421,
              "completion_tokens_details": {"text_tokens": 528, "audio_tokens": None,
                                            "image_tokens": None, "video_tokens": None,
                                            "reasoning_tokens": 0,
                                            "accepted_prediction_tokens": None,
                                            "rejected_prediction_tokens": None},
              "cache_creation_input_tokens": 207},
}

LOCAL_CALL = {
    "id": "chatcmpl-0000000000000001", "start": 1796405814.122, "model": "openai/workhorse",
    "model_group": "smoke-local", "provider": "openai",
    "api_base": "http://10.0.0.9:8000/v1/", "key_alias": None,
    "session_id": "dc53465c-0000-0000-0000-000000000002", "status": "success",
    "spend": 0, "prompt_tokens": 59, "completion_tokens": 20,
    "usage": {"total_tokens": 79, "prompt_tokens": 59, "completion_tokens": 20,
              "prompt_tokens_details": {"text_tokens": None, "audio_tokens": None,
                                        "image_tokens": None, "video_tokens": None,
                                        "cached_tokens": 0, "initial_prompt_tokens": None},
              "completion_tokens_details": {"text_tokens": None, "audio_tokens": None,
                                            "image_tokens": None, "video_tokens": None,
                                            "reasoning_tokens": 20}},
}


def _call(base: dict, **changes) -> dict:
    rec = json.loads(json.dumps(base))
    rec.update(changes)
    return rec


@pytest.fixture
def proxy(tmp_tokometer, monkeypatch):
    """A fake `docker exec ... psql` that prints whatever calls the test puts in `logged`."""
    monkeypatch.setenv("TOKOMETER_LITELLM_CONTAINER", "af-proxy-db-1")
    monkeypatch.setenv("TOKOMETER_PROVIDER_ALIASES", "10.0.0.9=dev-ai")
    monkeypatch.delenv("TOKOMETER_LITELLM_HARNESS", raising=False)
    monkeypatch.delenv("TOKOMETER_COLLECT_SINCE", raising=False)
    state = {"logged": [], "argv": []}

    def run(argv, **kw):
        state["argv"].append(argv)
        out = "\n".join(json.dumps(r) for r in state["logged"])
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(litellm.subprocess, "run", run)
    return state


def _rows(tmp_tokometer) -> list[dict]:
    con = sqlite3.connect(str(tmp_tokometer / "ledger.db"))
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute("SELECT * FROM usage ORDER BY ts")]


def test_an_api_call_is_spend_at_the_proxys_cost(proxy, tmp_tokometer):
    proxy["logged"] = [ANTHROPIC_CALL]

    litellm.harvest()

    (row,) = _rows(tmp_tokometer)
    assert row["cost_usd"] == pytest.approx(0.0146872)
    assert (row["provider"], row["model"], row["subscription"]) == (
        "anthropic", "claude-opus-5-5", "api")
    assert row["account"] == "rig-b"
    assert row["ts"] == "2026-12-04T23:08:30Z"


def test_api_calls_carry_the_organization_that_owns_the_key(proxy, tmp_tokometer, monkeypatch):
    # The proxy's key is one Console organization's; without it the fleet shows
    # the calls as a harness with no organization beside the local seats.
    monkeypatch.setenv("TOKOMETER_LITELLM_ORG", "Personal")
    proxy["logged"] = [ANTHROPIC_CALL]

    litellm.harvest()

    (row,) = _rows(tmp_tokometer)
    assert row["org"] == "Personal"


def test_api_calls_have_no_organization_until_one_is_named(proxy, tmp_tokometer):
    proxy["logged"] = [ANTHROPIC_CALL]

    litellm.harvest()

    (row,) = _rows(tmp_tokometer)
    assert row["org"] is None


def test_cache_reads_and_writes_are_split_out_of_the_prompt(proxy, tmp_tokometer):
    proxy["logged"] = [ANTHROPIC_CALL]

    litellm.harvest()

    (row,) = _rows(tmp_tokometer)
    assert (row["input_tokens"], row["cache_read_tokens"], row["cache_write_tokens"],
            row["output_tokens"]) == (2, 15421, 207, 528)


def test_a_local_model_call_is_self_hosted_on_its_server_and_costs_nothing(proxy, tmp_tokometer):
    proxy["logged"] = [LOCAL_CALL]

    litellm.harvest()

    (row,) = _rows(tmp_tokometer)
    assert (row["provider"], row["model"], row["subscription"], row["org"]) == (
        "dev-ai", "workhorse", "self-hosted", "Local")
    assert row["cost_usd"] == 0
    assert row["total_tokens"] == 79, "completion tokens already include reasoning"


def test_a_call_with_no_tokens_and_no_cost_is_not_counted(proxy, tmp_tokometer):
    failed = _call(ANTHROPIC_CALL, id="msg_failed", status="failure", spend=0,
                   prompt_tokens=0, completion_tokens=0, usage=None)
    proxy["logged"] = [failed]

    litellm.harvest()

    assert _rows(tmp_tokometer) == []


def test_the_harness_can_be_named_for_the_proxys_one_client(proxy, tmp_tokometer, monkeypatch):
    monkeypatch.setenv("TOKOMETER_LITELLM_HARNESS", "agent-factory")
    proxy["logged"] = [ANTHROPIC_CALL]

    litellm.harvest()

    (row,) = _rows(tmp_tokometer)
    assert row["harness"] == "agent-factory"
    assert row["uid"].startswith("litellm:"), "the uid stays the proxy's, whatever the name"


def test_rereading_the_log_counts_each_call_once(proxy, tmp_tokometer):
    later = _call(ANTHROPIC_CALL, id="msg_later", start=ANTHROPIC_CALL["start"] + 60)
    proxy["logged"] = [ANTHROPIC_CALL]
    first = litellm.harvest()
    proxy["logged"] = [ANTHROPIC_CALL, later]

    second = litellm.harvest()

    assert (first, second) == (1, 1)
    assert len(_rows(tmp_tokometer)) == 2


def test_each_run_rereads_from_a_day_before_the_last_call_seen(proxy, tmp_tokometer):
    proxy["logged"] = [ANTHROPIC_CALL]
    litellm.harvest()

    litellm.harvest()

    since = int(ANTHROPIC_CALL["start"]) - 86400
    assert f"since={since}" in proxy["argv"][-1]


def test_the_query_runs_in_the_database_container(proxy, tmp_tokometer):
    litellm.harvest()

    argv = proxy["argv"][-1]
    assert argv[:4] == ["docker", "exec", "-i", "af-proxy-db-1"]
    assert "psql" in argv and "litellm" in argv


def test_no_proxy_configured_is_not_an_error(tmp_tokometer, monkeypatch, capsys):
    monkeypatch.delenv("TOKOMETER_LITELLM_CONTAINER", raising=False)

    assert litellm.harvest() == 0
    assert "skipping" in capsys.readouterr().out
