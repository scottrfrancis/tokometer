#!/usr/bin/env python3
"""Fancy HTML morning report.

Sections, top to bottom:
  1. Claude limits         -- rolling 5h/daily/weekly (+Opus weekly) usage per account.
  2. Headline stats        -- totals + per-harness table. Account-aware harnesses
                              (claude-code) split per account ("· Employer" etc).
                              "value" prices Claude tokens at API list prices
                              (lib/pricing.py), with a per-model table under it.
  3. Graphs (inline SVG)   -- tokens by harness, daily totals, hour-of-day
                              (day-part), and top models.
  4. Productivity (Sankey) -- output tokens harness -> model -> repo -> code/docs/tests.
  5. Accounts              -- usage and value by account / subscription (friendly org label),
                              plus a repo x account matrix flagging multi-account repos.

Self-contained: inline CSS + inline SVG, no CDN/JS, works offline. Writes
$TOKOMETER_HOME/reports/morning-YYYY-MM-DD.html and prints the path.
"""
import os
import sys
import json
import math
import sqlite3
import datetime as dt
import html as htmllib

from lib import pricing
from lib.projects import Projects, harness_projects

TOKOMETER_HOME = os.path.expanduser(os.environ.get("TOKOMETER_HOME", "~/.tokometer"))
DB_PATH = os.path.join(TOKOMETER_HOME, "ledger.db")
REPORT_DIR = os.path.join(TOKOMETER_HOME, "reports")
CURSOR_FETCH_STATE = os.path.join(TOKOMETER_HOME, "state", "cursor_fetch.json")
PRICE_STATE = os.path.join(TOKOMETER_HOME, "state", "price_check.json")
PRICE_STALE_DAYS = 35   # price_check.py runs every 30 days; allow a few days' slack

COLORS = {"droid": "#8b7cff", "cursor": "#22b8cf", "copilot": "#ff922b",
          "opencode": "#20c997", "factory": "#8b7cff", "github": "#ff922b",
          "local": "#20c997", "claude-code": "#5c7cfa"}
GREY = "#8a90a6"
# stable fallback palette for composite labels (e.g. "claude-code · Employer")
PALETTE = ["#5c7cfa", "#22b8cf", "#20c997", "#ff922b", "#f06595", "#cc5de8",
           "#fcc419", "#94d82d", "#ff6b6b", "#4dabf7"]

# A "display harness": account-aware harnesses (claude-code) are split per org so
# each account pair reads as its own first-level harness across the whole report.
HKEY = ("(CASE WHEN org IS NOT NULL AND TRIM(COALESCE(org,'')) <> '' "
        "THEN harness || ' · ' || org ELSE harness END)")


def enabled_harnesses():
    """Set of harness names to surface, from TOKOMETER_HARNESSES; None = all enabled."""
    v = os.environ.get("TOKOMETER_HARNESSES")
    return set(v.split()) if v and v.strip() else None
# Reporting period. When PERIOD_START is None the report covers the current
# month-to-date; set_period('YYYY-MM') scopes it to a specific completed month.
PERIOD_START = None   # 'YYYY-MM-DD' inclusive
PERIOD_END = None     # 'YYYY-MM-DD' exclusive
IS_MONTH = False
PERIOD_LABEL = "month-to-date"


def set_period(month=None):
    """month='YYYY-MM' scopes to that calendar month; None = current MTD."""
    global PERIOD_START, PERIOD_END, IS_MONTH, PERIOD_LABEL
    if not month:
        PERIOD_START = PERIOD_END = None
        IS_MONTH = False
        PERIOD_LABEL = "month-to-date"
        return
    y, m = (int(x) for x in month.split("-"))
    PERIOD_START = f"{y:04d}-{m:02d}-01"
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    PERIOD_END = f"{ny:04d}-{nm:02d}-01"
    IS_MONTH = True
    PERIOD_LABEL = dt.date(y, m, 1).strftime("%B %Y")


def set_window(start, label):
    """Open-ended period from `start` (a date) on, e.g. the fleet report's month
    to date, or 'since <start date>' in the month the fleet count began."""
    global PERIOD_START, PERIOD_END, IS_MONTH, PERIOD_LABEL
    PERIOD_START, PERIOD_END = start.isoformat(), None
    IS_MONTH = False
    PERIOD_LABEL = label


def pred(col="ts"):
    """SQL predicate (no WHERE) restricting `col` to the active period."""
    if PERIOD_START is None:
        return f"date({col},'localtime') >= date('now','localtime','start of month')"
    if PERIOD_END is None:
        return f"date({col},'localtime') >= '{PERIOD_START}'"
    return (f"date({col},'localtime') >= '{PERIOD_START}' "
            f"AND date({col},'localtime') < '{PERIOD_END}'")


def where(col="ts"):
    return "WHERE " + pred(col)


def color(name):
    if name in COLORS:
        return COLORS[name]
    if name and " · " in name:   # composite "harness · org" -> stable distinct color
        h = 0
        for ch in name:
            h = (h * 31 + ord(ch)) & 0xFFFFFFFF
        return PALETTE[h % len(PALETTE)]
    return GREY


def human(n):
    n = n or 0
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return f"{n/div:.1f}{unit}"
    return str(int(n))


def cache_hit_pct(cache_read, input_tok, cache_write):
    """cache_read / (input + cache_read + cache_write), or "—" if all zero.

    Cache reads can dominate the input-side token count (97%+ on a real
    account) and are the biggest driver of actual cost, so this ratio -- not
    the raw cache_read number alone -- is what makes that visible.
    """
    denom = (input_tok or 0) + (cache_read or 0) + (cache_write or 0)
    if not denom:
        return "—"
    return f"{(cache_read or 0) / denom:.0%}"


def q(con, sql, p=()):
    pricing.register(con)   # cheap, and keeps every query able to use SUM_VALUE
    return con.execute(sql, p).fetchall()


def money(v):
    """Dollars, or a dash when nothing in the group has a list price."""
    return "—" if v is None else f"${v:,.2f}"


# ------------------------------------------------------------------------ advisory
LOGIN_CMD = "python3 ~/.tokometer/collectors/cursor_fetch.py --login"


def claude_limits(con):
    """Rolling-window Claude usage per account (5-hour / daily / weekly + Opus weekly).

    Anthropic does not publish fixed token thresholds for these windows and Claude
    Code doesn't persist live limit consumption locally, so this shows YOUR usage in
    each window (messages + tokens) computed from the ledger -- a burn-rate gauge, not
    a literal % of limit. Set TOKOMETER_CLAUDE_LIMIT_{5H,24H,7D,OPUS7D} (token counts)
    to render a % bar against your own observed thresholds.
    """
    en = enabled_harnesses()
    if en is not None and "claude_code" not in en:
        return ""
    now = dt.datetime.now(dt.timezone.utc)

    def cutoff(**kw):
        return (now - dt.timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%SZ")

    WINDOWS = [("5-hour", cutoff(hours=5), "5H", False),
               ("daily (24h)", cutoff(days=1), "24H", False),
               ("weekly (7d)", cutoff(days=7), "7D", False),
               ("Opus weekly", cutoff(days=7), "OPUS7D", True)]
    # accounts present in claude-code usage (current month or recent)
    accts = [r[0] for r in q(con, """
        SELECT COALESCE(NULLIF(org,''),'(unattributed)') org
        FROM usage WHERE harness='claude-code'
        GROUP BY org ORDER BY SUM(total_tokens) DESC""")]
    if not accts:
        return ""

    def cell(acct, since, opus):
        opus_f = "AND model LIKE '%opus%'" if opus else ""
        r = q(con, f"""SELECT COUNT(*), COALESCE(SUM(total_tokens),0)
                       FROM usage WHERE harness='claude-code'
                         AND COALESCE(NULLIF(org,''),'(unattributed)')=? AND ts>=? {opus_f}""",
              (acct, since))[0]
        return r[0], r[1]

    head = "".join(f'<th class="r">{w[0]}</th>' for w in WINDOWS)
    trs = []
    for acct in accts:
        tds = []
        for _, since, key, opus in WINDOWS:
            msgs, tok = cell(acct, since, opus)
            thr = os.environ.get(f"TOKOMETER_CLAUDE_LIMIT_{key}")
            extra = ""
            if thr:
                try:
                    pct = tok / float(thr)
                    dgr = "bar-red" if pct >= 1 else ("bar-amber" if pct >= 0.85 else "bar-green")
                    extra = (f'<div class="track" style="margin-top:3px"><div class="fill {dgr}" '
                             f'style="width:{min(100, pct*100):.0f}%"></div></div>'
                             f'<span class="cap-pct">{pct:.0%}</span>')
                except ValueError:
                    pass
            celltxt = "·" if not msgs else f"{msgs} msg · {human(tok)}"
            tds.append(f'<td class="r">{celltxt}{extra}</td>')
        trs.append(f"<tr><td>{acct}</td>{''.join(tds)}</tr>")
    note = ("Your usage per rolling window (not a published limit — Anthropic's thresholds "
            "are dynamic). Set <code>TOKOMETER_CLAUDE_LIMIT_5H/24H/7D/OPUS7D</code> to gauge "
            "against your own observed caps.")
    return f"""
      <h2 style="font-size:15px;margin:18px 0 8px">Claude limits &middot; rolling windows
        <span class="sub" style="font-weight:400">(per account; messages &middot; tokens)</span></h2>
      <table class="stats">
        <thead><tr><th>account (org)</th>{head}</tr></thead>
        <tbody>{''.join(trs)}</tbody>
      </table>
      <p class="sub" style="margin:6px 2px 0">{note}</p>"""


def advisory_html(con):
    en = enabled_harnesses()
    if en is not None and "cursor" not in en:
        return ""   # cursor disabled on this machine; no Cursor advisory
    try:
        with open(CURSOR_FETCH_STATE) as f:
            st = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        st = {"ok": False, "error": "auto-fetch has never run"}
    if st.get("ok"):
        return ""

    asof = q(con, f"SELECT MAX(date(ts,'localtime')) FROM usage WHERE harness='cursor' "
                  f"AND {pred('ts')}")[0][0]
    asof_txt = (f"Showing last-good Cursor data through <b>{asof}</b> (usage only grows within a "
                f"month, so the most recent successful pull stays valid)."
                if asof else "No Cursor data yet this month.")
    return (f'<div class="advisory">'
            f'<strong>Cursor auto-fetch failed</strong> &mdash; {st.get("error","?")[:120]}<br>'
            f'{asof_txt} To refresh, log in again (one-time, opens a browser):'
            f'<pre class="cmd">{LOGIN_CMD}</pre></div>')


def price_advisory(today=None):
    """What the monthly price check (price_check.py) found, or "" when all is well."""
    today = today or dt.date.today()
    try:
        with open(PRICE_STATE) as f:
            st = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return ('<div class="advisory"><strong>List prices have never been checked.</strong> '
                'daily.sh runs the check; to run it now:'
                '<pre class="cmd">python3 ~/.tokometer/price_check.py --force</pre></div>')
    last = st.get("checked_at")
    age = (today - dt.date.fromisoformat(last)).days if last else None
    items = [f"<li><code>{d['id']}</code> {d['field']}: ${d['ours']:,.2f} in the table, "
             f"${d['theirs']:,.2f} on OpenRouter</li>" for d in st.get("drift", [])]
    items += [f"<li>new: <code>{mid}</code> (priced as its family's current model until added)</li>"
              for mid in st.get("new_claude", [])]
    parts = []
    if items:
        parts.append(f"<strong>API prices moved since <code>lib/pricing.py</code> was written</strong> "
                     f"(checked {last}). The value column uses the table, so update it:"
                     f"<ul>{''.join(items)}</ul>")
    if age is None or age > PRICE_STALE_DAYS:
        why = (f"failing: {st.get('error', '?')}" if not st.get("ok")
               else "not run by daily.sh")
        parts.append(f"<strong>Price check overdue</strong>, last good check "
                     f"{last or 'never'} ({why}).")
    return f'<div class="advisory">{"<br>".join(parts)}</div>' if parts else ""


# ------------------------------------------------------------------- headline stats
# ------------------------------------------------------------------------ API credit
# Calls billed to an Anthropic API key cost real money, drawn from a monthly credit.
API_SPEND = "provider = 'anthropic' AND subscription = 'api'"
PACE_DAYS = 7


def _renewal(year: int, month: int, day: int) -> dt.date:
    """The renewal date in a month: `day`, or the month's last day if it is shorter."""
    last = (dt.date(year + month // 12, month % 12 + 1, 1) - dt.timedelta(days=1)).day
    return dt.date(year, month, min(day, last))


def credit_cycle(today: dt.date, renew_day: int) -> tuple[dt.date, dt.date]:
    """(the cycle's first day, the day it renews) for the cycle that holds today."""
    start = _renewal(today.year, today.month, renew_day)
    if start > today:
        y, m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
        start = _renewal(y, m, renew_day)
    y, m = (start.year, start.month + 1) if start.month < 12 else (start.year + 1, 1)
    return start, _renewal(y, m, renew_day)


def api_credit_config() -> tuple[float, int] | None:
    """(monthly credit in dollars, renewal day) from the environment, or None if unset.

    Raises ValueError naming the setting when a value is not usable."""
    raw = os.environ.get("TOKOMETER_API_CREDIT_USD", "").strip()
    if not raw:
        return None
    try:
        credit = float(raw)
    except ValueError:
        raise ValueError(f"TOKOMETER_API_CREDIT_USD={raw!r} is not a dollar amount") from None
    day_raw = os.environ.get("TOKOMETER_API_CREDIT_RENEWS", "1").strip()
    if not day_raw.isdigit() or not 1 <= int(day_raw) <= 31:
        raise ValueError(f"TOKOMETER_API_CREDIT_RENEWS={day_raw!r} is not a day of the month (1-31)")
    return credit, int(day_raw)


def _api_spend(con, first: dt.date, before: dt.date) -> float:
    (v,) = q(con, f"""SELECT COALESCE(SUM(cost_usd), 0) FROM usage WHERE {API_SPEND}
        AND date(ts,'localtime') >= ? AND date(ts,'localtime') < ?""",
             (first.isoformat(), before.isoformat()))[0]
    return v


def api_credit(con, today: dt.date | None = None) -> str:
    """API spend in this credit cycle against the credit, with the pace to the renewal."""
    try:
        cfg = api_credit_config()
    except ValueError as e:
        return f'<div class="advisory">{htmllib.escape(str(e))}; the API credit is not shown.</div>'
    if cfg is None:
        return ""
    credit, day = cfg
    today = today or dt.date.today()
    start, renews = credit_cycle(today, day)
    tomorrow = today + dt.timedelta(days=1)
    spent = _api_spend(con, start, tomorrow)
    yesterday = _api_spend(con, today - dt.timedelta(days=1), today)
    # the last PACE_DAYS days, today so far included
    pace = _api_spend(con, tomorrow - dt.timedelta(days=PACE_DAYS), tomorrow) / PACE_DAYS
    left = credit - spent
    credit_txt = f"${credit:,.0f}" if credit == int(credit) else f"${credit:,.2f}"
    balance = (f'<div class="card"><div class="num">${left:,.2f}</div>'
               f'<div class="lbl">left of {credit_txt}</div></div>' if left >= 0 else
               f'<div class="card" style="border-color:#ffa94d"><div class="num">${-left:,.2f}</div>'
               f'<div class="lbl">over the {credit_txt} credit</div></div>')
    keys = q(con, f"""SELECT COALESCE(NULLIF(account,''), harness), SUM(cost_usd) FROM usage
        WHERE {API_SPEND} AND date(ts,'localtime') >= ? AND date(ts,'localtime') < ?
        GROUP BY 1 HAVING SUM(cost_usd) > 0 ORDER BY 2 DESC""",
             (start.isoformat(), tomorrow.isoformat()))
    notes = []
    if keys:
        notes.append("By key: " + " &middot; ".join(
            f"{htmllib.escape(k)} ${v:,.2f}" for k, v in keys) + ".")
    days_left = (renews - today).days
    if pace <= 0:
        notes.append(f"Nothing spent in the last {PACE_DAYS} days.")
    elif left > 0:
        lead = f"Last {PACE_DAYS} days: ${pace:,.2f} a day. At that pace the credit "
        if pace * days_left > left:
            runout = today + dt.timedelta(days=int(left // pace))
            notes.append(lead + f"runs out about {runout:%b %-d}.")
        else:
            notes.append(lead + f"lasts to the renewal, with about ${left - pace * days_left:,.0f} left.")
    note = f'<p class="note" style="margin:-8px 2px 18px">{" ".join(notes)}</p>' if notes else ""
    return f"""
      <h2 style="font-size:15px;margin:18px 0 8px">Anthropic API credit</h2>
      <div class="cards">
        <div class="card"><div class="num">${spent:,.2f}</div><div class="lbl">spent since {start:%b %-d}</div></div>
        {balance}
        <div class="card"><div class="num">${yesterday:,.2f}</div><div class="lbl">spent yesterday</div></div>
        <div class="card"><div class="num">{renews:%b %-d}</div><div class="lbl">renews</div></div>
      </div>{note}"""


def headline(con):
    rows = q(con, f"""
        SELECT {HKEY} hk, MAX(confidence) conf,
               SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens),
               SUM(cache_write_tokens), SUM(total_tokens), SUM(cost_usd),
               SUM(credits), COUNT(*), {pricing.SUM_VALUE}
        FROM usage {where()} GROUP BY hk ORDER BY SUM(total_tokens) DESC""")
    tot_tok = sum(r[6] for r in rows)
    tot_cost = sum(r[7] or 0 for r in rows)
    tot_rec = sum(r[9] for r in rows)
    tot_input = sum(r[2] or 0 for r in rows)
    tot_cache_read = sum(r[4] or 0 for r in rows)
    tot_cache_write = sum(r[5] or 0 for r in rows)
    values = [r[10] for r in rows if r[10] is not None]
    tot_value = sum(values) if values else None
    overall_hit = cache_hit_pct(tot_cache_read, tot_input, tot_cache_write)

    cards = f"""
      <div class="cards">
        <div class="card"><div class="num">{human(tot_tok)}</div><div class="lbl">total tokens (MTD)</div></div>
        <div class="card"><div class="num">${tot_cost:,.2f}</div><div class="lbl">spend (MTD)</div></div>
        <div class="card"><div class="num">{money(tot_value)}</div><div class="lbl">list value (MTD)</div></div>
        <div class="card"><div class="num">{tot_rec}</div><div class="lbl">records</div></div>
        <div class="card"><div class="num">{overall_hit}</div><div class="lbl">cache hit % (MTD)</div></div>
      </div>"""

    trs = []
    for h, conf, i, o, c, cw, t, cost, cr, n, val in rows:
        dot = f'<span class="dot" style="background:{color(h)}"></span>'
        badge = "ok" if conf == "exact" else "est"
        hit = cache_hit_pct(c, i, cw)
        trs.append(f"""<tr>
          <td>{dot}{h}</td><td class="b-{badge}">{conf}</td>
          <td class="r">{human(i)}</td><td class="r">{human(o)}</td>
          <td class="r">{human(c)}</td><td class="r">{hit}</td><td class="r">{human(t)}</td>
          <td class="r">${(cost or 0):,.2f}</td><td class="r">{money(val)}</td>
          <td class="r">{human(cr)}</td><td class="r">{n}</td></tr>""")
    table = f"""
      <table class="stats">
        <thead><tr><th>harness</th><th>conf</th><th class="r">in</th><th class="r">out</th>
          <th class="r">cache</th><th class="r">hit%</th><th class="r">total</th><th class="r">cost</th>
          <th class="r">value</th><th class="r">credits</th><th class="r">recs</th></tr></thead>
        <tbody>{''.join(trs)}</tbody>
      </table>
      <p class="note" style="margin:-14px 2px 18px">{VALUE_NOTE}</p>"""
    return cards + table


VALUE_NOTE = ("<b>value</b> = what the same tokens would cost on an API, to compare against a "
              "plan's flat fee or a server's running cost. Claude at Anthropic list prices "
              "(cache writes at the midpoint of the 5-minute and 1-hour rates); self-hosted "
              "open-weight models at the median OpenRouter provider for the same weights. "
              "Approximate. Models with no price show &mdash;.")


def accounts(con):
    """Usage by account/subscription, grouped by friendly org label."""
    rows = q(con, f"""
        SELECT COALESCE(NULLIF(org,''),'(unattributed)') org,
               COALESCE(NULLIF(account,''),'-') account,
               COALESCE(NULLIF(subscription,''),'-') sub,
               SUM(total_tokens), SUM(cost_usd), COUNT(*), {pricing.SUM_VALUE}
        FROM usage {where()}
          AND (org IS NOT NULL OR account IS NOT NULL
               OR subscription IS NOT NULL OR harness='claude-code')
        GROUP BY org, account, sub ORDER BY 4 DESC""")
    if not rows:
        return ""
    trs = []
    for org, acct, sub, t, cost, n, val in rows:
        trs.append(f"""<tr>
          <td>{org}</td><td>{acct}</td><td>{sub}</td>
          <td class="r">{human(t)}</td><td class="r">${(cost or 0):,.2f}</td>
          <td class="r">{money(val)}</td><td class="r">{n}</td></tr>""")
    return f"""
      <h2 style="font-size:15px;margin:18px 0 8px">Accounts</h2>
      <table class="stats">
        <thead><tr><th>account (org)</th><th>login</th><th>plan</th>
          <th class="r">total</th><th class="r">cost</th><th class="r">value</th>
          <th class="r">recs</th></tr></thead>
        <tbody>{''.join(trs)}</tbody>
      </table>{repo_accounts(con)}"""


def repo_accounts(con):
    """Repo x account matrix; flags repos lit up under more than one account."""
    rows = q(con, f"""
        SELECT cwd, COALESCE(NULLIF(org,''),'(unattributed)') org, SUM(total_tokens)
        FROM usage {where()} AND harness='claude-code'
        GROUP BY cwd, org""")
    if not rows:
        return ""
    projects = Projects.from_ledger(con)
    orgs, by_repo = [], {}
    for cwd, org, tot in rows:
        repo = projects.of(cwd) or "(no cwd)"
        if org not in orgs:
            orgs.append(org)
        cell = by_repo.setdefault(repo, {})
        cell[org] = cell.get(org, 0) + (tot or 0)
    orgs.sort(key=lambda o: (o == "(unattributed)", o))
    head = "".join(f'<th class="r">{o}</th>' for o in orgs)
    trs = []
    for repo in sorted(by_repo, key=lambda r: -sum(by_repo[r].values())):
        cells = by_repo[repo]
        n_acct = sum(1 for o in cells if o != "(unattributed)")
        flag = '<span class="b-est">multi</span>' if n_acct > 1 else ""
        tds = "".join(
            f'<td class="r">{human(cells[o]) if cells.get(o) else "·"}</td>' for o in orgs)
        trs.append(f"<tr><td>{repo}</td>{tds}<td class='r'>{flag}</td></tr>")
    return f"""
      <h2 style="font-size:15px;margin:18px 0 8px">Repos &times; accounts
        <span class="sub" style="font-weight:400">(IP-isolation check; "multi" = touched by &gt;1 account)</span></h2>
      <table class="stats">
        <thead><tr><th>repo</th>{head}<th class="r"></th></tr></thead>
        <tbody>{''.join(trs)}</tbody>
      </table>"""


# ----------------------------------------------------------------------- SVG charts
def svg_hbar(title, data, note=""):
    """data: list of (label, value, color). Returns inner chart content."""
    if not data:
        return f'<h3>{title}</h3><p class="empty">no data</p>'
    peak = max(v for _, v, _ in data) or 1
    row_h, lab_w, bar_w, pad = 30, 150, 360, 8
    h = pad * 2 + row_h * len(data)
    W = lab_w + bar_w + 90
    parts = [f'<svg viewBox="0 0 {W} {h}" width="100%" preserveAspectRatio="xMinYMin meet">']
    for idx, (label, val, col) in enumerate(data):
        y = pad + idx * row_h
        bw = max(2, bar_w * val / peak)
        parts.append(f'<text x="{lab_w-8}" y="{y+row_h/2+4}" text-anchor="end" class="svg-lab">{label}</text>')
        parts.append(f'<rect x="{lab_w}" y="{y+5}" width="{bw:.1f}" height="{row_h-12}" rx="3" fill="{col}"/>')
        parts.append(f'<text x="{lab_w+bw+6}" y="{y+row_h/2+4}" class="svg-val">{human(val)}</text>')
    parts.append("</svg>")
    n = f'<p class="note">{note}</p>' if note else ""
    return f'<h3>{title}</h3>{"".join(parts)}{n}'


VBAR_MIN_WIDTH = 660   # a month of days or 24 hours fits; fewer bars leave space at the right


def svg_vbar(title, data, note="", highlight_peak=True):
    """data: list of (label, value, color?). Returns inner chart content."""
    if not data:
        return f'<h3>{title}</h3><p class="empty">no data</p>'
    vals = [v for _, v, *_ in data]
    peak = max(vals) or 1
    n = len(data)
    plot_h, top, bot, gap = 150, 14, 38, 6
    bw = max(8, min(48, int(640 / n) - gap))
    # Never narrower than a full chart, so a few bars keep the scale of many.
    W = max(n * (bw + gap) + 30, VBAR_MIN_WIDTH)
    H = plot_h + top + bot
    # Axis text is 9 units tall, about 5.4 wide a character. Label every k-th bar,
    # k the fewest bars whose width fits the longest label.
    label_w = 5.4 * max(len(str(item[0])) for item in data) + 4
    every = max(1, math.ceil(label_w / (bw + gap)))
    parts = [f'<svg viewBox="0 0 {W} {H}" width="100%" preserveAspectRatio="xMinYMin meet">']
    for idx, item in enumerate(data):
        label, val = item[0], item[1]
        col = item[2] if len(item) > 2 else "#5b8def"
        if highlight_peak and val == peak:
            col = "#ffd43b"
        x = 20 + idx * (bw + gap)
        bh = max(1, plot_h * val / peak)
        y = top + (plot_h - bh)
        parts.append(f'<rect x="{x}" y="{y:.1f}" width="{bw}" height="{bh:.1f}" rx="2" fill="{col}"/>')
        if idx % every == 0:
            parts.append(f'<text x="{x+bw/2}" y="{H-bot+14}" text-anchor="middle" class="svg-ax">{label}</text>')
        if val and (val == peak or n <= 16):
            parts.append(f'<text x="{x+bw/2}" y="{y-3:.1f}" text-anchor="middle" class="svg-tip">{human(val)}</text>')
    parts.append("</svg>")
    nt = f'<p class="note">{note}</p>' if note else ""
    return f'<h3>{title}</h3>{"".join(parts)}{nt}'


def chart_by_harness(con):
    rows = q(con, f"SELECT {HKEY} hk, SUM(total_tokens) FROM usage {where()} "
                  "GROUP BY hk ORDER BY 2 DESC")
    data = [(h, v, color(h)) for h, v in rows]
    return svg_hbar("Tokens by harness (MTD)", data)


def chart_daily(con):
    rows = q(con, f"SELECT date(ts,'localtime') d, SUM(total_tokens) FROM usage {where()} "
                  "GROUP BY d ORDER BY d")
    data = [(d[5:], v, "#5b8def") for d, v in rows]   # MM-DD label
    return svg_vbar("Daily total tokens (MTD)", data, note="peak day highlighted")


def chart_hourly(con):
    rows = q(con, f"SELECT CAST(strftime('%H',ts,'localtime') AS INT) hr, SUM(total_tokens) "
                  f"FROM usage {where()} GROUP BY hr")
    by_hr = {h: 0 for h in range(24)}
    for hr, v in rows:
        by_hr[hr] = v
    data = [(f"{h:02d}", by_hr[h], "#9775fa") for h in range(24)]
    return svg_vbar("Usage by hour of day (day-part, local time)", data,
                    note="Droid attributes a whole session to its last-activity hour; "
                         "Cursor/OpenCode/Copilot are per-event. Peak hour highlighted.")


def _model_label(model, provider, width=26):
    """Chart label for a model. Self-hosted servers serve the same model names
    under different providers (dev-ai, omlx, llama.cpp, ...), so the provider
    is shown, and kept when the name is shortened. Anthropic is left off:
    claude-* names already say it."""
    if not provider or provider == "anthropic":
        return model[:width]
    suffix = f" ({provider})"
    room = width - len(suffix)
    if len(model) > room:
        model = model[:max(room - 1, 1)] + "…"
    return model + suffix


def chart_models(con):
    rows = q(con, f"""SELECT {HKEY} hk, COALESCE(NULLIF(provider,''),'') p,
                      COALESCE(NULLIF(model,''),'(unspecified)') m,
                      SUM(total_tokens) t FROM usage {where()}
                      GROUP BY hk, p, m ORDER BY t DESC LIMIT 8""")
    data = [(_model_label(m, p), t, color(h)) for h, p, m, t in rows]
    return svg_hbar("Top models by tokens (MTD)", data)


def models_table(con, limit=12):
    """List-price value per model and display harness, largest value first."""
    rows = q(con, f"""SELECT {HKEY} hk, COALESCE(NULLIF(provider,''),'') p,
                      COALESCE(NULLIF(model,''),'(unspecified)') m,
                      SUM(output_tokens) + SUM(reasoning_tokens), SUM(total_tokens),
                      {pricing.SUM_VALUE} v
                      FROM usage {where()}
                      GROUP BY hk, p, m ORDER BY v IS NULL, v DESC, 5 DESC LIMIT ?""",
             (limit,))
    if not rows:
        return ""
    tot_value = sum(r[5] for r in rows if r[5] is not None) or None
    trs = []
    for h, p, m, out, t, val in rows:
        dot = f'<span class="dot" style="background:{color(h)}"></span>'
        share = f"{val / tot_value:.0%}" if val is not None and tot_value else "—"
        trs.append(f"""<tr>
          <td>{_model_label(m, p, width=40)}</td><td>{dot}{h}</td>
          <td class="r">{human(out)}</td><td class="r">{human(t)}</td>
          <td class="r">{money(val)}</td><td class="r">{share}</td></tr>""")
    return f"""
      <h2 style="font-size:15px;margin:4px 0 8px">Value by model
        <span class="sub" style="font-weight:400">(API list price, MTD)</span></h2>
      <table class="stats">
        <thead><tr><th>model</th><th>harness</th><th class="r">out</th><th class="r">total</th>
          <th class="r">value</th><th class="r">share</th></tr></thead>
        <tbody>{''.join(trs)}</tbody>
      </table>"""


# ----------------------------------------------------- productivity Sankey
ATTR_WINDOW_S = 30 * 60   # 30-minute time+cwd attribution window
CAT_COLOR = {"code": "#37b24d", "docs": "#4dabf7", "tests": "#f59f00",
             "overhead": "#5c6470", "unattributed": "#3a3f4b"}


def short_model(m):
    if not m:
        return "(unspecified)"
    return m.split("/")[-1][:22]


def period_commits(con, projects):
    """This period's commits under their project, each once: a commit recorded
    from two checkouts of one repo (a worktree, a second clone) is one commit."""
    rows = q(con, f"""SELECT repo, repo_path, sha, ts, code_add, code_del, docs_add, docs_del,
                             test_add, test_del
                      FROM commit_metric WHERE {pred('ts')} ORDER BY rowid""")
    seen, out = set(), []
    for repo, path, sha, ts, *lines in rows:
        if sha in seen:
            continue
        seen.add(sha)
        c = dict(zip(("code_add", "code_del", "docs_add", "docs_del", "test_add", "test_del"),
                     (n or 0 for n in lines)))
        out.append({"project": projects.of_commit(repo, path), "ts": ts, **c})
    return out


def productivity_flows(con):
    """Return (links, node_labels, totals) for the output-token Sankey + summary.

    links: dict[(layer,src,dst,harness)] = output_tokens, conserved across 4 layers
    Layers: 0 harness, 1 model, 2 repo, 3 output-category.
    """
    # repo -> LOC by class (MTD) decides the repo->category split
    projects = Projects.from_ledger(con)
    loc = {}
    for c in period_commits(con, projects):
        mix = loc.setdefault(c["project"], {"code": 0, "docs": 0, "tests": 0})
        mix["code"] += c["code_add"] + c["code_del"]
        mix["docs"] += c["docs_add"] + c["docs_del"]
        mix["tests"] += c["test_add"] + c["test_del"]

    # Cursor's usage CSV is repo-blind; infer its repo from the local AI-code
    # tracking DB. cw[hour][repo] = activity hits; cwd_day is the same-day fallback
    # for Cursor hours that have token usage but no recorded AI-code activity.
    cw, cw_day = {}, {}
    for hour, repo, hits in q(con, """SELECT hour, repo, hits FROM cursor_repo_hour"""):
        cw.setdefault(hour, {})[repo] = hits
        day = cw_day.setdefault(hour[:10], {})
        day[repo] = day.get(repo, 0) + hits

    rows = q(con, f"""SELECT {HKEY} hk, harness, model, cwd, SUM(output_tokens)
                      FROM usage {where()} AND harness != 'cursor'
                      GROUP BY hk, harness, model, cwd""")
    owners = harness_projects()
    cur_rows = q(con, f"""SELECT strftime('%Y-%m-%dT%H', ts, 'localtime') hr,
                                 model, SUM(output_tokens)
                          FROM usage WHERE harness = 'cursor' AND {pred('ts')}
                          GROUP BY hr, model""")
    links = {}
    cat_tokens = {"code": 0, "docs": 0, "tests": 0, "overhead": 0, "unattributed": 0}

    def add(layer, src, dst, h, v):
        links[(layer, src, dst, h)] = links.get((layer, src, dst, h), 0) + v

    def route_category(m, repo, h, val):
        """Layer 2->3: split a model->repo flow into code/docs/tests by LOC mix."""
        add(1, m, repo, h, val)
        mix = loc.get(repo)
        tot = (mix["code"] + mix["docs"] + mix["tests"]) if mix else 0
        if not tot:
            add(2, repo, "overhead", h, val)
            cat_tokens["overhead"] += val
            return
        for cat in ("code", "docs", "tests"):
            share = val * mix[cat] / tot
            if share > 0:
                add(2, repo, cat, h, share)
                cat_tokens[cat] += share

    for h, harness, model, cwd, out in rows:
        if not out:
            continue
        m = short_model(model)
        repo = projects.of(cwd)
        add(0, h, m, h, out)
        if repo is None and harness in owners:
            # work for a project that wrote none of its commits (agent seats, mail)
            add(1, m, owners[harness], h, out)
            add(2, owners[harness], "overhead", h, out)
            cat_tokens["overhead"] += out
            continue
        if repo is None:
            add(1, m, "(no repo)", h, out)
            add(2, "(no repo)", "unattributed", h, out)
            cat_tokens["unattributed"] += out
            continue
        route_category(m, repo, h, out)

    # Cursor: split each hour's output tokens across repos by that hour's AI-code
    # activity share (same-day fallback when the exact hour has no activity).
    for hr, model, out in cur_rows:
        if not out:
            continue
        m = short_model(model)
        add(0, "cursor", m, "cursor", out)
        dist = cw.get(hr) or cw_day.get(hr[:10])
        if not dist:
            add(1, m, "(no repo)", "cursor", out)
            add(2, "(no repo)", "unattributed", "cursor", out)
            cat_tokens["unattributed"] += out
            continue
        wtot = sum(dist.values())
        for repo, w in dist.items():
            route_category(m, repo, "cursor", out * w / wtot)
    return links, cat_tokens, loc


SANKEY_MAX_NODES = 12   # per column; the smaller rest fold into one "N more" node


def _node_values(links, layers):
    """Node value per layer: outgoing for layer 0, incoming for layers 1..n.

    Flow is conserved, so this avoids double-counting middle nodes.
    """
    nodes = [{} for _ in range(layers)]
    for (layer, src, dst, h), v in links.items():
        if layer == 0:
            nodes[0][src] = nodes[0].get(src, 0) + v
        nodes[layer + 1][dst] = nodes[layer + 1].get(dst, 0) + v
    return nodes


def _fold_long_tail(links, layers, limit=SANKEY_MAX_NODES):
    """Keep each column's largest nodes and merge the rest into one "N more" node.

    Every node takes a fixed gap, so a column of 70 repos (the fleet's) is all
    gap: no node is tall enough to carry a label and the column runs off the
    drawing. Tokens are conserved; only the names change.
    """
    rename = []
    for col in _node_values(links, layers):
        ranked = sorted(col, key=lambda n: -col[n])
        tail = ranked[limit - 1:] if len(ranked) > limit else []
        rename.append({n: f"{len(tail)} more" for n in tail})
    folded = {}
    for (layer, src, dst, h), v in links.items():
        key = (layer, rename[layer].get(src, src), rename[layer + 1].get(dst, dst), h)
        folded[key] = folded.get(key, 0) + v
    return folded


def sankey_svg(links):
    """Layered SVG Sankey; widths proportional to output tokens (conserved)."""
    if not links:
        return '<p class="empty">no attributable output-token flow yet</p>'
    LAYERS = 4
    links = _fold_long_tail(links, LAYERS)
    nodes = _node_values(links, LAYERS)

    W, H = 920, 460
    pad_top, pad_bot = 24, 14
    node_w = 14
    col_gap = (W - node_w) / (LAYERS - 1)
    usable = H - pad_top - pad_bot
    total = sum(nodes[0].values()) or 1

    # order + y-position nodes per layer
    pos = {}            # (layer,name) -> (y_top, height)
    for layer in range(LAYERS):
        items = sorted(nodes[layer].items(), key=lambda kv: -kv[1])
        gap = 6
        scale = (usable - gap * (len(items) - 1)) / total
        y = pad_top
        for name, val in items:
            h = max(2, val * scale)
            pos[(layer, name)] = [y, h, y, y]   # y_top, height, out_cursor, in_cursor
            y += h + gap

    parts = [f'<svg viewBox="0 0 {W} {H}" width="100%" preserveAspectRatio="xMinYMin meet">']
    # ribbons first (under nodes)
    scale_v = usable / total  # same vertical scale per token across layers? per-layer differs; use link thickness from source scale
    for (layer, src, dst, h), v in sorted(links.items(), key=lambda kv: -kv[1]):
        s = pos[(layer, src)]
        d = pos[(layer + 1, dst)]
        s_scale = s[1] / nodes[layer][src]
        d_scale = d[1] / nodes[layer + 1][dst]
        th_s = v * s_scale
        th_d = v * d_scale
        x0 = node_w + layer * col_gap
        x1 = layer * col_gap + col_gap
        y0 = s[2]; s[2] += th_s
        y1 = d[3]; d[3] += th_d
        cx0, cx1 = x0 + (x1 - x0) * 0.5, x0 + (x1 - x0) * 0.5
        path = (f"M{x0},{y0:.1f} C{cx0:.1f},{y0:.1f} {cx1:.1f},{y1:.1f} {x1},{y1:.1f} "
                f"L{x1},{y1 + th_d:.1f} C{cx1:.1f},{y1 + th_d:.1f} {cx0:.1f},{y0 + th_s:.1f} {x0},{y0 + th_s:.1f} Z")
        parts.append(f'<path d="{path}" fill="{color(h)}" fill-opacity="0.32"/>')

    # nodes + labels
    for layer in range(LAYERS):
        x = layer * col_gap
        for name, val in nodes[layer].items():
            y, hgt = pos[(layer, name)][0], pos[(layer, name)][1]
            fill = CAT_COLOR.get(name, "#aab2c5") if layer == 3 else "#8089a0"
            parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{node_w}" height="{hgt:.1f}" rx="2" fill="{fill}"/>')
            label = f"{name} ({human(val)})"
            if layer == LAYERS - 1:
                tx, anchor = x - 6, "end"
            else:
                tx, anchor = x + node_w + 5, "start"
            # always label the endpoints (harness/output); intermediate only if tall
            if hgt >= 9 or layer in (0, LAYERS - 1):
                parts.append(f'<text x="{tx:.1f}" y="{y + hgt/2 + 3:.1f}" text-anchor="{anchor}" class="sk-lab">{label}</text>')
    # column headers
    heads = ["harness", "model", "repo", "output"]
    for i, hd in enumerate(heads):
        x = i * col_gap + (node_w if i < 3 else -node_w)
        anchor = "end" if i == 3 else "start"
        parts.append(f'<text x="{x:.1f}" y="12" text-anchor="{anchor}" class="sk-head">{hd}</text>')
    parts.append("</svg>")
    return "".join(parts)


def attributed_outputs(con):
    """Credit each commit (30-min cwd window) to the harness with the most
    output tokens in that repo just before the commit. Returns summary rows."""
    projects = Projects.from_ledger(con)
    commits = [(c["project"], c["ts"], c["code_add"] + c["docs_add"] + c["test_add"])
               for c in period_commits(con, projects)]
    usage = q(con, f"""SELECT harness, cwd, ts, output_tokens
                       FROM usage {where()} AND cwd IS NOT NULL""")
    # index usage by repo
    by_repo = {}
    for h, cwd, ts, out in usage:
        r = projects.of(cwd)
        if r:
            by_repo.setdefault(r, []).append((ts, h, out or 0))
    tally = {}
    for repo, cts, added in commits:
        lo = (dt.datetime.fromisoformat(cts.replace("Z", "+00:00"))
              - dt.timedelta(seconds=ATTR_WINDOW_S)).isoformat().replace("+00:00", "Z")
        best_h, best_v = "unattributed", 0
        for uts, h, out in by_repo.get(repo, []):
            if lo <= uts <= cts and out > best_v:
                best_h, best_v = h, out
        t = tally.setdefault(best_h, {"commits": 0, "loc": 0})
        t["commits"] += 1
        t["loc"] += added or 0
    return tally


def build_productivity(con):
    links, cat, loc = productivity_flows(con)
    svg = sankey_svg(links)

    pr_total = q(con, f"""SELECT COUNT(*), COALESCE(SUM(additions),0) FROM pr_metric
                         WHERE {pred('merged_at')}""")[0]
    loc_tot = {k: sum(v[k] for v in loc.values()) for k in ("code", "docs", "tests")}
    cards = f"""
      <div class="cards">
        <div class="card"><div class="num">{loc_tot['code']:,}</div><div class="lbl">code LOC touched (MTD)</div></div>
        <div class="card"><div class="num">{loc_tot['docs']:,}</div><div class="lbl">docs LOC</div></div>
        <div class="card"><div class="num">{loc_tot['tests']:,}</div><div class="lbl">test LOC</div></div>
        <div class="card"><div class="num">{pr_total[0]}</div><div class="lbl">PRs merged</div></div>
      </div>"""

    unattr = cat.get("unattributed", 0)
    attr = sum(v for k, v in cat.items() if k != "unattributed")
    callout = ""
    if unattr:
        pct = unattr / (unattr + attr) * 100 if (unattr + attr) else 0
        callout = (f'<div class="advisory" style="background:#1a2230;border-color:#2a3a52;color:#9ec5fe">'
                   f'<strong>{human(unattr)} output tokens ({pct:.0f}%) remain unattributed</strong> — '
                   f'dirless sessions, or Cursor hours with no recorded local AI-code activity to infer a repo from. '
                   f'The remaining {human(attr)} is attributed to a repo.</div>')

    tally = attributed_outputs(con)
    trs = []
    for h, t in sorted(tally.items(), key=lambda kv: -kv[1]["loc"]):
        dot = f'<span class="dot" style="background:{color(h)}"></span>'
        trs.append(f'<tr><td>{dot}{h}</td><td class="r">{t["commits"]}</td><td class="r">{t["loc"]:,}</td></tr>')
    attr_table = f"""
      <table class="stats" style="max-width:420px">
        <thead><tr><th>credited harness (30-min window)</th><th class="r">commits</th><th class="r">LOC added</th></tr></thead>
        <tbody>{''.join(trs) or '<tr><td colspan=3 class="empty">no commits in window</td></tr>'}</tbody>
      </table>"""

    note = ('<p class="note">Flow width = <b>output tokens</b> (work done, not cache), conserved '
            'harness&rarr;model&rarr;repo&rarr;output. Output category split by LOC mix from your commits; '
            'repos with tokens but no commits = <i>overhead</i>. '
            'Cursor&rsquo;s usage export is repo-blind, so its repo is <i>inferred</i> from Cursor&rsquo;s local '
            'AI-code tracking by matching the hour (same-day fallback) &mdash; an estimate, not an exact token map. '
            'Terminal labels and the table below show real git/PR numbers. '
            'Attribution is time+cwd (fuzzy causal), not a literal token&rarr;line conversion.</p>')
    return f"""
    <h2 style="font-size:15px;margin:22px 0 8px">Productivity &middot; tokens in, code out (MTD)</h2>
    {cards}
    {callout}
    <div class="chart full">{svg}</div>
    {note}
    {attr_table}"""


# ------------------------------------------------------------------------- assemble
CSS = """
:root{--bg:#0f1117;--panel:#171a23;--line:#262b38;--fg:#e6e8ef;--mut:#8a90a6;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:28px;}
h1{font-size:20px;margin:0 0 4px} .sub{color:var(--mut);margin:0 0 20px}
.cap-pct{text-align:right;font-variant-numeric:tabular-nums}
.track{background:#0e1018;border-radius:6px;height:12px;width:180px;overflow:hidden}
.fill{height:100%}.bar-green{background:#37b24d}.bar-amber{background:#f59f00}.bar-red{background:#e03131}
.cards{display:flex;gap:14px;margin:6px 0 16px}
.card{flex:1;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}
.card .num{font-size:26px;font-weight:700}.card .lbl{color:var(--mut);font-size:12px;margin-top:2px}
table.stats{width:100%;border-collapse:collapse;font-size:13px;margin-bottom:22px}
table.stats th{color:var(--mut);font-weight:500;text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
table.stats td{padding:6px 8px;border-bottom:1px solid var(--line)}
table.stats td.r{text-align:right;font-variant-numeric:tabular-nums}
table.stats th.r{text-align:right}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:7px}
.b-ok{color:#51cf66}.b-est{color:#ffa94d}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.chart{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}
.chart h3{margin:0 0 10px;font-size:14px}
.chart.full{grid-column:1 / -1}
.svg-lab{fill:var(--fg);font-size:12px}.svg-val{fill:var(--mut);font-size:11px}
.svg-ax{fill:var(--mut);font-size:9px}.svg-tip{fill:var(--fg);font-size:9px}
.note{color:var(--mut);font-size:11px;margin:8px 0 0}.empty{color:var(--mut)}
.advisory{background:#2a1f10;border:1px solid #5c4708;border-radius:10px;padding:12px 16px;margin-bottom:16px;color:#ffd8a8}
.advisory ul{margin:6px 0 0;padding-left:18px}.advisory code{background:#0e1018;padding:1px 5px;border-radius:4px}
.advisory pre.cmd{background:#0e1018;border:1px solid #5c4708;border-radius:6px;padding:10px 12px;margin:10px 0 0;color:#ffe8b3;font-family:ui-monospace,Menlo,monospace;font-size:13px;overflow-x:auto;user-select:all}
.sk-lab{fill:var(--fg);font-size:10px}.sk-head{fill:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.08em}
"""


def watch_html(con):
    """Tool-call watch hits from the latest run; empty when the watch never ran.
    Any failure here is one line, never a lost report."""
    try:
        return _watch_html(con)
    except Exception as e:
        return ('<h2 style="font-size:15px;margin:18px 0 8px">Watch: report failed: '
                f'{htmllib.escape(type(e).__name__)}</h2>')


def _watch_html(con):
    from watch import store
    section = store.report_section(con)
    if section is None:
        return ""
    esc = htmllib.escape
    heading, listed, dest_n, top = section
    out = f'<h2 style="font-size:15px;margin:18px 0 8px">{esc(heading)}</h2>'
    if listed:
        trs = "".join(
            "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td><code>%s</code></td></tr>"
            % tuple(esc(str(c)) for c in (
                store.local_when(r["ts"]), store.harness_cell(r),
                store.repo_of(r["cwd"]), r["rule"], r["target"] or "", r["snippet"] or ""))
            for r in listed)
        out += ('<table class="stats"><thead><tr><th>When (local)</th><th>harness</th>'
                '<th>repo</th><th>rule</th><th>target</th><th>command</th></tr></thead>'
                f'<tbody>{trs}</tbody></table>')
    if dest_n:
        dests = ", ".join("%s %d" % (d, n) for d, n in top)
        out += f'<p class="sub">New destinations from local-model sessions: {dest_n} ({esc(dests)}).</p>'
    return out


def build(con):
    now = dt.datetime.now()
    if IS_MONTH:
        # historical month report: the live cursor-fetch advisory is about *now*,
        # so it doesn't belong here.
        title = f"tokometer monthly report &middot; {PERIOD_LABEL}"
        sub = f"{PERIOD_LABEL} &middot; full month &middot; generated {now:%Y-%m-%d}"
        top = ""
    else:
        title = "tokometer morning report"
        sub = f"{now:%A, %B %d %Y &middot; %H:%M} &middot; month-to-date"
        top = advisory_html(con) + price_advisory() + watch_html(con)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{title}</title><style>{CSS}</style></head><body>
<h1>{title}</h1>
<p class="sub">{sub}</p>
{top}
{api_credit(con) if not IS_MONTH else ''}
{claude_limits(con)}
<h2 style="font-size:15px;margin:18px 0 8px">Headline</h2>
{headline(con)}
{models_table(con)}
<h2 style="font-size:15px;margin:4px 0 10px">Graphs</h2>
<div class="grid">
  <div class="chart">{chart_by_harness(con)}</div>
  <div class="chart">{chart_models(con)}</div>
  <div class="chart full">{chart_daily(con)}</div>
  <div class="chart full">{chart_hourly(con)}</div>
</div>
{build_productivity(con)}
{accounts(con)}
</body></html>"""


def build_fleet(con, machines_html, flags_html=""):
    """The report over every machine (see fleet.py)."""
    now = dt.datetime.now()
    title = "tokometer fleet report"
    sub = f"{now:%A, %B %d %Y &middot; %H:%M} &middot; every machine &middot; {PERIOD_LABEL}"
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{title}</title><style>{CSS}</style></head><body>
<h1>{title}</h1>
<p class="sub">{sub}</p>
{flags_html}
{price_advisory()}
{api_credit(con)}
{claude_limits(con)}
<h2 style="font-size:15px;margin:18px 0 8px">Headline</h2>
{headline(con)}
<h2 style="font-size:15px;margin:4px 0 10px">Machines</h2>
{machines_html}
{models_table(con)}
<h2 style="font-size:15px;margin:4px 0 10px">Graphs</h2>
<div class="grid">
  <div class="chart">{chart_by_harness(con)}</div>
  <div class="chart">{chart_models(con)}</div>
  <div class="chart full">{chart_daily(con)}</div>
  <div class="chart full">{chart_hourly(con)}</div>
</div>
{build_productivity(con)}
{accounts(con)}
</body></html>"""


def generate(month=None):
    """Render the report for `month` ('YYYY-MM') or current MTD, return its path."""
    if not os.path.exists(DB_PATH):
        sys.exit(f"no ledger at {DB_PATH}")
    set_period(month)
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    html = build(con)
    con.close()
    os.makedirs(REPORT_DIR, exist_ok=True)
    name = f"month-{month}.html" if month else f"morning-{dt.date.today()}.html"
    path = os.path.join(REPORT_DIR, name)
    with open(path, "w") as f:
        f.write(html)
    return path


def main():
    month = None
    if "--month" in sys.argv:
        i = sys.argv.index("--month")
        month = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
    print(generate(month))


if __name__ == "__main__":
    main()
