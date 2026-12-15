<h1 align="center">tokometer</h1>

<p align="center"><b>A local-first odometer for your AI coding spend.</b><br>
Track every token your coding agents burn — by harness, model, <b>account/subscription</b>, and repo —
into one SQLite ledger on your machine, with a morning report that turns it into something you can act on.</p>

<p align="center"><i>No cloud. No telemetry service. No account to sign up for. Some assembly required.</i></p>

<p align="center"><img src="docs/screenshots/sankey.png" alt="tokometer Sankey — output tokens flowing harness to model to repo to code/docs/tests" width="900"></p>

---

## Why

You're juggling more AI coding tools than you can keep straight, each metered its own opaque way:

- **The enterprise drone.** Copilot *and* a Cursor seat *and* a Claude subscription, with no single
  place to see what you've burned this week before you hit a wall.
- **The independent contractor.** The same harness run under **different accounts for different clients** —
  personal MAX here, a client's Team seat there — that you must keep cleanly separated for billing and IP.

tokometer reads what each tool already writes to disk, normalizes it into one ledger, and shows you the
picture. Here's what that looks like.

---

## Track all your token usage — across harnesses *and* accounts

One normalized ledger across OpenCode, OMP, Claude Code, Droid, Copilot, and Cursor. The headline splits
Claude Code **per account** (`claude-code · Personal`, `· Employer`, `· Client`) so subscription-by-subscription
usage is never blended, and a **Claude limits** panel shows your rolling 5-hour / daily / weekly (and
weekly-Opus) usage per account so you know where you stand. Exact vs. estimate is labeled throughout.

## See what a flat-fee plan is worth

Subscription use and self-hosted models cost nothing per token, so the report also shows a **value**
column: what the same tokens would cost on an API, per harness, account, plan and model. Claude is priced
at Anthropic's list prices, with cache writes at the midpoint of the 5-minute and 1-hour rates.
Self-hosted open-weight models are priced at the median of OpenRouter's providers for the same weights.
It is an order-of-magnitude figure for judging a plan or a server, not a bill. The price tables are
`lib/pricing.py`; `price_check.py` compares them with OpenRouter every 30 days from `daily.sh`, and the
morning report lists any price that moved more than 20% and any Claude model the table lacks.

## Check that you're using the right account on the right repo

<img src="docs/screenshots/accounts.png" alt="Accounts table and the repo-by-account matrix, flagging a repo used under two accounts" width="820">

Usage flows **account → repo**, and a companion repo×account matrix flags any repository touched under more
than one account — your IP-isolation gut check. If a client's code lit up under your personal seat, you'll see it.

## Track usage all the way to code outcome

The Sankey at the top conserves **output tokens** from harness → model → repo → **code / docs / tests**,
joined to your actual git commits — so you see not just *what you spent* but *what it produced*:

<img src="docs/screenshots/productivity.png" alt="Productivity summary: code LOC, docs LOC, test LOC, PRs merged" width="820">

Work in a `git worktree` counts under the repo it was added from, and so does work in a Claude Code
session's scratchpad (`/tmp/claude-<uid>/<project>/<session>/...`), under the folder the session ran
in. A commit that two checkouts of one repo both hold counts once.

## See your hotspots — days of the month, hours of the day

<img src="docs/screenshots/hotspots.png" alt="Daily token totals and usage-by-hour-of-day charts" width="820">

When does the work actually happen? Peak days and peak hours, at a glance.

---

## Supported harnesses

| Harness | Provider | How it's harvested | Granularity |
|---|---|---|---|
| **Claude Code** | anthropic | session transcripts + per-account attribution | exact, per-message |
| **OpenCode** | local/any | `opencode.db` message rows | exact, per-message |
| **OMP** | self-hosted / any | session transcripts; self-hosted providers grouped as `Local` | exact, per-message |
| **OpenClaw** | self-hosted / any | agent event store (`openclaw-agent.sqlite`, read-only) | exact, per-call |
| **Open WebUI** | self-hosted / any | `webui.db` chat messages, through `docker exec` when it runs in a container | exact, per-reply |
| **LiteLLM proxy** | its upstreams | the proxy's spend log (Postgres), through `docker exec`, with its cost per call | exact, per-call |
| **agent-factory** seats on another machine | that machine's model server | the event stream the factory's controller recorded for each seat, counted under the machine that ran it | exact, per-call |
| **Droid** (Factory) | factory | session sidecars | exact, per-session |
| **GitHub Copilot CLI** | github | session event logs | estimate (output-only) |
| **Cursor** | cursor | dashboard scrape via Playwright *(optional)* | estimate |
| git / GitHub | — | commit LOC + merged PRs (feeds the Sankey) | exact |

Don't use one? Turn it off in config — it vanishes from the report, no errors, no noise.

## Requirements

- macOS, Linux, or **Windows** (via Git Bash — see [docs/WINDOWS.md](docs/WINDOWS.md)),
  `python3` (3.9+, **stdlib only**) and `sqlite3`
- `git` (code metrics), optionally `gh` (merged-PR metrics)
- *Optional:* `playwright` — only for the Cursor dashboard scrape
- Scheduling: macOS uses **launchd** (installed automatically); on Linux, add the cron line `install.sh` prints; on Windows, register a Task Scheduler job ([docs/WINDOWS.md §5](docs/WINDOWS.md#5-schedule-the-daily-run-with-task-scheduler))

## Quick start

```sh
git clone https://github.com/scottrfrancis/tokometer && cd tokometer
./install.sh                          # installs to ~/.tokometer, schedules a 04:00 daily harvest+report
# don't use Cursor? skip its optional Playwright dependency:
TOKOMETER_SKIP_PLAYWRIGHT=1 ./install.sh

$EDITOR ~/.tokometer/tokometer.env    # pick harnesses + your git root/author
~/.tokometer/harvest.sh               # first harvest
python3 ~/.tokometer/report_html.py   # build the HTML report (prints its path)
```

The scheduled `daily.sh` harvests, rolls over the month, regenerates the HTML report, and opens it.

> **macOS — Full Disk Access for scheduled runs.** If your git scan root is on an
> **external/removable volume** (e.g. `/Volumes/workspace`), grant **Full Disk Access**
> to **`/bin/bash`** (System Settings → Privacy & Security → Full Disk Access → add
> `/bin/bash`). launchd background jobs can't be shown the per-volume consent prompt,
> so without this `git_metrics`/`session_logs` silently report zero. The installed
> launchd job runs `daily.sh` *as* `/bin/bash` (and `daily.sh` calls `harvest.sh` the
> same way) specifically so this single, stable grant flows down TCC's
> responsible-process chain to the python collectors. Grant `/bin/bash`, **not** a
> versioned Homebrew/miniforge `python3` — those move on every upgrade and the grant
> goes stale.

> **On Windows?** The same scripts run under Git Bash with a few one-time adaptations
> (install `python3` + `sqlite3`, shadow the Store `python3` alias, force UTF-8, and schedule
> via Task Scheduler instead of launchd/cron). The full walkthrough is in
> **[docs/WINDOWS.md](docs/WINDOWS.md)**.

## Configuration — `~/.tokometer/tokometer.env`

`install.sh` writes this with auto-detected values; it's sourced by every run and is **gitignored**
(holds your email + paths).

```sh
# Which harnesses to harvest + show. Drop the ones you don't use: they leave the report
# entirely (table, charts, advisories all follow this list).
# Available: opencode omp openclaw openwebui litellm agent_factory droid copilot claude_code git_metrics gh_metrics cursor
export TOKOMETER_HARNESSES="opencode omp claude_code git_metrics gh_metrics"

# Repos live here, scanned recursively (so nested <root>/<group>/<repo> layouts are covered).
export TOKOMETER_GIT_ROOT="$HOME/workspace"
export TOKOMETER_GIT_AUTHOR="you@example.com"   # your commit identities, comma-separated, or '*'
export TOKOMETER_GIT_DEPTH="4"

# Count only activity from this local date on (YYYY-MM-DD). Set it when a machine moves to a
# new build or you switch on a collector, so files read again can't add rows for past days.
# export TOKOMETER_COLLECT_SINCE="2026-11-28"

# Record a client's generic server name as the server's own provider name, so OpenClaw and
# Open WebUI calls group and price with OMP's calls to the same server.
# export TOKOMETER_PROVIDER_ALIASES="vllm=dev-ai"
# Open WebUI: the container to query (docker exec), or a local webui.db.
# export TOKOMETER_OPENWEBUI_CONTAINER="open-webui"
# export TOKOMETER_OPENWEBUI_DB="$HOME/open-webui/webui.db"
# LiteLLM proxy: its Postgres container. Calls billed to an API key keep the proxy's cost as
# spend; name the harness after the proxy's client when it has only one.
# export TOKOMETER_LITELLM_CONTAINER="litellm-db-1"
# export TOKOMETER_LITELLM_HARNESS="my-agent-app"
# The Accounts table's name for the organization that owns the proxy's API key.
# export TOKOMETER_LITELLM_ORG="Personal"
# agent-factory: its controller's records directory. A seat it runs on another machine calls
# that machine's model server directly, so no proxy logs it; its recorded stream does. Name the
# machine as it pushes, and the server behind any model the seat reaches through a relay.
# export TOKOMETER_AF_RECORDS="$HOME/factory/records"
# export TOKOMETER_AF_MACHINES="lab=laptop"
# export TOKOMETER_AF_MODEL_PROVIDERS="workhorse=dev-ai"
# Harnesses whose rows name no folder, and the project their work belongs to. The Sankey counts
# it under that project as overhead, since it wrote none of the project's commits. On the hub,
# set it in fleet.env.
# export TOKOMETER_HARNESS_PROJECTS="my-agent-app=my-agent-app mail-bot=assistant"
# A monthly Anthropic API credit: the report shows this cycle's API spend against it.
# export TOKOMETER_API_CREDIT_USD="200"
# export TOKOMETER_API_CREDIT_RENEWS="18"     # day of the month it renews
```

Calls billed to an API key are real money. The report counts them, provider `anthropic` with
subscription `api`, from the day the credit last renewed, whatever period the rest of the page
covers. It shows what the cycle has spent, what is left, yesterday's spend, the spend by key, and
whether the last seven days' pace runs the credit out before it renews. The cost is the proxy's,
at the prices in its config, so keep those at list price; the provider's invoice is the final word.

With a `flightplan.env` present, `daily.sh` also pushes to Beaufort straight after the harvest, and
every pushed usage row names the build `install.sh` recorded in `~/.tokometer/VERSION`.

## Multi-account Claude Code

Claude Code keeps all transcripts in one shared place regardless of which account is active, so tokometer
figures out *who* ran each session from each profile's own `history.jsonl`. If you switch accounts with a
profile scheme (separate `HOME`s), point the discovery glob at them. Config dirs named `~/.claude-*`
(for example ones a shell hook selects per project through `CLAUDE_CONFIG_DIR`) are picked up on their
own.

```sh
export CLAUDE_PROFILES_GLOB="$HOME/.claude-profiles/*/.claude"
```

### Claude limits (rolling windows)

The report shows your Claude usage per **5-hour / daily / weekly / weekly-Opus** window, per account.
Anthropic doesn't publish fixed token thresholds and Claude Code stores no live limit counter, so this is a
**burn-rate gauge**, not a literal "% of limit." Set your own observed caps to render a % bar:

```sh
export TOKOMETER_CLAUDE_LIMIT_5H="..."   # also _24H, _7D, _OPUS7D
```

## One report for every machine

Each machine with a `flightplan.env` pushes its rows to Beaufort's `bronze.tokometer_usage`, and its
commits and merged PRs to `bronze.commit_metric` and `bronze.pr_metric`. On the hub, `fleet.sh` (cron,
04:40, after every machine's 04:00 harvest and push) reads them back with a read-only role and renders the
same report over all of them, Sankey included, plus a Machines table, into
`~/.tokometer/reports/fleet-<date>.html` and `fleet-latest.html`. It also writes `fleet-summary.json`,
whose lines `kata-tokens` prints verbatim for a daily chat summary:

```text
:bar_chart: Tokens yesterday: 412M on 5 machines, $86 list value
   MTD $1.9K: Acme team $1.2K · Personal max $610 · Local $25
:warning: bladerunner14: no data since Tue
```

A machine is flagged when Beaufort has not heard from it for more than 26 hours, or when it runs a different
build from the hub. Every push run also sends one zero-token heartbeat row per machine per day, so an idle
machine still counts as heard from; the fleet report keeps heartbeat rows out of every total. On a Mac,
`fleet_open.sh` (LaunchAgent `ai.tokometer.fleet-open`, 05:05) copies the hub's page over ssh and opens it,
and falls back to the Mac's own report with a banner when today's page is not there.

One machine can record work another did: dev's agent-factory collector counts the calls of a seat it ran
on a laptop. Those rows travel with `meta.machine` and count under the laptop in the Machines table and
the totals. The laptop's last-heard and build still come only from what it pushes itself, so a laptop
that has gone quiet is flagged even while dev keeps pushing its seats' calls.

The fleet Sankey splits each repo's tokens by the commits every machine pushed. Beaufort stores a commit
or PR once, however many machines harvested it, and a commit carries its lines by file role in `meta`,
which needs Beaufort's ingest to keep that field. Each machine's daily heartbeat carries its worktrees
and the repo each was added from, so the hub counts them the same way. Cursor's repo-by-hour table stays
on each machine, so Cursor's tokens reach the fleet Sankey as unattributed.

```sh
# hub: ~/.tokometer/fleet.env (plain KEY=VALUE, mode 600)
FLEET_PG_HOST=…  FLEET_PG_PORT=…  FLEET_PG_DB=…  FLEET_PG_USER=…  FLEET_PG_PASSWORD=…
FLEET_SINCE=2026-11-28                      # the count starts here; month to date after that
FLEET_HOSTS="studio bladerunner14 dev …"    # machines to flag when they go quiet
FLEET_PYTHON=…                              # an interpreter with psycopg2
TOKOMETER_API_CREDIT_USD=200                # optional: API spend against a monthly credit
TOKOMETER_API_CREDIT_RENEWS=18
# a Mac that opens the page: ~/.tokometer/fleet.env
FLEET_HUB=hub.local
```

## Watch

An opt-in daily review of the tool calls your coding agents made. With `TOKOMETER_WATCH=1` in
`tokometer.env`, `daily.sh` runs `python3 -m watch.run` after the session-log step. It reads the
transcripts of every enabled harness and flags calls to cloud metadata endpoints, pipes of a download
into a shell, uploads to hosts outside your network, domains on your watch list, reads of secret
files and namespace tricks such as `unshare`. For sessions on a local model it also notes the first
call to each new destination. The first run seeds what it has seen and reports only the rules above.

Two plain-text lists live in `~/.tokometer/`, one domain per line with `#` comments:
`watch-allow.txt` for destinations to ignore and `watch-domains.txt` for domains to flag
(`install.sh` creates it from `watch-domains.example` and never overwrites it). Loopback, `*.local` names and private and Tailscale
(100.64.0.0/10) addresses count as your network. Tailscale `*.ts.net` names do not, because a Funnel
name is reachable from the internet: put your own tailnet name, such as `tail1234.ts.net`, in
`watch-allow.txt`. Commands never leave the machine: hits are stored in the local
ledger, and the push carries only counts and rule names. The watch reads transcripts and never runs,
fetches or resolves anything in them. A watch failure does not stop the harvest, report or push.

## Privacy

Each collector reads what a tool already writes on disk and normalizes it into `~/.tokometer/ledger.db`.
Rows leave the machine only when a `flightplan.env` configures the push to your own Beaufort, and the
fleet report reads them back from there. Full design notes and per-harness collection
details are in **[DESIGN.md](DESIGN.md)**.

## Caveats

- Local counts are as good as what each tool writes: Copilot is output-only and Cursor is dashboard-scraped
  (both estimates); everything else is exact. The report labels which is which.
- Tested on macOS; Linux works for harvest/report (you supply the cron entry).

## Contributing

This repository is public, and the work it measures usually is not. A pre-push hook keeps
the two apart. Enable it once per clone:

```sh
git config core.hooksPath .githooks
```

`dev/leak_check.py` then reads every commit a push would send: messages, added lines and
file names. It refuses the push for a name on your scrublist, an email address outside the
reserved `example` domains, or a private key or token. Names your own ledger knows (orgs,
repos, session-log projects), LAN hostnames and private IPs get a warning, once each, so you
can add them to the scrublist or the allowlist.

The lists are `~/.config/field-kit.scrublist`, `.allowlist` and `.graylist`, overridden by
`FIELD_KIT_SCRUBLIST`, `FIELD_KIT_ALLOWLIST` and `FIELD_KIT_GRAYLIST`. Each holds one
case-insensitive regex per line, matched as a whole word. They name what they hide, so they
stay on your machine; `dev/*.example` shows the format. A line containing `public-ok` is a
reviewed exception. To check a PR body or any other file the same way:

```sh
python3 dev/leak_check.py --files pr-body.md
```

The pictures in `docs/screenshots/` are rendered from a synthetic ledger
(`dev/demo_ledger.py`). Remake them with `python3 dev/screenshots.py`, which needs Chrome,
instead of capturing a real report.

## License

[MIT](LICENSE) © 2026 Scott Francis
