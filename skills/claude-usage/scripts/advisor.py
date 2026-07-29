"""Turn a usage snapshot into an answer to "can I afford this workload?".

A single percentage is not enough to decide with. 92% with ten minutes left in
the window is fine; 92% with four hours left is not. A one-line edit and a
twelve-agent fan-out are not the same question. So this module combines three
inputs — headroom, burn rate, and work already in flight — and answers about a
specific workload class.

Everything tunable lives in ``thresholds.json`` (overridable at
``~/.claude/usage-thresholds.json``), not in this file.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from usage_client import Snapshot, UsageError, Window, format_duration, parse_timestamp

_DEFAULTS_PATH = Path(__file__).with_name("thresholds.json")
_USER_OVERRIDE_ENV = "CLAUDE_USAGE_THRESHOLDS"

#: Samples closer together than this cannot produce a trustworthy slope.
_MIN_BURN_SPAN_SECONDS = 120


class WorkloadClass(StrEnum):
    LIGHT = "light"
    MODERATE = "moderate"
    HEAVY = "heavy"
    FANOUT = "fanout"


class Verdict(StrEnum):
    OK = "ok"
    REDUCE = "reduce"
    HOLD = "hold"
    WAIT = "wait"


@dataclass(frozen=True, slots=True)
class Workload:
    kind: WorkloadClass
    agents: int = 1

    def __str__(self) -> str:
        return f"{self.kind}:{self.agents}" if self.kind is WorkloadClass.FANOUT else str(self.kind)


def parse_workload(text: str) -> Workload:
    """Parse ``light`` / ``moderate`` / ``heavy`` / ``fanout`` / ``fanout:8``."""
    cleaned = (text or "").strip().lower()
    match = re.fullmatch(r"(light|moderate|heavy|fanout)(?::(\d+))?", cleaned)
    if not match:
        raise UsageError(
            f"unrecognised workload {text!r}; expected light, moderate, heavy, or fanout[:N]"
        )
    kind = WorkloadClass(match.group(1))
    if kind is not WorkloadClass.FANOUT:
        return Workload(kind)
    count = int(match.group(2)) if match.group(2) else 0
    if match.group(2) and count < 1:
        raise UsageError("fanout size must be at least 1")
    return Workload(kind, count)


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def user_override_path() -> Path:
    import os

    raw = os.environ.get(_USER_OVERRIDE_ENV)
    if raw:
        return Path(raw).expanduser()
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(config).expanduser() if config else Path.home() / ".claude"
    return base / "usage-thresholds.json"


def load_settings() -> dict[str, Any]:
    try:
        with _DEFAULTS_PATH.open(encoding="utf-8") as handle:
            settings = json.load(handle)
    except (OSError, ValueError) as exc:
        raise UsageError(f"could not read bundled thresholds.json: {exc}") from exc

    override = user_override_path()
    if override.is_file():
        try:
            with override.open(encoding="utf-8") as handle:
                settings = _deep_merge(settings, json.load(handle))
        except (OSError, ValueError) as exc:
            raise UsageError(f"could not read {override}: {exc}") from exc
    return settings


def resolve_plan(
    settings: dict[str, Any], explicit: str | None, subscription_type: str | None
) -> tuple[str, dict[str, Any]]:
    """Pick a plan config from an explicit flag, then the credential hint."""
    plans: dict[str, Any] = settings.get("plans", {})

    def lookup(candidate: str | None) -> str | None:
        if not candidate:
            return None
        needle = candidate.strip().lower().replace("-", "_").replace(" ", "_")
        if needle in plans:
            return needle
        for name, config in plans.items():
            aliases = config.get("aliases") or []
            if needle in {str(alias).lower() for alias in aliases}:
                return name
        return None

    resolved = lookup(explicit)
    if resolved is None and explicit:
        raise UsageError(f"unknown plan {explicit!r}; known plans: {', '.join(sorted(plans))}")
    if resolved is None:
        resolved = lookup(subscription_type)
    if resolved is None:
        resolved = settings.get("default_plan") or "unknown"
    if resolved not in plans:
        raise UsageError(f"plan {resolved!r} is not defined in thresholds.json")
    return resolved, plans[resolved]


# --------------------------------------------------------------------------
# Burn rate
# --------------------------------------------------------------------------


def burn_rate_per_hour(
    history: list[dict[str, Any]], window: str, settings: dict[str, Any]
) -> float | None:
    """Percentage points of the window consumed per hour, or None if unknown.

    Only samples since the most recent window reset are used, so a reset does
    not read as a large negative slope.
    """
    minimum = int(settings.get("global", {}).get("burn_rate_min_samples", 2))

    points: list[tuple[datetime, float]] = []
    for entry in history:
        stamped = parse_timestamp(entry.get("t"))
        value = entry.get(window)
        if stamped is None or not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        points.append((stamped, float(value)))
    if len(points) < minimum:
        return None

    points.sort(key=lambda item: item[0])

    # Drop everything up to and including the last drop in utilization; a drop
    # means the window rolled over.
    start = 0
    for index in range(1, len(points)):
        if points[index][1] < points[index - 1][1]:
            start = index
    points = points[start:]
    if len(points) < minimum:
        return None

    first, last = points[0], points[-1]
    span = (last[0] - first[0]).total_seconds()
    if span < _MIN_BURN_SPAN_SECONDS:
        return None
    return max(0.0, (last[1] - first[1]) / (span / 3600.0))


# --------------------------------------------------------------------------
# The verdict
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Advice:
    plan: str
    plan_label: str
    workload: Workload
    window: str
    verdict: Verdict
    max_parallel_agents: int
    reason: str
    utilization: float
    effective_utilization: float
    remaining: float
    in_flight: int
    burn_rate_per_hour: float | None
    projected_at_reset: float | None
    resets_in_seconds: int | None
    imminent_reset: bool
    exhausts_in_seconds: int | None = None

    @property
    def ok(self) -> bool:
        return self.verdict is Verdict.OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan,
            "plan_label": self.plan_label,
            "workload": str(self.workload),
            "window": self.window,
            "verdict": str(self.verdict),
            "max_parallel_agents": self.max_parallel_agents,
            "reason": self.reason,
            "utilization": round(self.utilization, 2),
            "effective_utilization": round(self.effective_utilization, 2),
            "remaining": round(self.remaining, 2),
            "in_flight": self.in_flight,
            "burn_rate_pct_per_hour": (
                None if self.burn_rate_per_hour is None else round(self.burn_rate_per_hour, 2)
            ),
            "projected_at_reset": (
                None if self.projected_at_reset is None else round(self.projected_at_reset, 2)
            ),
            "resets_in_seconds": self.resets_in_seconds,
            "resets_in": format_duration(self.resets_in_seconds),
            "imminent_reset": self.imminent_reset,
            "exhausts_in_seconds": self.exhausts_in_seconds,
            "exhausts_in": format_duration(self.exhausts_in_seconds),
            "exhausts_before_reset": (
                self.exhausts_in_seconds is not None
                and self.resets_in_seconds is not None
                and self.exhausts_in_seconds < self.resets_in_seconds
            ),
        }


def advise(
    snapshot: Snapshot,
    *,
    workload: Workload,
    in_flight: int = 0,
    plan: str | None = None,
    window: str = Window.FIVE_HOUR,
    settings: dict[str, Any] | None = None,
    history: list[dict[str, Any]] | None = None,
) -> Advice:
    settings = settings or load_settings()
    plan_name, plan_config = resolve_plan(settings, plan, snapshot.subscription_type)
    globals_ = settings.get("global", {})

    hard_stop = float(globals_.get("hard_stop", 99.0))
    grace = int(globals_.get("reset_grace_seconds", 900))
    ceilings = plan_config.get("ceilings", {})
    agent_cost = float(plan_config.get("agent_cost_pct", 4.0))
    in_flight_cost = float(plan_config.get("in_flight_cost_pct", 4.0))
    cap = int(plan_config.get("max_agents_cap", 6))

    state = snapshot.window(window)
    utilization = state.utilization
    resets_in = state.resets_in_seconds

    burn = burn_rate_per_hour(history if history is not None else [], window, settings)

    # The cache is deliberately up to ten minutes old. When we know the burn
    # rate, extrapolate forward to now rather than pretending the reading is
    # current.
    age_hours = snapshot.cache.age_seconds / 3600.0
    drift = burn * age_hours if burn is not None else 0.0

    # Unclamped, so the overrun below can measure how badly the pace overshoots.
    projected_raw = None
    if burn is not None and resets_in is not None:
        projected_raw = utilization + burn * (resets_in / 3600.0)
    # Reported clamped: utilization cannot exceed 100, and "projects to 441%"
    # is noise. The useful signal in that case is time-to-exhaustion below.
    projected = None if projected_raw is None else min(100.0, projected_raw)

    imminent = resets_in is not None and resets_in <= grace

    # If the current pace already overruns the window, piling on more parallel
    # work makes that worse. Charge the overrun against headroom so burn rate
    # cuts both ways instead of only compensating for a stale cache. Skipped
    # when the reset is imminent — there is nothing left to overrun.
    overrun_penalty = 0.0
    if projected_raw is not None and projected_raw > 100.0 and not imminent:
        ceiling_penalty = float(globals_.get("max_overrun_penalty_pct", 15.0))
        overrun_penalty = min(projected_raw - 100.0, ceiling_penalty)

    effective = min(
        100.0,
        utilization + drift + overrun_penalty + max(0, in_flight) * in_flight_cost,
    )
    remaining = max(0.0, 100.0 - effective)

    # Fan-out capacity, in agents, given the headroom we are willing to spend.
    fanout_ceiling = float(ceilings.get(WorkloadClass.FANOUT, 80.0))
    usable = max(0.0, fanout_ceiling - effective)
    max_agents = int(usable // agent_cost) if agent_cost > 0 else cap
    if imminent and utilization < hard_stop:
        # The window is about to roll over, so the cost of being wrong is
        # bounded by a few minutes of waiting.
        max_agents = cap
    max_agents = max(0, min(max_agents, cap))

    # How long the remaining headroom lasts at the current pace. When that is
    # sooner than the reset, it is the number that actually matters.
    exhausts_in: float | None = None
    if burn is not None and burn > 0 and remaining > 0:
        exhausts_in = (remaining / burn) * 3600.0

    exhausts_first = (
        exhausts_in is not None and resets_in is not None and exhausts_in < resets_in
    )

    context = (
        f"{remaining:.0f}% headroom on {window}"
        + (f", burning {burn:.1f}%/h" if burn is not None else ", burn rate unknown")
        + (f" with {format_duration(resets_in)} left" if resets_in is not None else "")
    )
    if exhausts_first:
        context += (
            f", exhausted in ~{format_duration(exhausts_in)} at this pace "
            f"— well before the reset"
        )
    elif projected is not None:
        context += f", projects to {projected:.0f}% at reset"
    if in_flight:
        context += f"; {in_flight} agent(s) in flight charged against headroom"
    if window in snapshot.unreliable_windows:
        # The cached reading predates this window's own reset, so the number is
        # stale-high by an unknown amount. Say so rather than quietly deciding
        # on it — the verdict below is conservative, possibly needlessly.
        context += (
            "; WARNING this reading predates the window's reset and is unreliable, refresh first"
        )
    if overrun_penalty > 0:
        context += (
            f"; pace overruns the window, {overrun_penalty:.0f} points charged against headroom"
        )

    # Above the hard stop nothing is affordable — the only useful move is to wait.
    if utilization >= hard_stop:
        return Advice(
            plan=plan_name,
            plan_label=plan_config.get("label", plan_name),
            workload=workload,
            window=window,
            verdict=Verdict.WAIT,
            max_parallel_agents=0,
            reason=(
                f"at {utilization:.0f}% of the {window} window (hard stop {hard_stop:.0f}%). "
                f"Resets in {format_duration(resets_in)}. Wait for reset or stop."
            ),
            utilization=utilization,
            effective_utilization=effective,
            remaining=remaining,
            in_flight=in_flight,
            burn_rate_per_hour=burn,
            projected_at_reset=projected,
            resets_in_seconds=resets_in,
            imminent_reset=imminent,
            exhausts_in_seconds=None if exhausts_in is None else int(exhausts_in),
        )

    if workload.kind is WorkloadClass.FANOUT:
        requested = workload.agents or max(1, max_agents)
        if max_agents >= requested:
            verdict = Verdict.OK
            reason = f"fan-out of {requested} fits: {context}."
        elif max_agents >= 1:
            verdict = Verdict.REDUCE
            reason = (
                f"fan-out of {requested} is too large; {max_agents} fits. {context}."
            )
        else:
            verdict = Verdict.HOLD
            reason = (
                f"no headroom for new fan-out (ceiling {fanout_ceiling:.0f}%, "
                f"effective {effective:.0f}%). Finish in-flight work first. {context}."
            )
    else:
        ceiling = float(ceilings.get(workload.kind, 90.0))
        allowed = effective < ceiling
        if not allowed and imminent:
            allowed = True
            verdict = Verdict.OK
            reason = (
                f"{workload.kind} work allowed despite {effective:.0f}% effective usage: "
                f"window resets in {format_duration(resets_in)}, so the downside is bounded. {context}."
            )
        elif allowed:
            verdict = Verdict.OK
            reason = f"{workload.kind} work fits under the {ceiling:.0f}% ceiling. {context}."
        else:
            verdict = Verdict.HOLD
            reason = (
                f"{workload.kind} work exceeds the {ceiling:.0f}% ceiling at "
                f"{effective:.0f}% effective usage. Checkpoint and converge. {context}."
            )

    return Advice(
        plan=plan_name,
        plan_label=plan_config.get("label", plan_name),
        workload=workload,
        window=window,
        verdict=verdict,
        max_parallel_agents=max_agents,
        reason=reason,
        utilization=utilization,
        effective_utilization=effective,
        remaining=remaining,
        in_flight=in_flight,
        burn_rate_per_hour=burn,
        projected_at_reset=projected,
        resets_in_seconds=resets_in,
        imminent_reset=imminent,
        exhausts_in_seconds=None if exhausts_in is None else int(exhausts_in),
    )


def now_utc() -> datetime:
    return datetime.now(UTC)
