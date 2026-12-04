"""The report shows API spend against a monthly API credit.

Calls billed to an Anthropic API key (provider anthropic, subscription api) cost real
money, drawn from a monthly credit that renews on a fixed day of the month. Set
TOKOMETER_API_CREDIT_USD and TOKOMETER_API_CREDIT_RENEWS (the day of the month) and
the report shows what this credit cycle has spent, what is left, yesterday's spend and
the pace, counted from the renewal day whatever period the rest of the report covers.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3

import pytest

import fleet
import report_html as rh

TODAY = dt.date(2026, 12, 4)


@pytest.fixture
def con(tmp_tokometer, monkeypatch):
    monkeypatch.setenv("TOKOMETER_API_CREDIT_USD", "200")
    monkeypatch.setenv("TOKOMETER_API_CREDIT_RENEWS", "18")
    c = sqlite3.connect(str(tmp_tokometer / "ledger.db"))
    rh.set_period(None)
    yield c
    rh.set_period(None)
    c.close()


def _spend(con, day: str, usd: float, *, account="rig-a", provider="anthropic", sub="api",
           harness="agent-factory"):
    n = con.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
    # noon UTC is the same date in every US and European time zone
    con.execute(
        "INSERT INTO usage (uid, ts, harness, provider, model, output_tokens, cost_usd,"
        " account, subscription, source, confidence)"
        " VALUES (?, ?, ?, ?, 'claude-opus-5-5', 1000, ?, ?, ?, 'test', 'exact')",
        (f"u{n}", f"{day}T12:00:00Z", harness, provider, usd, account, sub))
    con.commit()


def _cards(html: str) -> dict[str, str]:
    return {lbl: num for num, lbl in re.findall(
        r'<div class="num">([^<]*)</div><div class="lbl">([^<]*)</div>', html)}


@pytest.mark.parametrize("today, day, cycle", [
    (dt.date(2026, 12, 4), 18, (dt.date(2026, 11, 18), dt.date(2026, 12, 18))),
    (dt.date(2026, 12, 17), 18, (dt.date(2026, 11, 18), dt.date(2026, 12, 18))),
    (dt.date(2026, 12, 18), 18, (dt.date(2026, 12, 18), dt.date(2027, 1, 18))),
    (dt.date(2027, 1, 4), 18, (dt.date(2026, 12, 18), dt.date(2027, 1, 18))),
    (dt.date(2027, 3, 1), 31, (dt.date(2027, 2, 28), dt.date(2027, 3, 31))),
])
def test_the_cycle_runs_from_the_last_renewal_to_the_next(today, day, cycle):
    assert rh.credit_cycle(today, day) == cycle


def test_the_cycle_counts_only_api_spend_since_the_renewal(con):
    _spend(con, "2026-11-17", 5)                       # the last cycle
    _spend(con, "2026-11-18", 10)
    _spend(con, "2026-12-03", 20)
    _spend(con, "2026-12-03", 7, provider="cursor", sub="pro", harness="cursor")
    _spend(con, "2026-12-03", 0, provider="dev-ai", sub="self-hosted", harness="omp")

    cards = _cards(rh.api_credit(con, today=TODAY))

    assert cards["spent since Nov 18"] == "$30.00"
    assert cards["left of $200"] == "$170.00"
    assert cards["renews"] == "Dec 18"


def test_todays_spend_so_far_counts(con):
    _spend(con, "2026-12-04", 3)

    assert _cards(rh.api_credit(con, today=TODAY))["spent since Nov 18"] == "$3.00"


def test_the_cycle_ignores_the_reports_own_period(con):
    _spend(con, "2026-11-20", 10)
    rh.set_window(dt.date(2026, 12, 1), "month-to-date")

    cards = _cards(rh.api_credit(con, today=TODAY))

    assert cards["spent since Nov 18"] == "$10.00"


def test_yesterdays_spend_is_shown(con):
    _spend(con, "2026-12-02", 4)
    _spend(con, "2026-12-03", 12.5)

    assert _cards(rh.api_credit(con, today=TODAY))["spent yesterday"] == "$12.50"


def test_spend_is_split_by_key(con):
    _spend(con, "2026-12-03", 17.69, account="rig-a")
    _spend(con, "2026-12-03", 5.30, account="validator")

    html = rh.api_credit(con, today=TODAY)

    assert "rig-a $17.69" in html and "validator $5.30" in html


def test_spending_past_the_credit_shows_how_far_over(con):
    _spend(con, "2026-11-25", 230)

    cards = _cards(rh.api_credit(con, today=TODAY))

    assert cards["over the $200 credit"] == "$30.00"
    assert "left of $200" not in cards


def test_at_the_last_weeks_pace_the_credit_runs_out_before_the_renewal(con):
    _spend(con, "2026-11-20", 80)                      # in the cycle, before the last 7 days
    _spend(con, "2026-12-01", 35)
    _spend(con, "2026-12-03", 35)                      # 70 in 7 days: $10 a day, $50 left

    html = rh.api_credit(con, today=TODAY)

    assert "$10.00 a day" in html
    assert "runs out about Dec 9" in html


def test_the_pace_counts_today_so_spend_that_started_today_is_not_nothing(con):
    _spend(con, "2026-12-04", 21)                      # $3 a day over the last 7 days

    html = rh.api_credit(con, today=TODAY)

    assert "$3.00 a day" in html
    assert "Nothing spent" not in html


def test_at_a_slow_pace_the_credit_lasts_to_the_renewal(con):
    _spend(con, "2026-11-20", 100)
    _spend(con, "2026-12-03", 7)                       # $1 a day, 14 days to go, $93 left

    html = rh.api_credit(con, today=TODAY)

    assert "lasts to the renewal" in html
    assert "about $79 left" in html


def test_no_credit_configured_shows_nothing(con, monkeypatch):
    monkeypatch.delenv("TOKOMETER_API_CREDIT_USD")
    _spend(con, "2026-12-03", 20)

    assert rh.api_credit(con, today=TODAY) == ""


def test_a_bad_setting_is_reported_in_the_page(con, monkeypatch):
    monkeypatch.setenv("TOKOMETER_API_CREDIT_RENEWS", "32")

    html = rh.api_credit(con, today=TODAY)

    assert 'class="advisory"' in html and "TOKOMETER_API_CREDIT_RENEWS" in html


def test_the_fleet_report_shows_the_credit(con):
    _spend(con, "2026-12-03", 20)

    page = rh.build_fleet(con, machines_html="")

    assert "left of $200" in page


def test_the_fleet_fetches_back_to_the_cycle_start(con):
    assert fleet.fetch_start(TODAY, start=dt.date(2026, 12, 1)) == dt.date(2026, 11, 18)


def test_without_a_credit_the_fleet_fetches_its_usual_window(con, monkeypatch):
    monkeypatch.delenv("TOKOMETER_API_CREDIT_USD")

    assert fleet.fetch_start(TODAY, start=dt.date(2026, 12, 1)) == dt.date(2026, 11, 26)
