"""Regression tests for configurable Kinetiqo -> Garmin duplicate matching."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from kinetiqo.matching import score_match_candidate
from kinetiqo.providers.models import ProviderActivity
from kinetiqo.sync_settings import (
    MatchingSettings,
    default_sync_settings,
    parse_sync_settings,
    serialize_sync_settings,
)


class TestOutboundGarminMatchingSettings(unittest.TestCase):
    """Protect the outbound duplicate guard against drift and false positives."""

    def setUp(self) -> None:
        self.start = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
        self.local_activity = {
            "id": 101,
            "garmin_activity_id": None,
            "strava_activity_id": 7001,
            "start_date": self.start,
            "sport": "Ride",
            "distance": 100_000.0,
            "moving_time": 3_600,
            "elapsed_time": 3_700,
        }

    def _remote(self, *, start_offset: int, distance: float, elapsed: int) -> ProviderActivity:
        return ProviderActivity(
            provider="garmin",
            external_id="garmin-existing-1",
            start_date=self.start + timedelta(seconds=start_offset),
            sport="Ride",
            name="Existing Garmin Ride",
            distance=distance,
            moving_time=elapsed - 100,
            elapsed_time=elapsed,
        )

    def _outbound_relaxed_settings(self, **overrides) -> MatchingSettings:
        values = {
            "start_tolerance_seconds": 180,
            "end_tolerance_seconds": 240,
            "max_distance_difference_pct": 5.0,
            "max_duration_difference_pct": 15.0,
        }
        values.update(overrides)
        return MatchingSettings().model_copy(update=values)

    def test_two_minute_start_drift_and_small_gps_distance_delta_match(self):
        """A Garmin recording started 2 minutes later still links to the same ride."""
        remote = self._remote(
            start_offset=120,
            distance=98_000.0,  # 2% difference; plausible GPS lock/recording delta
            elapsed=3_800,      # 2.6% elapsed-time difference
        )

        candidate = score_match_candidate(
            remote,
            self.local_activity,
            self._outbound_relaxed_settings(),
        )

        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.local_id, 101)
        self.assertLessEqual(candidate.distance_diff_pct, 5.0)
        self.assertLessEqual(candidate.duration_diff_pct, 15.0)

    def test_same_day_activity_with_material_distance_difference_is_not_a_duplicate(self):
        """Time proximity alone must not bypass the strict outbound metric limits."""
        remote = self._remote(
            start_offset=30,
            distance=88_000.0,  # 12% difference, outside the configured 5% guard
            elapsed=3_700,
        )

        candidate = score_match_candidate(
            remote,
            self.local_activity,
            self._outbound_relaxed_settings(),
        )

        self.assertIsNone(candidate)

    def test_custom_outbound_thresholds_are_applied(self):
        """Changing the profile's thresholds changes candidate eligibility."""
        remote = self._remote(
            start_offset=120,
            distance=94_000.0,  # 6% difference
            elapsed=3_700,
        )

        conservative = score_match_candidate(
            remote,
            self.local_activity,
            self._outbound_relaxed_settings(outbound_max_distance_difference_pct=5.0),
        )
        permissive = score_match_candidate(
            remote,
            self.local_activity,
            self._outbound_relaxed_settings(max_distance_difference_pct=7.0),
        )

        self.assertIsNone(conservative)
        self.assertIsNotNone(permissive)

    def test_outbound_settings_round_trip_through_profile_sync_settings_json(self):
        """New values survive the same JSON serialization used by profile storage."""
        settings = default_sync_settings(strava_enabled=True)
        settings.matching.outbound_start_tolerance_seconds = 210
        settings.matching.outbound_end_tolerance_seconds = 300
        settings.matching.outbound_max_distance_difference_pct = 6.5
        settings.matching.outbound_max_duration_difference_pct = 12.5
        settings.matching.outbound_exact_confidence_threshold = 0.75
        settings.matching.outbound_min_confidence = 0.65
        settings.matching.outbound_time_fallback_seconds = 150

        stored_profile_value = serialize_sync_settings(settings)
        restored = parse_sync_settings(stored_profile_value)

        self.assertEqual(restored.matching.outbound_start_tolerance_seconds, 210)
        self.assertEqual(restored.matching.outbound_end_tolerance_seconds, 300)
        self.assertEqual(restored.matching.outbound_max_distance_difference_pct, 6.5)
        self.assertEqual(restored.matching.outbound_max_duration_difference_pct, 12.5)
        self.assertEqual(restored.matching.outbound_exact_confidence_threshold, 0.75)
        self.assertEqual(restored.matching.outbound_min_confidence, 0.65)
        self.assertEqual(restored.matching.outbound_time_fallback_seconds, 150)

    def test_outbound_thresholds_reject_values_outside_supported_ranges(self):
        for field, value in (
            ("outbound_start_tolerance_seconds", 1801),
            ("outbound_end_tolerance_seconds", -1),
            ("outbound_max_distance_difference_pct", 101.0),
            ("outbound_max_duration_difference_pct", -0.1),
            ("outbound_exact_confidence_threshold", 1.1),
            ("outbound_min_confidence", -0.1),
            ("outbound_time_fallback_seconds", 1801),
        ):
            with self.subTest(field=field):
                with self.assertRaises(Exception):
                    MatchingSettings.model_validate({field: value})


if __name__ == "__main__":
    unittest.main()
