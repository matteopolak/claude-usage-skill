# The decision model

## What it is

The logic in `skills/claude-usage/scripts/advisor.py` that turns a usage
snapshot into an answer to *"can I afford this workload right now?"* — rather
than leaving a caller to eyeball a percentage.

## Why a percentage is not enough

A single number cannot support the decision:

- **Time matters.** 92% with ten minutes left in the window is fine; the same
  92% with four hours left is trouble.
- **The workload matters.** A one-line edit and a twelve-agent fan-out are not
  the same question.
- **The plan matters.** `utilization` is normalised against your own ceiling, so
  80% is the same *fraction* everywhere — but the absolute headroom behind the
  remaining 20% is much larger on Max than on Pro.
- **What is already running matters.** With six agents in flight, real usage is
  already above whatever the last reading said.

## How it works

### Three inputs

**1. Headroom** — `remaining = 100 - effective_utilization`.

**2. Burn rate** — percentage points consumed per hour, derived from the sample
history the cache accumulates for free (`history-*.json`). Only samples since
the most recent window reset are used, so a rollover reads as a new window
rather than as a large negative slope. Needs at least two samples spanning
120 seconds; otherwise it is reported as `null` and simply not used.

Burn rate feeds two things:

- **Drift correction.** The cache is up to ten minutes old by design, so the
  reading is extrapolated forward: `utilization + burn × cache_age_hours`.
- **Overrun penalty.** `projected_at_reset = utilization + burn × hours_to_reset`.
  If that exceeds 100, the current pace already blows through the window, and
  piling on parallel work makes it worse — so the overrun is charged against
  headroom (capped by `max_overrun_penalty_pct`). This is what stops the tool
  from cheerfully approving a fan-out while simultaneously reporting that usage
  projects to 160%.

**3. In-flight work** — `--in-flight N` charges `N × in_flight_cost_pct`
against headroom before deciding.

Together:

```
effective = utilization
          + burn × cache_age_hours        (drift)
          + overrun_penalty               (pace already overruns the window)
          + in_flight × in_flight_cost_pct
```

### Workload classes

| Class | Meaning |
|---|---|
| `light` | Single short query or edit |
| `moderate` | Normal iterative coding |
| `heavy` | Long batch, large refactor, deep single-agent run |
| `fanout:N` | N parallel agents — cost scales with N |

`light` / `moderate` / `heavy` are allowed while `effective` is below that
class's ceiling. `fanout` is capacity-based:

```
usable     = max(0, fanout_ceiling - effective)
max_agents = min(floor(usable / agent_cost_pct), max_agents_cap)
```

so the answer degrades to a smaller number rather than a flat refusal.

### Imminent reset

If the window resets within `reset_grace_seconds` (default 15 minutes) and
utilization is below the hard stop, ceilings are relaxed and `max_agents` opens
to the cap. The reasoning is that the cost of being wrong is bounded by a few
minutes of waiting. The overrun penalty is also skipped — there is nothing left
to overrun.

This is what makes 93%-with-8-minutes-left green while 93%-with-4-hours-left is
not.

### Hard stop

At or above `hard_stop` (default 99%) every workload returns `wait`, regardless
of anything else.

### Verdicts

| Verdict | Meaning |
|---|---|
| `ok` | Proceed |
| `reduce` | Requested fan-out too large; `max_parallel_agents` is what fits |
| `hold` | No new work of this class; finish what is running |
| `wait` | At the hard stop; wrap up or block on the reset |

## How to change it

Tuning happens in `skills/claude-usage/scripts/thresholds.json` — **do not edit
the Python for a threshold change.** Copy the keys you care about into
`~/.claude/usage-thresholds.json`, which is deep-merged over the defaults:

```json
{ "plans": { "max_5x": { "ceilings": { "fanout": 85.0 } } } }
```

| Key | Effect |
|---|---|
| `ceilings.{light,moderate,heavy,fanout}` | Effective utilization must be below this |
| `agent_cost_pct` | Assumed share of the window one fanned-out agent consumes |
| `in_flight_cost_pct` | Charged per already-running agent |
| `max_agents_cap` | Hard ceiling on recommended parallelism |
| `global.hard_stop` | Above this, everything returns `wait` |
| `global.reset_grace_seconds` | How near a reset counts as "imminent" |
| `global.max_overrun_penalty_pct` | Cap on the pace penalty |

Defaults for Max 5x — fan-out stays viable past 80%, gets cautious past 90%:

| Utilization | Posture |
|---|---|
| < 80% | Anything, full fan-out |
| 80–90% | Fan-out fine, sized to headroom |
| 90–95% | Finish what is running; no new heavy work or fan-out |
| 95–99% | Single-agent only; checkpoint and converge |
| ≥ 99% | Stop or wait for reset |

Pro is roughly ten points tighter at each step, with a much larger
`agent_cost_pct` because its pool is smaller.

### Gotchas

- **Never trust the credential blob for the plan.** Its `subscriptionType` and
  `rateLimitTier` are written at login and are *never corrected afterwards*: an
  account upgraded Pro → Max keeps reporting `pro` and `default_claude_ai`
  indefinitely, even on a freshly refreshed token. `claude auth status` repeats
  the same wrong value. Detection therefore uses `/api/oauth/profile`
  (`organization.rate_limit_tier`, e.g. `default_claude_max_5x`), cached for 24
  hours, and only falls back to the blob if that request fails. If the plan
  still looks wrong, pass `--plan max_5x` or pin `default_plan` in the override
  file.
- **Costs are heuristics, not measurements.** `agent_cost_pct` is a guess about
  how much a subagent burns. If the advice feels consistently wrong, tune that
  number first — it drives both fan-out sizing and the in-flight charge.
- Burn rate is unavailable on a cold cache (fewer than two samples). Everything
  still works; drift correction and the overrun penalty are simply skipped.

## Dependencies

`usage_client` for the snapshot, history, and `Window` enum. Standard library
otherwise. Tests in `test_advisor.py` cover the model against synthetic
snapshots, since these situations cannot be reproduced on demand against a live
account.
