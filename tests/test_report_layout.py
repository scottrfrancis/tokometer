"""Report layout: what a reader sees on the rendered page.

Each table's header sits over its column's figures, the fleet's flags banner is
readable on the dark page, and a vertical bar chart keeps its scale when it has
only a few bars (the first days of a month).
"""

from __future__ import annotations

import re
import sqlite3
from html.parser import HTMLParser

import pytest

import fleet
import report_html as rh
from lib import ledger
from tests.test_fleet import HUB_BUILD, NOW, YDAY, fleet_rows, rec

M = 1_000_000


class _StatsTables(HTMLParser):
    """Each table.stats as its header cells (classes, text) and body rows (cell classes)."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[dict] = []
        self._table: dict | None = None
        self._row: list[list[str]] | None = None
        self._th: list | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = (dict(attrs).get("class") or "").split()
        if tag == "table" and "stats" in classes:
            self._table = {"head": [], "rows": []}
            self.tables.append(self._table)
        elif self._table is None:
            return
        elif tag == "tr":
            self._row = []
        elif tag == "th":
            self._th = [classes, ""]
            self._table["head"].append(self._th)
        elif tag == "td" and self._row is not None:
            self._row.append(classes)

    def handle_data(self, data: str) -> None:
        if self._th is not None:
            self._th[1] += data.strip()

    def handle_endtag(self, tag: str) -> None:
        if self._table is None:
            return
        if tag == "th":
            self._th = None
        elif tag == "tr" and self._row:
            self._table["rows"].append(self._row)
            self._row = None
        elif tag == "table":
            self._table = None


def _misaligned_headers(page: str) -> list[str]:
    """Headers left-aligned over a column whose figures are right-aligned."""
    parser = _StatsTables()
    parser.feed(page)
    assert parser.tables, "the page should have stats tables to check"
    bad = []
    for table in parser.tables:
        for i, (classes, label) in enumerate(table["head"]):
            numeric = any(len(row) > i and "r" in row[i] for row in table["rows"])
            if numeric and "r" not in classes:
                bad.append(label or f"(column {i + 1} of {[h[1] for h in table['head']]})")
    return bad


def _fleet_page(rows: list[dict], expected: list[str]) -> str:
    report = fleet.Report(fleet.load(rows), expected=expected, since=NOW.date().replace(day=1),
                          now=NOW, hub_build=HUB_BUILD, last_seen={})
    return report.html()


def _flags_banner(page: str) -> list[str]:
    m = re.search(r'<div class="advisory flags">(.*?)</div>', page, flags=re.S)
    assert m, "the flags banner should use the page's advisory style"
    return m.group(1).split("<br>")


@pytest.fixture
def morning_page(tmp_tokometer) -> str:
    """The local morning report over two accounts that share a repo."""
    con = sqlite3.connect(str(tmp_tokometer / "ledger.db"))
    for uid, org, cwd in (("u1", "Personal", "/w/alpha"), ("u2", "Client", "/w/beta"),
                          ("u3", "Client", "/w/alpha")):
        con.execute(
            "INSERT INTO usage (uid, ts, harness, provider, model, output_tokens, org,"
            " subscription, cwd, source, confidence)"
            " VALUES (?, ?, 'claude-code', 'anthropic', 'claude-opus-5-5', ?, ?, 'max', ?,"
            " 'test', 'exact')",
            (uid, ledger.iso_utc(), M, org, cwd))
    con.commit()
    rh.set_period(None)
    return rh.build(con)


# ---- tables

def test_fleet_page_headers_sit_over_their_figures():
    page = _fleet_page(fleet_rows(), ["studio", "bladerunner14", "dev", "dev-ai", "hasami"])

    assert _misaligned_headers(page) == []


def test_morning_page_headers_sit_over_their_figures(morning_page):
    assert "Repos &times; accounts" in morning_page, "the fixture should render the repo matrix"

    assert _misaligned_headers(morning_page) == []


# ---- flags banner

def _luminance(hex_colour: str) -> float:
    """WCAG relative luminance of #rrggbb."""
    def channel(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_the_flags_banner_is_readable():
    page = _fleet_page(fleet_rows(), ["studio", "dev", "hasami"])

    assert "dev: build 4d43908, hub runs 0d06d72" in _flags_banner(page)
    rule = re.search(r"\.advisory\{([^}]*)\}", page).group(1)
    bg = re.search(r"background:(#[0-9a-f]{6})", rule).group(1)
    fg = re.search(r"(?<![-\w])color:(#[0-9a-f]{6})", rule).group(1)
    assert _contrast(fg, bg) >= 4.5, f"banner text {fg} on {bg} is below WCAG AA"


def test_machines_with_the_same_flag_share_one_line():
    rows = [rec(host, YDAY, i=M, build="91e2806") for host in ("studio", "dev", "mini")]
    rows.append(rec("hasami", YDAY, i=M))

    page = _fleet_page(rows, ["studio", "dev", "hasami", "mini"])

    assert _flags_banner(page) == ["studio, dev, mini: build 91e2806, hub runs 0d06d72"]


# ---- vertical bar charts

def _viewbox_width(svg: str) -> float:
    return float(re.search(r'viewBox="0 0 ([\d.]+) ', svg).group(1))


def test_the_first_days_of_a_month_are_drawn_at_full_month_scale():
    def days(n: int) -> list[tuple[str, int]]:
        return [(f"12-{d:02d}", 1000 * d) for d in range(1, n + 1)]

    two, month = rh.svg_vbar("daily", days(2)), rh.svg_vbar("daily", days(31))

    assert _viewbox_width(two) >= _viewbox_width(month), \
        "a narrow viewBox scales two bars up to fill the whole card"


def test_day_labels_do_not_overlap_in_a_full_month():
    """Axis text is 9 units tall; a 5-character date needs about 28 units of room."""
    svg = rh.svg_vbar("daily", [(f"06-{d:02d}", 1000 * d) for d in range(1, 31)])
    labels = [(float(x), t) for x, t in re.findall(
        r'<text x="([\d.]+)" y="[\d.]+" text-anchor="middle" class="svg-ax">([^<]+)</text>', svg)]

    for (x1, a), (x2, b) in zip(labels, labels[1:]):
        assert x2 - x1 >= 5.4 * (len(a) + len(b)) / 2, f"{a} and {b} overlap"
    assert labels[0][1] == "06-01" and len(labels) >= 10, "keep enough dates to read the axis"


def test_hour_labels_are_all_drawn():
    svg = rh.svg_vbar("hourly", [(f"{h:02d}", h) for h in range(24)])

    assert svg.count('class="svg-ax"') == 24


# ── Sankey: a column with many repos ──────────────────────────────────────

def _sankey_with_repos(n_repos: int) -> str:
    """One harness and model feeding n repos, the first holding a fifth of the tokens."""
    links = {(0, "claude-code", "opus", "claude-code"): 1_000_000}
    rest = 800_000 / (n_repos - 1)
    for i in range(n_repos):
        repo = "acme-app" if i == 0 else f"repo-{i:02d}"
        val = 200_000 if i == 0 else rest
        links[(1, "opus", repo, "claude-code")] = val
        links[(2, repo, "code", "claude-code")] = val
    return rh.sankey_svg(links)


def test_a_sankey_with_seventy_repos_still_labels_the_largest_repo():
    # The fleet's repo column has ~70 repos; a fixed gap per node left no
    # room for any repo to be tall enough to carry a label.
    svg = _sankey_with_repos(70)
    assert ">acme-app (200.0K)</text>" in svg, "largest repo lost its label"


def test_a_sankey_with_seventy_repos_stays_inside_its_drawing():
    svg = _sankey_with_repos(70)
    height = float(re.search(r'viewBox="0 0 \d+ (\d+)"', svg).group(1))
    bottoms = [float(y) + float(h) for y, h in
               re.findall(r'<rect x="[\d.]+" y="([\d.]+)" width="14" height="([\d.]+)"', svg)]
    assert max(bottoms) <= height, f"a node runs off the bottom: {max(bottoms):.0f} > {height:.0f}"


def test_the_small_repos_fold_into_one_node_that_keeps_their_tokens():
    svg = _sankey_with_repos(70)
    folded = re.search(r">(\d+) more \(", svg)
    assert folded, "no folded node for the long tail"
    n = int(folded.group(1))
    # each small repo holds 800K/69 tokens; the folded node holds all of them
    assert f">{n} more ({rh.human(n * 800_000 / 69)})</text>" in svg
