# The usage API

## What it is

`GET https://api.anthropic.com/api/oauth/usage` is an **undocumented** endpoint
that returns subscription quota utilization for the signed-in Claude account. It
is what Claude Code's own `/usage` view and statusline read from. It is not part
of the public API, has no published contract, and can change or disappear
without notice.

It is **not** the Admin API (`/v1/organizations/{id}/usage_report/messages`).
That one requires an `sk-ant-admin…` key, applies to API organisations, and
reports token spend and cost — not subscription session windows. If you are on a
Pro or Max subscription, the Admin API cannot tell you how close you are to your
session limit.

## How it works

### Request

```
GET https://api.anthropic.com/api/oauth/usage
Authorization: Bearer <oauth_access_token>
anthropic-beta: oauth-2025-04-20
User-Agent: claude-code/<version>
Accept: application/json
```

> **The `User-Agent` is mandatory.** Without a `claude-code/<version>` value you
> are routed into an aggressively rate-limited bucket that returns 429s more or
> less permanently. This is the single most common way third-party tools break
> against this endpoint. See
> [#31637](https://github.com/anthropics/claude-code/issues/31637) and
> [#30930](https://github.com/anthropics/claude-code/issues/30930).
>
> `usage_client.build_headers()` raises rather than send a request without it.

### Response

```json
{
  "five_hour":        { "utilization": 8.0,  "resets_at": "2026-07-28T21:00:00Z" },
  "seven_day":        { "utilization": 77.0, "resets_at": "2026-08-02T19:00:00Z" },
  "seven_day_opus":   null,
  "seven_day_sonnet": null,
  "extra_usage": {
    "is_enabled": false,
    "monthly_limit": null,
    "used_credits": null,
    "utilization": null
  }
}
```

| Field | Meaning |
|---|---|
| `five_hour` | The rolling session window. This is the one that interrupts work. |
| `seven_day` | Weekly allowance across all models. |
| `seven_day_opus` / `seven_day_sonnet` | Per-model weekly buckets. `null` when unused — treat as absent, not as zero. |
| `extra_usage` | Pay-as-you-go credits. `monthly_limit` and `used_credits` are in **cents**. |

`utilization` is a percentage from 0 to 100, normalised against *your own plan's*
ceiling. 80% means the same fraction on Pro and on Max — but the absolute
headroom behind that 20% is far larger on Max, which is why the decision model
scales its advice by plan.

`resets_at` is an ISO 8601 UTC timestamp.

### Errors

Failures can arrive either as an HTTP status or as a 200 with an error envelope,
so both are handled:

```json
{ "type": "error", "error": { "type": "authentication_error", "message": "..." } }
```

429s carry **no `Retry-After`** and can persist for hours, which is why the
client enforces a 10-minute floor and a persisted backoff ladder rather than
retrying eagerly.

## Authentication

Token resolution order (`usage_client.get_credentials()`):

1. `CLAUDE_CODE_OAUTH_TOKEN` environment variable
2. macOS Keychain, service `Claude Code-credentials`
3. `$CLAUDE_CONFIG_DIR/.credentials.json` (defaults to `~/.claude/`)
4. GNOME Keyring via `secret-tool`

When `CLAUDE_CONFIG_DIR` is set, the keychain service name gains a suffix:
`Claude Code-credentials-<sha256(CLAUDE_CONFIG_DIR)[:8]>`.

The stored blob looks like:

```json
{ "claudeAiOauth": {
    "accessToken": "sk-ant-oat01-…",
    "expiresAt": 1783597937862,
    "subscriptionType": "max_5x",
    "refreshToken": "…"
} }
```

`expiresAt` is milliseconds since the epoch. The client checks it **before**
making a request, so an expired credential fails locally and instantly instead
of burning a rate-limited call.

### The desktop app does not use these sources

If you run Claude Code through the **desktop app** (`CLAUDE_CODE_ENTRYPOINT=claude-desktop`),
your live credential is held in Electron's encrypted storage, not in the keychain
entry above. Any keychain entry you do have may be a stale leftover from a
previous login or a previous plan — it can even report the wrong
`subscriptionType`.

For desktop users, the reliable route is an explicit long-lived token:

```bash
claude setup-token
export CLAUDE_CODE_OAUTH_TOKEN=<printed token>
```

## The profile endpoint (plan detection)

```
GET https://api.anthropic.com/api/oauth/profile
```

Same headers as the usage endpoint. This is the **only** trustworthy source for
which plan an account is on:

```json
{
  "account":      { "has_claude_max": true, "has_claude_pro": false, "...": "..." },
  "organization": {
    "organization_type": "claude_max",
    "rate_limit_tier": "default_claude_max_5x",
    "has_extra_usage_enabled": false,
    "subscription_status": "active"
  }
}
```

> **The credential blob lies about the plan.** Its `subscriptionType` and
> `rateLimitTier` are written when you log in and are never corrected. An
> account upgraded from Pro to Max reports `subscriptionType: "pro"` and
> `rateLimitTier: "default_claude_ai"` forever — on a *freshly refreshed*
> token, and `claude auth status` reports the same wrong value. This is not
> staleness that a re-login fixes.
>
> `detect_plan_hint()` therefore prefers `organization.rate_limit_tier`, cached
> for 24 hours (`PROFILE_TTL_SECONDS`), and falls back to the blob only if the
> request fails. Plan detection is entirely non-fatal — it never breaks a usage
> read.

Known tier values, mapped via `aliases` in `thresholds.json`:

| `rate_limit_tier` | Plan |
|---|---|
| `default_claude_ai` | Pro |
| `default_claude_max_5x` | Max 5x |
| `default_claude_max_20x` | Max 20x |

`/api/oauth/account` also exists and returns organisation memberships;
`/api/oauth/me`, `/organizations`, and `/subscription` return 404.

### Why there is no automatic refresh

The stored blob contains a `refreshToken`, and it would be technically possible
to exchange it for a new access token. This tool deliberately does not, because
refresh tokens rotate: if the exchange succeeds but the write-back fails, the
stored refresh token is dead and you are logged out of Claude Code.

Reading credentials is safe; writing them is not worth the risk. On expiry the
scripts fail with exit code 3 and tell the user how to fix it.

## How to change it

- Endpoint, headers, and TTL constants are at the top of
  `skills/claude-usage/scripts/usage_client.py`.
- If the response gains a field, add it to `_parse_window` / `_parse_extra` and
  to `Window` if it is a new quota window. Parsing is deliberately defensive —
  a missing or `null` key must degrade, never raise.
- If Anthropic ships an official endpoint or a `claude usage` command, swap the
  body of `http_get_usage()`; nothing above it depends on the transport.

## Configuration

| Variable | Purpose |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | Token override; highest priority |
| `CLAUDE_CONFIG_DIR` | Alternate config dir; also changes the keychain service name |
| `CLAUDE_USAGE_STATE_DIR` | Where cache/backoff/history live (default `$TMPDIR/claude-usage`) |
| `CLAUDE_USAGE_THRESHOLDS` | Path to a thresholds override file |

## Dependencies

Python 3.11+ standard library only — no third-party packages. `security`
(macOS) or `secret-tool` (Linux) are used opportunistically for credential
lookup, and `claude` is used to detect the CLI version for the User-Agent.

## Related issues

- [#44328](https://github.com/anthropics/claude-code/issues/44328) — feature request for a `claude usage` command
- [#32796](https://github.com/anthropics/claude-code/issues/32796) — expose Max plan limits via API/SDK
- [#21943](https://github.com/anthropics/claude-code/issues/21943) — request for a local usage cache file
- [#31637](https://github.com/anthropics/claude-code/issues/31637), [#30930](https://github.com/anthropics/claude-code/issues/30930) — the 429 / User-Agent behaviour
