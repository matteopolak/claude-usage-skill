# Scripts reference

## What it is

Two entry points in `skills/claude-usage/scripts/`:

- **`usage.py`** — report usage, or explain an affordability verdict.
- **`usage_gate.py`** — gate on usage, or block until conditions are met.

Both share `usage_client.py` (auth, fetch, cache) and `advisor.py` (the
decision model).

## Exit codes

Shared across both scripts (`usage_client.ExitCode`):

| Code | Meaning |
|---|---|
| 0 | OK / affordable / below threshold |
| 1 | Generic error |
| 2 | Not affordable, or threshold reached |
| 3 | Auth error — token missing or expired |
| 4 | Rate limited and no cached data available |
| 5 | Cached data older than the requested `--max-age` |

Exit 2 is a *result*, not a failure — it is how the gate says "no".

## `usage.py`

```bash
usage.py [--window W] [--field F] [--json] [--fresh [--force]]
         [--max-age SECONDS] [--quiet]
         [--advise --workload CLASS [--in-flight N] [--plan PLAN]]
```

| Flag | Purpose |
|---|---|
| `--window` | `five_hour` (default report covers all), `seven_day`, `seven_day_opus`, `seven_day_sonnet`, `extra_usage`, `all` |
| `--field` | Print one bare value: `utilization`, `remaining`, `resets_at`, `resets_in`, `age`. Requires a specific `--window` |
| `--json` | Machine-readable, always includes the `cache` block |
| `--fresh` | Prefer live data; still respects the 10-minute floor |
| `--force` | With `--fresh`, ignore the floor. **Never in a loop** |
| `--max-age` | Exit 5 rather than return data older than this |
| `--advise` | Report a verdict instead of raw numbers |

```bash
usage.py                                          # human summary
usage.py --json                                   # everything, machine readable
usage.py --window five_hour --field utilization   # -> 62.00
usage.py --advise --workload fanout:8 --in-flight 2 --json
```

## `usage_gate.py`

```bash
usage_gate.py [--window W]
              [--workload CLASS [--in-flight N] [--plan PLAN]]
              [--threshold PCT] [--watch]
              [--wait-for-reset] [--wait-below PCT]
              [--interval SECONDS] [--timeout SECONDS] [--json] [--quiet]
```

### Asking

| Flag | Purpose |
|---|---|
| `--workload` | `light`, `moderate`, `heavy`, `fanout[:N]` — the affordability question |
| `--in-flight` | Agents already running, charged against headroom |
| `--plan` | Override plan detection (`max_5x`, `max_20x`, `pro`) |
| `--threshold` | Raw percentage gate; bypasses the decision model |

### Blocking

| Flag | Purpose |
|---|---|
| `--watch` | Poll until `--threshold` is crossed, then exit 2 |
| `--wait-for-reset` | Sleep until the window resets |
| `--wait-below PCT` | Block until utilization drops below PCT |
| `--interval` | Poll interval; floored at 600s |
| `--timeout` | Give up after this long, exit 1 |

`--wait-for-reset` sleeps toward the reset timestamp and re-verifies on waking,
so it is precise. `--watch` and `--wait-below` poll, and polling honours the
10-minute cache floor, so they can be up to 10 minutes late. That is a
deliberate trade against the endpoint's punitive rate limiting.

Combining `--threshold` with `--wait-for-reset` waits *only if* the threshold is
crossed — otherwise it returns 0 immediately.

## Recipes

```bash
# Scale a fan-out to what actually fits.
if ! usage_gate.py --workload fanout:8 --quiet; then
  N=$(usage.py --advise --workload fanout:8 --json | jq .max_parallel_agents)
  echo "reducing to $N agents"
fi

# Long batch: pause at 95%, resume after the window resets.
for item in "${items[@]}"; do
  usage_gate.py --threshold 95 --wait-for-reset --quiet
  process "$item"
done

# Stop a runaway loop once the session hits 99%.
usage_gate.py --threshold 99 --watch && echo "budget exhausted"

# Fail loudly if the reading is not genuinely current.
usage.py --json --max-age 120 || echo "no fresh data available"
```

## Stale readings that predate a reset

`--json` may include `unreliable_windows`, and each window carries
`reset_elapsed`. Both flag the same situation: the cached reading is older than
that window's own `resets_at`, so the window has rolled over and the cached
utilization is too high by an unknown amount.

It cannot be corrected — a rollover tells you the old number is wrong, not what
the new one is — so it is surfaced rather than silently adjusted. It only occurs
on a stale cache, which in practice means the refresh has been failing (usually
an expired token). Treat it as "refresh required", not as a usage figure.

## How to change it

- Both entry points **must stay parseable on Python 3.9**. They `import
  _bootstrap` first, which re-execs into a 3.11+ interpreter; a `match`
  statement or other 3.10+ syntax in these two files would raise `SyntaxError`
  before that shim can run. Modern syntax is fine in `usage_client.py` and
  `advisor.py`, which are imported afterwards.
- Adding a flag that changes *what is decided* belongs in `advisor.py`; a flag
  that changes *what is printed* belongs in the entry point.
- Keep new output paths honest about staleness — anything user-facing should be
  able to say how old its data is.

## Dependencies

Python 3.11+ standard library only. `_bootstrap.py` locates a suitable
interpreter, including `/opt/homebrew/bin` when it is missing from `PATH`.

## Tests

```bash
cd skills/claude-usage/scripts
python3 -m unittest discover -p "test_*.py" -v
```

`test_advisor.py` covers the decision model against synthetic snapshots;
`test_client.py` covers the cache floor, backoff ladder, staleness reporting,
and credential parsing with the network stubbed.
