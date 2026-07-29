#!/usr/bin/env bash
# Block or exit on a Claude usage threshold.
#
#   usage_gate.sh --threshold 90                 # exit 2 if at/above 90%
#   usage_gate.sh --wait-for-reset               # park until the window resets
#   usage_gate.sh --threshold 99 --wait-for-reset
#   usage_gate.sh --threshold 90 --watch         # run until usage hits 90%
#   usage_gate.sh --wait-below 50
#
# Mechanical checks against a number you choose. Deciding which number is right
# for the work at hand is the caller's job — see usage.sh for the level, pace,
# and time-to-empty needed to make that call.
#
# The waiting modes block for a long time. Run them backgrounded rather than
# holding up a turn.

set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
# shellcheck source=_common.sh
. ./_common.sh

# Never poll faster than the cache floor: a tighter loop cannot see new data and
# only risks the punitive rate-limit bucket.
MIN_INTERVAL=$CACHE_TTL_SECONDS
POST_RESET_SETTLE=30

WINDOW=five_hour
THRESHOLD=""
WAIT_BELOW=""
WATCH=false
WAIT_FOR_RESET=false
INTERVAL=$MIN_INTERVAL
TIMEOUT=""
JSON=false
QUIET=false

usage_text() {
    cat <<'EOF'
usage_gate.sh — block or exit on a Claude usage threshold

  --window W         window to gate on (default: five_hour)
  --threshold PCT    exit 2 when utilization >= PCT
  --watch            poll until --threshold is crossed, then exit 2
  --wait-for-reset   block until the window resets
  --wait-below PCT   block until utilization drops below PCT
  --interval N       poll interval in seconds (minimum and default 600)
  --timeout N        give up after N seconds and exit 1
  --json             emit JSON
  --quiet            suppress progress on stderr

--wait-for-reset sleeps to the reset timestamp and re-verifies on waking, so it
is precise. --watch and --wait-below poll, and polling honours the 10-minute
cache floor, so they can be up to 10 minutes late.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --window) WINDOW="$2"; shift 2 ;;
        --threshold) THRESHOLD="$2"; shift 2 ;;
        --wait-below) WAIT_BELOW="$2"; shift 2 ;;
        --watch) WATCH=true; shift ;;
        --wait-for-reset) WAIT_FOR_RESET=true; shift ;;
        --interval) INTERVAL="$2"; shift 2 ;;
        --timeout) TIMEOUT="$2"; shift 2 ;;
        --json) JSON=true; shift ;;
        --quiet) QUIET=true; shift ;;
        -h|--help) usage_text; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

case "$WINDOW" in
    five_hour|seven_day|seven_day_opus|seven_day_sonnet) ;;
    *) die "unknown window: $WINDOW" ;;
esac
[ "$WATCH" = true ] && [ -z "$THRESHOLD" ] && die "--watch requires --threshold"
if [ -z "$THRESHOLD" ] && [ -z "$WAIT_BELOW" ] && [ "$WAIT_FOR_RESET" != true ]; then
    die "nothing to do: pass --threshold, --wait-for-reset, or --wait-below"
fi
if [ "$INTERVAL" -lt "$MIN_INTERVAL" ]; then
    [ "$QUIET" != true ] && printf 'note: raising --interval to the %ss cache floor\n' "$MIN_INTERVAL" >&2
    INTERVAL=$MIN_INTERVAL
fi

cu_require_deps

DEADLINE=""
[ -n "$TIMEOUT" ] && DEADLINE=$(( $(cu_now) + TIMEOUT ))

progress() { [ "$QUIET" != true ] && printf '%s\n' "$1" >&2; return 0; }

emit() {
    local human="$1"; shift
    if [ "$JSON" = true ]; then
        jq -n --argjson cache "$(cu_cache_json)" --arg window "$WINDOW" \
              --argjson w "$(cu_window_json "$WINDOW")" --argjson extra "${1:-\{\}}" \
              '{window:$window, cache:$cache} + $w + $extra'
    else
        printf '%s\n' "$human"
    fi
}

# Sleep in slices so Ctrl-C stays responsive; returns 1 when the timeout hits.
nap() {
    local remaining="$1" slice
    while [ "$remaining" -gt 0 ]; do
        if [ -n "$DEADLINE" ] && [ "$(cu_now)" -ge "$DEADLINE" ]; then return 1; fi
        slice=$remaining; [ "$slice" -gt 5 ] && slice=5
        sleep "$slice"
        remaining=$((remaining - slice))
    done
    return 0
}

# Numeric >= without bc.
gte() { awk -v a="$1" -v b="$2" 'BEGIN { exit !(a >= b) }'; }
lt()  { awk -v a="$1" -v b="$2" 'BEGIN { exit !(a < b) }'; }

refresh() { CU_WARNINGS=(); cu_fetch; cu_emit_warnings; }

# --- one-shot threshold -----------------------------------------------------

if [ -n "$THRESHOLD" ] && [ "$WATCH" != true ] && [ "$WAIT_FOR_RESET" != true ]; then
    refresh
    util=$(cu_window_utilization "$WINDOW")
    if gte "$util" "$THRESHOLD"; then
        emit "$(printf '%s at %.1f%% (>= threshold %.1f%%)' "$WINDOW" "$util" "$THRESHOLD")" \
             "$(jq -n --argjson t "$THRESHOLD" '{threshold:$t, crossed:true}')"
        exit $EXIT_THRESHOLD
    fi
    emit "$(printf '%s at %.1f%% (< threshold %.1f%%)' "$WINDOW" "$util" "$THRESHOLD")" \
         "$(jq -n --argjson t "$THRESHOLD" '{threshold:$t, crossed:false}')"
    exit $EXIT_OK
fi

# --- watch ------------------------------------------------------------------

if [ "$WATCH" = true ]; then
    while true; do
        refresh
        util=$(cu_window_utilization "$WINDOW")
        if gte "$util" "$THRESHOLD"; then
            emit "$(printf '%s reached %.1f%%' "$WINDOW" "$util")" \
                 "$(jq -n --argjson t "$THRESHOLD" '{threshold:$t, crossed:true}')"
            exit $EXIT_THRESHOLD
        fi
        progress "$(printf '%s at %.1f%% (threshold %.1f%%); next check in %s' \
            "$WINDOW" "$util" "$THRESHOLD" "$(cu_format_duration "$INTERVAL")")"
        nap "$INTERVAL" || die "timed out waiting for the threshold"
    done
fi

# --- wait below -------------------------------------------------------------

if [ -n "$WAIT_BELOW" ]; then
    while true; do
        refresh
        util=$(cu_window_utilization "$WINDOW")
        if lt "$util" "$WAIT_BELOW"; then
            emit "$(printf '%s dropped to %.1f%%' "$WINDOW" "$util")" \
                 "$(jq -n --argjson b "$WAIT_BELOW" '{wait_below:$b}')"
            exit $EXIT_OK
        fi
        progress "$(printf '%s at %.1f%%, waiting for < %.1f%%; next check in %s' \
            "$WINDOW" "$util" "$WAIT_BELOW" "$(cu_format_duration "$INTERVAL")")"
        nap "$INTERVAL" || die "timed out waiting for usage to drop"
    done
fi

# --- wait for reset ---------------------------------------------------------

# A threshold alongside --wait-for-reset decides whether waiting is needed.
if [ -n "$THRESHOLD" ]; then
    refresh
    util=$(cu_window_utilization "$WINDOW")
    if ! gte "$util" "$THRESHOLD"; then
        emit "$(printf '%s at %.1f%%, below %.1f%% — not waiting' "$WINDOW" "$util" "$THRESHOLD")" \
             "$(jq -n --argjson t "$THRESHOLD" '{threshold:$t, crossed:false, waited:false}')"
        exit $EXIT_OK
    fi
    progress "$(printf '%s at %.1f%%; waiting for reset' "$WINDOW" "$util")"
fi

while true; do
    refresh
    resets_in=$(cu_window_resets_in "$WINDOW")
    util=$(cu_window_utilization "$WINDOW")

    if [ -z "$resets_in" ]; then
        die "$WINDOW did not report a reset time, cannot wait"
    fi

    if [ "$resets_in" -le 0 ]; then
        # Timestamp passed — confirm usage actually dropped, since the reported
        # reset can lag slightly.
        if lt "$util" 100; then
            emit "$(printf '%s has reset; now at %.1f%%' "$WINDOW" "$util")" \
                 "$(jq -n '{reset:true}')"
            exit $EXIT_OK
        fi
        progress "reset time passed but usage is still pinned; re-checking"
        nap "$MIN_INTERVAL" || die "timed out waiting for the window to reset"
        continue
    fi

    # Sleep toward the reset, but wake at least once per cache TTL so a long
    # sleep re-reads rather than trusting a stale value.
    sleep_for=$((resets_in + POST_RESET_SETTLE))
    [ "$sleep_for" -gt "$MIN_INTERVAL" ] && sleep_for=$MIN_INTERVAL
    progress "$(printf '%s at %.1f%%, resets in %s; sleeping %s' \
        "$WINDOW" "$util" "$(cu_format_duration "$resets_in")" "$(cu_format_duration "$sleep_for")")"
    nap "$sleep_for" || die "timed out waiting for the window to reset"
done
