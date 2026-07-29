---
name: claude-usage
description: Read Claude subscription usage — the 5-hour session and 7-day weekly quota, how much time is left in each window, and how fast usage is climbing. Use before spawning subagents or workflows, before long batch jobs, when the user asks how much usage or quota is left, when deciding how many agents to run in parallel, or when work should pause until limits reset. Also provides a blocking gate that waits for the session window to reset.
---

# Claude usage limits

Reports how much of your quota is used, how long the window has left, and how
fast you are burning it. **It reports; you decide.** There is no built-in
verdict, because how much work is safe depends on what you are about to do —
which this skill cannot know and you can.

Scripts live in `scripts/` next to this file — in an installed plugin that is
`${CLAUDE_PLUGIN_ROOT}/skills/claude-usage/scripts/`. Needs `bash`, `curl`, and
`jq`.

## Always run these in the background

Run every invocation with the Bash tool's `run_in_background: true`.

For the waiting modes this is not optional. `--wait-for-reset` can sleep for
**hours**. Never hold a turn open on it:

1. Tell the user you are waiting and roughly how long.
2. Start the gate backgrounded.
3. **End your turn.** You will be notified when it exits.

Blocking the turn stops the user from talking to you, which is the one thing
they are most likely to want while a limit is in the way. If you have other work
that does not depend on the reset, do that work while the gate runs.

## Reading usage

```bash
scripts/usage.sh
```

```
usage as of 00:41 (7m ago) · refreshable in 2m · plan Max 5x

five_hour           56.0%  (resets in 3h41m)   +67.5%/h, empty in ~39m ← before reset
seven_day           48.0%  (resets in 1d19h)   +6.9%/h, empty in ~7h30m ← before reset
```

Add `--json` for machine-readable output. Per window you get `utilization`,
`remaining`, `resets_in_seconds`, `burn_rate_pct_per_hour`,
`exhausts_in_seconds`, and `exhausts_before_reset`.

Single values for shell use:

```bash
scripts/usage.sh --window five_hour --field utilization   # 56.0
scripts/usage.sh --window five_hour --field burn_rate     # 67.5
scripts/usage.sh --window five_hour --field exhausts_in   # 2346
```

Windows: `five_hour` (the session limit — the one that interrupts work),
`seven_day` (weekly, all models), `seven_day_opus` / `seven_day_sonnet`
(per-model weekly, often absent), and `extra_usage` (credits, when enabled).

## Making sense of the numbers

The three that matter together:

- **`utilization`** — how much of the window is gone.
- **`exhausts_in`** — how long the rest lasts at the current pace.
- **`resets_in`** — when you get a fresh window regardless.

**`exhausts_before_reset` is the key signal.** If true, at the current pace you
will hit the limit and have to wait. If false, the pace is sustainable and the
raw percentage matters much less.

Things to reason about, not rules to follow:

- **Running out early is not a failure.** The window is a fixed quota, so pacing
  yourself does not buy extra capacity — it only changes when you spend it. If
  you exhaust it, you wait for the reset. There is no benefit to timing
  consumption so it lands exactly at the reset.
- **What actually hurts is being cut off mid-task.** Before starting something
  long or fanning out widely, ask whether the remaining headroom covers it. A
  12-agent fan-out on 8% headroom will not finish.
- **A near reset changes everything.** At 95% with five minutes left, just wait.
  At 95% with four hours left, that is the whole session.
- **Weekly matters too.** A comfortable 5-hour window is no help if `seven_day`
  is nearly gone; that one resets in days, not hours.
- **Burn rate is noisy over short spans.** It comes from cached samples, so a
  rate derived from a few minutes over-extrapolates. Treat it as direction, not
  a promise. It reads `null` when there is not enough history.

Scale the work to what is left: fewer parallel agents, a smaller batch, or
checkpoint and stop. Say what you are doing and why rather than silently
shrinking scope.

## Waiting

```bash
# Park until the session window rolls over.
scripts/usage_gate.sh --wait-for-reset

# Only wait if actually at 99%; otherwise return immediately.
scripts/usage_gate.sh --threshold 99 --wait-for-reset

# Exit 2 if already at or above 90%.
scripts/usage_gate.sh --threshold 90

# Run until usage climbs to 90%, then stop.
scripts/usage_gate.sh --threshold 90 --watch

# Block until usage drops below 50%.
scripts/usage_gate.sh --wait-below 50
```

All of these go in the background — see above. `--timeout SECONDS` bounds any
wait.

`--wait-for-reset` sleeps to the reset timestamp and re-verifies on waking, so
it is precise. `--watch` and `--wait-below` poll, and polling honours the
10-minute cache floor, so they can be up to 10 minutes late.

## The data is deliberately stale

Every response carries a `cache` block, so you never have to guess how current
it is:

```json
"cache": {
  "fetched_at": "2026-07-29T04:41:03Z",
  "age_seconds": 480,
  "is_stale": false,
  "next_refresh_at": "2026-07-29T04:51:03Z",
  "seconds_until_refresh": 120,
  "source": "cache"
}
```

`source` is `network` (just fetched), `cache` (within the 10-minute window), or
`stale-cache` (older, because a refresh failed or a rate-limit cooldown is
active — check the warnings on stderr).

A sub-10-minute-old reading is fine for pacing decisions. Ask for fresh data
only after a reset boundary or a long stretch of heavy work:

```bash
scripts/usage.sh --fresh          # respects the 10-minute floor
```

**Never put `--fresh --force` in a loop.** It bypasses the floor, and this
endpoint answers abuse with 429s that persist for hours. For a hard freshness
guarantee use `--max-age SECONDS`, which fails (exit 5) instead of quietly
returning older data.

### When a reading cannot be trusted at all

If `unreliable_windows` is present, that window's cached reading is older than
its own reset — the window has rolled over since, so the number is too high by
an unknown amount. **Do not report it as current usage** or justify blocking
work with it. Say the data is stale and get a fresh reading.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | OK / below threshold |
| 1 | Generic error |
| 2 | Threshold reached |
| 3 | Auth error — refresh failed or the refresh token is dead |
| 4 | Rate limited and no cached data available |
| 5 | Cached data older than the requested `--max-age` |

## Tokens renew themselves

The stored access token lives about 8 hours — shorter than a `--wait-for-reset`
can run. Every request checks freshness first and renews the token when it is
expired or nearly so, writing the new one back. Long waits survive this on their
own; you do not need to do anything.

### When authentication fails anyway (exit 3)

Renewal happened automatically, so exit 3 means the refresh token itself is no
longer valid. Tell the user to either sign in again:

```bash
claude auth login
```

or mint a token that does not expire for about a year — the better option if
they run long or unattended jobs:

```bash
claude setup-token
export CLAUDE_CODE_OAUTH_TOKEN=<the printed token>
```

If a usable cache exists the scripts serve it as `stale-cache` with a warning
rather than failing, so a bad token degrades gracefully.

## Plan detection

The plan comes from `/api/oauth/profile` (cached for a day), **not** from the
stored credential — that credential's `subscriptionType` is written at login and
never corrected, so an upgraded account reports its old plan forever.
