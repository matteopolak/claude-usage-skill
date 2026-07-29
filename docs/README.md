# Documentation

Docs for the `claude-usage` plugin — reading Claude subscription usage and
gating work on it.

| Doc | What it covers |
|---|---|
| [installation.md](installation.md) | Installing the plugin, authenticating, the Python 3.11+ requirement, verifying |
| [usage-api.md](usage-api.md) | The undocumented `/api/oauth/usage` endpoint: headers, response shape, auth sources, rate-limit behaviour |
| [decision-model.md](decision-model.md) | How headroom, burn rate, and in-flight work combine into a verdict, and every tuning knob |
| [scripts.md](scripts.md) | `usage.py` and `usage_gate.py` flags, exit codes, and recipes |

## Start here

- **Just installed it?** → [installation.md](installation.md)
- **Want to script against it?** → [scripts.md](scripts.md)
- **Advice feels too cautious or too permissive?** → [decision-model.md](decision-model.md)
- **Getting 429s or auth errors?** → [usage-api.md](usage-api.md)

## The two things worth knowing up front

1. **The endpoint is undocumented and aggressively rate limited.** Responses are
   cached for 10 minutes and the `User-Agent` header is mandatory. Both are
   explained in [usage-api.md](usage-api.md).
2. **Ask about a workload, not a percentage.** `usage_gate.py --workload
   fanout:8 --in-flight 2` answers a question a bare number cannot. See
   [decision-model.md](decision-model.md).
