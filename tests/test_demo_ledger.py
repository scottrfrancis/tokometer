"""dev/demo_ledger.py and dev/screenshots.py: README pictures from made-up data.

The README shows the report. Screenshots of a real report carry real client, repo and
account names, and boxes drawn over them leave the edges readable. A synthetic ledger
that fills every section the README shows removes the need to redact anything.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import report_html as rh

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "dev"))
import demo_ledger  # noqa: E402
import screenshots  # noqa: E402


@pytest.fixture
def demo(tmp_path, monkeypatch) -> sqlite3.Connection:
    monkeypatch.setenv("TOKOMETER_HOME", str(tmp_path))
    monkeypatch.delenv("TOKOMETER_HARNESSES", raising=False)
    db = tmp_path / "ledger.db"
    rh.set_period(demo_ledger.build(db))
    yield sqlite3.connect(db)
    rh.set_period(None)


def _cards(html: str) -> dict[str, str]:
    return {lbl: num for num, lbl in re.findall(
        r'<div class="num">([^<]*)</div><div class="lbl">([^<]*)</div>', html)}


def test_the_productivity_cards_all_have_numbers(demo):
    cards = _cards(rh.build_productivity(demo))

    for label in ("code LOC touched (MTD)", "docs LOC", "test LOC", "PRs merged"):
        assert cards.get(label, "0") != "0", f"{label} is empty: {cards}"


def test_commits_are_credited_to_harnesses(demo):
    """The credited-harness table needs commits inside the 30-minute window."""
    assert "no commits in window" not in rh.build_productivity(demo)


def test_the_charts_have_data_on_most_days_and_working_hours(demo):
    daily, hourly = rh.chart_daily(demo), rh.chart_hourly(demo)

    assert daily.count("<rect") >= 15, "a month of activity, not a handful of days"
    assert "no data" not in hourly


def test_the_repo_matrix_shows_a_repo_under_two_accounts(demo):
    page = rh.accounts(demo)
    matrix = page.split("Repos &times; accounts", 1)[1]
    head = re.search(r"<thead>(.*?)</thead>", matrix, flags=re.S).group(1)

    for org in ("Personal", "Employer", "Client"):
        assert f">{org}</th>" in head, f"{org} should be a matrix column"
    assert '<span class="b-est">multi</span>' in matrix, "the IP-isolation check needs a repo to flag"


def test_the_pages_pass_the_leak_check(demo, tmp_path, monkeypatch):
    """Logins are reserved example addresses, and no name matches an empty list's checks."""
    monkeypatch.setenv("FIELD_KIT_SCRUBLIST", str(tmp_path / "none"))
    pages = screenshots.pages(demo)
    files = []
    for name, html in pages.items():
        f = tmp_path / f"{name}.html"
        f.write_text(html)
        files.append(str(f))

    out = subprocess.run([sys.executable, str(ROOT / "dev" / "leak_check.py"), "--files", *files],
                         capture_output=True, text=True)

    assert set(pages) == {"sankey", "accounts", "productivity", "hotspots"}
    assert out.returncode == 0, out.stdout
