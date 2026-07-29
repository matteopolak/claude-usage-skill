#!/usr/bin/env python3
"""Tests for the affordability model and the client's parsing/cache helpers.

Run with:  python3.14 -m unittest discover -s skills/claude-usage/scripts -v

These paths are impractical to exercise against the live API — you cannot make
the account sit at 93% with eight minutes to reset on demand — so the decision
model is tested against synthetic snapshots.
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from advisor import (
    Verdict,
    WorkloadClass,
    advise,
    burn_rate_per_hour,
    load_settings,
    parse_workload,
    resolve_plan,
)
from usage_client import (
    Source,
    UsageError,
    Window,
    build_snapshot,
    format_duration,
    parse_timestamp,
)

SETTINGS = load_settings()


def make_snapshot(
    *,
    utilization: float,
    resets_in_seconds: int | None = 3600,
    age_seconds: int = 0,
    subscription_type: str | None = "max_5x",
    seven_day: float = 10.0,
):
    now = datetime.now(UTC)
    resets_at = (
        (now + timedelta(seconds=resets_in_seconds)).isoformat().replace("+00:00", "Z")
        if resets_in_seconds is not None
        else None
    )
    raw = {
        "five_hour": {"utilization": utilization, "resets_at": resets_at},
        "seven_day": {
            "utilization": seven_day,
            "resets_at": (now + timedelta(days=3)).isoformat().replace("+00:00", "Z"),
        },
        "seven_day_opus": None,
        "seven_day_sonnet": None,
        "extra_usage": {
            "is_enabled": False,
            "monthly_limit": None,
            "used_credits": None,
            "utilization": None,
        },
    }
    return build_snapshot(
        raw,
        fetched_at=now - timedelta(seconds=age_seconds),
        source=Source.CACHE,
        subscription_type=subscription_type,
    )


def advise_for(snapshot, workload: str, **kwargs):
    return advise(
        snapshot,
        workload=parse_workload(workload),
        settings=SETTINGS,
        history=kwargs.pop("history", []),
        **kwargs,
    )


class TestWorkloadParsing(unittest.TestCase):
    def test_plain_classes(self):
        for name in ("light", "moderate", "heavy"):
            self.assertEqual(parse_workload(name).kind, WorkloadClass(name))

    def test_fanout_with_count(self):
        workload = parse_workload("fanout:8")
        self.assertEqual(workload.kind, WorkloadClass.FANOUT)
        self.assertEqual(workload.agents, 8)
        self.assertEqual(str(workload), "fanout:8")

    def test_bare_fanout_is_allowed(self):
        self.assertEqual(parse_workload("fanout").agents, 0)

    def test_rejects_garbage(self):
        with self.assertRaises(UsageError):
            parse_workload("enormous")
        with self.assertRaises(UsageError):
            parse_workload("fanout:0")


class TestPlanResolution(unittest.TestCase):
    def test_explicit_beats_credential(self):
        name, _ = resolve_plan(SETTINGS, "pro", "max_5x")
        self.assertEqual(name, "pro")

    def test_alias_lookup(self):
        self.assertEqual(resolve_plan(SETTINGS, "max", None)[0], "max_5x")
        self.assertEqual(resolve_plan(SETTINGS, "20x", None)[0], "max_20x")

    def test_profile_rate_limit_tiers_resolve(self):
        """The strings /api/oauth/profile actually returns must map cleanly."""
        for tier, expected in (
            ("default_claude_max_5x", "max_5x"),
            ("default_claude_max_20x", "max_20x"),
            ("claude_max", "max_5x"),
            ("default_claude_ai", "pro"),
        ):
            self.assertEqual(resolve_plan(SETTINGS, None, tier)[0], expected, tier)

    def test_credential_hint_used_when_no_flag(self):
        self.assertEqual(resolve_plan(SETTINGS, None, "pro")[0], "pro")

    def test_falls_back_to_default(self):
        self.assertEqual(resolve_plan(SETTINGS, None, None)[0], SETTINGS["default_plan"])

    def test_unknown_explicit_plan_raises(self):
        with self.assertRaises(UsageError):
            resolve_plan(SETTINGS, "enterprise-tier-9", None)


class TestResetProximity(unittest.TestCase):
    """The case that motivates the whole model: level alone is not enough."""

    def test_high_usage_with_imminent_reset_allows_fanout(self):
        snapshot = make_snapshot(utilization=93.0, resets_in_seconds=8 * 60)
        advice = advise_for(snapshot, "fanout:4", plan="max_5x")
        self.assertTrue(advice.imminent_reset)
        self.assertIs(advice.verdict, Verdict.OK)

    def test_same_usage_far_from_reset_does_not(self):
        snapshot = make_snapshot(utilization=93.0, resets_in_seconds=4 * 3600)
        advice = advise_for(snapshot, "fanout:4", plan="max_5x")
        self.assertFalse(advice.imminent_reset)
        self.assertIsNot(advice.verdict, Verdict.OK)

    def test_imminent_reset_also_relaxes_heavy_work(self):
        snapshot = make_snapshot(utilization=96.0, resets_in_seconds=5 * 60)
        self.assertIs(advise_for(snapshot, "heavy", plan="max_5x").verdict, Verdict.OK)

    def test_hard_stop_still_wins_over_imminent_reset(self):
        snapshot = make_snapshot(utilization=99.4, resets_in_seconds=5 * 60)
        advice = advise_for(snapshot, "light", plan="max_5x")
        self.assertIs(advice.verdict, Verdict.WAIT)
        self.assertEqual(advice.max_parallel_agents, 0)


class TestPlanScaling(unittest.TestCase):
    def test_max5x_allows_more_agents_than_pro_at_equal_utilization(self):
        snapshot = make_snapshot(utilization=70.0)
        max5x = advise_for(snapshot, "fanout", plan="max_5x").max_parallel_agents
        pro = advise_for(snapshot, "fanout", plan="pro").max_parallel_agents
        self.assertGreater(max5x, pro)

    def test_max20x_allows_the_most(self):
        snapshot = make_snapshot(utilization=70.0)
        self.assertGreater(
            advise_for(snapshot, "fanout", plan="max_20x").max_parallel_agents,
            advise_for(snapshot, "fanout", plan="max_5x").max_parallel_agents,
        )

    def test_fanout_fine_above_80_on_max5x(self):
        # The user's stated expectation: >80% is still fine for subagents.
        snapshot = make_snapshot(utilization=82.0, resets_in_seconds=3 * 3600)
        advice = advise_for(snapshot, "fanout:2", plan="max_5x")
        self.assertIs(advice.verdict, Verdict.OK)

    def test_pro_is_more_conservative_at_82_percent(self):
        snapshot = make_snapshot(utilization=82.0, resets_in_seconds=3 * 3600)
        self.assertIsNot(advise_for(snapshot, "fanout:2", plan="pro").verdict, Verdict.OK)

    def test_agents_capped_by_plan(self):
        snapshot = make_snapshot(utilization=0.0, resets_in_seconds=4 * 3600)
        cap = SETTINGS["plans"]["max_5x"]["max_agents_cap"]
        self.assertEqual(advise_for(snapshot, "fanout", plan="max_5x").max_parallel_agents, cap)


class TestInFlight(unittest.TestCase):
    def test_in_flight_monotonically_shrinks_capacity(self):
        snapshot = make_snapshot(utilization=60.0, resets_in_seconds=3 * 3600)
        previous = None
        for count in range(0, 8):
            agents = advise_for(
                snapshot, "fanout", plan="max_5x", in_flight=count
            ).max_parallel_agents
            if previous is not None:
                self.assertLessEqual(agents, previous)
            previous = agents

    def test_enough_in_flight_work_blocks_new_fanout(self):
        snapshot = make_snapshot(utilization=85.0, resets_in_seconds=3 * 3600)
        advice = advise_for(snapshot, "fanout:4", plan="max_5x", in_flight=6)
        self.assertIs(advice.verdict, Verdict.HOLD)

    def test_reduce_reports_a_smaller_but_usable_fanout(self):
        snapshot = make_snapshot(utilization=85.0, resets_in_seconds=3 * 3600)
        advice = advise_for(snapshot, "fanout:12", plan="max_5x")
        self.assertIs(advice.verdict, Verdict.REDUCE)
        self.assertGreaterEqual(advice.max_parallel_agents, 1)
        self.assertLess(advice.max_parallel_agents, 12)


class TestBurnRate(unittest.TestCase):
    def _history(self, points):
        now = datetime.now(UTC)
        return [
            {
                "t": (now - timedelta(seconds=age)).isoformat().replace("+00:00", "Z"),
                "five_hour": value,
            }
            for age, value in points
        ]

    def test_slope_matches_hand_calculation(self):
        # 20 points over one hour == 20%/h.
        history = self._history([(3600, 40.0), (0, 60.0)])
        rate = burn_rate_per_hour(history, Window.FIVE_HOUR, SETTINGS)
        self.assertIsNotNone(rate)
        self.assertAlmostEqual(rate, 20.0, places=1)

    def test_window_reset_does_not_produce_negative_burn(self):
        # Utilization drops from 90 to 5 — a reset, not negative consumption.
        history = self._history([(7200, 80.0), (5400, 90.0), (3600, 5.0), (0, 25.0)])
        rate = burn_rate_per_hour(history, Window.FIVE_HOUR, SETTINGS)
        self.assertIsNotNone(rate)
        self.assertGreaterEqual(rate, 0.0)
        self.assertAlmostEqual(rate, 20.0, places=1)

    def test_too_few_samples_is_unknown(self):
        self.assertIsNone(burn_rate_per_hour(self._history([(0, 10.0)]), Window.FIVE_HOUR, SETTINGS))

    def test_samples_too_close_together_are_unknown(self):
        history = self._history([(10, 10.0), (0, 11.0)])
        self.assertIsNone(burn_rate_per_hour(history, Window.FIVE_HOUR, SETTINGS))

    def test_stale_cache_is_extrapolated_forward(self):
        history = self._history([(3600, 40.0), (0, 60.0)])
        fresh = make_snapshot(utilization=60.0, age_seconds=0, resets_in_seconds=3 * 3600)
        stale = make_snapshot(utilization=60.0, age_seconds=600, resets_in_seconds=3 * 3600)
        fresh_advice = advise_for(fresh, "fanout", plan="max_5x", history=history)
        stale_advice = advise_for(stale, "fanout", plan="max_5x", history=history)
        self.assertGreater(
            stale_advice.effective_utilization, fresh_advice.effective_utilization
        )

    def test_overrunning_pace_reduces_capacity(self):
        """Burn rate must cut both ways, not only compensate for staleness."""
        snapshot = make_snapshot(utilization=60.0, resets_in_seconds=3 * 3600)
        calm = self._history([(3600, 58.0), (0, 60.0)])  # ~2%/h, projects ~66%
        frantic = self._history([(3600, 20.0), (0, 60.0)])  # 40%/h, projects ~180%
        calm_agents = advise_for(
            snapshot, "fanout", plan="max_5x", history=calm
        ).max_parallel_agents
        frantic_agents = advise_for(
            snapshot, "fanout", plan="max_5x", history=frantic
        ).max_parallel_agents
        self.assertLess(frantic_agents, calm_agents)

    def test_overrun_penalty_is_capped(self):
        snapshot = make_snapshot(utilization=50.0, resets_in_seconds=4 * 3600)
        absurd = self._history([(3600, 0.0), (0, 50.0)])  # projects way past 100
        advice = advise_for(snapshot, "moderate", plan="max_5x", history=absurd)
        cap = SETTINGS["global"]["max_overrun_penalty_pct"]
        self.assertLessEqual(advice.effective_utilization, 50.0 + cap + 1.0)

    def test_no_overrun_penalty_when_reset_is_imminent(self):
        """Nothing left to overrun, so pace should not be charged."""
        snapshot = make_snapshot(utilization=60.0, resets_in_seconds=5 * 60)
        frantic = self._history([(3600, 20.0), (0, 60.0)])
        advice = advise_for(snapshot, "fanout", plan="max_5x", history=frantic)
        self.assertTrue(advice.imminent_reset)
        self.assertIs(advice.verdict, Verdict.OK)

    def test_projection_reported_when_burn_known(self):
        history = self._history([(3600, 40.0), (0, 60.0)])
        snapshot = make_snapshot(utilization=60.0, resets_in_seconds=3600)
        advice = advise_for(snapshot, "moderate", plan="max_5x", history=history)
        self.assertIsNotNone(advice.projected_at_reset)
        self.assertAlmostEqual(advice.projected_at_reset, 80.0, places=0)


class TestVerdictBasics(unittest.TestCase):
    def test_idle_account_allows_everything(self):
        snapshot = make_snapshot(utilization=5.0, resets_in_seconds=4 * 3600)
        for workload in ("light", "moderate", "heavy", "fanout:4"):
            self.assertIs(advise_for(snapshot, workload, plan="max_5x").verdict, Verdict.OK)

    def test_light_work_survives_higher_utilization_than_heavy(self):
        snapshot = make_snapshot(utilization=96.0, resets_in_seconds=4 * 3600)
        self.assertIs(advise_for(snapshot, "light", plan="max_5x").verdict, Verdict.OK)
        self.assertIs(advise_for(snapshot, "heavy", plan="max_5x").verdict, Verdict.HOLD)

    def test_advice_serialises(self):
        snapshot = make_snapshot(utilization=50.0)
        payload = advise_for(snapshot, "fanout:3", plan="max_5x").to_dict()
        for key in ("plan", "verdict", "max_parallel_agents", "reason", "utilization"):
            self.assertIn(key, payload)


class TestClientHelpers(unittest.TestCase):
    def test_parse_timestamp_handles_z_suffix(self):
        parsed = parse_timestamp("2026-07-28T21:00:00Z")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.tzinfo, UTC)

    def test_parse_timestamp_handles_offset_and_epoch(self):
        self.assertIsNotNone(parse_timestamp("2026-07-28T21:00:00+02:00"))
        self.assertIsNotNone(parse_timestamp(1_800_000_000))

    def test_parse_timestamp_rejects_junk(self):
        for value in (None, "", "not-a-date", {}):
            self.assertIsNone(parse_timestamp(value))

    def test_null_model_windows_are_absent_not_zero(self):
        snapshot = make_snapshot(utilization=10.0)
        self.assertFalse(snapshot.windows[Window.SEVEN_DAY_OPUS].present)
        self.assertTrue(snapshot.windows[Window.FIVE_HOUR].present)

    def test_missing_keys_do_not_crash(self):
        snapshot = build_snapshot({}, datetime.now(UTC), Source.CACHE, None)
        self.assertEqual(snapshot.window(Window.FIVE_HOUR).utilization, 0.0)
        self.assertFalse(snapshot.extra_usage.is_enabled)

    def test_extra_usage_cents_become_dollars(self):
        raw = {
            "extra_usage": {
                "is_enabled": True,
                "monthly_limit": 5000,
                "used_credits": 1234,
                "utilization": 24.68,
            }
        }
        payload = build_snapshot(raw, datetime.now(UTC), Source.CACHE, None).extra_usage.to_dict()
        self.assertEqual(payload["monthly_limit_usd"], 50.0)
        self.assertEqual(payload["used_credits_usd"], 12.34)

    def test_format_duration(self):
        self.assertEqual(format_duration(45), "45s")
        self.assertEqual(format_duration(600), "10m")
        self.assertEqual(format_duration(6120), "1h42m")
        self.assertEqual(format_duration(None), "unknown")

    def test_cache_info_reports_staleness(self):
        stale = make_snapshot(utilization=10.0, age_seconds=900).cache
        self.assertTrue(stale.is_stale)
        self.assertEqual(stale.seconds_until_refresh, 0)
        fresh = make_snapshot(utilization=10.0, age_seconds=60).cache
        self.assertFalse(fresh.is_stale)
        self.assertGreater(fresh.seconds_until_refresh, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
