#!/usr/bin/env bash
# Report Claude subscription usage: level, time left, and how fast it is climbing.
#
#   usage.sh                                     # human summary
#   usage.sh --json                              # machine readable
#   usage.sh --window five_hour --field utilization
#
# Reports facts and makes no judgements. Deciding how much work to start,
# whether to ramp down, or when to pause is the caller's job.

set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
# shellcheck source=_common.sh
. ./_common.sh

WINDOWS=(five_hour seven_day seven_day_opus seven_day_sonnet)
WINDOW=all
FIELD=""
JSON=false
FRESH=false
FORCE=false
MAX_AGE=""
QUIET=false

usage_text() {
    cat <<'EOF'
usage.sh — report Claude session (5h) and weekly (7d) usage

  --window W     five_hour | seven_day | seven_day_opus | seven_day_sonnet
                 | extra_usage | all   (default: all)
  --field F      utilization | remaining | resets_at | resets_in | burn_rate
                 | exhausts_in | age   (requires a specific --window)
  --json         emit JSON
  --fresh        prefer live data (still respects the 10-minute floor)
  --force        with --fresh, ignore the floor; do not use in loops
  --max-age N    exit 5 rather than return data older than N seconds
  --quiet        suppress warnings on stderr

Data is cached for 10 minutes by design. Every response reports how old it is
and when a refresh becomes possible.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --window) WINDOW="$2"; shift 2 ;;
        --field) FIELD="$2"; shift 2 ;;
        --json) JSON=true; shift ;;
        --fresh) FRESH=true; shift ;;
        --force) FORCE=true; shift ;;
        --max-age) MAX_AGE="$2"; shift 2 ;;
        --quiet) QUIET=true; shift ;;
        -h|--help) usage_text; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

case "$WINDOW" in
    five_hour|seven_day|seven_day_opus|seven_day_sonnet|extra_usage|all) ;;
    *) die "unknown window: $WINDOW" ;;
esac
if [ -n "$FIELD" ] && [ "$FIELD" != "age" ]; then
    case "$WINDOW" in
        all|extra_usage) die "--field requires a specific --window" ;;
    esac
fi
[ "$FORCE" = true ] && [ "$FRESH" != true ] && die "--force only applies together with --fresh"

cu_require_deps
cu_fetch "$FRESH" "$FORCE"
cu_emit_warnings

if [ -n "$MAX_AGE" ]; then
    age=$(cu_cache_age)
    if [ "$age" -gt "$MAX_AGE" ]; then
        printf 'error: cached usage is %ss old, older than the requested --max-age %ss.\n' \
            "$age" "$MAX_AGE" >&2
        exit $EXIT_STALE
    fi
fi

# --- single field -----------------------------------------------------------

if [ -n "$FIELD" ]; then
    case "$FIELD" in
        age) cu_cache_age; echo ;;
        utilization) cu_window_json "$WINDOW" | jq -r '.utilization' ;;
        remaining) cu_window_json "$WINDOW" | jq -r '.remaining' ;;
        resets_at) cu_window_json "$WINDOW" | jq -r '.resets_at // ""' ;;
        resets_in) cu_window_json "$WINDOW" | jq -r '.resets_in_seconds // ""' ;;
        burn_rate) cu_window_json "$WINDOW" | jq -r '.burn_rate_pct_per_hour // ""' ;;
        exhausts_in) cu_window_json "$WINDOW" | jq -r '.exhausts_in_seconds // ""' ;;
        *) die "unknown field: $FIELD" ;;
    esac
    exit $EXIT_OK
fi

TIER=$(cu_plan_tier)
PLAN=$(cu_plan_label "$TIER")

# --- JSON -------------------------------------------------------------------

if [ "$JSON" = true ]; then
    out=$(jq -n --argjson cache "$(cu_cache_json)" --arg plan "$PLAN" --arg tier "$TIER" \
        '{cache:$cache, plan:(if $plan == "" then null else $plan end),
          plan_tier:(if $tier == "" then null else $tier end)}')
    if [ "$WINDOW" = all ]; then
        for w in "${WINDOWS[@]}"; do
            out=$(printf '%s' "$out" | jq --arg w "$w" --argjson v "$(cu_window_json "$w")" '.[$w] = $v')
        done
        out=$(printf '%s' "$out" | jq --argjson e "$(printf '%s' "$CU_RAW" | jq '{
            is_enabled: (.extra_usage.is_enabled // false),
            utilization: (.extra_usage.utilization // null),
            used_credits_usd: (if .extra_usage.used_credits == null then null else (.extra_usage.used_credits / 100) end),
            monthly_limit_usd: (if .extra_usage.monthly_limit == null then null else (.extra_usage.monthly_limit / 100) end)
        }')" '.extra_usage = $e')
    else
        out=$(printf '%s' "$out" | jq --arg w "$WINDOW" --argjson v "$(cu_window_json "$WINDOW")" '.[$w] = $v')
    fi
    unreliable=$(cu_unreliable_windows | jq -R . | jq -sc .)
    [ "$unreliable" != "[]" ] && out=$(printf '%s' "$out" | jq --argjson u "$unreliable" '.unreliable_windows = $u')
    printf '%s\n' "$out"
    exit $EXIT_OK
fi

# --- human ------------------------------------------------------------------

age=$(cu_cache_age)
stamp=$(cu_epoch_to_hm "$(cu_iso_to_epoch "$CU_FETCHED_AT")")
case "$CU_SOURCE" in
    network) header="usage as of $stamp (just fetched)" ;;
    *)
        if [ "$age" -ge "$CACHE_TTL_SECONDS" ]; then
            header="usage as of $stamp ($(cu_format_duration "$age") ago, STALE — refresh unavailable)"
        else
            header="usage as of $stamp ($(cu_format_duration "$age") ago) · refreshable in $(cu_format_duration $((CACHE_TTL_SECONDS - age)))"
        fi
        ;;
esac
[ -n "$PLAN" ] && header="$header · plan $PLAN"
printf '%s\n\n' "$header"

render_window() {
    local w="$1" json util resets burn exhausts before
    json=$(cu_window_json "$w")
    util=$(printf '%s' "$json" | jq -r '.utilization')
    resets=$(printf '%s' "$json" | jq -r 'if .resets_at then "resets in " + .resets_in else "reset time unknown" end')
    burn=$(printf '%s' "$json" | jq -r '.burn_rate_pct_per_hour // ""')
    exhausts=$(printf '%s' "$json" | jq -r '.exhausts_in // ""')
    before=$(printf '%s' "$json" | jq -r '.exhausts_before_reset')

    local line
    line=$(printf '%-18s %5.1f%%  (%s)' "$w" "$util" "$resets")
    if [ -z "$burn" ]; then
        line="$line   pace unknown"
    else
        line="$line$(printf '   +%.1f%%/h' "$burn")"
        if [ -n "$exhausts" ] && [ "$exhausts" != "unknown" ]; then
            line="$line, empty in ~$exhausts"
            [ "$before" = true ] && line="$line ← before reset"
        fi
    fi
    printf '%s\n' "$line"
}

if [ "$WINDOW" = all ] || [ "$WINDOW" = extra_usage ]; then
    for w in "${WINDOWS[@]}"; do
        cu_window_present "$w" && render_window "$w"
    done
else
    if cu_window_present "$WINDOW"; then
        render_window "$WINDOW"
    else
        printf '%-18s not reported for this account\n' "$WINDOW"
    fi
fi

if [ "$WINDOW" = all ] || [ "$WINDOW" = extra_usage ]; then
    if printf '%s' "$CU_RAW" | jq -e '.extra_usage.is_enabled == true' >/dev/null 2>&1; then
        printf '%s' "$CU_RAW" | jq -r '"\("extra_usage" | .[0:18]) $\(((.extra_usage.used_credits // 0)/100)) / $\(((.extra_usage.monthly_limit // 0)/100))"'
    elif [ "$WINDOW" = extra_usage ]; then
        printf '%-18s disabled\n' extra_usage
    fi
fi

exit $EXIT_OK
