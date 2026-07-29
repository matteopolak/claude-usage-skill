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
> `cu_curl()` in `_common.sh` always sets it; there is no code path that omits it.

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
headroom behind that 20% is far larger on Max, which is worth keeping in mind
when interpreting it.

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

Token resolution order (`cu_get_token()` in `_common.sh`):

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

`expiresAt` is milliseconds since the epoch, checked **before** every request so
an expired credential is renewed (see below) rather than spent on a call that
would be rejected.

### Expiry in practice

The stored access token is short-lived — roughly eight hours. Claude Code
refreshes it in the background as you use it, including the desktop app, which
writes the refreshed token back to the same keychain entry. So the keychain is a
working source; it simply goes stale during any long gap in usage.

If you want a credential that does not lapse between sessions, mint a long-lived
one instead:

```bash
claude setup-token
export CLAUDE_CODE_OAUTH_TOKEN=<printed token>
```

### Automatic refresh

Every request checks token freshness first and renews when the token is expired
or within `TOKEN_SKEW_SECONDS` (120s) of expiring. This is per-request, not
once at startup: `--wait-for-reset` can run for hours, far longer than an
~8-hour token lives.

```
POST https://console.anthropic.com/v1/oauth/token
Content-Type: application/json

{"grant_type":"refresh_token","refresh_token":"…","client_id":"9d1c250a-e61b-44d9-88ed-5944d1962f5e"}
```

The response's `access_token`, `refresh_token`, and `expires_in` are merged back
into the stored blob — every other field is preserved — and written to whichever
source it came from.

**Refresh tokens rotate**, so a successful exchange invalidates the old one. If
the write-back then failed, you would be logged out of Claude Code. Three things
guard against that:

1. **A cross-process lock.** Two concurrent exchanges would leave one holding a
   dead token, so refreshes are serialised; waiters re-read afterwards rather
   than exchanging again.
2. **Re-read before exchanging.** Claude Code refreshes this credential in the
   background too. If it already did, that token is used and no exchange
   happens.
3. **A backup written before the write-back.** The rotation has already happened
   server-side by then, so the new blob is saved to
   `$CLAUDE_USAGE_STATE_DIR/refreshed-credentials-*.json` first. If storing it
   fails, the script says so and names the file; it is deleted on success.

A token from `claude setup-token` is different: it lives about a year, carries
no refresh token, and is used exactly as given. That is the better option for
unattended use — see [installation.md](installation.md).

Set `CLAUDE_USAGE_NO_REFRESH=1` to disable refreshing entirely; expiry then
fails with exit code 3 as before.

If the API rejects a token that still looked valid locally (revoked, or rotated
by another client), the fetch forces one refresh and retries before giving up.

> **Caveat:** `security add-generic-password` takes the secret as an argument,
> so the credential is briefly visible in the process list during write-back.
> There is no stdin option; avoiding it would need a compiled helper.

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
> `cu_plan_tier()` therefore prefers `organization.rate_limit_tier`, cached for
> 24 hours (`PROFILE_TTL_SECONDS`), and falls back to the blob only if the
> request fails. Plan detection is entirely non-fatal — it never breaks a usage
> read.

Known tier values, mapped by `cu_plan_label()`:

| `rate_limit_tier` | Plan |
|---|---|
| `default_claude_ai` | Pro |
| `default_claude_max_5x` | Max 5x |
| `default_claude_max_20x` | Max 20x |

`/api/oauth/account` also exists and returns organisation memberships;
`/api/oauth/me`, `/organizations`, and `/subscription` return 404.

## How to change it

- Endpoint, headers, and TTL constants are at the top of
  `skills/claude-usage/scripts/_common.sh`.
- If the response gains a field, add it to `cu_window_json()`, and to the window
  list in `usage.sh` if it is a new quota window. Parsing is deliberately
  defensive — a missing or `null` key must degrade, never fail.
- If Anthropic ships an official endpoint or a `claude usage` command, swap the
  body of `cu_fetch()`; nothing above it depends on the transport.

## Configuration

| Variable | Purpose |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | Token override; highest priority |
| `CLAUDE_CONFIG_DIR` | Alternate config dir; also changes the keychain service name |
| `CLAUDE_USAGE_STATE_DIR` | Where cache/backoff/history live (default `$TMPDIR/claude-usage`) |
| `CLAUDE_USAGE_NO_REFRESH` | Set to any value to disable automatic token refresh |

## Dependencies

`bash`, `curl`, and `jq`. `security` (macOS) or `secret-tool` (Linux) are used
opportunistically for credential lookup, and `claude` is used to detect the CLI
version for the User-Agent.

## Related issues

- [#44328](https://github.com/anthropics/claude-code/issues/44328) — feature request for a `claude usage` command
- [#32796](https://github.com/anthropics/claude-code/issues/32796) — expose Max plan limits via API/SDK
- [#21943](https://github.com/anthropics/claude-code/issues/21943) — request for a local usage cache file
- [#31637](https://github.com/anthropics/claude-code/issues/31637), [#30930](https://github.com/anthropics/claude-code/issues/30930) — the 429 / User-Agent behaviour
