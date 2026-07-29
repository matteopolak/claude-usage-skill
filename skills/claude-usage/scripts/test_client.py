#!/usr/bin/env python3
"""Tests for the cache floor, backoff ladder, and staleness reporting.

The network layer is stubbed, so these assert the guarantee that matters most:
the endpoint is contacted at most once per ten minutes no matter how often the
scripts are called.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import usage_client as uc


def sample_payload(five_hour: float = 40.0) -> dict:
    now = datetime.now(UTC)
    return {
        "five_hour": {
            "utilization": five_hour,
            "resets_at": (now + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        },
        "seven_day": {
            "utilization": 55.0,
            "resets_at": (now + timedelta(days=4)).isoformat().replace("+00:00", "Z"),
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


class ClientTestCase(unittest.TestCase):
    """Isolate state on disk and stub out credentials + HTTP."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name)
        patcher = mock.patch.dict(
            "os.environ",
            {"CLAUDE_USAGE_STATE_DIR": str(self.state), "CLAUDE_CODE_OAUTH_TOKEN": "test-token"},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

        version = mock.patch.object(uc, "get_cli_version", return_value="2.1.205")
        version.start()
        self.addCleanup(version.stop)

        # Plan detection hits /api/oauth/profile on a cold cache. Stub it so the
        # suite never touches the network.
        self.profile_calls = 0

        def _fake_profile(_token: str) -> dict:
            self.profile_calls += 1
            return {
                "account": {"has_claude_max": True, "has_claude_pro": False},
                "organization": {
                    "organization_type": "claude_max",
                    "rate_limit_tier": "default_claude_max_5x",
                },
            }

        profile = mock.patch.object(uc, "http_get_profile", side_effect=_fake_profile)
        profile.start()
        self.addCleanup(profile.stop)

        self.calls = 0

    def stub_http(self, payload=None, error: Exception | None = None):
        def _fake(_token: str) -> dict:
            self.calls += 1
            if error is not None:
                raise error
            return payload if payload is not None else sample_payload()

        return mock.patch.object(uc, "http_get_usage", side_effect=_fake)

    def age_cache(self, seconds: int) -> None:
        """Rewrite the cache timestamp to simulate the passage of time."""
        record = uc.read_cache()
        assert record is not None
        uc._write_cache(record.raw, datetime.now(UTC) - timedelta(seconds=seconds))


class TestCacheFloor(ClientTestCase):
    def test_first_call_hits_network(self):
        with self.stub_http():
            snapshot = uc.fetch_usage()
        self.assertEqual(self.calls, 1)
        self.assertEqual(snapshot.cache.source, uc.Source.NETWORK)
        self.assertEqual(snapshot.window(uc.Window.FIVE_HOUR).utilization, 40.0)

    def test_repeated_calls_inside_the_floor_make_one_request(self):
        with self.stub_http():
            for _ in range(25):
                snapshot = uc.fetch_usage()
        self.assertEqual(self.calls, 1)
        self.assertEqual(snapshot.cache.source, uc.Source.CACHE)

    def test_refresh_once_the_floor_has_elapsed(self):
        with self.stub_http():
            uc.fetch_usage()
            self.age_cache(uc.CACHE_TTL_SECONDS + 1)
            uc.fetch_usage()
        self.assertEqual(self.calls, 2)

    def test_fresh_inside_the_floor_does_not_hit_network(self):
        with self.stub_http():
            uc.fetch_usage()
            snapshot = uc.fetch_usage(fresh=True)
        self.assertEqual(self.calls, 1)
        self.assertTrue(any("--fresh ignored" in w for w in snapshot.warnings))

    def test_force_overrides_the_floor(self):
        with self.stub_http():
            uc.fetch_usage()
            snapshot = uc.fetch_usage(fresh=True, force=True)
        self.assertEqual(self.calls, 2)
        self.assertEqual(snapshot.cache.source, uc.Source.NETWORK)


class TestStaleness(ClientTestCase):
    def test_fresh_fetch_reports_zero_age(self):
        with self.stub_http():
            snapshot = uc.fetch_usage()
        self.assertLess(snapshot.cache.age_seconds, 5)
        self.assertFalse(snapshot.cache.is_stale)
        self.assertGreater(snapshot.cache.seconds_until_refresh, 500)

    def test_nine_minute_old_cache_is_not_yet_stale(self):
        with self.stub_http():
            uc.fetch_usage()
            self.age_cache(540)
            snapshot = uc.fetch_usage()
        self.assertFalse(snapshot.cache.is_stale)
        self.assertAlmostEqual(snapshot.cache.age_seconds, 540, delta=5)
        self.assertAlmostEqual(snapshot.cache.seconds_until_refresh, 60, delta=5)

    def test_cache_block_serialises_every_documented_field(self):
        with self.stub_http():
            payload = uc.fetch_usage().to_dict()["cache"]
        for key in (
            "fetched_at",
            "age_seconds",
            "is_stale",
            "next_refresh_at",
            "seconds_until_refresh",
            "source",
        ):
            self.assertIn(key, payload)

    def test_history_accumulates_for_burn_rate(self):
        with self.stub_http():
            uc.fetch_usage()
            self.age_cache(uc.CACHE_TTL_SECONDS + 1)
        with self.stub_http(payload=sample_payload(55.0)):
            uc.fetch_usage()
        history = uc.read_history()
        self.assertEqual(len(history), 2)
        self.assertEqual([entry["five_hour"] for entry in history], [40.0, 55.0])


class TestPlanDetection(ClientTestCase):
    """The credential blob lies about the plan; the profile endpoint does not."""

    def test_profile_beats_the_credential_blob(self):
        # The stored credential says "pro"; the account is really Max 5x.
        blob = mock.patch.object(
            uc,
            "get_valid_credentials",
            return_value=uc.Credentials("t", None, "pro", "keychain"),
        )
        with blob, self.stub_http():
            snapshot = uc.fetch_usage()
        self.assertEqual(snapshot.subscription_type, "default_claude_max_5x")

    def test_plan_is_cached_not_refetched(self):
        with self.stub_http():
            uc.detect_plan_hint()
            first = self.profile_calls
            for _ in range(5):
                uc.detect_plan_hint()
        self.assertEqual(self.profile_calls, first)

    def test_force_refetches_the_plan(self):
        with self.stub_http():
            uc.detect_plan_hint()
            before = self.profile_calls
            uc.detect_plan_hint(force=True)
        self.assertEqual(self.profile_calls, before + 1)

    def test_profile_failure_falls_back_to_the_blob(self):
        creds = mock.patch.object(
            uc,
            "get_valid_credentials",
            return_value=uc.Credentials("t", None, "pro", "keychain"),
        )
        blob = mock.patch.object(
            uc, "get_credentials", return_value=uc.Credentials("t", None, "pro", "keychain")
        )
        failing = mock.patch.object(
            uc, "http_get_profile", side_effect=uc.UsageError("profile unavailable")
        )
        with creds, blob, failing:
            self.assertEqual(uc.detect_plan_hint(), "pro")

    def test_tier_extraction_prefers_rate_limit_tier(self):
        profile = {
            "account": {"has_claude_max": True},
            "organization": {
                "organization_type": "claude_max",
                "rate_limit_tier": "default_claude_max_20x",
            },
        }
        self.assertEqual(uc.plan_tier_from_profile(profile), "default_claude_max_20x")

    def test_tier_extraction_falls_back_through_the_shape(self):
        self.assertEqual(
            uc.plan_tier_from_profile({"organization": {"organization_type": "claude_max"}}),
            "claude_max",
        )
        self.assertEqual(
            uc.plan_tier_from_profile({"account": {"has_claude_max": True}}), "claude_max"
        )
        self.assertIsNone(uc.plan_tier_from_profile({}))


class TestUnreliableReadings(ClientTestCase):
    """A cached reading that predates its own window reset is meaningless."""

    def test_fresh_reading_is_never_unreliable(self):
        with self.stub_http():
            snapshot = uc.fetch_usage()
        self.assertEqual(snapshot.unreliable_windows, ())

    def test_stale_reading_past_its_reset_is_flagged(self):
        payload = sample_payload(90.0)
        # Reading taken 6h ago, for a window that was due to reset 5h ago.
        payload["five_hour"]["resets_at"] = (
            (datetime.now(UTC) - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
        )
        with self.stub_http(payload=payload):
            uc.fetch_usage()
        self.age_cache(6 * 3600)
        with self.stub_http(error=uc.AuthError("expired")):
            snapshot = uc.fetch_usage()

        self.assertIn(uc.Window.FIVE_HOUR, snapshot.unreliable_windows)
        self.assertTrue(snapshot.window(uc.Window.FIVE_HOUR).reset_elapsed)
        self.assertTrue(any("predates" in w for w in snapshot.all_warnings()))
        self.assertIn("unreliable_windows", snapshot.to_dict())

    def test_stale_reading_before_its_reset_is_not_flagged(self):
        payload = sample_payload(90.0)
        payload["five_hour"]["resets_at"] = (
            (datetime.now(UTC) + timedelta(hours=4)).isoformat().replace("+00:00", "Z")
        )
        with self.stub_http(payload=payload):
            uc.fetch_usage()
        self.age_cache(uc.CACHE_TTL_SECONDS + 60)
        with self.stub_http(error=uc.AuthError("expired")):
            snapshot = uc.fetch_usage()
        self.assertEqual(snapshot.unreliable_windows, ())


class TestFailureHandling(ClientTestCase):
    def test_rate_limit_records_backoff_and_serves_cache(self):
        with self.stub_http():
            uc.fetch_usage()
        self.age_cache(uc.CACHE_TTL_SECONDS + 1)

        with self.stub_http(error=uc.RateLimitedError("429")):
            snapshot = uc.fetch_usage()
        self.assertEqual(snapshot.cache.source, uc.Source.STALE_CACHE)
        self.assertGreater(uc.backoff_remaining(), 0)

    def test_backoff_persists_across_processes(self):
        """A fresh process must not be able to reset the cooldown."""
        with self.stub_http():
            uc.fetch_usage()
        self.age_cache(uc.CACHE_TTL_SECONDS + 1)
        with self.stub_http(error=uc.RateLimitedError("429")):
            uc.fetch_usage()

        # Simulate a new invocation: nothing in memory, state read from disk.
        self.assertGreater(uc.backoff_remaining(), 0)

        # And a subsequent call must not even attempt the network.
        self.calls = 0
        with self.stub_http():
            snapshot = uc.fetch_usage()
        self.assertEqual(self.calls, 0, "cooldown should suppress the request")
        self.assertEqual(snapshot.cache.source, uc.Source.STALE_CACHE)

    def test_backoff_ladder_escalates(self):
        with self.stub_http():
            uc.fetch_usage()
        seen = []
        for _ in range(len(uc.BACKOFF_LADDER_SECONDS)):
            uc._record_rate_limit()
            backoff_file = next((self.state / "claude-usage").glob("backoff-*.json"))
            seen.append(json.loads(backoff_file.read_text())["cooldown"])
        self.assertEqual(seen, list(uc.BACKOFF_LADDER_SECONDS))

    def test_successful_fetch_clears_backoff(self):
        uc._record_rate_limit()
        self.assertGreater(uc.backoff_remaining(), 0)
        with self.stub_http():
            uc.fetch_usage(force=True)
        self.assertEqual(uc.backoff_remaining(), 0)

    def test_auth_failure_with_cache_degrades_to_stale(self):
        with self.stub_http():
            uc.fetch_usage()
        self.age_cache(uc.CACHE_TTL_SECONDS + 1)
        with self.stub_http(error=uc.AuthError("expired\n\nlong remediation text")):
            snapshot = uc.fetch_usage()
        self.assertEqual(snapshot.cache.source, uc.Source.STALE_CACHE)
        self.assertTrue(snapshot.warnings)
        # The warning must be one line, not the whole remediation block.
        self.assertNotIn("\n", snapshot.warnings[0])

    def test_auth_failure_without_cache_raises(self):
        with self.stub_http(error=uc.AuthError("expired")):
            with self.assertRaises(uc.AuthError):
                uc.fetch_usage()

    def test_corrupt_cache_is_treated_as_missing(self):
        with self.stub_http():
            uc.fetch_usage()
        cache_file = next((self.state / "claude-usage").glob("usage-*.json"))
        cache_file.write_text('{"fetched_at": "trunc')
        self.assertIsNone(uc.read_cache())
        with self.stub_http():
            snapshot = uc.fetch_usage()
        self.assertEqual(snapshot.cache.source, uc.Source.NETWORK)


class TestHeaders(unittest.TestCase):
    def test_user_agent_is_always_present(self):
        """Omitting it routes us into the punitive rate-limit bucket."""
        with mock.patch.object(uc, "get_cli_version", return_value="2.1.205"):
            headers = uc.build_headers("token")
        self.assertEqual(headers["User-Agent"], "claude-code/2.1.205")
        self.assertEqual(headers["anthropic-beta"], uc.OAUTH_BETA)
        self.assertEqual(headers["Authorization"], "Bearer token")

    def test_refuses_to_send_a_bogus_user_agent(self):
        with mock.patch.object(uc, "get_user_agent", return_value="curl/8"):
            with self.assertRaises(uc.UsageError):
                uc.build_headers("token")


class TestCredentialParsing(unittest.TestCase):
    def test_reads_nested_oauth_blob(self):
        blob = json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "sk-ant-oat01-abc",
                    "expiresAt": 1_900_000_000_000,
                    "subscriptionType": "max_5x",
                }
            }
        )
        creds = uc._credentials_from_blob(blob, "test")
        self.assertIsNotNone(creds)
        self.assertEqual(creds.subscription_type, "max_5x")
        self.assertFalse(creds.is_expired)

    def test_detects_expiry(self):
        blob = json.dumps(
            {"claudeAiOauth": {"accessToken": "x", "expiresAt": 1_000_000_000_000}}
        )
        creds = uc._credentials_from_blob(blob, "test")
        self.assertTrue(creds.is_expired)

    def test_rejects_blob_without_token(self):
        self.assertIsNone(uc._credentials_from_blob('{"claudeAiOauth": {}}', "test"))
        self.assertIsNone(uc._credentials_from_blob("not json", "test"))

    def test_error_summary_is_first_line_only(self):
        error = uc.AuthError("short reason\n\nlong\nremediation\nblock")
        self.assertEqual(error.summary, "short reason")


if __name__ == "__main__":
    unittest.main(verbosity=2)
