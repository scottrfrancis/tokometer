#!/usr/bin/env python3
"""Remake docs/screenshots/*.png from the synthetic ledger, with headless Chrome.

  dev/screenshots.py [OUT_DIR]      default docs/screenshots

Each picture is one section of the real report, rendered from dev/demo_ledger.py, so
the README shows true output and no real name. Chrome takes two passes per picture: the
first reports how tall the section is, the second captures exactly that much.
Set CHROME to the browser binary when it is not in the usual macOS place.
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dev"))
import demo_ledger  # noqa: E402
import report_html as rh  # noqa: E402

CHROME = os.environ.get("CHROME",
                        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
WIDTH, SCALE = 1280, 1.5
# The element whose bottom edge ends each picture, and the margin kept below it. The
# margin stays under the gap to the next element, so none of that element shows.
CROP = {"sankey": (".chart", 14), "accounts": ("body", 0), "productivity": (".cards", 12),
        "hotspots": (".grid", 14)}


def _page(body: str) -> str:
    return (f'<!doctype html><html><head><meta charset="utf-8"><style>{rh.CSS}</style>'
            f"</head><body>{body}</body></html>")


def pages(con: sqlite3.Connection) -> dict[str, str]:
    """One page per README picture, from the report's own section builders."""
    links, _, _ = rh.productivity_flows(con)
    return {
        "sankey": _page(f'<div class="chart">{rh.sankey_svg(links)}</div>'),
        "accounts": _page(rh.accounts(con)),
        "productivity": _page(rh.build_productivity(con)),
        "hotspots": _page(f'<div class="grid"><div class="chart full">{rh.chart_daily(con)}'
                          f'</div><div class="chart full">{rh.chart_hourly(con)}</div></div>'),
    }


def _chrome(profile: Path, *args: str) -> str:
    out = subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                          f"--user-data-dir={profile}", *args],
                         capture_output=True, text=True, check=True)
    return out.stdout


def shoot(html: str, crop: tuple[str, int], out: Path, work: Path) -> None:
    selector, margin = crop
    measure = ("<script>document.title = Math.ceil(document.querySelector("
               f"'{selector}').getBoundingClientRect().bottom) + {margin};</script>")
    page = work / f"{out.stem}.html"
    page.write_text(html.replace("</body>", measure + "</body>"))
    dom = _chrome(work / "profile", f"--window-size={WIDTH},4000", "--dump-dom",
                  page.as_uri())
    height = int(re.search(r"<title>(\d+)</title>", dom).group(1))
    _chrome(work / "profile", f"--window-size={WIDTH},{height}",
            f"--force-device-scale-factor={SCALE}", f"--screenshot={out}", page.as_uri())


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "screenshots"
    if not Path(CHROME).exists():
        print(f"no Chrome at {CHROME}; set CHROME", file=sys.stderr)
        return 1
    os.environ.pop("TOKOMETER_HARNESSES", None)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        os.environ["TOKOMETER_HOME"] = str(work)
        db = work / "ledger.db"
        rh.set_period(demo_ledger.build(db))
        con = sqlite3.connect(db)
        for name, html in pages(con).items():
            shoot(html, CROP[name], out_dir / f"{name}.png", work)
            print(out_dir / f"{name}.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
