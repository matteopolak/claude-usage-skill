#!/usr/bin/env python3
"""Gate work on Claude usage: decide, or block until it is safe to proceed.

    # Can I afford this right now? Exit 2 if not.
    usage_gate.py --workload fanout:8 --in-flight 2

    # Raw percentage line, for scripts that want one.
    usage_gate.py --window five_hour --threshold 90

    # Park until the session window rolls over.
    usage_gate.py --wait-for-reset

    # Run until usage climbs to 99%, then stop.
    usage_gate.py --threshold 99 --watch

Exit codes are shared across the skill; see usage_client.ExitCode.

NOTE: this file must stay parseable on Python 3.9 so the _bootstrap re-exec can
run before anything modern is imported. No `match` statements.
"""

from __future__ import annotations

import _bootstrap  # noqa: F401  # re-execs into python3.11+ when needed

import argparse
import json
import sys
import time

from advisor import Verdict, WorkloadClass, advise, load_settings, parse_workload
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

#: Never poll faster than the cache floor — a tighter loop cannot see new data
#: and only risks the punitive rate-limit bucket.
MIN_INTERVAL_SECONDS = CACHE_TTL_SECONDS

#: Re-check shortly after a reset rather than trusting the original timestamp.
_POST_RESET_SETTLE_SECONDS = 30


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="usage_gate.py",
        description="Gate or block work based on Claude usage limits.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Polling honours the 10-minute cache floor, so --watch can be up to\n"
            "10 minutes late. --wait-for-reset sleeps to the reset timestamp and\n"
            "is unaffected."
        ),
    )
    parser.add_argument(
        "--window", default=Window.FIVE_HOUR, choices=_ALL_WINDOWS, help="window to gate on"
    )

    mode = parser.add_argument_group("what to ask")
    mode.add_argument(
        "--workload",
        metavar="CLASS",
        help="light | moderate | heavy | fanout[:N] — the affordability question",
    )
    mode.add_argument("--in-flight", type=int, default=0, metavar="N", help="agents already running")
    mode.add_argument("--plan", metavar="PLAN", help="override plan detection, e.g. max_5x")
    mode.add_argument(
        "--threshold",
        type=float,
        metavar="PCT",
        help="raw percentage gate; exit 2 when utilization >= PCT",
    )

    block = parser.add_argument_group("blocking")
    block.add_argument(
        "--watch", action="store_true", help="poll until the threshold is crossed, then exit 2"
    )
    block.add_argument(
        "--wait-for-reset", action="store_true", help="block until the window resets"
    )
    block.add_argument(
        "--wait-below",
        type=float,
        metavar="PCT",
        help="block until utilization drops below PCT",
    )
    block.add_argument(
        "--interval",
        type=int,
        default=MIN_INTERVAL_SECONDS,
        metavar="SECONDS",
        help=f"poll interval (minimum and default {MIN_INTERVAL_SECONDS})",
    )
    block.add_argument(
        "--timeout", type=int, metavar="SECONDS", help="give up after this long and exit 1"
    )

    parser.add_argument("--json", action="store_true", help="emit JSON state transitions")
    parser.add_argument("--quiet", action="store_true", help="suppress progress on stderr")
    return parser


def _emit(args: argparse.Namespace, payload: dict, human: str) -> None:
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(human)


def _progress(args: argparse.Namespace, message: str) -> None:
    if not args.quiet:
        print(message, file=sys.stderr)


def _snapshot(settings: dict) -> Snapshot:
    return fetch_usage(settings=settings.get("global", {}))


def _run_advice(args: argparse.Namespace, settings: dict) -> int:
    snapshot = _snapshot(settings)
    advice = advise(
        snapshot,
        workload=parse_workload(args.workload),
        in_flight=args.in_flight,
        plan=args.plan,
        window=args.window,
        settings=settings,
        history=read_history(),
    )
    payload = advice.to_dict()
    payload["cache"] = snapshot.cache.to_dict()
    # max_parallel_agents only means something for a fan-out; showing it next to
    # an `ok` verdict on single-agent work just reads as a contradiction.
    capacity = (
        f", max parallel agents {advice.max_parallel_agents}"
        if advice.workload.kind is WorkloadClass.FANOUT
        else ""
    )
    human = f"verdict: {advice.verdict} (plan {advice.plan_label}{capacity})\n{advice.reason}"
    _emit(args, payload, human)
    return ExitCode.OK if advice.verdict is Verdict.OK else ExitCode.THRESHOLD


def _threshold_state(snapshot: Snapshot, args: argparse.Namespace) -> tuple[float, bool]:
    utilization = snapshot.window(args.window).utilization
    return utilization, utilization >= args.threshold


def _run_threshold(args: argparse.Namespace, settings: dict) -> int:
    snapshot = _snapshot(settings)
    utilization, crossed = _threshold_state(snapshot, args)
    payload = {
        "window": args.window,
        "utilization": round(utilization, 2),
        "threshold": args.threshold,
        "crossed": crossed,
        "cache": snapshot.cache.to_dict(),
    }
    human = (
        f"{args.window} at {utilization:.1f}% "
        f"({'>=' if crossed else '<'} threshold {args.threshold:.1f}%)"
    )
    _emit(args, payload, human)
    return ExitCode.THRESHOLD if crossed else ExitCode.OK


def _sleep(seconds: float, deadline: float | None) -> bool:
    """Sleep in short slices so Ctrl-C stays responsive. False if timed out."""
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(min(1.0, end - time.monotonic()))
    return True


def _run_watch(args: argparse.Namespace, settings: dict) -> int:
    deadline = time.monotonic() + args.timeout if args.timeout else None
    interval = max(args.interval, MIN_INTERVAL_SECONDS)
    while True:
        snapshot = _snapshot(settings)
        utilization, crossed = _threshold_state(snapshot, args)
        if crossed:
            payload = {
                "window": args.window,
                "utilization": round(utilization, 2),
                "threshold": args.threshold,
                "crossed": True,
                "cache": snapshot.cache.to_dict(),
            }
            _emit(args, payload, f"{args.window} reached {utilization:.1f}%")
            return ExitCode.THRESHOLD
        _progress(
            args,
            f"{args.window} at {utilization:.1f}% (threshold {args.threshold:.1f}%); "
            f"next check in {format_duration(interval)}",
        )
        if not _sleep(interval, deadline):
            print("error: timed out waiting for the threshold", file=sys.stderr)
            return ExitCode.ERROR


def _run_wait_below(args: argparse.Namespace, settings: dict) -> int:
    deadline = time.monotonic() + args.timeout if args.timeout else None
    interval = max(args.interval, MIN_INTERVAL_SECONDS)
    while True:
        snapshot = _snapshot(settings)
        utilization = snapshot.window(args.window).utilization
        if utilization < args.wait_below:
            payload = {
                "window": args.window,
                "utilization": round(utilization, 2),
                "wait_below": args.wait_below,
                "cache": snapshot.cache.to_dict(),
            }
            _emit(args, payload, f"{args.window} dropped to {utilization:.1f}%")
            return ExitCode.OK
        _progress(
            args,
            f"{args.window} at {utilization:.1f}%, waiting for < {args.wait_below:.1f}%; "
            f"next check in {format_duration(interval)}",
        )
        if not _sleep(interval, deadline):
            print("error: timed out waiting for usage to drop", file=sys.stderr)
            return ExitCode.ERROR


def _run_wait_for_reset(args: argparse.Namespace, settings: dict) -> int:
    deadline = time.monotonic() + args.timeout if args.timeout else None
    while True:
        snapshot = _snapshot(settings)
        state = snapshot.window(args.window)
        resets_in = state.resets_in_seconds

        if resets_in is None:
            print(
                f"error: {args.window} did not report a reset time, cannot wait",
                file=sys.stderr,
            )
            return ExitCode.ERROR

        if resets_in <= 0:
            # The timestamp has passed. Confirm utilization actually dropped
            # before declaring success — the reported reset can lag slightly.
            if state.utilization < 100.0:
                payload = {
                    "window": args.window,
                    "utilization": round(state.utilization, 2),
                    "reset": True,
                    "cache": snapshot.cache.to_dict(),
                }
                _emit(
                    args,
                    payload,
                    f"{args.window} has reset; now at {state.utilization:.1f}%",
                )
                return ExitCode.OK
            _progress(args, "reset time passed but usage is still pinned; re-checking")
            if not _sleep(MIN_INTERVAL_SECONDS, deadline):
                print("error: timed out waiting for the window to reset", file=sys.stderr)
                return ExitCode.ERROR
            continue

        # Sleep to the reset, plus a settle margin, but wake at least once per
        # cache TTL so a long sleep re-reads rather than trusting a stale value.
        nap = min(resets_in + _POST_RESET_SETTLE_SECONDS, MIN_INTERVAL_SECONDS)
        _progress(
            args,
            f"{args.window} at {state.utilization:.1f}%, resets in "
            f"{format_duration(resets_in)}; sleeping {format_duration(nap)}",
        )
        if not _sleep(nap, deadline):
            print("error: timed out waiting for the window to reset", file=sys.stderr)
            return ExitCode.ERROR


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    wants_threshold = args.threshold is not None
    if args.watch and not wants_threshold:
        parser.error("--watch requires --threshold")
    if not any([args.workload, wants_threshold, args.wait_for_reset, args.wait_below is not None]):
        parser.error(
            "nothing to do: pass --workload, --threshold, --wait-for-reset, or --wait-below"
        )
    if args.interval < MIN_INTERVAL_SECONDS and not args.quiet:
        print(
            f"note: raising --interval to the {MIN_INTERVAL_SECONDS}s cache floor",
            file=sys.stderr,
        )

    settings = load_settings()

    # If we are told to wait for a reset, that is the blocking action; any
    # threshold given alongside it decides *whether* waiting is necessary.
    if args.wait_for_reset:
        if wants_threshold:
            snapshot = _snapshot(settings)
            utilization, crossed = _threshold_state(snapshot, args)
            if not crossed:
                _emit(
                    args,
                    {
                        "window": args.window,
                        "utilization": round(utilization, 2),
                        "threshold": args.threshold,
                        "crossed": False,
                        "waited": False,
                        "cache": snapshot.cache.to_dict(),
                    },
                    f"{args.window} at {utilization:.1f}%, below {args.threshold:.1f}% — not waiting",
                )
                return ExitCode.OK
            _progress(args, f"{args.window} at {utilization:.1f}%; waiting for reset")
        return _run_wait_for_reset(args, settings)

    if args.wait_below is not None:
        return _run_wait_below(args, settings)
    if args.watch:
        return _run_watch(args, settings)
    if args.workload:
        return _run_advice(args, settings)
    return _run_threshold(args, settings)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UsageError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(error.exit_code) from error
    except KeyboardInterrupt:
        raise SystemExit(130) from None
