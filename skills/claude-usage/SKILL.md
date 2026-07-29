---
name: claude-usage
description: Read Claude subscription usage (5-hour session and 7-day weekly quota) and decide whether to start, shrink, or postpone work. Use before spawning subagents or workflows, before long batch jobs, when the user asks how much usage or quota is left, when deciding how many agents to run in parallel, or when work should pause until limits reset. Also provides a blocking gate that waits for the session window to reset.
---

# Claude usage limits

Read the current session (5h) and weekly (7d) quota, and gate work on it.

The data comes from an **undocumented** endpoint (`/api/oauth/usage`). It can change
without notice, and it is aggressively rate limited, so this skill caches every
response for 10 minutes and never polls faster than that.

Scripts live in `scripts/` next to this file. In an installed plugin that is
`${CLAUDE_PLUGIN_ROOT}/skills/claude-usage/scripts/`.

## Ask the affordability question, not the percentage question

Do not eyeball a percentage and guess. A single number cannot tell you whether
work is safe: 92% with ten minutes left in the window is fine, 92% with four
hours left is not, and a one-line edit is not a twelve-agent fan-out.

Instead, say what you are about to do and let the tool answer:

```bash
python3 scripts/usage_gate.py --workload fanout:8 --in-flight 2
```

- `--workload` — `light` (one short query/edit), `moderate` (normal iterative
  coding), `heavy` (long batch, big refactor), `fanout:N` (N parallel agents).
- `--in-flight N` — agents or workflows **already running**. Always pass this
  when something is in flight; it is what keeps a burst of parallel work from
  reading as safe.
- Exit `0` = go ahead, exit `2` = do not, with a `verdict` explaining why.

The verdicts:

| Verdict | What to do |
|---|---|
| `ok` | Proceed as planned. |
| `reduce` | Too big. Re-run with `max_parallel_agents` from the output. |
| `hold` | Start no new work of this class; finish what is running, then converge. |
| `wait` | At the hard stop. Wrap up, or block on `--wait-for-reset`. |

`reduce` is the common one — **scale the fan-out down rather than abandoning the
work.** The output always names the largest fan-out that would pass.

## When to check

Check before committing to something expensive:

- before spawning subagents or a workflow — pass the real `fanout:N`
- before a long batch job or a big refactor — `--workload heavy`
- when the user asks about usage, quota, or limits
- when a long-running task should pause rather than die at 100%

Do not check before every tool call. A reading is good for ten minutes.

## Reading usage directly

```bash
python3 scripts/usage.py                  # human summary of every window
python3 scripts/usage.py --json           # machine readable
python3 scripts/usage.py --advise --workload heavy --json
python3 scripts/usage.py --window five_hour --field utilization   # bare number
```

Windows: `five_hour` (the session limit), `seven_day` (weekly, all models),
`seven_day_opus` / `seven_day_sonnet` (per-model weekly; often `null`), and
`extra_usage` (pay-as-you-go credits, when enabled).

## Waiting

```bash
# Park until the session window rolls over.
python3 scripts/usage_gate.py --wait-for-reset

# Only wait if actually at 99%; otherwise return immediately.
python3 scripts/usage_gate.py --threshold 99 --wait-for-reset

# Run until usage climbs to 90%, then stop.
python3 scripts/usage_gate.py --threshold 90 --watch

# Block until usage drops below 50%.
python3 scripts/usage_gate.py --wait-below 50
```

`--wait-for-reset` sleeps to the reset timestamp and re-verifies on waking, so
it is precise. `--watch` polls, and polling honours the 10-minute floor, so it
can be up to 10 minutes late. Add `--timeout SECONDS` to bound any wait.

**Tell the user before you block.** A `--wait-for-reset` can sleep for hours;
that is their call, not yours.

## The data is deliberately stale

Every response carries a `cache` block — you never have to guess how current it
is:

```json
"cache": {
  "fetched_at": "2026-07-28T16:05:00Z",
  "age_seconds": 540,
  "is_stale": false,
  "next_refresh_at": "2026-07-28T16:15:00Z",
  "seconds_until_refresh": 60,
  "source": "cache"
}
```

`source` is `network` (just fetched), `cache` (within the 10-minute window), or
`stale-cache` (older, because a refresh failed or a rate-limit cooldown is
active — check `warnings`).

### When a reading cannot be trusted at all

If a window appears in `unreliable_windows`, the cached reading is older than
that window's own reset — the window has rolled over since, so the number is
too high by an unknown amount. This happens after a long gap with a broken or
expired token.

**Do not report such a number to the user as their current usage**, and do not
justify blocking work with it. Say the data is stale, and get a fresh reading
(fix auth if that is what is failing).

**A sub-10-minute-old reading is good enough to throttle on.** Utilization only
moves as tokens are spent, and the advisor already extrapolates forward using
the measured burn rate and charges `--in-flight` work against headroom.

Ask for fresh data only when a reset boundary has just passed, or after a long
stretch of heavy work:

```bash
python3 scripts/usage.py --fresh          # respects the 10-minute floor
```

**Never put `--fresh --force` in a loop.** It bypasses the floor, and this
endpoint answers abuse with 429s that persist for hours. If you need a hard
freshness guarantee, use `--max-age SECONDS`, which fails (exit 5) rather than
silently returning older data.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | OK / affordable / below threshold |
| 1 | Generic error |
| 2 | Not affordable, or threshold reached |
| 3 | Auth error — token missing or expired |
| 4 | Rate limited and no cached data available |
| 5 | Cached data older than the requested `--max-age` |

## When authentication fails (exit 3)

The stored Claude Code credential expires. This skill never writes to it and
never touches the refresh token, so it cannot repair it. Tell the user to run:

```bash
claude setup-token
```

then export the printed value as `CLAUDE_CODE_OAUTH_TOKEN`. That token is
long-lived, unlike the cached session credential. Starting any `claude` session
also refreshes the stored credential.

If a usable cache exists, the scripts serve it as `stale-cache` with a warning
rather than failing — so a bad token degrades gracefully instead of blocking.

## Tuning

Thresholds are per-plan and live in `scripts/thresholds.json`. To change them,
copy the keys you care about into `~/.claude/usage-thresholds.json`; that file
is merged over the defaults.

The plan is detected from `/api/oauth/profile` (cached for a day), **not** from
the stored credential — that credential's `subscriptionType` is written at login
and never corrected, so an upgraded account reports the old plan forever. If the
reported plan still looks wrong, pass `--plan max_5x` (or `pro`, `max_20x`).

See `docs/decision-model.md` for how headroom, burn rate, and in-flight work
combine.
