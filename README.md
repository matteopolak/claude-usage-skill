# claude-usage

A Claude Code plugin that reads your subscription usage — the 5-hour session
window and the 7-day weekly quota — plus how much time each window has left and
how fast you are burning it.

There is no supported way to get this today. `claude` has no `usage` subcommand,
and the feature requests for one
([#44328](https://github.com/anthropics/claude-code/issues/44328),
[#32796](https://github.com/anthropics/claude-code/issues/32796)) are still
open. This plugin reads the same undocumented endpoint Claude Code's own
statusline uses, and wraps it in something safe to call from an agent loop.

## Install

```bash
claude plugin marketplace add matteopolak/claude-usage-skill
claude plugin install claude-usage@claude-usage-skill
```

Needs `bash`, `curl`, and `jq` (`brew install jq` — macOS does not ship it).
See [docs/installation.md](docs/installation.md).

## Use

```bash
usage.sh
```

```
usage as of 00:41 (7m ago) · refreshable in 2m · plan Max 5x

five_hour           56.0%  (resets in 3h41m)   +67.5%/h, empty in ~39m ← before reset
seven_day           48.0%  (resets in 1d19h)   +6.9%/h, empty in ~7h30m ← before reset
```

Machine-readable, or a single value for scripting:

```bash
usage.sh --json
usage.sh --window five_hour --field utilization   # 56.0
usage.sh --window five_hour --field exhausts_in   # 2346
```

Block until it is safe to continue:

```bash
usage_gate.sh --threshold 90                  # exit 2 if at/above 90%
usage_gate.sh --wait-for-reset                # park until the window rolls over
usage_gate.sh --threshold 99 --wait-for-reset # only wait if actually at 99%
usage_gate.sh --threshold 90 --watch          # run until usage hits 90%, then stop
```

## It reports; you decide

There is no verdict, no "safe/unsafe", no per-plan policy. How much work is safe
depends on what you are about to start — which the caller knows and a script
cannot guess.

What you get instead is the three numbers that matter: **how much is left**,
**how long the window has**, and **how fast it is going**. `exhausts_before_reset`
combines them into the one signal usually worth acting on — whether the current
pace will hit the limit before the window rolls over.

An earlier version did score workloads against per-plan ceilings and returned
hold/reduce/wait verdicts. It was removed: the constants were guesses, and
pacing yourself buys nothing anyway. The window is a fixed quota, so running out
early just means waiting early — there is no prize for landing exactly at the
reset. What actually hurts is being cut off mid-task, and that is a question
about the work you are about to do.

## Rate limiting

The endpoint is undocumented and answers abuse with 429s that carry no
`Retry-After` and can persist for hours. So:

- responses are cached for **10 minutes**, shared across every session on the
  machine, with a stampede lock
- the mandatory `User-Agent: claude-code/<version>` header is always sent —
  omitting it is the usual reason third-party tools break against this endpoint
- 429s trigger a persisted backoff ladder (3 → 6 → 12 → 15 min) that a fresh
  process cannot reset

Every response carries a `cache` block saying how old it is and when a refresh
is possible, so a caller never has to guess whether it is acting on stale data.

## Docs

[docs/README.md](docs/README.md) — installation, the API, and the script
reference.

## Caveats

This depends on undocumented endpoints that can change or disappear without
notice.

Burn rate is measured from cached samples, so a rate derived from a few minutes
extrapolates aggressively — treat it as direction, not a promise.

Tokens are renewed automatically when they expire, which means the scripts
write back to your stored credential. Refresh tokens rotate, so this is
serialised across processes and backed up before the write-back; set
`CLAUDE_USAGE_NO_REFRESH=1` to opt out, or use `claude setup-token` for a
long-lived token that never needs it.

Plan detection deliberately ignores the stored credential's `subscriptionType`,
which is written at login and never corrected — an account upgraded from Pro to
Max reports `pro` forever, as does `claude auth status`. It reads
`/api/oauth/profile` instead.

## License

MIT
