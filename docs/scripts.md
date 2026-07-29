# Scripts reference

## What it is

Two entry points in `skills/claude-usage/scripts/`:

- **`usage.sh`** — report usage: level, time left, and pace.
- **`usage_gate.sh`** — exit on or block until a usage threshold.

Both share `_common.sh` (auth, fetch, cache, burn rate).

Neither makes judgements. They report numbers and enforce thresholds you pick;
deciding what is safe for a given piece of work belongs to the caller.

## Exit codes

Shared across both scripts (defined in `_common.sh`):

| Code | Meaning |
|---|---|
| 0 | OK / below threshold |
| 1 | Generic error |
| 2 | Threshold reached |
| 3 | Auth error — refresh failed or the refresh token is dead |
| 4 | Rate limited and no cached data available |
| 5 | Cached data older than the requested `--max-age` |

Exit 2 is a *result*, not a failure — it is how the gate says "yes, that
threshold is crossed".

## `usage.sh`

```bash
usage.sh [--window W] [--field F] [--json] [--fresh [--force]]
         [--max-age SECONDS] [--quiet]
```

| Flag | Purpose |
|---|---|
| `--window` | `five_hour`, `seven_day`, `seven_day_opus`, `seven_day_sonnet`, `extra_usage`, `all` (default) |
| `--field` | Print one bare value: `utilization`, `remaining`, `resets_at`, `resets_in`, `burn_rate`, `exhausts_in`, `age`. Requires a specific `--window` |
| `--json` | Machine-readable; always includes the `cache` block |
| `--fresh` | Prefer live data; still respects the 10-minute floor |
| `--force` | With `--fresh`, ignore the floor. **Never in a loop** |
| `--max-age` | Exit 5 rather than return data older than this |

### What a window report contains

```json
"five_hour": {
  "utilization": 56.0,
  "remaining": 44.0,
  "resets_at": "2026-07-29T08:29:59Z",
  "resets_in_seconds": 13550,
  "resets_in": "3h45m",
  "present": true,
  "reset_elapsed": false,
  "burn_rate_pct_per_hour": 67.5,
  "exhausts_in_seconds": 2346,
  "exhausts_in": "39m",
  "exhausts_before_reset": true
}
```

- `burn_rate_pct_per_hour` — percentage points consumed per hour, measured from
  the cached sample history. `null` when there is not enough history (fewer than
  two samples, or spanning under 120 seconds).
- `exhausts_in_seconds` — how long `remaining` lasts at that pace.
- `exhausts_before_reset` — whether you will hit the limit before the window
  rolls over. This is usually the number worth acting on.

Burn rate over a short span extrapolates aggressively; treat it as direction,
not a promise.

## `usage_gate.sh`

```bash
usage_gate.sh [--window W] [--threshold PCT] [--watch]
              [--wait-for-reset] [--wait-below PCT]
              [--interval SECONDS] [--timeout SECONDS] [--json] [--quiet]
```

| Flag | Purpose |
|---|---|
| `--threshold PCT` | Exit 2 when utilization >= PCT |
| `--watch` | Poll until `--threshold` is crossed, then exit 2 |
| `--wait-for-reset` | Sleep until the window resets |
| `--wait-below PCT` | Block until utilization drops below PCT |
| `--interval` | Poll interval; floored at 600s |
| `--timeout` | Give up after this long, exit 1 |

`--wait-for-reset` sleeps toward the reset timestamp and re-verifies on waking,
so it is precise. `--watch` and `--wait-below` poll, and polling honours the
10-minute cache floor, so they can be up to 10 minutes late — a deliberate trade
against the endpoint's punitive rate limiting.

Combining `--threshold` with `--wait-for-reset` waits *only if* the threshold is
crossed; otherwise it returns 0 immediately.

## Recipes

```bash
# Pause a long batch when the session window is nearly gone.
for item in "${items[@]}"; do
  usage_gate.sh --threshold 95 --wait-for-reset --quiet
  process "$item"
done

# Stop a runaway loop once the session hits 99%.
usage_gate.sh --threshold 99 --watch && echo "budget exhausted"

# Branch on whether the current pace will outlast the window.
if [ "$(usage.sh --window five_hour --json | jq .five_hour.exhausts_before_reset)" = true ]; then
  echo "will run out before reset — scale down"
fi

# Fail loudly if the reading is not genuinely current.
usage.sh --json --max-age 120 || echo "no fresh data available"
```

## Stale readings that predate a reset

`--json` may include `unreliable_windows`, and each window carries
`reset_elapsed`. Both flag the same thing: the cached reading is older than that
window's `resets_at`, so the window has rolled over and the cached utilization
is too high by an unknown amount.

It cannot be corrected — a rollover tells you the old number is wrong, not what
the new one is — so it is surfaced rather than silently adjusted. It only
happens on a stale cache, which in practice means refreshes have been failing
(usually an expired token). Treat it as "refresh required", not as a usage
figure.

## How to change it

- Shared logic lives in `_common.sh`, sourced by both entry points. Constants
  (endpoints, cache TTL, backoff ladder) are at the top of that file.
- State is written atomically (temp file + `mv`) and every read tolerates a
  corrupt or truncated file by degrading to "no state". Keep it that way — these
  files are shared across concurrent sessions.
- Resist adding verdict logic. An earlier version scored workloads against
  per-plan ceilings and returned hold/reduce/wait; it was removed because the
  constants were guesses and the caller always knows more about the work than
  the script does. New signals should be *reported*, not acted on.
- Functions that need to return a value *and* set state (`cu_get_token`,
  `_cu_credential_blob`, `_cu_refresh_credentials`) return through globals, not
  stdout. `$(...)` runs them in a subshell, which silently discards the error
  message and the credential source. Do not "tidy" these into command
  substitution.
- Keep new output paths honest about staleness — anything user-facing should be
  able to say how old its data is.

## Dependencies

`bash`, `curl`, and `jq`. No runtime beyond that — `security` (macOS) or
`secret-tool` (Linux) are used opportunistically for credential lookup, and
`claude` is used to detect the CLI version for the User-Agent.

## Tests

```bash
cd skills/claude-usage/scripts
./test.sh
```

42 assertions covering duration and ISO parsing, the cache floor, burn-rate
maths (including reset detection), derived values, staleness flagging, the
backoff ladder, and corrupt-state handling. Everything runs against a seeded
cache in a temporary state directory, so no network and no touching your real
cache.
