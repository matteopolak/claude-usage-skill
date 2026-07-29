# Installation

## What it is

How to install the `claude-usage` plugin, authenticate it, and verify it works.
The repository is both a plugin and a single-plugin marketplace, so it installs
from the CLI or the UI without extra scaffolding.

## Install

### From the CLI

```bash
claude plugin marketplace add matteopolak/claude-usage-skill
claude plugin install claude-usage@claude-usage-skill
```

### From a local checkout

```bash
claude plugin marketplace add /path/to/claude-usage-skill
claude plugin install claude-usage@claude-usage-skill
```

### From the UI

Open plugin settings, add `matteopolak/claude-usage-skill` as a marketplace,
then install **claude-usage** from it.

Verify:

```bash
claude plugin list
```

## Authentication

The scripts read your existing Claude credential — they never write to it and
never touch your refresh token.

### Recommended: a long-lived token

```bash
claude setup-token
```

Export the printed value so every shell and every Claude session can see it:

```bash
echo 'export CLAUDE_CODE_OAUTH_TOKEN=<printed token>' >> ~/.zshrc
```

This is the most reliable option, and the **only** reliable one if you use the
Claude Code **desktop app** — the desktop app keeps its live credential in
Electron's encrypted storage, not in the macOS Keychain. Any keychain entry you
have may be a stale leftover from an earlier login or an earlier plan.

### Otherwise

Credentials are resolved in this order:

1. `CLAUDE_CODE_OAUTH_TOKEN`
2. macOS Keychain (`Claude Code-credentials`)
3. `~/.claude/.credentials.json`
4. GNOME Keyring (`secret-tool`)

Starting any `claude` CLI session refreshes the stored credential.

If a credential is expired or missing, the scripts exit **3** and print how to
fix it. When a usable cache exists they serve it with a warning instead of
failing outright.

## Python

Requires **Python 3.11+**. macOS ships 3.9 as `/usr/bin/python3`, which is too
old — `datetime.fromisoformat()` there cannot parse the `Z`-suffixed timestamps
the API returns.

The scripts handle this themselves: `_bootstrap.py` re-execs into the newest
available `python3.11`–`python3.14`, checking `/opt/homebrew/bin`,
`/usr/local/bin`, and `/opt/local/bin` even when they are absent from `PATH`.

If you have Homebrew Python installed but not on `PATH` (common — `brew`
installs to `/opt/homebrew/bin`, which some shell profiles never add), the
cleaner permanent fix is:

```bash
echo 'export PATH="/opt/homebrew/bin:$PATH"' >> ~/.zshrc
```

Otherwise install one:

```bash
brew install python@3.13
```

## Configuration

| Variable | Purpose |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | Token override; highest priority |
| `CLAUDE_CONFIG_DIR` | Alternate config dir; also changes the keychain service name |
| `CLAUDE_USAGE_STATE_DIR` | Cache/backoff/history location (default `$TMPDIR/claude-usage`) |
| `CLAUDE_USAGE_THRESHOLDS` | Path to a thresholds override file |

Tuning lives in `~/.claude/usage-thresholds.json`, deep-merged over the bundled
defaults. Pin your plan there if auto-detection is wrong:

```json
{ "default_plan": "max_5x" }
```

See [decision-model.md](decision-model.md) for every knob.

## Verify

```bash
cd skills/claude-usage/scripts

python3 usage.py                      # should print your 5h and 7d usage
python3 usage.py --json               # check the `cache` block looks sane
python3 usage_gate.py --workload fanout:4   # exit 0 or 2, with a reason

python3 -m unittest discover -p "test_*.py"   # 63 tests, no network needed
```

Compare `usage.py` against `/usage` in a Claude Code session — the numbers
should match, allowing for up to ten minutes of cache age.

## Uninstall

```bash
claude plugin uninstall claude-usage
claude plugin marketplace remove claude-usage-skill
rm -rf "${TMPDIR:-/tmp}/claude-usage"     # cached usage, history, backoff state
```
