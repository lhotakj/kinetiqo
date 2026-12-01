"""Unit tests for Kinetiqo MCP tool implementations."""

import unittest
from unittest.mock import MagicMock, patch

from kinetiqo.mcp.tools import activities, telemetry, physiology, achievements, generator, operations


class TestMCPTools(unittest.TestCase):
    """Test all MCP tools with isolated mocked database repository."""

    def setUp(self):
        self.mock_repo = MagicMock()
        self.mock_config = MagicMock()
        self.mock_config.athlete_id = 1

    # --- Group A: Discovery ---
    def test_search_activities(self):
        self.mock_repo.search_activities.return_value = (
            [
                {
                    "activity_id": 12345,
                    "name": "Tempo Ride",
                    "start_date": "2026-05-12T08:00:00Z",
                    "sport_type": "Ride",
                    "distance": 54200.0,
                    "moving_time": 5400,
                    "total_elevation_gain": 450.0,
                    "average_watts": 215.0,
                    "suffer_score": 65,
                }
            ],
            "cursor_abc",
            True,
        )

        res = activities.kinetiqo_search_activities(self.mock_repo, athlete_id=1, query="Tempo", min_distance_km=50.0)
        self.assertEqual(res["data_status"], "complete")
        acts = res["data"]["activities"]
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0]["distance_km"], 54.2)
        self.assertEqual(res["data"]["pagination"]["next_cursor"], "cursor_abc")

    def test_search_activities_with_date_preset_and_flexible_dates(self):
        self.mock_repo.search_activities.return_value = ([], None, False)

        # Preset test: 'this_year'
        activities.kinetiqo_search_activities(self.mock_repo, athlete_id=1, date_preset="this_year")
        called_filters = self.mock_repo.search_activities.call_args[1]["filters"]
        self.assertIn("start_date", called_filters)
        self.assertIn("end_date", called_filters)
        self.assertTrue(called_filters["start_date"].endswith("-01-01T00:00:00+00:00"))

        # Flexible year string: '2026'
        activities.kinetiqo_search_activities(self.mock_repo, athlete_id=1, start_date="2026")
        called_filters = self.mock_repo.search_activities.call_args[1]["filters"]
        self.assertEqual(called_filters["start_date"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(called_filters["end_date"], "2026-12-31T23:59:59+00:00")

        # Dynamic period string: 'last 2weeks'
        activities.kinetiqo_search_activities(self.mock_repo, athlete_id=1, start_date="last 2weeks")
        called_filters = self.mock_repo.search_activities.call_args[1]["filters"]
        self.assertIn("start_date", called_filters)
        self.assertIn("end_date", called_filters)

        # European date string: '24.10.2026'
        activities.kinetiqo_search_activities(self.mock_repo, athlete_id=1, start_date="24.10.2026", end_date="25.10.2026")
        called_filters = self.mock_repo.search_activities.call_args[1]["filters"]
        self.assertTrue(called_filters["start_date"].startswith("2026-10-24T00:00:00"))
        self.assertTrue(called_filters["end_date"].startswith("2026-10-25T23:59:59"))

        # Preset test: 'this_week'
        activities.kinetiqo_search_activities(self.mock_repo, athlete_id=None, date_preset="this_week")
        call_kwargs = self.mock_repo.search_activities.call_args[1]
        self.assertIsNone(call_kwargs["athlete_id"])
        called_filters = call_kwargs["filters"]
        self.assertIn("start_date", called_filters)
        self.assertIn("end_date", called_filters)
        self.assertTrue(called_filters["start_date"].endswith("T00:00:00+00:00"))
        self.assertTrue(called_filters["end_date"].endswith("T23:59:59+00:00"))

        # start_date='this_week' with matching end_date='this_week'
        activities.kinetiqo_search_activities(self.mock_repo, start_date="this_week", end_date="this_week")
        call_kwargs = self.mock_repo.search_activities.call_args[1]
        self.assertIsNone(call_kwargs["athlete_id"])
        called_filters = call_kwargs["filters"]
        self.assertTrue(called_filters["start_date"].endswith("T00:00:00+00:00"))
        self.assertTrue(called_filters["end_date"].endswith("T23:59:59+00:00"))

    def test_search_activities_all_telemetry_filters(self):
        self.mock_repo.search_activities.return_value = (
            [
                {
                    "activity_id": 999,
                    "name": "Power Test",
                    "start_date": "2026-06-01T10:00:00Z",
                    "sport_type": "Ride",
                    "distance": 40000.0,
                    "moving_time": 3600,
                    "total_elevation_gain": 500.0,
                    "average_speed": 11.11,
                    "average_watts": 280.0,
                    "max_watts": 850.0,
                    "average_cadence": 92.0,
                    "average_heartrate": 160.0,
                    "max_heartrate": 185.0,
                    "suffer_score": 95,
                    "gear_id": "bike_pro",
                    "trophies": {"1": 2},
                    "pr_count": 3,
                }
            ],
            None,
            False,
        )

        res = activities.kinetiqo_search_activities(
            self.mock_repo,
            athlete_id=1,
            min_moving_time_min=30.0,
            max_moving_time_min=120.0,
            min_watts=200.0,
            max_watts=350.0,
            min_max_watts=800.0,
            min_heartrate=140.0,
            max_heartrate=190.0,
            has_heartrate=True,
            has_power=True,
            min_speed_kmh=25.0,
            max_speed_kmh=45.0,
            min_suffer_score=50,
            gear_id="bike_pro",
            workout_type=10,
            has_trophies=True,
            koms_only=True,
            sort_by="average_watts",
            sort_order="desc",
        )

        called_filters = self.mock_repo.search_activities.call_args[1]["filters"]
        self.assertEqual(called_filters["min_watts"], 200.0)
        self.assertEqual(called_filters["min_heartrate"], 140.0)
        self.assertTrue(called_filters["has_power"])
        self.assertTrue(called_filters["has_trophies"])
        self.assertEqual(called_filters["sort_by"], "average_watts")

        # Verify enriched returned record
        act = res["data"]["activities"][0]
        self.assertEqual(act["activity_id"], "999")
        self.assertEqual(act["average_speed_kmh"], 40.0)
        self.assertEqual(act["max_watts"], 850.0)
        self.assertEqual(act["average_cadence"], 92.0)
        self.assertEqual(act["average_heartrate"], 160.0)
        self.assertEqual(act["max_heartrate"], 185.0)
        self.assertEqual(act["gear_id"], "bike_pro")
        self.assertEqual(act["trophies"], {"1": 2})
        self.assertEqual(act["pr_count"], 3)

    def test_search_activities_weather_filters_and_payload(self):
        self.mock_repo.search_activities.return_value = (
            [
                {
                    "activity_id": 555,
                    "name": "Rainy Ride",
                    "start_date": "2026-10-24T14:00:00Z",
                    "sport": "Ride",
                    "distance": 45000.0,
                    "moving_time": 5400,
                    "total_elevation_gain": 320.0,
                    "average_speed": 8.33,
                    "weather_temp_min": 14.0,
                    "weather_temp_max": 19.0,
                    "weather_temp_avg": 16.3,
                    "weather_condition": "Rain",
                    "weather_condition_icon": "rain",
                    "weather_wind_deg": 270,
                    "weather_wind_speed": 3.4,
                    "weather_wind_gust_max": 11.5,
                    "weather_precipitation": "Rain (1.4mm)",
                }
            ],
            None,
            False,
        )

        res = activities.kinetiqo_search_activities(
            self.mock_repo,
            athlete_id=1,
            weather_condition="rain",
            min_temp_c=10.0,
            max_temp_c=20.0,
            min_wind_speed_kmh=10.0,
            min_wind_gust_kmh=40.0,
            has_weather=True,
            sort_by="wind_gust",
            sort_order="desc",
        )

        called_filters = self.mock_repo.search_activities.call_args[1]["filters"]
        self.assertEqual(called_filters["weather_condition"], "rain")
        self.assertEqual(called_filters["min_temp_c"], 10.0)
        self.assertEqual(called_filters["max_temp_c"], 20.0)
        self.assertEqual(called_filters["min_wind_speed_kmh"], 10.0)
        self.assertEqual(called_filters["min_wind_gust_kmh"], 40.0)
        self.assertTrue(called_filters["has_weather"])
        self.assertEqual(called_filters["sort_by"], "wind_gust")

        act = res["data"]["activities"][0]
        self.assertEqual(act["name"], "Rainy Ride")
        self.assertIsNotNone(act["weather"])
        self.assertEqual(act["weather"]["condition"], "Rain")
        self.assertEqual(act["weather"]["temp_avg_c"], 16.3)
        self.assertEqual(act["weather"]["wind_speed_ms"], 3.4)
        self.assertEqual(act["weather"]["wind_speed_kmh"], 12.2)
        self.assertEqual(act["weather"]["wind_gust_max_ms"], 11.5)
        self.assertEqual(act["weather"]["wind_gust_max_kmh"], 41.4)
        self.assertEqual(act["weather"]["precipitation"], "Rain (1.4mm)")

    def test_get_activity_details(self):
        self.mock_repo.get_activities_by_ids.return_value = [
            {
                "activity_id": 12345,
                "name": "Hill Repeats",
                "sport_type": "Ride",
                "distance": 32000.0,
                "moving_time": 3600,
                "total_elevation_gain": 800.0,
                "average_watts": 240.0,
            }
        ]
        self.mock_repo.get_stream_coverage.return_value = {
            "watts": {"status": "present", "rows": 3600},
            "heartrate": {"status": "absent", "rows": 0},
        }

        res = activities.kinetiqo_get_activity_details(self.mock_repo, "12345")
        self.assertEqual(res["data"]["name"], "Hill Repeats")
        self.assertEqual(res["data"]["distance_km"], 32.0)
        self.assertIn("watts", res["data"]["sensor_coverage"])

    def test_compare_activities_bounds(self):
        # Less than 2 activities
        res = activities.kinetiqo_compare_activities(self.mock_repo, ["123"])
        self.assertEqual(res["data_status"], "unavailable")

    def test_compare_periods(self):
        self.mock_repo.get_activities_totals.side_effect = [
            {"distance": 100000.0, "elevation": 1000.0, "moving_time": 10800},
            {"distance": 120000.0, "elevation": 1200.0, "moving_time": 12600},
        ]
        self.mock_repo.count_activities.side_effect = [5, 6]

        res = activities.kinetiqo_compare_periods(
            self.mock_repo,
            period_a={"start_date": "2026-05-01", "end_date": "2026-05-31"},
            period_b={"start_date": "2026-06-01", "end_date": "2026-06-30"},
        )
        self.assertEqual(res["data"]["deltas"]["distance_km"], 20.0)
        self.assertEqual(res["data"]["deltas"]["distance_pct"], 20.0)

    def test_find_similar_routes_uses_normalized_sport_types_filter(self):
        self.mock_repo.get_activities_by_ids.return_value = [
            {"activity_id": "123", "athlete_id": 1, "distance": 50000.0}
        ]
        # First stream lookup for source activity, second for candidates
        self.mock_repo.get_streams_coords_for_activities.side_effect = [
            {"123": [[14.0 + i * 0.001, 50.0 + i * 0.001] for i in range(12)]},
            {"456": [[14.0005 + i * 0.001, 50.0005 + i * 0.001] for i in range(12)]},
        ]
        self.mock_repo.search_activities.return_value = (
            [{"activity_id": "456", "distance": 50500.0, "name": "Loop", "start_date": "2026-10-01T10:00:00Z"}],
            None,
            False,
        )

        res = activities.kinetiqo_find_similar_routes(
            self.mock_repo,
            activity_id="123",
            sport_types=["cycling"],
            max_candidates=5,
        )

        self.assertEqual(res["data_status"], "complete")
        filters = self.mock_repo.search_activities.call_args.kwargs["filters"]
        self.assertIn("sport_types", filters)
        self.assertIn("Ride", filters["sport_types"])
        self.assertIn("VirtualRide", filters["sport_types"])

    def test_find_similar_routes_does_not_raise_invalid_argument_when_sport_types_omitted(self):
        self.mock_repo.get_activities_by_ids.return_value = [
            {"activity_id": "123", "athlete_id": 1, "distance": 50000.0}
        ]
        self.mock_repo.get_streams_coords_for_activities.side_effect = [
            {"123": [[14.0 + i * 0.001, 50.0 + i * 0.001] for i in range(12)]},
            {},
        ]
        self.mock_repo.search_activities.return_value = ([], None, False)

        res = activities.kinetiqo_find_similar_routes(
            self.mock_repo,
            activity_id="123",
        )

        self.assertEqual(res["data_status"], "complete")
        self.assertEqual(res["data"]["candidates"], [])

    def test_get_activity_totals_normalizes_cycling_sport_types(self):
        self.mock_repo.get_activities_totals.return_value = {
            "total_distance": 11122550.0,
            "total_elevation": 91245.9,
            "total_moving_time": 1529063,
        }
        self.mock_repo.count_activities.return_value = 250

        # When AI passes ['cycling'], it is normalized to include all cycling types (VirtualRide, GravelRide, etc.)
        res = activities.kinetiqo_get_activity_totals(self.mock_repo, sport_types=["cycling"], start_date="2026-01-01", end_date="2026-12-31")
        self.assertEqual(res["data_status"], "complete")
        self.assertEqual(res["data"]["distance_km"], 11122.55)
        self.assertEqual(res["data"]["elevation_m"], 91245.9)
        call_types = self.mock_repo.get_activities_totals.call_args.kwargs["types"]
        self.assertIn("VirtualRide", call_types)
        self.assertIn("GravelRide", call_types)
        self.assertIn("Ride", call_types)

        # When AI passes ['outdoor_cycling'], it includes all outdoor cycling types but excludes VirtualRide
        res_out = activities.kinetiqo_get_activity_totals(self.mock_repo, sport_types=["outdoor_cycling"], start_date="2026-01-01", end_date="2026-12-31")
        self.assertEqual(res_out["data_status"], "complete")
        call_out_types = self.mock_repo.get_activities_totals.call_args.kwargs["types"]
        self.assertNotIn("VirtualRide", call_out_types)
        self.assertIn("Ride", call_out_types)
        self.assertIn("GravelRide", call_out_types)

        # When AI passes ['indoor_cycling'], it includes only VirtualRide
        res_in = activities.kinetiqo_get_activity_totals(self.mock_repo, sport_types=["indoor_cycling"], start_date="2026-01-01", end_date="2026-12-31")
        self.assertEqual(res_in["data_status"], "complete")
        call_in_types = self.mock_repo.get_activities_totals.call_args.kwargs["types"]
        self.assertEqual(call_in_types, ["VirtualRide"])

        # When AI passes ['ride'] (general biking), it includes all cycling types (indoor + outdoor)
        res_ride = activities.kinetiqo_get_activity_totals(self.mock_repo, sport_types=["ride"], start_date="2026-01-01", end_date="2026-12-31")
        self.assertEqual(res_ride["data_status"], "complete")
        call_ride_types = self.mock_repo.get_activities_totals.call_args.kwargs["types"]
        self.assertIn("VirtualRide", call_ride_types)
        self.assertIn("Ride", call_ride_types)

    # --- Group B: Telemetry ---
    def test_get_activity_streams(self):
        self.mock_repo.get_activity_stream_window.return_value = [
            {"ts": i, "watts": 220.0, "heartrate": 150} for i in range(100)
        ]
        res = telemetry.kinetiqo_get_activity_streams(self.mock_repo, "12345", resolution="auto")
        self.assertEqual(res["data"]["original_samples_count"], 100)
        self.assertIn("samples", res["data"])

    def test_calculate_power_curve_activity(self):
        self.mock_repo.get_activity_stream_window.return_value = [
            {"ts": i, "watts": 250.0} for i in range(100)
        ]
        res = telemetry.kinetiqo_calculate_power_curve(self.mock_repo, activity_id="12345", durations=[5, 10, 30])
        mmp = res["data"]["mmp_curve"]
        self.assertEqual(mmp["5"]["watts"], 250.0)

    def test_analyze_workout_structure(self):
        self.mock_repo.get_activities_by_ids.return_value = [{"activity_id": "123", "name": "Crit", "moving_time": 3600}]
        self.mock_repo.get_profile.return_value = {"ftp": 250.0}
        samples = [{"ts": i, "watts": 200.0} for i in range(120)]
        samples[60] = {"ts": 60, "watts": 600.0}
        self.mock_repo.get_activity_stream_window.return_value = samples

        res = telemetry.kinetiqo_analyze_workout_structure(self.mock_repo, "123")
        self.assertEqual(res["data"]["max_watts"], 600.0)
        self.assertEqual(res["data"]["time_to_max_watts_s"], 60)
        self.assertEqual(res["data"]["time_to_max_watts_min"], 1.0)
        self.assertIsNotNone(res["data"]["normalized_power_w"])

    def test_calculate_power_curve_cross_activity(self):
        self.mock_repo.get_profile.return_value = {"weight": 70.0}
        self.mock_repo.get_activity_ids_by_types.return_value = [
            {"id": "101", "name": "Crit", "start_date": "2026-05-10T10:00:00Z"},
            {"id": "102", "name": "TT", "start_date": "2026-05-12T10:00:00Z"},
        ]
        def mock_best_power(ids, duration):
            return {"101": 300.0, "102": 320.0}
        self.mock_repo.get_best_power_per_activity.side_effect = mock_best_power

        res = telemetry.kinetiqo_calculate_power_curve(self.mock_repo, activity_id=None, days=30, durations=[5, 60])
        self.assertEqual(res["data_status"], "complete")
        self.assertEqual(res["data"]["mmp_curve"]["5"]["watts"], 320.0)
        self.assertEqual(res["data"]["mmp_curve"]["5"]["source_activity_id"], "102")
        self.assertAlmostEqual(res["data"]["mmp_curve"]["5"]["w_per_kg"], 4.57, places=2)

    def test_get_personal_records(self):
        self.mock_repo.get_profile.return_value = {"weight": 70.0}
        self.mock_repo.get_activity_ids_by_types.return_value = [
            {"id": "101", "name": "Morning Ride", "start_date": "2026-05-10T10:00:00Z"},
            {"id": "102", "name": "Evening Ride", "start_date": "2026-05-12T10:00:00Z"},
        ]
        def mock_best_power(ids, duration):
            if duration == 5:
                return {"101": 800.0, "102": 750.0}
            if duration == 300:
                return {"101": 350.0, "102": 380.0}
            return {}
        self.mock_repo.get_best_power_per_activity.side_effect = mock_best_power

        res = telemetry.kinetiqo_get_personal_records(
            self.mock_repo,
            athlete_id=1,
            durations=[5, 300],
            start_date="2026-05-01",
            end_date="2026-05-31",
        )
        self.assertEqual(res["data_status"], "complete")
        records = res["data"]["records"]
        self.assertEqual(records["5"]["watts"], 800.0)
        self.assertEqual(records["5"]["activity_id"], "101")
        self.assertEqual(records["5"]["activity_name"], "Morning Ride")
        self.assertEqual(records["300"]["watts"], 380.0)
        self.assertEqual(records["300"]["activity_id"], "102")
        self.assertEqual(records["300"]["activity_name"], "Evening Ride")

    # --- Group C: Physiology ---
    def test_get_ftp_history(self):
        self.mock_repo.get_profile.return_value = {"weight": 70.0, "ftp": 280.0}
        self.mock_repo.get_activity_ids_by_types.return_value = [
            {"id": "201", "name": "20m Test", "start_date": "2026-05-10T10:00:00Z"},
            {"id": "202", "name": "Zwift Race", "start_date": "2026-05-12T10:00:00Z"},
        ]
        def mock_best_power(ids, duration):
            if duration == 1200:
                return {"201": 300.0, "202": 320.0}
            return {}
        self.mock_repo.get_best_power_per_activity.side_effect = mock_best_power

        res = physiology.kinetiqo_get_ftp_history(self.mock_repo, athlete_id=1)
        self.assertEqual(res["data_status"], "complete")
        self.assertEqual(res["data"]["configured_ftp_watts"], 280.0)
        self.assertEqual(res["data"]["athlete_weight_kg"], 70.0)
        breakthroughs = res["data"]["historical_20m_breakthroughs"]
        self.assertEqual(len(breakthroughs), 2)
        self.assertEqual(breakthroughs[0]["activity_id"], "202")
        self.assertEqual(breakthroughs[0]["best_20m_watts"], 320.0)
        self.assertEqual(breakthroughs[0]["estimated_ftp_watts"], 304.0)
        self.assertAlmostEqual(breakthroughs[0]["w_per_kg"], 4.34, places=2)

    def test_get_power_skills(self):
        self.mock_repo.get_profile.return_value = {"weight": 70.0, "ftp": 280.0}
        self.mock_repo.get_activity_ids_by_types.return_value = [
            {"id": "301", "name": "Sprint Workout", "start_date": "2026-05-10T10:00:00Z"},
            {"id": "302", "name": "Threshold Intervals", "start_date": "2026-05-12T10:00:00Z"},
        ]
        def mock_best_power(ids, duration):
            if duration == 5:
                return {"301": 1000.0, "302": 700.0}
            if duration == 1200:
                return {"301": 250.0, "302": 320.0}
            return {}
        self.mock_repo.get_best_power_per_activity.side_effect = mock_best_power

        res = physiology.kinetiqo_get_power_skills(self.mock_repo, athlete_id=1)
        self.assertEqual(res["data_status"], "complete")
        benchmarks = res["data"]["benchmarks"]
        self.assertEqual(benchmarks["5"]["watts"], 1000.0)
        self.assertEqual(benchmarks["5"]["activity_id"], "301")
        self.assertEqual(benchmarks["1200"]["watts"], 320.0)
        self.assertEqual(benchmarks["1200"]["activity_id"], "302")

    def test_get_fitness_and_freshness(self):
        self.mock_repo.get_activities_web.return_value = [
            {"start_date": "2026-05-10T10:00:00Z", "suffer_score": 80},
            {"start_date": "2026-05-12T10:00:00Z", "suffer_score": 60},
        ]
        res = physiology.kinetiqo_get_fitness_and_freshness(self.mock_repo, period_days=14, warmup_days=7)
        self.assertIn("fitness_ctl", res["data"]["current_status"])
        self.assertIn("training_status", res["data"]["current_status"])

    def test_get_vo2max_trend(self):
        self.mock_repo.get_profile.return_value = {"weight": 70.0, "ftp": 280.0}
        self.mock_repo.get_activity_ids_by_types.return_value = ["101"]
        self.mock_repo.get_best_power_per_activity.return_value = {"101": {300: 350.0}}
        self.mock_repo.get_activities_by_ids.return_value = [{"activity_id": "101", "name": "5m MAP test"}]

        res = physiology.kinetiqo_get_vo2max_trend(self.mock_repo, days=30)
        self.assertEqual(res["data"]["athlete_weight_kg"], 70.0)
        self.assertIsNotNone(res["data"]["coggan_ftp_vo2max"])
        self.assertEqual(len(res["data"]["recent_storer_davis_efforts"]), 1)

    def test_get_weekly_training_profile(self):
        self.mock_repo.get_activities_web.return_value = [
            {
                "activity_id": 101,
                "name": "Tuesday Intervals",
                "start_date": "2026-05-12T08:00:00Z",
                "distance": 45000.0,
                "moving_time": 4500,
                "total_elevation_gain": 400.0,
                "average_watts": 220.0,
                "weighted_average_watts": 235.0,
                "kilojoules": 990.0,
            },
            {
                "activity_id": 102,
                "name": "Saturday Long Ride",
                "start_date": "2026-05-16T09:00:00Z",
                "distance": 110000.0,
                "moving_time": 12600,
                "total_elevation_gain": 1200.0,
                "average_watts": 195.0,
                "weighted_average_watts": 210.0,
                "kilojoules": 2450.0,
            },
        ]

        res = physiology.kinetiqo_get_weekly_training_profile(self.mock_repo, athlete_id=1, year=2026)
        self.assertEqual(res["data_status"], "complete")
        self.assertEqual(res["data"]["period"]["total_activities"], 2)
        history = res["data"]["weekly_history"]
        self.assertEqual(len(history), 1)
        w = history[0]
        self.assertEqual(w["activity_count"], 2)
        self.assertEqual(w["distance_km"], 155.0)
        self.assertEqual(w["elevation_m"], 1600.0)
        self.assertAlmostEqual(w["kilojoules"], 3440.0)
        self.assertIsNotNone(w["average_watts"])
        self.assertIsNotNone(res["data"]["peak_weeks"]["best_power_week"])
        self.assertIn("day_of_week_distribution", res["data"]["typical_week_profile"])

    def test_analyze_recovery_turnaround(self):
        self.mock_repo.get_activities_web.return_value = [
            {
                "activity_id": 201,
                "name": "Gran Fondo 120k",
                "start_date": "2026-05-01T08:00:00Z",
                "distance": 120000.0,
                "moving_time": 14400,
                "total_elevation_gain": 1500.0,
                "suffer_score": 180,
            },
            {
                "activity_id": 202,
                "name": "Easy Recovery Spin",
                "start_date": "2026-05-03T10:00:00Z",
                "distance": 30000.0,
                "moving_time": 3600,
                "total_elevation_gain": 150.0,
                "suffer_score": 25,
            },
            {
                "activity_id": 203,
                "name": "Threshold Repeats",
                "start_date": "2026-05-05T08:00:00Z",
                "distance": 55000.0,
                "moving_time": 5500,
                "total_elevation_gain": 600.0,
                "suffer_score": 85,
            },
        ]

        res = physiology.kinetiqo_analyze_recovery_turnaround(self.mock_repo, min_distance_km=100.0)
        self.assertEqual(res["data_status"], "complete")
        self.assertEqual(res["data"]["qualifying_milestone_count"], 1)
        summary = res["data"]["turnaround_summary"]
        self.assertEqual(summary["median_rest_days_until_next_activity"], 2.0)
        self.assertEqual(summary["median_days_until_next_hard_workout"], 4.0)
        self.assertIn("guidance", summary)

    # --- Group D: Achievements ---
    @patch("kinetiqo.mcp.tools.achievements.load_verified_koms")
    def test_get_verified_koms(self, mock_load_koms):
        mock_load_koms.return_value = {"12345": 2}
        self.mock_repo.get_activities_by_ids.return_value = [{"activity_id": "12345", "name": "Passo Ride"}]

        res = achievements.kinetiqo_get_verified_koms(self.mock_repo, athlete_id=1)
        self.assertEqual(res["data"]["total_verified_koms"], 2)
        self.assertEqual(len(res["data"]["activities"]), 1)

    def test_update_training_goals_gating(self):
        # Denied when allow_write is False
        res = achievements.kinetiqo_update_training_goals(self.mock_repo, athlete_id=1, period="weekly", goal_type="cycling", target=200.0, allow_write=False)
        self.assertEqual(res["data_status"], "unavailable")

        # Allowed when allow_write is True
        res_ok = achievements.kinetiqo_update_training_goals(self.mock_repo, athlete_id=1, period="weekly", goal_type="cycling", target=200.0, allow_write=True)
        self.assertTrue(res_ok["data"]["success"])

    # --- Group E: Generator ---
    @patch("kinetiqo.mcp.tools.generator.render_poster_artifact")
    def test_generate_activity_poster(self, mock_render):
        mock_render.return_value = b"\x89PNG\r\n\x1a\nfake_poster_bytes"
        res = generator.kinetiqo_generate_activity_poster(self.mock_repo, self.mock_config, activity_id="12345")
        self.assertEqual(res["source"], "rendered")
        self.assertEqual(res["data"]["artifact_type"], "activity_poster")
        self.assertIn("inline_image_base64", res["data"])

    @patch("kinetiqo.mcp.tools.generator.render_poster_artifact")
    def test_generate_activity_poster_missing_playwright(self, mock_render):
        mock_render.side_effect = RuntimeError("Playwright is not installed. Run: pip install playwright && playwright install chromium")
        res = generator.kinetiqo_generate_activity_poster(self.mock_repo, self.mock_config, activity_id="12345")
        self.assertEqual(res["data_status"], "unavailable")
        self.assertIn("Playwright", res["data"]["message"])
        self.assertIn("kinetiqo/web-mcp", res["data"]["message"])

    # --- Group F: Operations ---
    def test_operations_gating(self):
        # Sync denied by default
        sync_denied = operations.kinetiqo_trigger_sync(self.mock_repo, self.mock_config, allow_sync=False)
        self.assertEqual(sync_denied["data_status"], "unavailable")

        # Sync allowed when flag enabled
        sync_ok = operations.kinetiqo_trigger_sync(self.mock_repo, self.mock_config, allow_sync=True)
        self.assertEqual(sync_ok["data"]["status"], "queued")

        # Strava write denied by default
        strava_denied = operations.kinetiqo_update_strava_description(self.mock_repo, self.mock_config, "123", "prev_1", allow_write=False)
        self.assertEqual(strava_denied["data_status"], "unavailable")

        # Profile write denied by default
        prof_denied = operations.kinetiqo_update_athlete_profile(self.mock_repo, weight_kg=72.0, allow_write=False)
        self.assertEqual(prof_denied["data_status"], "unavailable")

    def test_trigger_sync_fast_and_full_with_limit_days(self):
        # 1. Fast sync with time limitation
        res_fast = operations.kinetiqo_trigger_sync(
            self.mock_repo,
            self.mock_config,
            sync_type="fast",
            limit_days=14,
            update_strava=True,
            allow_sync=True,
        )
        self.assertEqual(res_fast["data_status"], "complete")
        job_id = res_fast["data"]["job_id"]
        self.assertTrue(job_id.startswith("sync_"))
        self.assertEqual(res_fast["data"]["sync_type"], "fast")
        self.assertEqual(res_fast["data"]["limit_days"], 14)
        self.assertTrue(res_fast["data"]["update_strava"])

        # Check job status retrieval
        status_res = operations.kinetiqo_get_sync_job_status(self.mock_repo, job_id=job_id)
        self.assertEqual(status_res["data_status"], "complete")
        self.assertEqual(status_res["data"]["requested_job_id"], job_id)
        self.assertIn("job_status", status_res["data"])

        # 2. Full sync without ack fails
        res_full_no_ack = operations.kinetiqo_trigger_sync(
            self.mock_repo,
            self.mock_config,
            sync_type="full",
            full_sync_ack=False,
            allow_sync=True,
        )
        self.assertEqual(res_full_no_ack["data_status"], "unavailable")
        self.assertIn("full_sync_ack", res_full_no_ack["data"]["message"])

        # 3. Full sync with ack and limit_days
        res_full = operations.kinetiqo_trigger_sync(
            self.mock_repo,
            self.mock_config,
            sync_type="full",
            limit_days=30,
            full_sync_ack=True,
            allow_sync=True,
        )
        self.assertEqual(res_full["data_status"], "complete")
        self.assertEqual(res_full["data"]["sync_type"], "full")
        self.assertEqual(res_full["data"]["limit_days"], 30)

        # 4. Negative limit_days rejected
        res_neg = operations.kinetiqo_trigger_sync(
            self.mock_repo,
            self.mock_config,
            limit_days=-5,
            allow_sync=True,
        )
        self.assertEqual(res_neg["data_status"], "unavailable")
        self.assertIn("negative", res_neg["data"]["message"])

    @patch("kinetiqo.strava.StravaClient")
    def test_update_strava_description_with_custom_description(self, mock_strava_client):
        self.mock_config.strava_client_id = "client-id"
        self.mock_config.strava_client_secret = "client-secret"
        self.mock_config.strava_refresh_token = "refresh-token"

        # 1. Custom description directly passed (no preview_id required)
        res_custom = operations.kinetiqo_update_strava_description(
            self.mock_repo,
            self.mock_config,
            activity_id="20749829518",
            custom_description="Awesome tempo ride with sustained 250W blocks! 🚴💨",
            allow_write=True,
        )
        self.assertEqual(res_custom["data_status"], "complete")
        self.assertTrue(res_custom["data"]["published"])
        self.assertEqual(res_custom["data"]["activity_id"], "20749829518")
        self.assertEqual(res_custom["data"]["description"], "Awesome tempo ride with sustained 250W blocks! 🚴💨")
        mock_strava_client.assert_called_with(self.mock_config)
        mock_strava_client.return_value.update_activity_description.assert_called_with(
            "20749829518",
            "Awesome tempo ride with sustained 250W blocks! 🚴💨",
        )

        # 2. Preview workflow followed by preview_id update
        self.mock_repo.get_activities_by_ids.return_value = [{
            "id": "20749829518",
            "name": "Sunday Ride",
            "sport_type": "Ride",
            "description": "Original description",
        }]
        prev_res = operations.kinetiqo_preview_strava_description(self.mock_repo, self.mock_config, activity_id="20749829518")
        self.assertEqual(prev_res["data_status"], "complete")
        prev_id = prev_res["data"]["preview_id"]

        res_from_prev = operations.kinetiqo_update_strava_description(
            self.mock_repo,
            self.mock_config,
            activity_id="20749829518",
            preview_id=prev_id,
            allow_write=True,
        )
        self.assertEqual(res_from_prev["data_status"], "complete")
        self.assertTrue(res_from_prev["data"]["published"])
        self.assertEqual(res_from_prev["data"]["preview_id"], prev_id)

        # 3. Missing both custom_description and valid preview_id fails
        res_missing = operations.kinetiqo_update_strava_description(
            self.mock_repo,
            self.mock_config,
            activity_id="20749829518",
            preview_id="",
            allow_write=True,
        )
        self.assertEqual(res_missing["data_status"], "unavailable")

    @patch("kinetiqo.strava.StravaClient")
    def test_update_strava_description_requires_strava_credentials(self, mock_strava_client):
        self.mock_config.strava_client_id = "client-id"
        self.mock_config.strava_client_secret = "client-secret"
        self.mock_config.strava_refresh_token = None

        result = operations.kinetiqo_update_strava_description(
            self.mock_repo,
            self.mock_config,
            activity_id="20749829518",
            custom_description="Updated description",
            allow_write=True,
        )

        self.assertEqual(result["data_status"], "unavailable")
        self.assertIn("Strava credentials are not configured", result["data"]["message"])
        mock_strava_client.assert_not_called()

    @patch("kinetiqo.sync.SyncService")
    def test_trigger_sync_executes_service_synchronously(self, mock_sync_service_cls):
        mock_instance = MagicMock()
        mock_instance.sync.return_value = ["Progress 1", "Progress 2"]
        mock_sync_service_cls.return_value = mock_instance

        res = operations.kinetiqo_trigger_sync(
            self.mock_repo,
            self.mock_config,
            sync_type="fast",
            limit_days=7,
            update_strava=True,
            allow_sync=True,
            run_in_background=False,
        )
        self.assertEqual(res["data_status"], "complete")
        mock_sync_service_cls.assert_called_once_with(self.mock_config)
        mock_instance.sync.assert_called_once_with(
            full_sync=False,
            trigger="mcp",
            user="mcp",
            limit_days=7,
            update_strava=True,
        )
        mock_instance.close.assert_called_once()

    def test_get_training_goals_db_schema(self):
        # DatabaseRepository returns rows with activity_type_id and goal columns
        self.mock_repo.get_goals.return_value = [
            {
                "activity_type_id": 1,
                "weekly_distance_goal": 200.0,
                "monthly_distance_goal": 800.0,
                "yearly_distance_goal": 10000.0,
                "weekly_elevation_goal": 2000.0,
                "monthly_elevation_goal": None,
                "yearly_elevation_goal": None,
            }
        ]
        self.mock_repo.get_activities_totals.return_value = {
            "total_distance": 150000.0,
            "total_elevation": 1800.0,
            "total_moving_time": 18000,
        }

        res = achievements.kinetiqo_get_training_goals(self.mock_repo, athlete_id=1)
        self.assertEqual(res["data_status"], "complete")
        goals = res["data"]["goals"]
        self.assertEqual(len(goals), 4)  # 3 distance goals + 1 elevation goal
        weekly_dist = next(g for g in goals if g["period"] == "weekly" and g["metric"] == "distance")
        self.assertEqual(weekly_dist["target"], 200.0)
        self.assertEqual(weekly_dist["actual"], 150.0)
        self.assertEqual(weekly_dist["remaining"], 50.0)
        self.assertEqual(weekly_dist["percent_completed"], 75.0)
        self.assertFalse(weekly_dist["is_completed"])

    def test_update_training_goals_upsert_goal(self):
        # DatabaseRepository uses upsert_goal
        mock_repo = MagicMock(spec=["get_goals", "upsert_goal"])
        mock_repo.get_goals.return_value = [
            {
                "activity_type_id": 1,
                "weekly_distance_goal": 150.0,
                "monthly_distance_goal": 600.0,
                "yearly_distance_goal": None,
                "weekly_elevation_goal": None,
                "monthly_elevation_goal": None,
                "yearly_elevation_goal": None,
            }
        ]

        res = achievements.kinetiqo_update_training_goals(
            mock_repo,
            athlete_id=1,
            period="weekly",
            goal_type="cycling",
            target=250.0,
            metric="distance",
            allow_write=True,
        )
        self.assertEqual(res["data_status"], "complete")
        self.assertTrue(res["data"]["success"])
        mock_repo.upsert_goal.assert_called_once_with(
            athlete_id=1,
            activity_type_id=1,
            weekly_distance_goal=250.0,
            monthly_distance_goal=600.0,
            yearly_distance_goal=None,
            weekly_elevation_goal=None,
            monthly_elevation_goal=None,
            yearly_elevation_goal=None,
        )

    def test_update_athlete_profile_upsert_profile(self):
        mock_repo = MagicMock(spec=["get_profile", "upsert_profile"])
        mock_repo.get_profile.return_value = {
            "athlete_id": 1,
            "first_name": "Test",
            "last_name": "Rider",
            "weight": 70.0,
            "ftp": 280.0,
            "refresh_token": "tok123",
            "gps_simplification": 1,
            "update_strava_cycling_indoor": "indoor template",
        }

        res = operations.kinetiqo_update_athlete_profile(
            mock_repo,
            weight_kg=72.5,
            ftp_watts=295.0,
            allow_write=True,
        )
        self.assertEqual(res["data_status"], "complete")
        self.assertTrue(res["data"]["success"])
        mock_repo.upsert_profile.assert_called_once()
        call_kwargs = mock_repo.upsert_profile.call_args[1]
        self.assertEqual(call_kwargs["weight"], 72.5)
        self.assertEqual(call_kwargs["ftp"], 295.0)
        self.assertEqual(call_kwargs["refresh_token"], "tok123")

    def test_tools_with_zero_argument_get_profile(self):
        # DatabaseRepository.get_profile() takes 0 arguments. Calling with 1 arg raises TypeError.
        class RealSignatureRepo:
            def get_profile(self):
                return {"athlete_id": 1, "weight": 70.0, "ftp": 280.0}

            def get_activity_ids_by_types(self, types, since_date=None, watts_only=False):
                return [{"id": "99", "name": "Solo TT", "start_date": "2026-05-15T09:00:00Z"}]

            def get_best_power_per_activity(self, activity_ids, duration_seconds, min_total_samples=0):
                return {"99": 350.0}

        repo = RealSignatureRepo()
        ftp_res = physiology.kinetiqo_get_ftp_history(repo, athlete_id=1)
        self.assertEqual(ftp_res["data_status"], "complete")
        self.assertEqual(ftp_res["data"]["configured_ftp_watts"], 280.0)

        skills_res = physiology.kinetiqo_get_power_skills(repo, athlete_id=1)
        self.assertEqual(skills_res["data_status"], "complete")
        self.assertIsNotNone(skills_res["data"]["benchmarks"]["1200"])

        pr_res = telemetry.kinetiqo_get_personal_records(repo, athlete_id=1, durations=[1200])
        self.assertEqual(pr_res["data_status"], "complete")
        self.assertIsNotNone(pr_res["data"]["records"]["1200"])

    def test_get_ftp_history_power_and_hr_zones(self):
        """Verify kinetiqo_get_ftp_history computes Coggan 7-Zone power bounds, W/kg, and HR zones."""
        self.mock_repo.get_profile.return_value = {"athlete_id": 1, "weight": 75.0, "ftp": 250.0}
        self.mock_repo.get_activity_ids_by_types.return_value = []
        self.mock_repo.get_activities_web.return_value = [{"max_heartrate": 190}]

        res = physiology.kinetiqo_get_ftp_history(self.mock_repo, athlete_id=1)
        self.assertEqual(res["data_status"], "complete")
        data = res["data"]
        self.assertEqual(data["configured_ftp_watts"], 250.0)
        self.assertEqual(data["athlete_weight_kg"], 75.0)

        # Coggan zones verification
        zones = data["power_zones_coggan"]
        self.assertTrue(len(zones) >= 7)
        z1 = next(z for z in zones if z["zone"] == "Z1")
        self.assertEqual(z1["max_watts"], round(250.0 * 0.55, 1))

        z2 = next(z for z in zones if z["zone"] == "Z2")
        self.assertEqual(z2["name"], "Endurance")
        self.assertEqual(z2["max_watts"], round(250.0 * 0.75, 1))

        z5 = next(z for z in zones if z["zone"] == "Z5")
        self.assertEqual(z5["name"], "VO2max")
        self.assertEqual(z5["min_watts"], round(250.0 * 1.06, 1))
        self.assertEqual(z5["max_watts"], round(250.0 * 1.20, 1))

        # VO2max target envelope
        vo2_tgt = data["vo2max_target"]
        self.assertIsNotNone(vo2_tgt)
        self.assertEqual(vo2_tgt["min_watts"], 265.0)
        self.assertEqual(vo2_tgt["max_watts"], 300.0)
        self.assertIn("W/kg", vo2_tgt["w_per_kg_range"])

        # HR zones verification
        hr_zones = data["heart_rate_zones"]
        self.assertEqual(len(hr_zones), 5)
        self.assertEqual(data["observed_max_heartrate"], 190)

    def test_get_vo2max_trend_targets_and_guidance(self):
        """Verify kinetiqo_get_vo2max_trend includes target power and physiological guidance."""
        self.mock_repo.get_profile.return_value = {"athlete_id": 1, "weight": 70.0, "ftp": 300.0}
        self.mock_repo.get_activity_ids_by_types.return_value = []

        res = physiology.kinetiqo_get_vo2max_trend(self.mock_repo, days=90)
        self.assertEqual(res["data_status"], "complete")
        data = res["data"]
        self.assertEqual(data["athlete_weight_kg"], 70.0)

        tgt = data["vo2max_target_power"]
        self.assertEqual(tgt["ftp_watts"], 300.0)
        self.assertEqual(tgt["zone_5_min_watts"], 318.0)
        self.assertEqual(tgt["zone_5_max_watts"], 360.0)

        guidance = data["training_guidance"]
        self.assertIn("aerobic ceiling", guidance["what_vo2max_means"].lower())
        self.assertIn("95-105+ RPM", guidance["cadence_recommendation"])
        self.assertTrue(len(guidance["evidence_based_protocols"]) >= 3)

    def test_analyze_workout_structure_vo2max_analysis(self):
        """Verify kinetiqo_analyze_workout_structure correctly classifies true VO2max intervals vs short surges."""
        self.mock_repo.get_activities_by_ids.return_value = [
            {"activity_id": 8888, "name": "5x4m VO2max Repeats", "moving_time": 3600, "average_watts": 230.0}
        ]
        self.mock_repo.get_profile.return_value = {"ftp": 250.0}

        # Simulate 5 intervals of 4 minutes (240s) @ 280W (Z5: 112% FTP) with 3m rest (180s) @ 120W (Z1)
        sim_stream = []
        for _ in range(5):
            sim_stream.extend([{"ts": len(sim_stream), "watts": 280.0} for _ in range(240)])
            sim_stream.extend([{"ts": len(sim_stream), "watts": 120.0} for _ in range(180)])

        self.mock_repo.get_activity_stream_window.return_value = sim_stream

        res = telemetry.kinetiqo_analyze_workout_structure(self.mock_repo, "8888", athlete_ftp=250.0)
        self.assertEqual(res["data_status"], "complete")
        data = res["data"]
        self.assertIn("power_zones_distribution", data)
        self.assertIn("Z5", data["power_zones_distribution"])

        vo2_an = data["vo2max_analysis"]
        self.assertIsNotNone(vo2_an)
        self.assertTrue(vo2_an["is_genuine_vo2max_workout"])
        self.assertEqual(vo2_an["sustained_z5_intervals_count"], 5)
        self.assertTrue(vo2_an["vo2max_time_min"] >= 19.0)
        self.assertIn("Genuine VO2max workout", vo2_an["classification_reason"])

    def test_parse_stream_ts_epoch_and_iso_streams(self):
        """Verify parse_stream_ts_epoch and telemetry downsampling handles ISO-8601 timestamps without int() error."""
        from datetime import datetime, timezone
        from kinetiqo.mcp.utils import parse_stream_ts_epoch

        # 1. Test parse_stream_ts_epoch helper across types
        self.assertEqual(parse_stream_ts_epoch(1700000000), 1700000000.0)
        self.assertEqual(parse_stream_ts_epoch(1700000000.8), 1700000000.8)
        self.assertEqual(parse_stream_ts_epoch("1700000000"), 1700000000.0)
        dt = datetime(2026, 10, 27, 11, 6, 20, tzinfo=timezone.utc)
        expected_epoch = dt.timestamp()
        self.assertEqual(parse_stream_ts_epoch("2026-10-27T11:06:20+00:00"), expected_epoch)
        self.assertEqual(parse_stream_ts_epoch(dt), expected_epoch)
        self.assertEqual(parse_stream_ts_epoch(None), 0)
        self.assertEqual(parse_stream_ts_epoch("invalid"), 0)

        # 2. Test kinetiqo_get_activity_streams with ISO timestamps and resolution="low"
        iso_stream = [
            {"ts": "2026-10-27T11:06:20+00:00", "watts": 200.0, "heartrate": 140},
            {"ts": "2026-10-27T11:06:21+00:00", "watts": 210.0, "heartrate": 142},
            {"ts": "2026-10-27T11:06:22+00:00", "watts": 220.0, "heartrate": 144},
            {"ts": "2026-10-27T11:06:23+00:00", "watts": 230.0, "heartrate": 146},
        ]
        self.mock_repo.get_activity_stream_window.return_value = iso_stream
        res = telemetry.kinetiqo_get_activity_streams(
            self.mock_repo,
            activity_id="20749829518",
            stream_types=["heartrate", "watts"],
            resolution="low",
        )
        self.assertEqual(res["data_status"], "complete")
        self.assertTrue(len(res["data"]["samples"]) > 0)

        # 3. Test kinetiqo_calculate_power_curve with ISO timestamps
        curve_stream = [
            {"ts": f"2026-10-27T11:06:{i:02d}+00:00", "watts": 250.0}
            for i in range(30)
        ]
        self.mock_repo.get_activity_stream_window.return_value = curve_stream
        curve_res = telemetry.kinetiqo_calculate_power_curve(
            self.mock_repo,
            activity_id="20749829518",
            durations=[5, 10, 20],
        )
        self.assertEqual(curve_res["data_status"], "complete")
        self.assertIn("mmp_curve", curve_res["data"])


if __name__ == "__main__":
    unittest.main()
