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

The scripts use your existing Claude credential, resolved in this order:

1. `CLAUDE_CODE_OAUTH_TOKEN`
2. macOS Keychain (`Claude Code-credentials`)
3. `~/.claude/.credentials.json`
4. GNOME Keyring (`secret-tool`)

The stored access token lives roughly eight hours. **The scripts renew it
automatically** — freshness is checked before every request, and an expired or
nearly-expired token is exchanged for a new one and written back where it came
from. A `--wait-for-reset` that runs for hours therefore keeps working.

Refresh tokens rotate, so this is done carefully: exchanges are serialised
across processes, the credential is re-read first in case Claude Code already
refreshed it, and the new token is backed up to the state directory before the
write-back so nothing is lost if storing it fails. See
[usage-api.md](usage-api.md#automatic-refresh).

Set `CLAUDE_USAGE_NO_REFRESH=1` to turn this off.

### A credential that never needs refreshing

```bash
claude setup-token
echo 'export CLAUDE_CODE_OAUTH_TOKEN=<printed token>' >> ~/.zshrc
```

This mints a different kind of token — long-lived (about a year) with no refresh
token — and takes priority over everything else. Worth doing for unattended or
long-running use, since it removes the refresh machinery from the picture
entirely.

Exit code **3** now means the refresh token itself is dead; sign in again with
`claude auth login`. When a usable cache exists the scripts serve it with a
warning instead of failing outright.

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
