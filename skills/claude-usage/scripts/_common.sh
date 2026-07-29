#!/usr/bin/env bash
# Shared helpers for reading Claude subscription usage.
#
# The endpoint is undocumented. Two things about it are load-bearing:
#
#   1. The `User-Agent: claude-code/<version>` header is mandatory. Without it
#      you land in an aggressively rate-limited bucket that returns 429s more or
#      less permanently (anthropics/claude-code#31637, #30930).
#   2. Its 429s carry no Retry-After and can persist for hours, so we enforce a
#      hard one-fetch-per-10-minutes floor plus a backoff ladder that survives
#      across processes.
#
# Dependencies: bash, curl, jq.

USAGE_URL="https://api.anthropic.com/api/oauth/usage"

# The credential blob's subscriptionType is written at login and never
# corrected — an account upgraded Pro -> Max reports "pro" forever. Only the
# profile endpoint tells the truth.
PROFILE_URL="https://api.anthropic.com/api/oauth/profile"

OAUTH_BETA="oauth-2025-04-20"
KEYCHAIN_SERVICE="Claude Code-credentials"
FALLBACK_CLI_VERSION="2.1.205"

# Hard floor between network fetches. Everything else follows from this.
CACHE_TTL_SECONDS=600

# Escalating cooldowns after consecutive 429s: 3, 6, 12, then 15 minutes.
BACKOFF_LADDER=(180 360 720 900)

# Burn rate needs at least 2 samples spanning at least this long; a slope
# measured over seconds extrapolates to nonsense.
BURN_MIN_SPAN_SECONDS=120

PROFILE_TTL_SECONDS=86400
HISTORY_MAX_AGE_SECONDS=21600
HISTORY_MAX_SAMPLES=200

# Exit codes, shared across both scripts.
EXIT_OK=0
EXIT_ERROR=1
EXIT_THRESHOLD=2
EXIT_AUTH=3
EXIT_RATE_LIMITED=4
EXIT_STALE=5

AUTH_REMEDIATION="To fix this, either:

  1. Mint a long-lived token (recommended — it does not expire like the
     cached session credential does):

         claude setup-token
         export CLAUDE_CODE_OAUTH_TOKEN=<the printed token>

  2. Or start any \`claude\` session, which refreshes the stored credential.

This tool never writes to your stored credentials and never touches your
refresh token, so it cannot repair the credential itself."

# Populated by cu_fetch.
CU_RAW=""
CU_FETCHED_AT=""
CU_SOURCE=""
CU_WARNINGS=()

die() { printf 'error: %s\n' "$1" >&2; exit "${2:-$EXIT_ERROR}"; }
warn() { CU_WARNINGS+=("$1"); }

cu_require_deps() {
    local missing=()
    command -v curl >/dev/null 2>&1 || missing+=(curl)
    command -v jq >/dev/null 2>&1 || missing+=(jq)
    if [ ${#missing[@]} -gt 0 ]; then
        die "missing required command(s): ${missing[*]}. Install with: brew install ${missing[*]}"
    fi
}

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

cu_config_dir() { printf '%s' "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"; }

_cu_sha8() {
    if command -v shasum >/dev/null 2>&1; then
        printf '%s' "$1" | shasum -a 256 | cut -c1-8
    else
        printf '%s' "$1" | sha256sum | cut -c1-8
    fi
}

cu_state_dir() {
    local base="${CLAUDE_USAGE_STATE_DIR:-${TMPDIR:-/tmp}}"
    local dir="${base%/}/claude-usage"
    mkdir -p "$dir"
    printf '%s' "$dir"
}

cu_state_file() { printf '%s/%s-%s.json' "$(cu_state_dir)" "$1" "$(_cu_sha8 "$(cu_config_dir)")"; }

cu_now() { date -u +%s; }

# Atomic write so a reader never sees a torn file.
cu_write_atomic() {
    local path="$1" tmp
    tmp="${path}.$$.tmp"
    cat >"$tmp" && mv -f "$tmp" "$path" || rm -f "$tmp"
}

# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

# ISO 8601 -> epoch seconds. Handles fractional seconds, Z, and ±HH:MM offsets
# across both GNU and BSD date.
cu_iso_to_epoch() {
    local iso="$1" stripped epoch
    [ -z "$iso" ] || [ "$iso" = "null" ] && return 1

    epoch=$(date -d "$iso" +%s 2>/dev/null) && { printf '%s' "$epoch"; return 0; }

    stripped="${iso%%.*}"                        # drop fractional seconds
    stripped="${stripped%Z}"
    stripped="${stripped%%+*}"
    stripped="${stripped%%-[0-9][0-9]:[0-9][0-9]}"
    case "$iso" in
        *Z*|*+00:00*) epoch=$(TZ=UTC date -j -f "%Y-%m-%dT%H:%M:%S" "$stripped" +%s 2>/dev/null) ;;
        *)            epoch=$(date -j -f "%Y-%m-%dT%H:%M:%S" "$stripped" +%s 2>/dev/null) ;;
    esac
    [ -n "$epoch" ] && { printf '%s' "$epoch"; return 0; }
    return 1
}

cu_epoch_to_hm() {
    date -d "@$1" +"%H:%M" 2>/dev/null || date -j -r "$1" +"%H:%M" 2>/dev/null
}

# Seconds -> "45s" / "12m" / "1h42m" / "2d7h".
cu_format_duration() {
    local total="${1:-}"
    [ -z "$total" ] || [ "$total" = "null" ] && { printf 'unknown'; return; }
    total=${total%.*}
    [ "$total" -lt 0 ] 2>/dev/null && total=0
    if [ "$total" -lt 60 ]; then printf '%ds' "$total"; return; fi
    local m=$((total / 60)) h d
    h=$((m / 60)); m=$((m % 60))
    d=$((h / 24)); h=$((h % 24))
    if [ "$d" -gt 0 ]; then printf '%dd%dh' "$d" "$h"
    elif [ "$h" -gt 0 ]; then printf '%dh%02dm' "$h" "$m"
    else printf '%dm' "$m"; fi
}

# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

_cu_keychain_service() {
    if [ -n "${CLAUDE_CONFIG_DIR:-}" ]; then
        printf '%s-%s' "$KEYCHAIN_SERVICE" "$(_cu_sha8 "$CLAUDE_CONFIG_DIR")"
    else
        printf '%s' "$KEYCHAIN_SERVICE"
    fi
}

# Prints the raw credential blob, or nothing.
_cu_credential_blob() {
    local blob=""
    if command -v security >/dev/null 2>&1; then
        blob=$(security find-generic-password -s "$(_cu_keychain_service)" -w 2>/dev/null) || blob=""
        [ -n "$blob" ] && { printf '%s' "$blob"; return 0; }
    fi
    local file="$(cu_config_dir)/.credentials.json"
    if [ -f "$file" ]; then
        blob=$(cat "$file" 2>/dev/null) || blob=""
        [ -n "$blob" ] && { printf '%s' "$blob"; return 0; }
    fi
    if command -v secret-tool >/dev/null 2>&1; then
        blob=$(secret-tool lookup service "$KEYCHAIN_SERVICE" 2>/dev/null) || blob=""
        [ -n "$blob" ] && { printf '%s' "$blob"; return 0; }
    fi
    return 1
}

# Prints a usable access token, or fails with a message on CU_AUTH_ERROR.
CU_AUTH_ERROR=""
cu_get_token() {
    CU_AUTH_ERROR=""
    if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
        printf '%s' "$CLAUDE_CODE_OAUTH_TOKEN"
        return 0
    fi

    local blob token expires_ms now_ms
    blob=$(_cu_credential_blob) || {
        CU_AUTH_ERROR="No Claude OAuth credentials found."
        return 1
    }
    token=$(printf '%s' "$blob" | jq -r '(.claudeAiOauth // .) | .accessToken // empty' 2>/dev/null)
    [ -z "$token" ] && { CU_AUTH_ERROR="Stored credential contains no access token."; return 1; }

    # Check expiry locally so an expired token fails instantly instead of
    # burning a rate-limited request.
    expires_ms=$(printf '%s' "$blob" | jq -r '(.claudeAiOauth // .) | .expiresAt // empty' 2>/dev/null)
    if [ -n "$expires_ms" ] && [ "$expires_ms" != "null" ]; then
        now_ms=$(( $(cu_now) * 1000 ))
        if [ "$expires_ms" -le "$now_ms" ] 2>/dev/null; then
            CU_AUTH_ERROR="Stored Claude credential expired on $(date -u -r $((expires_ms / 1000)) +"%Y-%m-%d %H:%M UTC" 2>/dev/null || date -u -d "@$((expires_ms / 1000))" +"%Y-%m-%d %H:%M UTC")."
            return 1
        fi
    fi
    printf '%s' "$token"
}

# ---------------------------------------------------------------------------
# User-Agent — mandatory, see header
# ---------------------------------------------------------------------------

cu_cli_version() {
    local cache version now stamped
    cache=$(cu_state_file cliver)
    now=$(cu_now)
    if [ -f "$cache" ]; then
        stamped=$(jq -r '.at // 0' "$cache" 2>/dev/null || echo 0)
        version=$(jq -r '.version // empty' "$cache" 2>/dev/null)
        if [ -n "$version" ] && [ $((now - ${stamped%.*})) -lt "$PROFILE_TTL_SECONDS" ]; then
            printf '%s' "$version"; return
        fi
    fi
    version=""
    if command -v claude >/dev/null 2>&1; then
        version=$(claude --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)
    fi
    [ -z "$version" ] && version="$FALLBACK_CLI_VERSION"
    jq -n --arg v "$version" --argjson at "$now" '{version:$v, at:$at}' | cu_write_atomic "$cache"
    printf '%s' "$version"
}

cu_curl() {
    local token="$1" url="$2"
    curl -s --max-time 15 \
        -H "Accept: application/json" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer $token" \
        -H "anthropic-beta: $OAUTH_BETA" \
        -H "User-Agent: claude-code/$(cu_cli_version)" \
        "$url"
}

# ---------------------------------------------------------------------------
# Backoff
# ---------------------------------------------------------------------------

cu_backoff_remaining() {
    local file until now
    file=$(cu_state_file backoff)
    [ -f "$file" ] || { printf '0'; return; }
    until=$(jq -r '.until // 0' "$file" 2>/dev/null || echo 0)
    now=$(cu_now)
    if [ "${until%.*}" -gt "$now" ] 2>/dev/null; then printf '%s' $((${until%.*} - now)); else printf '0'; fi
}

_cu_record_rate_limit() {
    local file strikes index cooldown
    file=$(cu_state_file backoff)
    strikes=0
    [ -f "$file" ] && strikes=$(jq -r '.strikes // 0' "$file" 2>/dev/null || echo 0)
    index=$strikes
    [ "$index" -ge ${#BACKOFF_LADDER[@]} ] && index=$((${#BACKOFF_LADDER[@]} - 1))
    cooldown=${BACKOFF_LADDER[$index]}
    jq -n --argjson s $((strikes + 1)) --argjson u $(( $(cu_now) + cooldown )) --argjson c "$cooldown" \
        '{strikes:$s, until:$u, cooldown:$c}' | cu_write_atomic "$file"
}

_cu_clear_backoff() { rm -f "$(cu_state_file backoff)"; }

# ---------------------------------------------------------------------------
# Plan detection
# ---------------------------------------------------------------------------

cu_plan_label() {
    case "$(printf '%s' "${1:-}" | tr '[:upper:]-' '[:lower:]_')" in
        default_claude_ai|claude_pro|pro) printf 'Pro' ;;
        default_claude_max_5x|claude_max_5x) printf 'Max 5x' ;;
        default_claude_max_20x|claude_max_20x) printf 'Max 20x' ;;
        claude_max) printf 'Max' ;;
        "") printf '' ;;
        *) printf '%s' "$1" ;;
    esac
}

# Prints the rate-limit tier, cached for a day. Never fatal.
cu_plan_tier() {
    local file tier stamped now token profile
    file=$(cu_state_file plan)
    now=$(cu_now)
    if [ -f "$file" ]; then
        stamped=$(jq -r '.at // 0' "$file" 2>/dev/null || echo 0)
        tier=$(jq -r '.tier // empty' "$file" 2>/dev/null)
        if [ -n "$tier" ] && [ $((now - ${stamped%.*})) -lt "$PROFILE_TTL_SECONDS" ]; then
            printf '%s' "$tier"; return
        fi
    fi
    token=$(cu_get_token) || { [ -f "$file" ] && jq -r '.tier // empty' "$file" 2>/dev/null; return; }
    profile=$(cu_curl "$token" "$PROFILE_URL" 2>/dev/null)
    tier=$(printf '%s' "$profile" | jq -r '
        .organization.rate_limit_tier // .organization.organization_type //
        (if .account.has_claude_max then "claude_max"
         elif .account.has_claude_pro then "claude_pro" else empty end) // empty' 2>/dev/null)
    if [ -n "$tier" ]; then
        jq -n --arg t "$tier" --argjson at "$now" '{tier:$t, at:$at}' | cu_write_atomic "$file"
        printf '%s' "$tier"
    elif [ -f "$file" ]; then
        jq -r '.tier // empty' "$file" 2>/dev/null
    fi
}

# ---------------------------------------------------------------------------
# History and burn rate
# ---------------------------------------------------------------------------

_cu_record_history() {
    local raw="$1" fetched_at="$2" file cutoff
    file=$(cu_state_file history)
    cutoff=$(( $(cu_now) - HISTORY_MAX_AGE_SECONDS ))
    [ -f "$file" ] || echo '[]' >"$file"
    jq --argjson raw "$raw" --arg t "$fetched_at" --argjson cutoff "$cutoff" --argjson cap "$HISTORY_MAX_SAMPLES" '
        . + [{
            t: $t,
            five_hour: ($raw.five_hour.utilization // null),
            seven_day: ($raw.seven_day.utilization // null),
            seven_day_opus: ($raw.seven_day_opus.utilization // null),
            seven_day_sonnet: ($raw.seven_day_sonnet.utilization // null)
        }]
        | map(select(.t != null and ((.t | sub("\\.[0-9]+";"") | fromdateiso8601) >= $cutoff)))
        | .[-$cap:]
    ' "$file" 2>/dev/null | cu_write_atomic "$file" || true
}

# Percentage points per hour for a window, or empty when unknown. Only samples
# since the most recent reset count, so a rollover does not read as a negative
# slope.
cu_burn_rate() {
    local window="$1" file
    file=$(cu_state_file history)
    [ -f "$file" ] || return 0
    jq -r --arg w "$window" --argjson minspan "$BURN_MIN_SPAN_SECONDS" '
        [ .[] | select(.[$w] != null)
              | {t: (.t | sub("\\.[0-9]+";"") | fromdateiso8601), v: .[$w]} ]
        | sort_by(.t)
        | . as $p
        | (reduce range(1; ($p | length)) as $i (0;
              if $p[$i].v < $p[$i-1].v then $i else . end)) as $start
        | $p[$start:]
        | select(length >= 2)
        | (.[-1].t - .[0].t) as $span
        | select($span >= $minspan)
        | (((.[-1].v - .[0].v) / ($span / 3600)) | if . < 0 then 0 else . end)
        | . * 100 | round / 100
    ' "$file" 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

_cu_serve_cache() {
    local file="$1" source="$2"
    CU_RAW=$(jq -c '.raw' "$file" 2>/dev/null)
    CU_FETCHED_AT=$(jq -r '.fetched_at' "$file" 2>/dev/null)
    CU_SOURCE="$source"
}

# cu_fetch [fresh] [force] — populates CU_RAW / CU_FETCHED_AT / CU_SOURCE.
cu_fetch() {
    local fresh="${1:-false}" force="${2:-false}"
    local cache lock age now fetched_epoch cooldown token response err_type
    cache=$(cu_state_file usage)
    now=$(cu_now)

    age=""
    if [ -f "$cache" ] && [ -s "$cache" ]; then
        fetched_epoch=$(cu_iso_to_epoch "$(jq -r '.fetched_at // empty' "$cache" 2>/dev/null)") || fetched_epoch=""
        [ -n "$fetched_epoch" ] && age=$((now - fetched_epoch))
    fi

    # Inside the floor: serve cache, no network.
    if [ -n "$age" ] && [ "$age" -lt "$CACHE_TTL_SECONDS" ] && [ "$force" != "true" ]; then
        if [ "$fresh" = "true" ]; then
            warn "--fresh ignored: the 10-minute floor allows the next fetch in $(cu_format_duration $((CACHE_TTL_SECONDS - age))). Use --fresh --force to override."
        fi
        _cu_serve_cache "$cache" cache
        return 0
    fi

    cooldown=$(cu_backoff_remaining)
    if [ "$cooldown" -gt 0 ] && [ "$force" != "true" ]; then
        if [ -n "$age" ]; then
            warn "serving cached data: rate-limit cooldown active for another $(cu_format_duration "$cooldown")."
            _cu_serve_cache "$cache" stale-cache
            return 0
        fi
        die "Rate-limit cooldown active for another $(cu_format_duration "$cooldown") and no cached usage data is available." $EXIT_RATE_LIMITED
    fi

    # Stampede lock so parallel sessions make one request, not N.
    lock="$(cu_state_dir)/usage-$(_cu_sha8 "$(cu_config_dir)").lock"
    if [ -f "$lock" ]; then
        local lock_age
        lock_age=$(( now - $(stat -f %m "$lock" 2>/dev/null || stat -c %Y "$lock" 2>/dev/null || echo "$now") ))
        [ "$lock_age" -gt 60 ] && rm -f "$lock"
    fi
    if ! (set -o noclobber; : >"$lock") 2>/dev/null; then
        if [ -n "$age" ]; then
            warn "another process is refreshing; served cached data."
            _cu_serve_cache "$cache" stale-cache
            return 0
        fi
    fi
    trap 'rm -f "$lock"' RETURN

    if ! token=$(cu_get_token); then
        if [ -n "$age" ]; then
            warn "refresh failed: $CU_AUTH_ERROR Run \`claude setup-token\` to fix. Served cached data."
            _cu_serve_cache "$cache" stale-cache
            return 0
        fi
        printf 'error: %s\n\n%s\n' "$CU_AUTH_ERROR" "$AUTH_REMEDIATION" >&2
        exit $EXIT_AUTH
    fi

    response=$(cu_curl "$token" "$USAGE_URL")
    err_type=$(printf '%s' "$response" | jq -r 'if type == "object" then (.error.type // empty) else empty end' 2>/dev/null)

    if [ "$err_type" = "rate_limit_error" ]; then
        _cu_record_rate_limit
        if [ -n "$age" ]; then
            warn "rate limited on refresh; served cached data."
            _cu_serve_cache "$cache" stale-cache
            return 0
        fi
        die "Rate limited by the usage endpoint." $EXIT_RATE_LIMITED
    fi

    if [ -n "$err_type" ] || ! printf '%s' "$response" | jq -e '.five_hour' >/dev/null 2>&1; then
        local msg
        msg=$(printf '%s' "$response" | jq -r '.error.message // "unexpected response"' 2>/dev/null)
        if [ -n "$age" ]; then
            warn "refresh failed: $msg. Served cached data."
            _cu_serve_cache "$cache" stale-cache
            return 0
        fi
        if [ "$err_type" = "authentication_error" ]; then
            printf 'error: API rejected the credential: %s\n\n%s\n' "$msg" "$AUTH_REMEDIATION" >&2
            exit $EXIT_AUTH
        fi
        die "Usage endpoint error: $msg"
    fi

    _cu_clear_backoff
    CU_RAW=$(printf '%s' "$response" | jq -c '.')
    CU_FETCHED_AT=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
    CU_SOURCE=network
    jq -n --argjson raw "$CU_RAW" --arg t "$CU_FETCHED_AT" '{fetched_at:$t, raw:$raw}' \
        | cu_write_atomic "$cache"
    _cu_record_history "$CU_RAW" "$CU_FETCHED_AT"
}

# ---------------------------------------------------------------------------
# Derived values
# ---------------------------------------------------------------------------

cu_cache_age() {
    local epoch
    epoch=$(cu_iso_to_epoch "$CU_FETCHED_AT") || { printf '0'; return; }
    printf '%s' $(( $(cu_now) - epoch ))
}

cu_window_utilization() {
    printf '%s' "$CU_RAW" | jq -r --arg w "$1" '.[$w].utilization // 0'
}

cu_window_present() {
    printf '%s' "$CU_RAW" | jq -e --arg w "$1" '.[$w] | type == "object"' >/dev/null 2>&1
}

cu_window_resets_at() {
    printf '%s' "$CU_RAW" | jq -r --arg w "$1" '.[$w].resets_at // empty'
}

# Seconds until reset, or empty.
cu_window_resets_in() {
    local iso epoch delta
    iso=$(cu_window_resets_at "$1")
    [ -z "$iso" ] && return 0
    epoch=$(cu_iso_to_epoch "$iso") || return 0
    delta=$(( epoch - $(cu_now) ))
    [ "$delta" -lt 0 ] && delta=0
    printf '%s' "$delta"
}

# True when this window's reset has already passed.
cu_window_reset_elapsed() {
    local iso epoch
    iso=$(cu_window_resets_at "$1")
    [ -z "$iso" ] && return 1
    epoch=$(cu_iso_to_epoch "$iso") || return 1
    [ "$epoch" -le "$(cu_now)" ]
}

# Seconds until the remaining headroom runs out at the current pace, or empty.
cu_window_exhausts_in() {
    local window="$1" burn remaining
    burn=$(cu_burn_rate "$window")
    [ -z "$burn" ] && return 0
    awk -v b="$burn" 'BEGIN { exit !(b > 0) }' || return 0
    remaining=$(printf '%s' "$CU_RAW" | jq -r --arg w "$window" '100 - (.[$w].utilization // 0)')
    awk -v r="$remaining" 'BEGIN { exit !(r > 0) }' || return 0
    awk -v r="$remaining" -v b="$burn" 'BEGIN { printf "%d", (r / b) * 3600 }'
}

# A cached reading older than its own window reset is meaningless: the window
# has rolled over, so the number is too high by an unknown amount.
cu_unreliable_windows() {
    local age window out=()
    age=$(cu_cache_age)
    [ "$age" -lt "$CACHE_TTL_SECONDS" ] && return 0
    for window in five_hour seven_day seven_day_opus seven_day_sonnet; do
        cu_window_present "$window" || continue
        cu_window_reset_elapsed "$window" && out+=("$window")
    done
    [ ${#out[@]} -gt 0 ] && printf '%s\n' "${out[@]}"
}

# Emits the cache block plus every derived warning.
cu_emit_warnings() {
    local unreliable
    unreliable=$(cu_unreliable_windows | paste -sd, - 2>/dev/null)
    if [ -n "$unreliable" ]; then
        warn "$unreliable reading is $(cu_format_duration "$(cu_cache_age)") old and predates the window's own reset — the real usage is lower by an unknown amount. Refresh before trusting it."
    fi
    if [ "${QUIET:-false}" != "true" ]; then
        local w
        for w in "${CU_WARNINGS[@]:-}"; do
            [ -n "$w" ] && printf 'warning: %s\n' "$w" >&2
        done
    fi
}

# JSON for one window, including pace.
cu_window_json() {
    local window="$1" burn resets_in exhausts elapsed
    burn=$(cu_burn_rate "$window")
    resets_in=$(cu_window_resets_in "$window")
    exhausts=$(cu_window_exhausts_in "$window")
    elapsed=false; cu_window_reset_elapsed "$window" && elapsed=true

    printf '%s' "$CU_RAW" | jq \
        --arg w "$window" \
        --argjson burn "${burn:-null}" \
        --argjson resets_in "${resets_in:-null}" \
        --argjson exhausts "${exhausts:-null}" \
        --arg resets_in_h "$(cu_format_duration "${resets_in:-}")" \
        --arg exhausts_h "$(cu_format_duration "${exhausts:-}")" \
        --argjson elapsed "$elapsed" '
        {
            utilization: (.[$w].utilization // 0),
            remaining: (100 - (.[$w].utilization // 0)),
            resets_at: (.[$w].resets_at // null),
            resets_in_seconds: $resets_in,
            resets_in: $resets_in_h,
            present: (.[$w] | type == "object"),
            reset_elapsed: $elapsed,
            burn_rate_pct_per_hour: $burn,
            exhausts_in_seconds: $exhausts,
            exhausts_in: $exhausts_h,
            exhausts_before_reset: ($exhausts != null and $resets_in != null and $exhausts < $resets_in)
        }'
}

cu_cache_json() {
    local age next fetched_epoch next_at
    age=$(cu_cache_age)
    next=$((CACHE_TTL_SECONDS - age)); [ "$next" -lt 0 ] && next=0
    fetched_epoch=$(cu_iso_to_epoch "$CU_FETCHED_AT") || fetched_epoch=$(cu_now)
    next_at=$(date -u -r $((fetched_epoch + CACHE_TTL_SECONDS)) +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null \
        || date -u -d "@$((fetched_epoch + CACHE_TTL_SECONDS))" +"%Y-%m-%dT%H:%M:%SZ")
    jq -n \
        --arg fetched_at "$CU_FETCHED_AT" \
        --argjson age "$age" \
        --arg age_h "$(cu_format_duration "$age")" \
        --argjson stale "$([ "$age" -ge "$CACHE_TTL_SECONDS" ] && echo true || echo false)" \
        --arg next_at "$next_at" \
        --argjson until "$next" \
        --arg source "$CU_SOURCE" '
        {fetched_at:$fetched_at, age_seconds:$age, age:$age_h, is_stale:$stale,
         next_refresh_at:$next_at, seconds_until_refresh:$until, source:$source}'
}
