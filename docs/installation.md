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
claude plugin marketplace add ./
claude plugin install claude-usage@claude-usage-skill
```

### From the UI

Open plugin settings, add `matteopolak/claude-usage-skill` as a marketplace,
then install **claude-usage** from it.

Verify:

```bash
claude plugin list
```

## Dependencies

`bash`, `curl`, and `jq`. curl and bash ship with macOS and most Linux
distributions; **jq does not ship with macOS**:

```bash
brew install jq
```

The scripts check for both at startup and name what is missing.

## Authentication

The scripts read your existing Claude credential — they never write to it and
never touch your refresh token.

Credentials are resolved in this order:

1. `CLAUDE_CODE_OAUTH_TOKEN`
2. macOS Keychain (`Claude Code-credentials`)
3. `~/.claude/.credentials.json`
4. GNOME Keyring (`secret-tool`)

The stored token is short-lived — roughly eight hours — and Claude Code
refreshes it in the background as you use it, including the desktop app. It
lapses during long gaps in usage, which shows up as exit code 3.

### A credential that does not lapse

```bash
claude setup-token
echo 'export CLAUDE_CODE_OAUTH_TOKEN=<printed token>' >> ~/.zshrc
```

This is worth doing if you want the scripts to keep working across days without
having to open Claude Code first.

If a credential is expired or missing, the scripts exit **3** and print how to
fix it. When a usable cache exists they serve it with a warning instead of
failing outright.

## Configuration

| Variable | Purpose |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | Token override; highest priority |
| `CLAUDE_CONFIG_DIR` | Alternate config dir; also changes the keychain service name |
| `CLAUDE_USAGE_STATE_DIR` | Cache/backoff/history location (default `$TMPDIR/claude-usage`) |

There is nothing else to configure. The scripts report numbers; there are no
thresholds or policy to tune.

## Verify

```bash
cd skills/claude-usage/scripts

./usage.sh                        # should print your 5h and 7d usage
./usage.sh --json                 # check the `cache` block looks sane
./usage_gate.sh --threshold 90    # exit 0 or 2

./test.sh                         # 42 assertions, no network needed
```

Compare `usage.sh` against `/usage` in a Claude Code session — the numbers
should match, allowing for up to ten minutes of cache age.

## Uninstall

```bash
claude plugin uninstall claude-usage
claude plugin marketplace remove claude-usage-skill
rm -rf "${TMPDIR:-/tmp}/claude-usage"     # cached usage, history, backoff state
```
