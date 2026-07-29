# claude-usage

A Claude Code plugin that reads your subscription usage — the 5-hour session
window and the 7-day weekly quota — and decides whether to start, shrink, or
postpone work.

There is no supported way to get this programmatically today. `claude` has no
`usage` subcommand, and the feature requests for one
([#44328](https://github.com/anthropics/claude-code/issues/44328),
[#32796](https://github.com/anthropics/claude-code/issues/32796)) are still
open. This plugin reads the same undocumented endpoint Claude Code's own
statusline uses, and wraps it in something safe to call from an agent loop.

## Install

```bash
claude plugin marketplace add matteopolak/claude-usage-skill
claude plugin install claude-usage@claude-usage-skill
```

Then authenticate — recommended for everyone, and **required** if you use the
desktop app:

```bash
claude setup-token
echo 'export CLAUDE_CODE_OAUTH_TOKEN=<printed token>' >> ~/.zshrc
```

Requires Python 3.11+. See [docs/installation.md](docs/installation.md).

## Use

Ask whether a workload is affordable, rather than eyeballing a percentage:

```bash
usage_gate.py --workload fanout:8 --in-flight 2
```

```
verdict: reduce (plan Max 5x, max parallel agents 5)
fan-out of 8 is too large; 5 fits. 24% headroom on five_hour,
burning 23.5%/h with 1h41m left, projects to 101% at reset;
2 agent(s) in flight charged against headroom.
```

Exit `0` means go, `2` means don't — and the output names the fan-out that
*would* fit, so work scales down instead of stopping.

Read the numbers directly:

```bash
usage.py                                        # human summary
usage.py --json                                 # machine readable
usage.py --window five_hour --field utilization # -> 62.00
```

Block until it's safe:

```bash
usage_gate.py --wait-for-reset                  # park until the window rolls over
usage_gate.py --threshold 99 --wait-for-reset   # only wait if actually at 99%
usage_gate.py --threshold 90 --watch            # run until usage hits 90%, then stop
```

## Why not just a percentage

One number can't answer the question. 92% with ten minutes left in the window is
fine; 92% with four hours left is not. A one-line edit isn't a twelve-agent
fan-out. And 80% on Max leaves far more absolute headroom than 80% on Pro.

So the model combines **headroom**, **burn rate** (measured from the cache
history, used both to extrapolate past a stale reading and to penalise a pace
that already overruns the window), and **work already in flight** — then answers
about a specific workload class on your specific plan.

Thresholds live in [`thresholds.json`](skills/claude-usage/scripts/thresholds.json)
and are overridable from `~/.claude/usage-thresholds.json`. Nothing is hardcoded
in the Python.

## Rate limiting

The endpoint is undocumented and answers abuse with 429s that carry no
`Retry-After` and can persist for hours. So:

- responses are cached for **10 minutes**, shared across every session on the
  machine, with a stampede lock
- the mandatory `User-Agent: claude-code/<version>` header is enforced in code —
  omitting it is the usual reason third-party tools break
- 429s trigger a persisted backoff ladder (3 → 6 → 12 → 15 min) that a fresh
  process cannot reset

Every response carries a `cache` block saying how old it is and when a refresh
is possible, so the agent never has to guess whether it is acting on stale data.

## Docs

[docs/README.md](docs/README.md) — installation, the API, the decision model,
and the script reference.

## Caveats

This depends on undocumented endpoints that can change or disappear without
notice. `agent_cost_pct` is a heuristic, not a measurement; tune it if the
advice feels off.

Plan detection deliberately ignores the stored credential's `subscriptionType`,
which is written at login and never corrected — an account upgraded from Pro to
Max reports `pro` forever, as does `claude auth status`. It reads
`/api/oauth/profile` instead. Override with `--plan` if it still looks wrong.

## License

MIT
