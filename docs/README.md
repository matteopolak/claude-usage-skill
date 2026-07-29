# Documentation

Docs for the `claude-usage` plugin — reading Claude subscription usage and
gating work on it.

| Doc | What it covers |
|---|---|
| [installation.md](installation.md) | Installing the plugin, authenticating, dependencies, verifying |
| [usage-api.md](usage-api.md) | The undocumented `/api/oauth/usage` and `/api/oauth/profile` endpoints: headers, response shape, auth sources, rate-limit behaviour |
| [scripts.md](scripts.md) | `usage.sh` and `usage_gate.sh` flags, exit codes, and recipes |

## Start here

- **Just installed it?** → [installation.md](installation.md)
- **Want to script against it?** → [scripts.md](scripts.md)
- **Getting 429s, auth errors, or a wrong plan?** → [usage-api.md](usage-api.md)

## The three things worth knowing up front

1. **The endpoint is undocumented and aggressively rate limited.** Responses are
   cached for 10 minutes and the `User-Agent` header is mandatory. Both are
   explained in [usage-api.md](usage-api.md).
2. **The scripts report; they do not decide.** You get level, time left, and
   burn rate. How much work is safe depends on what you are about to do, which
   the caller knows and a script cannot.
3. **Run the waiting modes in the background.** `--wait-for-reset` can sleep for
   hours; it should never hold a turn open.
