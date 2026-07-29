#!/usr/bin/env bash
# Tests for the usage helpers. No network: every case runs against a seeded
# cache in an isolated state directory.
#
#   ./test.sh

set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

PASS=0
FAIL=0

# Isolate all state so the real cache is never touched.
TEST_ROOT=$(mktemp -d)
trap 'rm -rf "$TEST_ROOT"' EXIT
export CLAUDE_USAGE_STATE_DIR="$TEST_ROOT"

# shellcheck source=_common.sh
. ./_common.sh

ok() { PASS=$((PASS + 1)); printf '  ok   %s\n' "$1"; }
no() { FAIL=$((FAIL + 1)); printf '  FAIL %s\n     expected: %s\n     actual:   %s\n' "$1" "$2" "$3"; }

is() { [ "$2" = "$3" ] && ok "$1" || no "$1" "$3" "$2"; }
isnt() { [ "$2" != "$3" ] && ok "$1" || no "$1" "not $3" "$2"; }

section() { printf '\n%s\n' "$1"; }

iso_ago() {  # seconds-ago -> ISO
    local epoch=$(( $(date -u +%s) - $1 ))
    date -u -r "$epoch" +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || date -u -d "@$epoch" +"%Y-%m-%dT%H:%M:%SZ"
}
iso_in() {   # seconds-from-now -> ISO
    local epoch=$(( $(date -u +%s) + $1 ))
    date -u -r "$epoch" +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || date -u -d "@$epoch" +"%Y-%m-%dT%H:%M:%SZ"
}

reset_state() {
    rm -rf "${TEST_ROOT:?}/claude-usage"
    mkdir -p "$TEST_ROOT/claude-usage"
}

# Seed the cache: <age-seconds> <five_hour-util> <resets-in-seconds>
seed_cache() {
    local age="$1" util="$2" resets_in="$3"
    jq -n --arg t "$(iso_ago "$age")" --argjson u "$util" --arg r "$(iso_in "$resets_in")" '
        {fetched_at:$t, raw:{
            five_hour:{utilization:$u, resets_at:$r},
            seven_day:{utilization:20, resets_at:$r},
            seven_day_opus:null, seven_day_sonnet:null,
            extra_usage:{is_enabled:false, monthly_limit:null, used_credits:null, utilization:null}
        }}' >"$(cu_state_file usage)"
}

# Seed history from "age:value age:value ..." pairs.
seed_history() {
    local entries="[]" pair age value
    for pair in "$@"; do
        age="${pair%%:*}"; value="${pair##*:}"
        entries=$(printf '%s' "$entries" | jq --arg t "$(iso_ago "$age")" --argjson v "$value" \
            '. + [{t:$t, five_hour:$v}]')
    done
    printf '%s' "$entries" >"$(cu_state_file history)"
}

# ---------------------------------------------------------------------------

section "duration formatting"
is "seconds"      "$(cu_format_duration 45)"    "45s"
is "minutes"      "$(cu_format_duration 600)"   "10m"
is "hours"        "$(cu_format_duration 6120)"  "1h42m"
is "days"         "$(cu_format_duration 198970)" "2d7h"
is "empty"        "$(cu_format_duration '')"    "unknown"
is "negative"     "$(cu_format_duration -5)"    "0s"

section "ISO parsing"
isnt "Z suffix"        "$(cu_iso_to_epoch '2026-07-29T08:29:59Z')" ""
isnt "fractional"      "$(cu_iso_to_epoch '2026-07-29T08:29:59.370854Z')" ""
isnt "offset"          "$(cu_iso_to_epoch '2026-07-29T08:29:59+00:00')" ""
is   "junk rejected"   "$(cu_iso_to_epoch 'not-a-date' || true)" ""
is   "empty rejected"  "$(cu_iso_to_epoch '' || true)" ""

section "plan labels"
is "max 5x tier"   "$(cu_plan_label default_claude_max_5x)"  "Max 5x"
is "max 20x tier"  "$(cu_plan_label default_claude_max_20x)" "Max 20x"
is "pro tier"      "$(cu_plan_label default_claude_ai)"      "Pro"
is "empty"         "$(cu_plan_label '')"                     ""
is "unknown pass-through" "$(cu_plan_label some_future_tier)" "some_future_tier"

section "cache floor"
reset_state
seed_cache 60 56 13000
CU_WARNINGS=(); cu_fetch false false
is "serves cache inside the floor" "$CU_SOURCE" "cache"
is "no warning on a plain read"    "${#CU_WARNINGS[@]}" "0"

CU_WARNINGS=(); cu_fetch true false
is "--fresh inside the floor still serves cache" "$CU_SOURCE" "cache"
case "${CU_WARNINGS[0]:-}" in
    *"--fresh ignored"*) ok "--fresh explains why it was ignored" ;;
    *) no "--fresh explains why it was ignored" "a --fresh ignored warning" "${CU_WARNINGS[0]:-none}" ;;
esac

section "burn rate"
reset_state
seed_cache 60 60 13000
seed_history 3600:40 0:60
is "slope over an hour" "$(cu_burn_rate five_hour)" "20"

seed_history 7200:80 5400:90 3600:5 0:25
is "reset is not negative burn" "$(cu_burn_rate five_hour)" "20"

seed_history 0:10
is "one sample is unknown" "$(cu_burn_rate five_hour)" ""

seed_history 10:10 0:11
is "samples too close are unknown" "$(cu_burn_rate five_hour)" ""

seed_history 3600:90 0:12
is "single sample after a reset is unknown" "$(cu_burn_rate five_hour)" ""

section "derived values"
reset_state
seed_cache 60 60 14400          # 60% used, resets in 4h
seed_history 3600:40 0:60       # 20%/h -> 40 points lasts 2h
CU_WARNINGS=(); cu_fetch false false
is "utilization"        "$(cu_window_utilization five_hour)" "60"
is "exhausts in ~2h"    "$(( $(cu_window_exhausts_in five_hour) / 60 ))" "120"
is "exhausts before reset" \
   "$(cu_window_json five_hour | jq -r '.exhausts_before_reset')" "true"

reset_state
seed_cache 60 60 3600           # resets in 1h
seed_history 3600:58 0:60       # 2%/h -> lasts far longer than the window
CU_WARNINGS=(); cu_fetch false false
is "slow pace outlasts the reset" \
   "$(cu_window_json five_hour | jq -r '.exhausts_before_reset')" "false"

reset_state
seed_cache 60 60 3600
CU_WARNINGS=(); cu_fetch false false
is "unknown pace is null, not zero" \
   "$(cu_window_json five_hour | jq -r '.burn_rate_pct_per_hour')" "null"

section "window presence"
reset_state
seed_cache 60 56 13000
CU_WARNINGS=(); cu_fetch false false
cu_window_present five_hour && ok "five_hour present" || no "five_hour present" true false
cu_window_present seven_day_opus && no "null opus absent" false true || ok "null opus absent"

section "stale readings past their reset"
reset_state
seed_cache 60 56 13000
CU_WARNINGS=(); cu_fetch false false
is "fresh reading is never unreliable" "$(cu_unreliable_windows)" ""

# Reading taken 6h ago for a window that was due to reset 5h ago.
reset_state
jq -n --arg t "$(iso_ago 21600)" --arg r "$(iso_ago 18000)" '
    {fetched_at:$t, raw:{five_hour:{utilization:90, resets_at:$r},
                         seven_day:{utilization:20, resets_at:$r}}}' >"$(cu_state_file usage)"
CU_FETCHED_AT=$(jq -r '.fetched_at' "$(cu_state_file usage)")
CU_RAW=$(jq -c '.raw' "$(cu_state_file usage)")
CU_SOURCE=stale-cache
case "$(cu_unreliable_windows | paste -sd, -)" in
    *five_hour*) ok "stale reading past its reset is flagged" ;;
    *) no "stale reading past its reset is flagged" "five_hour" "$(cu_unreliable_windows)" ;;
esac

section "no verdict fields leak into output"
reset_state
seed_cache 60 56 13000
CU_WARNINGS=(); cu_fetch false false
blob=$(cu_window_json five_hour)
for banned in verdict max_parallel_agents workload reason; do
    case "$blob" in
        *"$banned"*) no "output omits '$banned'" "absent" "present" ;;
        *) ok "output omits '$banned'" ;;
    esac
done

section "token freshness"
now_ms=$(( $(date -u +%s) * 1000 ))
_cu_blob_needs_refresh $(( now_ms + 3600000 )) && no "valid token not refreshed" false true || ok "valid token not refreshed"
_cu_blob_needs_refresh $(( now_ms + 30000 ))   && ok "token inside the skew window is refreshed" || no "token inside the skew window is refreshed" true false
_cu_blob_needs_refresh $(( now_ms - 1000 ))    && ok "expired token is refreshed" || no "expired token is refreshed" true false
_cu_blob_needs_refresh ""                      && no "missing expiry is not refreshed" false true || ok "missing expiry is not refreshed"

section "credential source tracking"
# Must survive without a subshell, or a refreshed token has nowhere to go.
CRED_DIR="$TEST_ROOT/cfg"; mkdir -p "$CRED_DIR"
(
    export CLAUDE_CONFIG_DIR="$CRED_DIR"
    unset CLAUDE_CODE_OAUTH_TOKEN
    printf '%s' '{"claudeAiOauth":{"accessToken":"a","refreshToken":"r","expiresAt":99999999999999}}' \
        >"$CRED_DIR/.credentials.json"
    . ./_common.sh
    _cu_credential_blob && [ "$CU_CRED_SOURCE" = file ] && [ -n "$CU_CRED_BLOB" ]
) && ok "source and blob returned via globals" || no "source and blob returned via globals" "file" "lost"

# Round-trip a rewritten credential through the file backend.
(
    export CLAUDE_CONFIG_DIR="$CRED_DIR"
    . ./_common.sh
    NEW='{"claudeAiOauth":{"accessToken":"new-a","refreshToken":"new-r","expiresAt":123}}'
    _cu_write_credentials "$NEW" file && [ "$(cat "$CRED_DIR/.credentials.json")" = "$NEW" ]
) && ok "write-back round-trips" || no "write-back round-trips" "identical" "differs"

is "write-back is owner-only" \
   "$(stat -f '%Lp' "$CRED_DIR/.credentials.json" 2>/dev/null || stat -c '%a' "$CRED_DIR/.credentials.json")" "600"

section "refresh guards (no network)"
(
    export CLAUDE_CONFIG_DIR="$CRED_DIR" CLAUDE_USAGE_NO_REFRESH=1
    unset CLAUDE_CODE_OAUTH_TOKEN
    . ./_common.sh
    _cu_refresh_credentials 2>/dev/null
    case "$CU_AUTH_ERROR" in *NO_REFRESH*) exit 0 ;; *) exit 1 ;; esac
) && ok "opt-out is honoured before any request" || no "opt-out is honoured before any request" "NO_REFRESH error" "$?"

(
    export CLAUDE_CONFIG_DIR="$CRED_DIR"
    unset CLAUDE_CODE_OAUTH_TOKEN
    printf '%s' '{"claudeAiOauth":{"accessToken":"a","refreshToken":"r","expiresAt":1,"refreshTokenExpiresAt":1}}' \
        >"$CRED_DIR/.credentials.json"
    . ./_common.sh
    _cu_refresh_credentials 2>/dev/null
    case "$CU_AUTH_ERROR" in *"refresh token have expired"*) exit 0 ;; *) exit 1 ;; esac
) && ok "dead refresh token fails before any request" || no "dead refresh token fails before any request" "expiry error" "other"

(
    export CLAUDE_CONFIG_DIR="$CRED_DIR"
    unset CLAUDE_CODE_OAUTH_TOKEN
    printf '%s' '{"claudeAiOauth":{"accessToken":"a","expiresAt":1}}' >"$CRED_DIR/.credentials.json"
    . ./_common.sh
    _cu_refresh_credentials 2>/dev/null
    case "$CU_AUTH_ERROR" in *"no refresh token"*) exit 0 ;; *) exit 1 ;; esac
) && ok "missing refresh token fails before any request" || no "missing refresh token fails before any request" "no refresh token" "other"

(
    export CLAUDE_CODE_OAUTH_TOKEN="setup-token-value"
    . ./_common.sh
    cu_get_token && [ "$CU_TOKEN" = "setup-token-value" ] && [ "$CU_CRED_SOURCE" = env ]
) && ok "env token is used as-is, never refreshed" || no "env token is used as-is, never refreshed" "env" "other"

section "successful refresh (curl stubbed)"
# The real exchange rotates the refresh token, so it cannot be tested live
# without risking the developer's own login. Stub the HTTP call instead and
# assert the merge and write-back, which is where the risk actually lives.
REFRESH_DIR="$TEST_ROOT/refresh"; mkdir -p "$REFRESH_DIR"
printf '%s' '{"claudeAiOauth":{"accessToken":"old-A","refreshToken":"old-R","expiresAt":1,"refreshTokenExpiresAt":99999999999999,"subscriptionType":"pro","scopes":["user:inference"],"rateLimitTier":"default_claude_ai"}}' \
    >"$REFRESH_DIR/.credentials.json"

REFRESH_OUT=$(
    export CLAUDE_CONFIG_DIR="$REFRESH_DIR"
    unset CLAUDE_CODE_OAUTH_TOKEN CLAUDE_USAGE_NO_REFRESH
    . ./_common.sh
    curl() { printf '%s' '{"access_token":"new-A","refresh_token":"new-R","expires_in":28800}'; }
    cu_cli_version() { printf '2.1.205'; }
    _cu_refresh_credentials >/dev/null 2>&1
    printf '%s' "$CU_REFRESHED_BLOB"
)

is "returns the new access token" \
   "$(printf '%s' "$REFRESH_OUT" | jq -r '.claudeAiOauth.accessToken')" "new-A"
is "stores the rotated refresh token" \
   "$(printf '%s' "$REFRESH_OUT" | jq -r '.claudeAiOauth.refreshToken')" "new-R"
is "persists to the credential source" \
   "$(jq -r '.claudeAiOauth.accessToken' "$REFRESH_DIR/.credentials.json")" "new-A"
is "preserves unrelated fields" \
   "$(jq -r '.claudeAiOauth.scopes[0]' "$REFRESH_DIR/.credentials.json")" "user:inference"
is "preserves subscriptionType" \
   "$(jq -r '.claudeAiOauth.subscriptionType' "$REFRESH_DIR/.credentials.json")" "pro"
# expires_in 28800 -> 8h in the future, stored in milliseconds. Assert a range;
# an exact hour count flips between 7 and 8 depending on execution timing.
NEW_EXP=$(jq -r '.claudeAiOauth.expiresAt' "$REFRESH_DIR/.credentials.json")
EXP_DELTA=$(( NEW_EXP / 1000 - $(date -u +%s) ))
if [ "$EXP_DELTA" -gt 28700 ] && [ "$EXP_DELTA" -le 28800 ]; then
    ok "expiry moved 8h out"
else
    no "expiry moved 8h out" "28700..28800s" "${EXP_DELTA}s"
fi
is "backup removed after a successful write" \
   "$(ls "$TEST_ROOT"/claude-usage/refreshed-credentials-*.json 2>/dev/null | wc -l | tr -d ' ')" "0"

# A refreshed token must satisfy the freshness check it just failed.
_cu_blob_needs_refresh "$NEW_EXP" && no "refreshed token is fresh" false true || ok "refreshed token is fresh"

# Write-back failure must leave the recovery copy behind.
BACKUP_LEFT=$(
    export CLAUDE_CONFIG_DIR="$REFRESH_DIR"
    unset CLAUDE_CODE_OAUTH_TOKEN CLAUDE_USAGE_NO_REFRESH
    . ./_common.sh
    printf '%s' '{"claudeAiOauth":{"accessToken":"o","refreshToken":"o","expiresAt":1,"refreshTokenExpiresAt":99999999999999}}' \
        >"$REFRESH_DIR/.credentials.json"
    curl() { printf '%s' '{"access_token":"x","refresh_token":"y","expires_in":100}'; }
    cu_cli_version() { printf '2.1.205'; }
    _cu_write_credentials() { return 1; }   # simulate a storage failure
    _cu_refresh_credentials >/dev/null 2>&1
    ls "$(cu_state_dir)"/refreshed-credentials-*.json 2>/dev/null | wc -l | tr -d ' '
)
is "failed write-back leaves a recovery copy" "$BACKUP_LEFT" "1"
rm -f "$TEST_ROOT"/claude-usage/refreshed-credentials-*.json

section "backoff ladder"
reset_state
seen=""
for _ in 1 2 3 4; do
    _cu_record_rate_limit
    seen="$seen $(jq -r '.cooldown' "$(cu_state_file backoff)")"
done
is "escalates 3/6/12/15 min" "${seen# }" "180 360 720 900"
isnt "cooldown is active" "$(cu_backoff_remaining)" "0"
_cu_clear_backoff
is "cleared" "$(cu_backoff_remaining)" "0"

section "corrupt state degrades, never crashes"
reset_state
printf '{"fetched_at": "trunc' >"$(cu_state_file usage)"
printf 'not json at all' >"$(cu_state_file history)"
is "corrupt history yields no burn rate" "$(cu_burn_rate five_hour)" ""

# ---------------------------------------------------------------------------

printf '\n%s passed, %s failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
