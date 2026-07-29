#!/usr/bin/env python3
"""Report current Claude subscription usage.

    usage.py                       # human summary of every window
    usage.py --json                # machine readable, includes cache metadata
    usage.py --window five_hour --field utilization
    usage.py --advise --workload fanout:8 --in-flight 2

Exit codes are shared across the skill; see usage_client.ExitCode.
"""

from __future__ import annotations

import _bootstrap  # noqa: F401  # re-execs into python3.11+ when needed

import argparse
import json
import sys

from advisor import WorkloadClass, advise, load_settings, parse_workload, resolve_plan
from usage_client import (
    CACHE_TTL_SECONDS,
    ExitCode,
    Snapshot,
    UsageError,
    Window,
    fetch_usage,
    format_duration,
    read_history,
)

_ALL_WINDOWS = [window.value for window in Window]
_FIELDS = ("utilization", "remaining", "resets_at", "resets_in", "age")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="usage.py",
        description="Report Claude session (5h) and weekly (7d) usage.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Data is cached for 10 minutes by design. Every response reports how\n"
            "old it is and when a refresh becomes possible."
        ),
    )
    parser.add_argument(
        "--window",
        default="all",
        choices=[*_ALL_WINDOWS, "extra_usage", "all"],
        help="which window to report (default: all)",
    )
    parser.add_argument(
        "--field",
        choices=_FIELDS,
        help="print a single value, for shell interpolation; requires --window",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="prefer live data (still respects the 10-minute floor)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="with --fresh, ignore the 10-minute floor; do not use in loops",
    )
    parser.add_argument(
        "--max-age",
        type=int,
        metavar="SECONDS",
        help="fail with exit code 5 rather than returning data older than this",
    )
    parser.add_argument("--quiet", action="store_true", help="suppress warnings on stderr")

    advice = parser.add_argument_group("affordability")
    advice.add_argument(
        "--advise",
        action="store_true",
        help="report whether a workload is affordable right now",
    )
    advice.add_argument(
        "--workload",
        default="moderate",
        metavar="CLASS",
        help="light | moderate | heavy | fanout[:N] (default: moderate)",
    )
    advice.add_argument(
        "--in-flight", type=int, default=0, metavar="N", help="agents already running"
    )
    advice.add_argument("--plan", metavar="PLAN", help="override plan detection, e.g. max_5x")
    return parser


def _summary_line(snapshot: Snapshot) -> str:
    cache = snapshot.cache
    stamp = cache.fetched_at.strftime("%H:%M")
    if cache.source == "network":
        return f"usage as of {stamp} (just fetched)"
    if cache.is_stale:
        return f"usage as of {stamp} ({format_duration(cache.age_seconds)} ago, STALE — refresh unavailable)"
    return (
        f"usage as of {stamp} ({format_duration(cache.age_seconds)} ago) "
        f"· refreshable in {format_duration(cache.seconds_until_refresh)}"
    )


def _render_human(snapshot: Snapshot, window: str, plan_label: str | None = None) -> str:
    lines = [_summary_line(snapshot)]
    # Show the friendly label ("Max 5x"), not the raw tier string
    # ("default_claude_max_5x") the profile endpoint returns.
    if plan_label:
        lines[0] += f" · plan {plan_label}"
    lines.append("")

    names = _ALL_WINDOWS if window in ("all", "extra_usage") else [window]
    for name in names:
        state = snapshot.windows[name]
        if not state.present:
            if window == "all":
                continue
            lines.append(f"{name:<18} not reported for this account")
            continue
        resets = (
            f"resets in {format_duration(state.resets_in_seconds)}"
            if state.resets_at
            else "reset time unknown"
        )
        lines.append(f"{name:<18} {state.utilization:5.1f}%  ({resets})")

    extra = snapshot.extra_usage
    if window in ("all", "extra_usage"):
        if extra.is_enabled:
            used = extra.to_dict()["used_credits_usd"]
            limit = extra.to_dict()["monthly_limit_usd"]
            if used is not None and limit is not None:
                lines.append(f"{'extra_usage':<18} ${used:.2f} / ${limit:.2f}")
            else:
                lines.append(f"{'extra_usage':<18} enabled")
        elif window == "extra_usage":
            lines.append(f"{'extra_usage':<18} disabled")

    return "\n".join(lines)


def _field_value(snapshot: Snapshot, window: str, field: str) -> str:
    # NOTE: entry-point modules must stay parseable on Python 3.9 so that the
    # _bootstrap re-exec can run. No `match` statements here.
    if field == "age":
        return str(snapshot.cache.age_seconds)
    state = snapshot.windows[window]
    if field == "utilization":
        return f"{state.utilization:.2f}"
    if field == "remaining":
        return f"{state.remaining:.2f}"
    if field == "resets_at":
        return state.resets_at.isoformat().replace("+00:00", "Z") if state.resets_at else ""
    if field == "resets_in":
        return str(state.resets_in_seconds if state.resets_in_seconds is not None else "")
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.field and args.window in ("all", "extra_usage") and args.field != "age":
        parser.error("--field requires a specific --window")
    if args.force and not args.fresh:
        parser.error("--force only applies together with --fresh")

    settings = load_settings()
    snapshot = fetch_usage(fresh=args.fresh, force=args.force, settings=settings.get("global", {}))

    if not args.quiet:
        for warning in snapshot.all_warnings():
            print(f"warning: {warning}", file=sys.stderr)

    if args.max_age is not None and snapshot.cache.age_seconds > args.max_age:
        print(
            f"error: cached usage is {snapshot.cache.age_seconds}s old, "
            f"older than the requested --max-age {args.max_age}s. "
            f"Next refresh possible in {format_duration(snapshot.cache.seconds_until_refresh)}.",
            file=sys.stderr,
        )
        return ExitCode.STALE

    if args.advise:
        advice = advise(
            snapshot,
            workload=parse_workload(args.workload),
            in_flight=args.in_flight,
            plan=args.plan,
            settings=settings,
            history=read_history(),
        )
        if args.json:
            payload = advice.to_dict()
            payload["cache"] = snapshot.cache.to_dict()
            print(json.dumps(payload, indent=2))
        else:
            print(_summary_line(snapshot))
            print()
            print(f"verdict: {advice.verdict}  (plan: {advice.plan_label})")
            # Only meaningful for a fan-out; alongside a single-agent `ok` it
            # just reads as a contradiction.
            if advice.workload.kind is WorkloadClass.FANOUT:
                print(f"max parallel agents: {advice.max_parallel_agents}")
            print(advice.reason)
        return ExitCode.OK

    if args.field:
        print(_field_value(snapshot, args.window, args.field))
        return ExitCode.OK

    if args.json:
        payload = snapshot.to_dict()
        if args.window not in ("all",):
            payload = {
                "cache": payload["cache"],
                "subscription_type": payload["subscription_type"],
                args.window: payload[args.window],
            }
        print(json.dumps(payload, indent=2))
        return ExitCode.OK

    try:
        _, plan_config = resolve_plan(settings, args.plan, snapshot.subscription_type)
        plan_label = plan_config.get("label")
    except UsageError:
        plan_label = snapshot.subscription_type

    print(_render_human(snapshot, args.window, plan_label))
    return ExitCode.OK


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UsageError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(error.exit_code) from error
    except KeyboardInterrupt:
        raise SystemExit(130) from None
