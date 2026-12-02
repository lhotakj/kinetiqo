"""Mocked unit tests for named Kinetiqo Agent Strava description integration.

Tests all layers:
1. Named-agent template validation
2. DescriptionContext caching, generation, and fallback behavior
3. Telemetry prompt generation and Agent runner
4. ChatService.generate_single_turn across primary and fallback models
5. DatabaseRepository AI response methods
6. Web API endpoints (/api/activities/purge-ai and /api/activities)
7. Sync single-line logging with AI status suffix
"""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'src')))

from kinetiqo.chat.agent_runner import build_activity_telemetry_prompt, run_agent_prompt
from kinetiqo.chat.errors import ChatConfigurationError
from kinetiqo.chat.models import StreamEvent
from kinetiqo.chat.service import ChatService
from kinetiqo.config import Config, UPDATE_STRAVA_PREFIX
from kinetiqo.strava_description import (
    SPECIAL_TOKENS,
    DescriptionContext,
    validate_template,
)
from kinetiqo.web.app import app, mark_startup_sync_done


class TestTemplateValidationAndSpecialTokens(unittest.TestCase):
    """Unit tests for named-agent template validation."""

    def test_validate_template_rejects_retired_generic_agent_tokens(self):
        for token in ("ai-agent", "agent-ai"):
            with self.subTest(token=token):
                valid, err = validate_template(f"Great workout! {{{{{token}}}}}")
                self.assertFalse(valid)
                self.assertIn(token, err)

    def test_validate_template_accepts_registered_named_agent_only(self):
        valid, err = validate_template("{{agent-ai-indoor-bike}}", {"indoor-bike"})
        self.assertTrue(valid)
        self.assertIsNone(err)

        valid, err = validate_template("{{agent-ai-hike}}", {"indoor-bike"})
        self.assertFalse(valid)
        self.assertIn("agent-ai-hike", err)

    def test_validate_template_with_unclosed_brace(self):
        valid, err = validate_template("Great workout {{ai-agent")
        self.assertFalse(valid)
        self.assertIsNotNone(err)
        self.assertIn("Mismatched braces", err)

    def test_validate_template_with_invalid_token(self):
        valid, err = validate_template("Great workout {{unknown-placeholder}}")
        self.assertFalse(valid)
        self.assertIsNotNone(err)
        self.assertIn("unknown-placeholder", err)


class TestDescriptionContextAIAgent(unittest.TestCase):
    """Unit tests for DescriptionContext caching and AI handler integration."""

    def setUp(self):
        self.config = MagicMock(spec=Config)
        self.config.update_strava_placement = "end"
        self.repo = MagicMock()
        self.repo.get_goals.return_value = []
        self.repo.get_profile.return_value = {"athlete_id": 1}

    def test_named_agent_uses_its_own_cache_key_and_handler_prompt(self):
        mock_handler = MagicMock(return_value=("Indoor intervals completed.", "generated"))
        ctx = DescriptionContext(config=self.config, repo=self.repo, ai_handler=mock_handler)
        activity = {"id": 1001, "start_date": "2026-06-10T10:00:00Z", "sport_type": "VirtualRide"}

        rendered = ctx.render_for_activity("{{agent-ai-indoor-bike}}", activity["start_date"], "", activity=activity)

        self.assertIn("Indoor intervals completed.", rendered)
        mock_handler.assert_called_once_with(activity, "indoor-bike")
        self.repo.update_activity_ai_responses.assert_called_once_with(
            1001, {"agent-ai-indoor-bike": "Indoor intervals completed."}
        )

    def test_empty_named_agent_response_uses_standard_kinetiqo_prefix(self):
        from kinetiqo.config import UPDATE_STRAVA_PREFIX

        mock_handler = MagicMock(return_value=("", "skipped"))
        ctx = DescriptionContext(config=self.config, repo=self.repo, ai_handler=mock_handler)
        activity = {"id": 1001, "start_date": "2026-06-10T10:00:00Z", "sport_type": "VirtualRide"}

        rendered = ctx.render_for_activity(
            "Completed workout. {{agent-ai-indoor-bike}}",
            activity["start_date"],
            "",
            activity=activity,
        )

        self.assertTrue(rendered.startswith(f"{UPDATE_STRAVA_PREFIX} Completed workout."))
        mock_handler.assert_called_once_with(activity, "indoor-bike")

    def test_disabled_agent_ignores_cached_response_and_uses_standard_prefix(self):
        from kinetiqo.config import UPDATE_STRAVA_PREFIX

        ctx = DescriptionContext(config=self.config, repo=self.repo, ai_enabled=False)
        activity = {
            "id": 1001,
            "start_date": "2026-06-10T10:00:00Z",
            "sport_type": "VirtualRide",
            "ai_responses": {"agent-ai-indoor-bike": "Previously generated text."},
        }

        rendered = ctx.render_for_activity(
            "Completed workout. {{agent-ai-indoor-bike}}",
            activity["start_date"],
            "",
            activity=activity,
        )

        self.assertTrue(rendered.startswith(f"{UPDATE_STRAVA_PREFIX} Completed workout."))
        self.assertNotIn("Previously generated text.", rendered)

    def test_retriggered_token_sets_last_ai_status_to_retriggered(self):
        ctx = DescriptionContext(config=self.config, repo=self.repo)
        ctx.retriggered_tokens.add("agent-ai-indoor-bike")
        activity = {
            "id": 1001,
            "start_date": "2026-06-10T10:00:00Z",
            "sport_type": "VirtualRide",
            "ai_responses": {"agent-ai-indoor-bike": "Freshly retriggered text."},
        }

        rendered = ctx.render_for_activity(
            "{{agent-ai-indoor-bike}}",
            activity["start_date"],
            "",
            activity=activity,
        )

        self.assertIn("Freshly retriggered text.", rendered)
        self.assertEqual(ctx.last_ai_status, "retriggered")
        self.assertEqual(ctx.agent_statuses.get("agent-ai-indoor-bike"), "refreshed")

    def test_unretriggered_token_sets_last_ai_status_to_cached(self):
        ctx = DescriptionContext(config=self.config, repo=self.repo)
        activity = {
            "id": 1001,
            "start_date": "2026-06-10T10:00:00Z",
            "sport_type": "VirtualRide",
            "ai_responses": {"agent-ai-indoor-bike": "Previously cached text."},
        }

        rendered = ctx.render_for_activity(
            "{{agent-ai-indoor-bike}}",
            activity["start_date"],
            "",
            activity=activity,
        )

        self.assertIn("Previously cached text.", rendered)
        self.assertEqual(ctx.last_ai_status, "cached")
        self.assertEqual(ctx.agent_statuses.get("agent-ai-indoor-bike"), "cache")

        self.assertIn("Previously cached text.", rendered)
        self.assertEqual(ctx.last_ai_status, "cached")


class TestAgentRunnerAndTelemetryPrompt(unittest.TestCase):
    """Unit tests for building telemetry prompt and executing agent runner."""

    def test_build_activity_telemetry_prompt_formats_fields_correctly(self):
        activity = {
            "name": "Morning Alpine Climb",
            "sport_type": "Ride",
            "start_date": "2026-07-15T08:30:00Z",
            "distance": 45200.0,
            "moving_time": 5400,
            "elapsed_time": 6000,
            "total_elevation_gain": 1250.0,
            "elev_high": 1820.0,
            "elev_low": 570.0,
            "average_speed": 8.37,
            "max_speed": 18.2,
            "average_watts": 235.0,
            "max_watts": 780.0,
            "weighted_average_watts": 255.0,
            "average_heartrate": 158.0,
            "max_heartrate": 182.0,
            "calories": 1420.0,
            "kilojoules": 1269.0,
            "suffer_score": 115,
            "average_temp": 19.5,
        }

        prompt, sys_inst = build_activity_telemetry_prompt(activity, athlete_prompt="Summarize my ride")

        self.assertIn("Morning Alpine Climb", prompt)
        self.assertIn("Ride", prompt)
        self.assertIn("45.2 km", prompt)
        self.assertIn("1h 30m 00s", prompt)
        self.assertIn("1250.0 m", prompt)
        self.assertIn("30.1 km/h", prompt)
        self.assertIn("235 W", prompt)
        self.assertIn("780 W", prompt)
        self.assertIn("158 bpm", prompt)
        self.assertIn("1420 kcal", prompt)
        self.assertIn("Summarize my ride", prompt)
        self.assertIn("Kinetiqo Agent", sys_inst)

    def test_build_activity_telemetry_prompt_prefers_ambient_weather_over_device_temp(self):
        activity = {
            "name": "DBG - metro Florenc",
            "sport_type": "Hike",
            "start_date": "2026-12-02T16:30:00Z",
            "start_date_local": "2026-12-02T17:30:00Z",
            "distance": 2380.0,
            "moving_time": 1699,
            "total_elevation_gain": 2.0,
            "average_speed": 1.39,
            "average_heartrate": 82.0,
            "average_temp": 21.0,
            "weather_temp_min": -4.0,
            "weather_temp_max": -3.0,
            "weather_temp_avg": -3.5,
            "weather_condition": "Overcast",
            "weather_wind_speed": 2.4,
            "weather_wind_deg": 225,
        }

        prompt, sys_inst = build_activity_telemetry_prompt(activity, athlete_prompt="Check the time, weather")

        self.assertIn("2026-12-02T17:30:00", prompt)
        self.assertIn("Weather Condition: Overcast", prompt)
        self.assertIn("Ambient Weather Temperature: -3.5 °C (range -4.0 to -3.0 °C)", prompt)
        self.assertIn("Wind: 2.4 m/s from SW", prompt)
        self.assertNotIn("21.0", prompt)
        self.assertNotIn("Device Sensor Temperature", prompt)
        self.assertIn("Ground every metric and weather claim", sys_inst)

    def test_build_activity_telemetry_prompt_uses_weather_json_and_feels_like(self):
        activity = {
            "name": "DBG - metro Florenc",
            "sport_type": "Hike",
            "start_date": "2026-12-02T16:30:00Z",
            "distance": 2380.0,
            "moving_time": 1699,
            "average_temp": 21.0,
            "weather_json": {
                "status": "complete",
                "activity": {
                    "start_utc": "2026-12-02T16:00:00Z",
                    "end_utc": "2026-12-02T17:00:00Z",
                    "sport_type": "Hike",
                },
                "samples": [
                    {
                        "time_utc": "2026-12-02T16:00:00Z",
                        "interval_seconds": 1800,
                        "conditions": "Overcast",
                        "temperature_c": -3.5,
                        "apparent_temperature_c": -7.2,
                        "precipitation_mm": 0.0,
                        "snowfall_cm": 0.0,
                        "precipitation_types": [],
                        "wind_speed_ms": 2.4,
                        "wind_direction_deg": 225,
                        "wind_gusts_ms": 4.1,
                    }
                ],
            },
        }

        prompt, _ = build_activity_telemetry_prompt(activity, athlete_prompt="Check weather")

        self.assertIn("Weather Condition: Overcast", prompt)
        self.assertIn("Ambient Weather Temperature: -3.5 °C, feels like -7.2 °C", prompt)
        self.assertIn("Wind: 2.4 m/s from SW, gusts up to 4.1 m/s", prompt)
        self.assertIn("Weather Summary: Overcast", prompt)
        self.assertNotIn("21.0", prompt)

    def test_build_activity_telemetry_prompt_falls_back_to_device_sensor_temp_without_weather(self):
        activity = {
            "name": "Indoor Ride",
            "sport_type": "VirtualRide",
            "distance": 25000.0,
            "moving_time": 3600,
            "average_temp": 21.5,
        }

        prompt, _ = build_activity_telemetry_prompt(activity, athlete_prompt="Summarize")

        self.assertIn("Device Sensor Temperature: 21.5 °C", prompt)
        self.assertNotIn("Ambient Weather Temperature", prompt)

    def test_run_agent_prompt_loads_stored_weather_from_source_repository(self):
        mock_source_repo = MagicMock()
        mock_source_repo.get_activity_weather.return_value = {
            "weather_json": {
                "status": "complete",
                "activity": {
                    "start_utc": "2026-12-02T16:00:00Z",
                    "end_utc": "2026-12-02T17:00:00Z",
                    "sport_type": "Hike",
                },
                "samples": [
                    {
                        "time_utc": "2026-12-02T16:00:00Z",
                        "interval_seconds": 1800,
                        "conditions": "Overcast",
                        "temperature_c": -4.0,
                        "apparent_temperature_c": -7.0,
                        "wind_speed_ms": 2.4,
                        "wind_direction_deg": 225,
                    }
                ],
            }
        }
        mock_chat_service = MagicMock(spec=ChatService)
        mock_chat_service.repository = MagicMock(source_repository=mock_source_repo)
        mock_chat_service.generate_single_turn.return_value = ("Bundle up out there!", "generated")

        activity = {"id": 42, "name": "DBG - metro Florenc", "sport_type": "Hike", "average_temp": 21.0}
        text, status = run_agent_prompt(mock_chat_service, "1", activity, "Check weather")

        self.assertEqual(text, "Bundle up out there!")
        self.assertEqual(status, "generated")
        mock_source_repo.get_activity_weather.assert_called_once_with(42)
        sent_prompt = mock_chat_service.generate_single_turn.call_args.kwargs["prompt"]
        self.assertIn("Ambient Weather Temperature: -4.0 °C", sent_prompt)
        self.assertNotIn("21.0", sent_prompt)

    def test_run_agent_prompt_success(self):
        mock_chat_service = MagicMock(spec=ChatService)
        mock_chat_service.generate_single_turn.return_value = ("Great pacing throughout the ride!", "generated")

        activity = {"id": 100, "name": "Morning Ride", "sport_type": "Ride"}
        text, status = run_agent_prompt(mock_chat_service, "1", activity, "Summarize ride")

        self.assertEqual(text, "Great pacing throughout the ride!")
        self.assertEqual(status, "generated")
        mock_chat_service.generate_single_turn.assert_called_once()

    def test_run_agent_prompt_exception_handled_gracefully(self):
        mock_chat_service = MagicMock(spec=ChatService)
        mock_chat_service.generate_single_turn.side_effect = RuntimeError("Connection timeout")

        activity = {"id": 100, "name": "Morning Ride", "sport_type": "Ride"}
        text, status = run_agent_prompt(mock_chat_service, "1", activity, "Summarize ride")

        self.assertEqual(text, "")
        self.assertEqual(status, "failed")


class TestChatServiceGenerateSingleTurn(unittest.TestCase):
    """Unit tests for ChatService.generate_single_turn() with primary and fallback cascade."""

    def test_generate_single_turn_primary_success(self):
        mock_repo = MagicMock()
        mock_repo.get_default_model.return_value = {
            "provider": "openrouter",
            "model_id": "anthropic/claude-3.5-sonnet",
        }
        mock_repo.get_fallback_models.return_value = []

        service = ChatService(mock_repo, "x" * 32)

        mock_adapter = MagicMock()
        mock_adapter.stream.return_value = [
            StreamEvent(type="text_delta", text="Awesome "),
            StreamEvent(type="text_delta", text="workout!"),
        ]

        with patch.object(service, "_provider", return_value=mock_adapter):
            text, status = service.generate_single_turn("1", "Give me 2 sentences", "Context")
            self.assertEqual(text, "Awesome workout!")
            self.assertEqual(status, "generated")

    def test_generate_single_turn_cascades_to_fallback(self):
        mock_repo = MagicMock()
        mock_repo.get_default_model.return_value = {
            "provider": "gemini",
            "model_id": "primary-model",
        }
        mock_repo.get_fallback_models.return_value = [
            {"provider": "openrouter", "model_id": "fallback-model-1"}
        ]
        service = ChatService(mock_repo, "x" * 32)

        mock_primary_adapter = MagicMock()
        mock_primary_adapter.stream.side_effect = RuntimeError("Primary 503 Service Unavailable")

        mock_fallback_adapter = MagicMock()
        mock_fallback_adapter.stream.return_value = [
            StreamEvent(type="text_delta", text="Fallback response.")
        ]

        def get_provider(athlete_id, provider):
            if provider == "gemini":
                return mock_primary_adapter
            return mock_fallback_adapter

        with patch.object(service, "_provider", side_effect=get_provider):
            text, status = service.generate_single_turn("1", "Prompt", "Context")
            self.assertEqual(text, "Fallback response.")
            self.assertEqual(status, "fallback fallback-model-1")

    def test_generate_single_turn_no_models_configured(self):
        mock_repo = MagicMock()
        mock_repo.get_default_model.return_value = None
        service = ChatService(mock_repo, "x" * 32)

        with patch.object(service, "configured_providers", return_value=[]):
            with self.assertRaises(ChatConfigurationError):
                service.generate_single_turn("1", "Prompt")

    def test_generate_single_turn_resolves_numeric_strava_id_to_admin(self):
        """When called with numeric Strava athlete ID, resolve_athlete_id bridges to 'admin'."""
        mock_repo = MagicMock()
        mock_repo.resolve_athlete_id.return_value = "admin"
        mock_repo.get_default_model.side_effect = lambda athlete_id: (
            {"provider": "gemini", "model_id": "gemini-2.5-flash"} if athlete_id == "admin" else None
        )
        mock_repo.get_fallback_models.return_value = []

        service = ChatService(mock_repo, "x" * 32)
        mock_adapter = MagicMock()
        mock_adapter.stream.return_value = [
            StreamEvent(type="text_delta", text="Great hike pacing!"),
        ]

        with patch.object(service, "_provider", return_value=mock_adapter):
            text, status = service.generate_single_turn("20729217464", "Summarize hike", "Context")
            self.assertEqual(text, "Great hike pacing!")
            self.assertEqual(status, "generated")
            mock_repo.resolve_athlete_id.assert_called_with("20729217464")


class TestChatRepositoryAthleteResolution(unittest.TestCase):
    """Unit tests for ChatRepository.resolve_athlete_id bridging."""

    def test_resolve_athlete_id_matches_candidate(self):
        from kinetiqo.chat.repository import ChatRepository
        mock_db = MagicMock()
        repo = ChatRepository(mock_db, "postgresql")
        repo._one = MagicMock(return_value=(1,))

        resolved = repo.resolve_athlete_id("admin")
        self.assertEqual(resolved, "admin")

    def test_resolve_athlete_id_bridges_strava_id_to_admin(self):
        from kinetiqo.chat.repository import ChatRepository
        mock_db = MagicMock()
        repo = ChatRepository(mock_db, "postgresql")

        # First call (for candidate 20729217464) returns None; second call (for admin) returns (1,)
        repo._one = MagicMock(side_effect=[None, (1,)])

        resolved = repo.resolve_athlete_id("20729217464")
        self.assertEqual(resolved, "admin")


class TestWebAPIPurgeAndAgentPrompt(unittest.TestCase):
    """Test suite for AI cache and named-agent web APIs."""

    def setUp(self):
        mark_startup_sync_done()
        self._orig_testing = app.config.get('TESTING')
        self._orig_login_disabled = app.config.get('LOGIN_DISABLED')
        self._orig_csrf = app.config.get('WTF_CSRF_ENABLED')
        app.config['TESTING'] = True
        app.config['LOGIN_DISABLED'] = True
        app.config['WTF_CSRF_ENABLED'] = False
        self.client = app.test_client()

    def tearDown(self):
        app.config['TESTING'] = self._orig_testing
        app.config['LOGIN_DISABLED'] = self._orig_login_disabled
        app.config['WTF_CSRF_ENABLED'] = self._orig_csrf

    @patch('kinetiqo.web.app.get_db')
    def test_purge_ai_api_empty_list_returns_400(self, mock_get_db):
        resp = self.client.post('/api/activities/purge-ai', json={'activity_ids': []})
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertIn("error", data)

    @patch('kinetiqo.web.app.get_db')
    def test_purge_ai_api_success(self, mock_get_db):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.purge_activities_ai_responses.return_value = 2

        resp = self.client.post('/api/activities/purge-ai', json={'activity_ids': ['1001', '1002']})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data['success'])
        self.assertEqual(data['purged_count'], 2)
        mock_repo.purge_activities_ai_responses.assert_called_once_with(['1001', '1002'])

    @patch('kinetiqo.web.app.get_db')
    def test_create_strava_agent_normalizes_name(self, mock_get_db):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.get_profile.return_value = {
            "athlete_id": 1,
            "first_name": "Jaroslav",
            "last_name": "Lhotak",
            "weight": 70.0,
            "strava_agents_config": '{"enabled": true, "agents": []}',
        }
        mock_repo.get_strava_agents.return_value = [{"name": "default", "prompt": ""}]

        resp = self.client.post('/api/profile/strava-agents', json={
            'name': 'Indoor Bike!',
            'prompt': 'Focus on cadence and intervals.',
        })

        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()['agent']['name'], 'indoor-bike')
        _, kwargs = mock_repo.upsert_profile.call_args
        self.assertIn('"name": "indoor-bike"', kwargs['strava_agents_config'])

    @patch('kinetiqo.web.app.get_db')
    def test_strava_agent_activity_search_is_scoped_and_returns_summaries(self, mock_get_db):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.get_profile.return_value = {
            'athlete_id': 12345,
            'strava_agents_config': '{"enabled": true, "agents": []}',
        }
        mock_repo.search_activities.return_value = ([
            {
                'activity_id': 987654,
                'name': 'Morning Ride',
                'sport': 'Ride',
                'start_date': '2026-10-30T08:00:00Z',
                'average_watts': 210,
            },
        ], None, False)

        response = self.client.get('/api/profile/strava-agents/activities?query=mor')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['activities'], [{
            'id': '987654',
            'name': 'Morning Ride',
            'sport': 'Ride',
            'start_date': '2026-10-30T08:00:00Z',
        }])
        mock_repo.search_activities.assert_called_once_with(
            profile_id=12345,
            filters={'keyword': 'mor', 'sort_by': 'start_date', 'sort_order': 'desc'},
            limit=10,
        )

    def test_strava_agent_activity_search_requires_two_characters(self):
        response = self.client.get('/api/profile/strava-agents/activities?query=x')

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json()['field'], 'query')

    def test_try_strava_agent_prompt_requires_json_object(self):
        response = self.client.post('/api/profile/strava-agents/try', json=[])

        self.assertEqual(response.status_code, 422)
        self.assertIn('JSON object', response.get_json()['error'])

    @patch('kinetiqo.chat.agent_runner.run_agent_prompt', return_value=('Strong tempo effort.', 'fallback test-model'))
    @patch('kinetiqo.web.app._chat_service')
    @patch('kinetiqo.web.app.get_db')
    def test_try_strava_agent_prompt_uses_current_prompt_without_caching(
        self, mock_get_db, mock_chat_service, mock_run_agent
    ):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        profile = {
            'athlete_id': 12345,
            'strava_agents_config': '{"enabled": true, "agents": []}',
        }
        mock_repo.get_profile.return_value = profile
        activity = {
            'activity_id': 987654,
            'name': 'Morning Ride',
            'sport': 'Ride',
            'start_date': '2026-10-30T08:00:00Z',
        }
        mock_repo.search_activities.return_value = ([activity], None, False)
        chat_service = MagicMock()
        chat_service.repository.resolve_athlete_id.return_value = 'admin'
        chat_service.repository.get_default_model.return_value = {
            'provider': 'gemini', 'model_id': 'gemini-3.1-flash-lite',
        }
        mock_chat_service.return_value = chat_service

        response = self.client.post('/api/profile/strava-agents/try', json={
            'activity_id': '987654',
            'prompt': 'Use the current unsaved instructions.',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'response': 'Strong tempo effort.',
            'status': 'fallback test-model',
        })
        mock_run_agent.assert_called_once_with(
            chat_service, '12345', activity, 'Use the current unsaved instructions.'
        )
        mock_repo.update_activity_ai_responses.assert_not_called()

    @patch('kinetiqo.chat.agent_runner.run_agent_prompt', return_value=('Subzero commute!', 'generated'))
    @patch('kinetiqo.web.app._chat_service')
    @patch('kinetiqo.web.app.get_db')
    def test_try_strava_agent_prompt_attaches_stored_weather_json(
        self, mock_get_db, mock_chat_service, mock_run_agent
    ):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.get_profile.return_value = {
            'athlete_id': 12345,
            'strava_agents_config': '{"enabled": true, "agents": []}',
        }
        activity = {
            'id': 42,
            'name': 'DBG - metro Florenc',
            'sport': 'Hike',
            'start_date': '2026-12-02T16:30:00Z',
            'average_temp': 21.0,
        }
        mock_repo.search_activities.return_value = ([activity], None, False)
        weather_payload = {'status': 'complete', 'samples': [{'temperature_c': -4.0}]}
        mock_repo.get_activity_weather.return_value = {'weather_json': weather_payload}
        chat_service = MagicMock()
        chat_service.repository.resolve_athlete_id.return_value = 'admin'
        chat_service.repository.get_default_model.return_value = {
            'provider': 'gemini', 'model_id': 'gemini-3.1-flash-lite',
        }
        mock_chat_service.return_value = chat_service

        response = self.client.post('/api/profile/strava-agents/try', json={
            'activity_id': '42',
            'prompt': 'Check weather.',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(activity['weather_json'], weather_payload)
        mock_run_agent.assert_called_once_with(chat_service, '12345', activity, 'Check weather.')
        mock_repo.update_activity_ai_responses.assert_not_called()

    @patch('kinetiqo.web.app._chat_service')
    @patch('kinetiqo.web.app.get_db')
    def test_try_strava_agent_prompt_requires_default_model(self, mock_get_db, mock_chat_service):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.get_profile.return_value = {
            'athlete_id': 12345,
            'strava_agents_config': '{"enabled": true, "agents": []}',
        }
        chat_service = MagicMock()
        chat_service.repository.resolve_athlete_id.return_value = 'admin'
        chat_service.repository.get_default_model.return_value = None
        mock_chat_service.return_value = chat_service

        response = self.client.post('/api/profile/strava-agents/try', json={
            'activity_id': '987654',
            'prompt': 'Summarize this activity.',
        })

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json()['field'], 'default_model')
        mock_repo.search_activities.assert_not_called()

    @patch('kinetiqo.web.app._chat_service')
    @patch('kinetiqo.web.app.get_db')
    def test_try_strava_agent_prompt_rejects_activity_outside_athlete_scope(
        self, mock_get_db, mock_chat_service
    ):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.get_profile.return_value = {
            'athlete_id': 12345,
            'strava_agents_config': '{"enabled": true, "agents": []}',
        }
        mock_repo.search_activities.return_value = ([], None, False)
        chat_service = MagicMock()
        chat_service.repository.resolve_athlete_id.return_value = 'admin'
        chat_service.repository.get_default_model.return_value = {
            'provider': 'gemini', 'model_id': 'gemini-3.1-flash-lite',
        }
        mock_chat_service.return_value = chat_service

        response = self.client.post('/api/profile/strava-agents/try', json={
            'activity_id': '987654',
            'prompt': 'Summarize this activity.',
        })

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()['field'], 'activity_id')
        mock_repo.update_activity_ai_responses.assert_not_called()

    @patch('kinetiqo.web.app.get_db')
    def test_delete_strava_agent_requires_confirmation_when_referenced(self, mock_get_db):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        profile = {
            "athlete_id": 1,
            "first_name": "Jaroslav",
            "last_name": "Lhotak",
            "weight": 70.0,
            "strava_agents_config": '{"enabled": true, "agents": [{"name": "indoor-bike", "prompt": "Analyze intervals"}]}',
            "update_strava_cycling_indoor": "{{agent-ai-indoor-bike}}",
        }
        mock_repo.get_profile.return_value = profile
        mock_repo.get_strava_agents.return_value = [{"name": "indoor-bike", "prompt": "Analyze intervals"}]

        resp = self.client.delete('/api/profile/strava-agents/indoor-bike', json={'confirm': False})

        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()['referenced_by'], ['update_strava_cycling_indoor'])
        mock_repo.delete_strava_agent.assert_not_called()

    @patch('kinetiqo.web.app.get_db')
    def test_delete_strava_agent_requires_confirmation_when_unreferenced(self, mock_get_db):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.get_profile.return_value = {
            "athlete_id": 1,
            "first_name": "Jaroslav",
            "last_name": "Lhotak",
            "weight": 70.0,
            "strava_agents_config": '{"enabled": true, "agents": [{"name": "road", "prompt": "Analyze ride"}]}',
        }

        response = self.client.delete('/api/profile/strava-agents/road', json={'confirm': False})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()['referenced_by'], [])

    @patch('kinetiqo.web.app.get_db')
    def test_rename_strava_agent_rewrites_referenced_template(self, mock_get_db):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        profile = {
            "athlete_id": 1,
            "first_name": "Jaroslav",
            "last_name": "Lhotak",
            "weight": 70.0,
            "strava_agents_config": '{"enabled": true, "agents": [{"name": "indoor-bike", "prompt": "Analyze intervals"}]}',
            "update_strava_cycling_indoor": "{{agent-ai-indoor-bike}}",
        }
        mock_repo.get_profile.return_value = profile
        mock_repo.get_strava_agents.return_value = [{"name": "indoor-bike", "prompt": "Analyze intervals"}]
        mock_repo.purge_strava_agent_ai_responses.return_value = 1

        resp = self.client.put('/api/profile/strava-agents/indoor-bike', json={
            'name': 'Trainer',
            'prompt': 'Focus on cadence.',
        })

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['agent']['name'], 'trainer')
        _, kwargs = mock_repo.upsert_profile.call_args
        self.assertEqual(kwargs['update_strava_cycling_indoor'], '{{agent-ai-trainer}}')
        self.assertIn('"name": "trainer"', kwargs['strava_agents_config'])

    @patch('kinetiqo.web.app.get_db')
    def test_get_activities_api_returns_ai_responses_field(self, mock_get_db):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.get_activities_web.return_value = [
            {
                'id': 5001,
                'name': 'Gravel Ride',
                'type': 'Ride',
                'start_date': '2026-06-10T14:30:00Z',
                'distance': 25000.0,
                'total_elevation_gain': 300.0,
                'moving_time': 3600,
                'average_speed': 6.94,
                'average_heartrate': 140,
                'average_watts': 180.0,
                'max_watts': 450.0,
                'weighted_average_watts': 190.0,
                'device_watts': 1,
                'calories': 600.0,
                'kilojoules': 650.0,
                'achievement_count': 1,
                'pr_count': 0,
                'suffer_score': 45,
                'average_temp': 20.0,
                'elev_high': 300.0,
                'elev_low': 100.0,
                'gear_id': 'g1',
                'has_heartrate': 1,
                'workout_type': 0,
                'ai_responses': {'agent-ai-road': 'Nice tempo effort'},
            }
        ]
        mock_repo.get_activities_totals.return_value = {
            'total_distance': 25000.0,
            'total_elevation': 300.0,
            'total_moving_time': 3600,
        }

        resp = self.client.get('/api/activities')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn('data', data)
        self.assertEqual(len(data['data']), 1)
        row = data['data'][0]
        self.assertIn('ai_responses', row)
        self.assertEqual(row['ai_responses'], {'agent-ai-road': 'Nice tempo effort'})

    @patch('kinetiqo.web.app._chat_user_id', return_value='12345')
    @patch('kinetiqo.web.app._chat_service')
    @patch('kinetiqo.web.app.get_db')
    def test_activities_page_hides_purge_ai_btn_when_ai_not_configured(self, mock_get_db, mock_chat_service, _mock_user):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.get_activities.return_value = []
        mock_repo.get_distinct_activity_types.return_value = ['Ride']

        mock_svc = MagicMock()
        mock_svc.configured_providers.return_value = []
        mock_svc.repository.get_default_model.return_value = None
        mock_chat_service.return_value = mock_svc

        resp = self.client.get('/activities')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertNotIn('id="purgeAiBtn"', html)

    @patch('kinetiqo.web.app._chat_user_id', return_value='12345')
    @patch('kinetiqo.web.app._chat_service')
    @patch('kinetiqo.web.app.get_db')
    def test_activities_page_shows_purge_ai_btn_when_ai_configured(self, mock_get_db, mock_chat_service, _mock_user):
        mock_repo = MagicMock()
        mock_get_db.return_value = mock_repo
        mock_repo.get_activities.return_value = []
        mock_repo.get_distinct_activity_types.return_value = ['Ride']

        mock_svc = MagicMock()
        mock_svc.configured_providers.return_value = ['gemini']
        mock_svc.repository.get_default_model.return_value = {'provider': 'gemini', 'model_id': 'gemini-3.1-flash-lite'}
        mock_chat_service.return_value = mock_svc

        resp = self.client.get('/activities')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('id="purgeAiBtn"', html)
        self.assertIn('bg-teal-600 hover:bg-teal-700', html)


class TestCliSyncWithAiAgent(unittest.TestCase):
    """Test suite ensuring sync works as expected when triggered via CLI."""

    @patch("kinetiqo.sync.create_repository")
    @patch("kinetiqo.sync.StravaClient")
    @patch("kinetiqo.chat.agent_runner.run_agent_prompt")
    def test_cli_sync_executes_ai_agent_and_updates_description(self, mock_run_agent, mock_strava_cls, mock_create_repo):
        from kinetiqo.sync import SyncService
        from kinetiqo.config import Config, UPDATE_STRAVA_AI_PREFIX

        mock_repo = MagicMock()
        mock_create_repo.return_value = mock_repo
        mock_repo.get_profile.return_value = {
            "athlete_id": "12345",
            "first_name": "Test",
            "last_name": "User",
            "weight": 70.0,
            "strava_agents_config": '{"enabled": true, "agents": [{"name": "road", "prompt": "Summarize run"}]}',
            "update_strava_cycling_outdoor": "{{agent-ai-road}}",
        }
        mock_repo.get_synced_activity_ids.return_value = set()
        mock_repo.get_synced_activity_ids_since.return_value = set()
        mock_repo.get_activities_totals.return_value = {"total_distance": 0, "total_elevation": 0, "total_moving_time": 0}
        mock_repo.get_activity_ai_responses.return_value = None
        mock_repo.get_strava_agents.return_value = [{"name": "road", "prompt": "Summarize run"}]

        mock_strava = MagicMock()
        mock_strava_cls.return_value = mock_strava
        activity = {
            "id": 88888,
            "name": "Morning Ride",
            "sport_type": "Ride",
            "start_date": "2026-10-25T08:00:00Z",
            "distance": 25000,
            "moving_time": 3600,
            "total_elevation_gain": 200,
        }
        mock_strava.get_activities.return_value = iter([[activity]])
        mock_strava.get_streams.return_value = {"time": {"data": [1, 2, 3]}}
        mock_strava.get_activity_detail.return_value = {"id": 88888, "description": "Existing strava text"}

        mock_run_agent.return_value = ("Crushed the morning ride!", "generated")

        config = Config()
        config.update_strava_cycling_outdoor = "{{agent-ai-road}}"
        config.database_type = "postgresql"

        service = SyncService(config)
        with patch.dict(os.environ, {"SECRET_KEY": "0123456789abcdef0123456789abcdef"}), \
             patch("kinetiqo.chat.repository.ChatRepository.resolve_athlete_id", return_value="12345"), \
             patch("kinetiqo.chat.repository.ChatRepository.get_provider_key", return_value="fake_key"), \
             patch("kinetiqo.chat.repository.ChatRepository.get_default_model", return_value={"provider": "gemini", "model_id": "gemini-3.1-flash-lite"}), \
             patch("kinetiqo.chat.repository.ChatRepository.list_configured_providers", return_value=["gemini"]):
            logs = list(service.sync(full_sync=False, trigger="cli", update_strava=True))

        mock_strava.update_activity_description.assert_called_once()
        call_args = mock_strava.update_activity_description.call_args[0]
        self.assertEqual(call_args[0], 88888)
        self.assertIn("Crushed the morning ride!", call_args[1])
        self.assertTrue(call_args[1].endswith(f"{UPDATE_STRAVA_AI_PREFIX} Crushed the morning ride!\n"))
        self.assertIn("Existing strava text", call_args[1])

        log_str = "".join(logs)
        self.assertIn("Morning Ride (Ride) | Strava description updated [agent-road: refreshed]", log_str)

    @patch("kinetiqo.sync.create_repository")
    @patch("kinetiqo.sync.StravaClient")
    def test_retrigger_preserves_other_cached_agents_and_previous_value_on_failure(self, _mock_strava, mock_create_repo):
        from kinetiqo.sync import SyncService
        from kinetiqo.config import Config
        from kinetiqo.strava_description import DescriptionContext

        config = Config()
        config.update_strava_cycling_outdoor = "{{agent-ai-road}}"
        repo = MagicMock()
        mock_create_repo.return_value = repo
        service = SyncService(config)

        mock_ai_handler = MagicMock(return_value=("", "service_error"))
        ctx = DescriptionContext(config=config, repo=repo, ai_handler=mock_ai_handler)

        activity = {
            "id": 5555,
            "sport_type": "Ride",
            "ai_responses": {
                "agent-ai-coach": "Preserved coach response",
                "agent-ai-road": "Old road response",
            },
        }

        failed = service._retrigger_ai_agents(ctx, activity, {"road"})

        self.assertEqual(failed, ["road (service_error)"])
        # Unrelated agent preserved
        self.assertEqual(activity["ai_responses"]["agent-ai-coach"], "Preserved coach response")
        # Target agent's old response preserved because fetch failed
        self.assertEqual(activity["ai_responses"]["agent-ai-road"], "Old road response")
        self.assertEqual(ctx.agent_statuses.get("agent-ai-road"), "error kept cached")
        repo.update_activity_ai_responses.assert_called_once_with(5555, activity["ai_responses"])

    @patch("kinetiqo.sync.create_repository")
    @patch("kinetiqo.sync.StravaClient")
    def test_cli_sync_with_retrigger_failure_emits_warning_and_normalized_tag(self, mock_strava_cls, mock_create_repo):
        from kinetiqo.sync import SyncService
        from kinetiqo.config import Config

        mock_repo = MagicMock()
        mock_create_repo.return_value = mock_repo
        mock_repo.get_profile.return_value = {
            "athlete_id": "12345",
            "strava_agents_config": '{"enabled": true, "agents": [{"name": "road", "prompt": "Summarize run"}]}',
            "update_strava_cycling_outdoor": "{{agent-ai-road}}",
        }
        mock_repo.get_synced_activity_ids.return_value = {"88888"}
        mock_repo.get_synced_activity_ids_since.return_value = {"88888"}
        mock_repo.get_activities_totals.return_value = {"total_distance": 0, "total_elevation": 0}
        mock_repo.get_activity_ai_responses.return_value = {"agent-ai-road": "Old road text"}

        mock_strava = MagicMock()
        mock_strava_cls.return_value = mock_strava
        activity = {
            "id": 88888,
            "name": "Evening Ride",
            "sport_type": "Ride",
            "start_date": "2026-10-25T18:00:00Z",
            "distance": 20000,
            "moving_time": 3000,
        }
        mock_strava.get_activities.return_value = iter([[activity]])
        mock_strava.get_activity_detail.return_value = {"id": 88888, "description": "Existing text"}

        config = Config()
        config.update_strava_cycling_outdoor = "{{agent-ai-road}}"
        config.database_type = "postgresql"

        service = SyncService(config)
        with patch.dict(os.environ, {"SECRET_KEY": "0123456789abcdef0123456789abcdef"}), \
             patch("kinetiqo.chat.repository.ChatRepository.resolve_athlete_id", return_value="12345"), \
             patch("kinetiqo.chat.repository.ChatRepository.get_provider_key", return_value="fake_key"), \
             patch("kinetiqo.chat.repository.ChatRepository.get_default_model", return_value={"provider": "gemini", "model_id": "gemini-3.1-flash-lite"}), \
             patch("kinetiqo.chat.repository.ChatRepository.list_configured_providers", return_value=["gemini"]), \
             patch("kinetiqo.chat.agent_runner.run_agent_prompt", return_value=("", "model_timeout")):
            logs = list(service.sync(full_sync=False, trigger="cli", update_strava=True, retrigger_ai_agents=True))

        log_str = "".join(logs)
        self.assertIn("Warning: AI Agent regeneration failed for activity 88888", log_str)
        self.assertIn("Previous cached response(s) were retained.", log_str)
        self.assertIn("Evening Ride (Ride) | Strava description updated [agent-road: error kept cached]", log_str)


if __name__ == '__main__':
    unittest.main()
