# Cost, subscriptions and overage

Written 2026-09-02 as notes for pickup; the status below is from 2026-12-04.

It began as a cloud-bill investigation on an unrelated client project, which turned into a
general question about what a token costs when nobody sends you a bill.

Every number in §2 to §4 can be reproduced against `~/.tokometer/ledger.db` with the query
beside it. Run them before trusting any of this: the ledger has moved on since.

## Status on 2026-12-04

- Claude Code rows carry `account`, `org` and `subscription`, so the team account's usage is
  visible. History before the change was not backfilled.
- Calls billed to an API key through a LiteLLM proxy are recorded with the proxy's cost in
  `cost_usd` and `subscription='api'`, and the reports show that spend against a monthly API
  credit (#47). That is the metered-provider row of the table in §2.
- Open: the `billing_model`, `list_price_usd`, `plan_window` and `region` columns, the positional
  overage calculation (§4), an `admin-api` collector to reconcile against the invoice, and DDL for
  `cap` and `launch`.

---

## 1. Why this file exists

A client project's monthly cloud bill turned out to be almost all model inference, concentrated
in a handful of days. Diagnosing it turned on one question: did the caller send prompt-cache
markers? That application's telemetry summed `input_tokens + cache_creation + cache_read` into a
single integer before recording it. Those are three token classes priced at $3.30, $4.13 and
$0.33 per million, a 12.5× spread, so the recorded field could not produce a cost, and two runs
with identical `input_tokens` could differ ninefold in price. A caching regression was invisible
in telemetry and showed up only on the invoice, five weeks later.

The pattern to recommend instead turned out to be this repo's `usage` table: components kept,
total derived, provenance retained.

```sql
input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens
total_tokens  INTEGER GENERATED ALWAYS AS (…sum of the five…) STORED
confidence    TEXT  -- exact|estimate
raw_ref       TEXT  -- path/line/url, for audit
```

That is the shape. The general rule, worth stating in `DESIGN.md`: when you aggregate metered
quantities that carry different unit prices, keep the components. A total is a summary; a cost
needs the parts.

Three defects turned up here. None is the schema's fault, and for one of them the obvious fix
would be wrong.

---

## 2. Finding one: `cost_usd` is zero everywhere, and that is mostly correct

```sql
SELECT confidence, COUNT(*), ROUND(SUM(cost_usd),2) FROM usage GROUP BY 1;
-- ('exact', 38293, 0.0)
SELECT COUNT(*) FROM usage WHERE cost_usd = 0 OR cost_usd IS NULL;
-- 38293
```

Every row. The first instinct is to fill the column from a price table. **That instinct is
wrong**, and it is the most useful point in this document.

Claude Code and the other harnesses run inside subscription, team and enterprise plans. Below
the plan allowance the marginal cost of a token is zero, and there is no bill. Filling the
column with API list prices manufactures a liability that does not exist, and a notional figure
in a field named `cost_usd` will eventually be summed into something real: a margin
calculation, a client conversation, a year-end number.

The real defect is narrower: `0.0` conflates "free at the margin" with "nobody priced it." The
schema cannot tell those two facts apart. And `confidence='exact'` on an unpriced row asserts a
measurement that never happened, a check that cannot fail.

Three states, one value:

| State | Should be | On 2026-09-02 |
|---|---|---|
| In-plan subscription usage, no marginal cost | `NULL`, `billing_model='subscription'` | `0.0`, `exact` |
| Overage past the allowance, real money | a computed figure | `0.0` |
| Metered provider (API, Bedrock, credits→$) | a computed figure | `0.0` |
| Local model, free and self-hosted | `NULL`, `billing_model='free-local'` | `0.0` |

`NULL` reads as not applicable; `0.0` reads as measured and zero. On a subscription that
distinction is the whole point.

### What is scarce is headroom

On metered infrastructure, dollars are the constraint and the right unit. On a subscription the
constraint is headroom. What stops work is the plan's usage window, and that is the quantity
worth seeing coming.

`cap` already models this, metering each provider in its own native unit:

```
('factory',   'credits',  250000000.0, 1, 1)
('cursor',    'usd',           1000.0, 2, 1)
('anthropic', 'tokens',           0.0, 3, 1)   -- 0.0 = uncapped
('github',    'credits',         39.0, 4, 1)
('local',     'tokens',           0.0, 5, 1)
```

Two gaps. The anthropic cap is `0.0`, so there is no threshold to measure against (see §4). And
`reset_dom` is a day of the month, while subscription limits roll over a much shorter window
plus a weekly cap, which a monthly reset cannot express.

### An honest dollar figure is already computable

`commit_metric` and `pr_metric` sit beside `usage`. Fixed seat cost divided by merged PRs, or by
`code_add` and `test_add`, is real money about real work from tables that already exist, and it
answers the question a subscription raises: is the seat earning its keep? A synthetic per-token
figure is precise about a charge nobody receives.

A counterfactual "what the API would have billed" figure has one legitimate use: the annual
renewal argument. Give it its own column, `list_price_usd`, named so it can never be mistaken for
a payable, and never sum it with metered `cost_usd`. The reports show this figure as "value",
in its own column beside cost.

---

## 3. Finding two: the account that goes into overage is invisible

This is the blocker. Everything in §4 depends on fixing it first.

```sql
SELECT COALESCE(account,'NULL'), COALESCE(org,'NULL'), COALESCE(subscription,'NULL'),
       COUNT(*), MIN(SUBSTR(ts,1,10)), MAX(SUBSTR(ts,1,10))
FROM usage GROUP BY 1,2,3 ORDER BY 4 DESC;
```

```
NULL               NULL       NULL   22538   2026-08-01  2026-09-01
<personal login>   Personal   max     8099   2026-08-18  2026-09-02
<personal login>   Personal   NULL    7656   2026-08-01  2026-08-17
```

- 22,538 of 38,293 rows (58.9%) had no account attribution at all.
- Attribution began around 2026-08-18, and `subscription` only from then.
- The team account had zero rows. Every attributed row was `Personal`.
- No row had `subscription='api'`, a value in the documented enum that nothing used.

The team account is the one that has spilled past its allowance into API pricing more than once.
Those are the only tokens in the ledger with a genuine marginal price, and they were
unrepresented.

### The join key already exists elsewhere

An account-mismatch hook in the author's Claude Code config already derives the expected Claude
account for a working directory, from a `.account-context` marker file with the git remote as
the fallback, and warns when it disagrees with the logged-in OAuth account. That is exactly the
attribution the collector was missing: two pieces of the same setup that did not talk to each
other.

Options, cheapest first:

1. Read the same signals the hook reads. The collector already captures `cwd`; resolve
   `.account-context` or the git remote from it at harvest time. Cheap, and consistent with the
   warning the user already sees.
2. Read it from the session file. If the harness records the authenticated identity in the
   session JSON, prefer that: it is what actually ran, where the directory only says what was
   expected. The hook exists because those two can disagree.
3. Backfill by directory. For the 22,538 historical NULLs, `cwd` plus a directory-to-account map
   recovers most of them. Mark backfilled rows `confidence='estimate'`, since they were inferred
   after the fact.

Prefer (2) where available and fall back to (1). When they disagree, record the disagreement: it
is the condition the hook exists to flag.

---

## 4. Finding three: cost is positional, and no row-level column can hold it

This is the conceptual correction, and the reason the problem is more interesting than a missing
price table.

An overage makes marginal cost a step function: zero up to the plan allowance, list price after
it. So:

> Two byte-identical usage rows cost different amounts depending on how much consumption
> preceded them in the billing window.

Cost is positional. It cannot be computed at insert time, because at insert time you do not yet
know where the row falls relative to the threshold, and a later correction or a late record can
move rows across the line. A ledger that stores cost as a per-row constant cannot represent
this, and most ledgers do, this one included.

The computation is a window function over `(account, plan_window)` ordered by `ts`, carrying a
running total and comparing it with the allowance from `cap`:

```sql
-- sketch: mark each row's position relative to the allowance.
-- weighted_tokens is a placeholder: see the weighting gotcha below.
WITH w AS (
  SELECT id, ts, account, weighted_tokens,
         SUM(weighted_tokens) OVER (
           PARTITION BY account, plan_window
           ORDER BY ts
           ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
         ) AS cumulative
  FROM usage_weighted
)
SELECT id,
       CASE WHEN cumulative <= :allowance THEN 'subscription' ELSE 'overage' END AS billing_model
FROM w;
```

The boundary row spans the threshold. Decide once whether to apportion it or to round it to the
side it started on, and write the decision down: it is the kind of detail that silently changes
a total later.

### The weighting gotcha, which is load-bearing

```sql
SELECT SUBSTR(ts,1,7) m, COUNT(*),
       SUM(input_tokens+output_tokens)              AS io,
       SUM(cache_read_tokens+cache_write_tokens)    AS cache
FROM usage GROUP BY 1 ORDER BY 1 DESC;
-- 2026-09   2857   3,377,693   1,392,218,865
-- 2026-08  35436  33,571,490  14,536,295,532
```

Cache tokens were about 430 times the input and output volume. Plan allowances weight token
classes very differently, so summing raw `total_tokens` against a cap will be wrong by orders of
magnitude. `total_tokens` is a fine activity metric and a poor billing metric. Whatever weighting
the plan uses has to be modelled explicitly, hence `weighted_tokens` in the sketch.

That leads to the last point, and the one to build first.

### Reconcile; do not infer

```sql
SELECT source, confidence, COUNT(*) FROM usage GROUP BY 1,2;
-- ('agent-aggregate', 'exact',    14)
-- ('session-file',    'exact', 38279)
```

No row used `source='admin-api'`, another documented value that nothing used. So nothing in the
ledger came from an authoritative billing source, while every row claimed `confidence='exact'`.

The billed overage figure is ground truth. A computed crossing is an estimate, and given the
weighting problem, one with a wide error bar. So:

- Pull the actual charge from the billing API, as `source='admin-api'`, `confidence='exact'`. For
  Anthropic API keys that is the Admin API's usage and cost reporting, which needs an admin key.
- Mark the inferred crossing `source='self-tally'`, `confidence='estimate'`.
- When they disagree, the API wins, and the gap says the weighting model is wrong.

The cloud-bill investigation reached the same lesson from the other end: the invoice is the
primary source and everything else is derived. Three separate artifacts agreed with each other on
that project and all three were wrong, because they were one inference copied three times.

---

## 5. Proposed changes

### Migration

```sql
ALTER TABLE usage ADD COLUMN billing_model  TEXT;    -- subscription|overage|metered|free-local
ALTER TABLE usage ADD COLUMN list_price_usd REAL;    -- notional counterfactual, NEVER summed with cost_usd
ALTER TABLE usage ADD COLUMN plan_window    TEXT;    -- the window this row was reckoned against
ALTER TABLE usage ADD COLUMN region         TEXT;    -- cost dimension for Bedrock-style providers; NULL elsewhere

CREATE INDEX IF NOT EXISTS idx_usage_billing_model ON usage(billing_model);
CREATE INDEX IF NOT EXISTS idx_usage_plan_window   ON usage(account, plan_window);
```

`cost_usd` stays, becomes `NULL`-able in practice, and is filled only for
`billing_model IN ('overage','metered')`.

`region` is included because it was the decisive forensic dimension in the investigation that
prompted this. It is irrelevant to subscription harnesses and should stay `NULL` there rather
than hold something plausible.

### `cap`

Set the anthropic allowance to the real plan figure. While `monthly_cap = 0.0` no crossing is
detectable, which is the mechanical reason the overage is invisible. Then widen the window model,
since `reset_dom` cannot express a rolling short window plus a weekly cap: either add
`window_kind` and `window_hours` columns or move plan windows into their own table.

Also check that `cap` and `launch` exist before relying on them. They are in the live database,
but their DDL is only in `DESIGN.md`, in no `schema*.sql`, so a fresh install may not create them.

### Collector

1. Populate `account`, `org` and `subscription` on every row (§3). Nothing else works without it.
2. Set `billing_model` from the positional calculation (§4), never from a per-row guess.
3. Tag overage rows `subscription='api'`; the enum value is there for this.
4. Add an `admin-api` collector for the billed figure and reconcile against it.

### Reports

The output worth building is a crossing report, with three numbers:

1. Headroom in the current window, per account. It is the only one of the three that is
   actionable in the moment, and it feeds what `cap.priority` and `cap.launch_cmd` were built
   for: choosing which harness to launch next.
2. The crossing: when the line was passed, and what the overage was billed at.
3. Attribution of the far side only: post-crossing tokens by `cwd` and repo. These are the only
   tokens with a real marginal price, so they are the only ones worth attributing to a project or
   client. On a fixed-retainer engagement where effort is already reconstructed from agent and
   token logs, this is a direct margin input.

Everything below the line is activity, reported in tokens or in percent of the window, never in
dollars.

---

## 6. Scope decisions

Count the agent work the author runs, and keep a product's own inference out. tokometer measures
how much AI work was done on the author's behalf, across harnesses and accounts. That includes
agents that run unattended and calls billed to an API key: OpenClaw and Open WebUI calls (#43),
and a software factory's rigs, whose calls through a LiteLLM proxy carry their real cost (#47).
It excludes the inference an application makes for its own users or evaluations, such as a
client dashboard's model calls. That is a different question with a different owner, granularity
and consumer: a cloud bill and its cost allocation.

For that inference, share the schema shape and join in reporting. Other projects copy the column
layout (the recommendation made to the client codebase) and keep their own store; the two meet,
if ever, in a reconciliation against the cloud invoice.

Do not populate `cost_usd` for in-plan rows, even though it is easy and would make reports look
complete (§2). Metered rows are what the column is for.

Do not sum `list_price_usd` with `cost_usd`, ever. Consider a `CHECK` or a view that makes it
awkward.

---

## 7. Verification

Each of these should be able to fail. An empty result is not a pass.

```sql
-- 1. No row claims exact when it was inferred
SELECT COUNT(*) FROM usage WHERE confidence='exact' AND source IN ('self-tally','scrape');
-- expect 0

-- 2. cost_usd is populated exactly where billing_model says money changed hands
SELECT billing_model, COUNT(*), SUM(cost_usd IS NULL), SUM(cost_usd > 0)
FROM usage GROUP BY 1;
-- expect: subscription/free-local all NULL; overage/metered all > 0

-- 3. Account attribution is complete going forward
SELECT COUNT(*) FROM usage WHERE ts >= :cutover AND account IS NULL;
-- expect 0

-- 4. The team account is present
SELECT org, subscription, COUNT(*) FROM usage GROUP BY 1,2;
-- expect at least one non-Personal org, and subscription='api' rows if an overage occurred

-- 5. The inferred crossing reconciles against the billed figure
--    compare SUM(cost_usd) WHERE billing_model='overage' AND source='self-tally'
--    with the admin-api row for the same window; record the delta rather than hiding it
```

Then the one check that is not a query: take a window where an overage is known to have happened
and confirm the report finds it. A crossing detector that has never detected a real crossing is
no evidence, in the same way that a rollback script that has never restored anything is no
rollback.

---

## 8. Open questions

- What is the actual allowance, in what unit, over what window? Everything positional needs it,
  and it is not in the repo. Read it from the billing API rather than hard-coding it.
- How does the plan weight cache reads against input tokens? The 430× ratio means this dominates.
  If the API exposes the weighting, use it; if not, derive it by fitting recorded usage against a
  window where the billed figure is known.
- Does the session file carry the authenticated account? It decides between options (2) and (1)
  in §3.
- Is the boundary row apportioned or rounded? Small, but it needs deciding once and writing down.
- Retention. On 2026-09-02 `usage` was 38k rows and 30 MB, with `session_log_raw` in the same
  file. A positional recomputation over a long history is cheap now and will not always be.

---

## 9. Provenance

Figures in §2 to §4 come from a read-only copy of `~/.tokometer/ledger.db` taken 2026-09-02, when
`usage` held 38,293 rows spanning 2026-08-01 to 2026-09-02. The client-side analysis that
prompted this lives in that project's own workspace, outside this repo.
