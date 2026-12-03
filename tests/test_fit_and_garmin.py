"""Unit tests for FIT parser/resampler/encoder/validator, sport mapping, crypto, and Garmin/Strava adapters."""

from __future__ import annotations

import io
import os
import sys
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from kinetiqo.fit import (
    FitActivity,
    FitEvent,
    FitRecord,
    FitValidationError,
    encode_fit,
    parse_fit,
    resample_fit_1hz,
    validate_fit_bytes,
)
from kinetiqo.garmin import (
    GarminAdapter,
    GarminDuplicateError,
    GarminPersonalApiClient,
    GarminRateLimitError,
    GarminUnofficialClient,
    decrypt_garmin_secret,
    encrypt_garmin_secret,
    redact_secrets,
)
from kinetiqo.providers import (
    garmin_to_kinetiqo_sport,
    kinetiqo_to_garmin_connect_type,
    kinetiqo_to_garmin_fit_sport,
    normalize_garmin_cadence,
)
from kinetiqo.providers.strava_adapter import StravaReadOnlyAdapter


class TestFitRoundTripAndResampler(unittest.TestCase):
    """Test binary FIT encoding, validation, parsing, and pause-aware 1 Hz resampling."""

    def test_encode_validate_parse_full_activity_roundtrip(self):
        t0 = datetime(2026, 7, 15, 7, 30, 0, tzinfo=timezone.utc)
        activity = {
            "id": 42,
            "name": "Morning Loop",
            "sport_type": "Ride",
            "start_date": t0,
            "distance": 1000.0,
            "moving_time": 60,
            "elapsed_time": 60,
            "total_elevation_gain": 25.0,
            "calories": 120,
            "average_speed": 10.0,
            "max_speed": 14.0,
            "average_heartrate": 148,
            "max_heartrate": 172,
            "average_cadence": 88,
            "average_watts": 240,
            "max_watts": 520,
            "weighted_average_watts": 255,
        }
        streams = [
            {
                "ts": t0 + timedelta(seconds=i),
                "lat": 50.0 + i * 0.0001,
                "lng": 14.0 + i * 0.0001,
                "altitude": 250.0 + i * 0.5,
                "heartrate": 140 + i,
                "cadence": 86 + (i % 4),
                "speed": 9.5 + (i % 3),
                "distance": float(i * 10),
                "watts": 230.0 + i * 5.0,
                "temp": 21.0,
            }
            for i in range(5)
        ]

        fit_bytes = encode_fit(activity, streams, garmin_sport=2, garmin_sub_sport=7)
        validated = validate_fit_bytes(fit_bytes, require_records=True)

        self.assertEqual(validated.file_type, 4)
        self.assertEqual(validated.sport, 2)
        self.assertEqual(len(validated.records), 5)
        self.assertAlmostEqual(validated.total_distance, 1000.0, places=1)
        self.assertEqual(validated.avg_heartrate, 148)
        self.assertAlmostEqual(validated.avg_watts, 240.0, places=1)
        self.assertAlmostEqual(validated.records[0].lat, 50.0, places=4)
        self.assertEqual(validated.records[2].heartrate, 142)

        # Flipping one byte inside payload triggers CRC validation error
        corrupted = bytearray(fit_bytes)
        corrupted[25] ^= 0xFF
        with self.assertRaises(FitValidationError):
            validate_fit_bytes(bytes(corrupted))

    def test_encode_summary_only_without_fabricating_sensors(self):
        t0 = datetime(2026, 8, 1, 9, 0, 0, tzinfo=timezone.utc)
        activity = {
            "id": 99,
            "name": "Indoor Spin (No Streams)",
            "sport_type": "VirtualRide",
            "start_date": t0,
            "distance": 15000.0,
            "moving_time": 1800,
            "elapsed_time": 1800,
        }
        fit_bytes = encode_fit(activity, streams=None, garmin_sport=2, garmin_sub_sport=58)
        validated = validate_fit_bytes(fit_bytes, require_records=False)
        self.assertEqual(len(validated.records), 0)
        self.assertEqual(validated.sport, 2)
        self.assertEqual(validated.sub_sport, 58)
        self.assertAlmostEqual(validated.total_distance, 15000.0, places=1)

    def test_resampler_interpolates_inside_interval_and_preserves_pause_gap(self):
        t0 = datetime(2026, 6, 10, 8, 0, 0, tzinfo=timezone.utc)
        fa = FitActivity(
            file_type=4,
            sport=2,
            start_time=t0,
            events=[
                FitEvent(timestamp=t0, event=0, event_type=0),
                FitEvent(timestamp=t0 + timedelta(seconds=2), event=0, event_type=1),  # Pause 2..10
                FitEvent(timestamp=t0 + timedelta(seconds=10), event=0, event_type=0),
                FitEvent(timestamp=t0 + timedelta(seconds=12), event=0, event_type=4),
            ],
            records=[
                FitRecord(timestamp=t0, heartrate=120, watts=200.0),
                FitRecord(timestamp=t0 + timedelta(seconds=2), heartrate=140, watts=220.0),
                FitRecord(timestamp=t0 + timedelta(seconds=10), heartrate=110, watts=180.0),
                FitRecord(timestamp=t0 + timedelta(seconds=12), heartrate=130, watts=210.0),
            ],
        )

        rows = resample_fit_1hz(fa)
        secs = [int(r["ts"].timestamp() - t0.timestamp()) for r in rows]
        # Seconds 3..9 must NOT be synthesized across pause gap
        self.assertEqual(secs, [0, 1, 2, 10, 11, 12])
        self.assertEqual(rows[1]["heartrate"], 130)  # interpolated at t+1
        self.assertIsNone(rows[1]["lat"])           # absent channel never fabricated
        self.assertEqual(rows[4]["heartrate"], 120)  # interpolated inside second active interval


class TestSportMappingAndCrypto(unittest.TestCase):
    """Test sport mapping, cadence scaling, AES-256-GCM secrets, and redaction."""

    def test_sport_mapping_roundtrip_and_cadence_normalization(self):
        self.assertEqual(garmin_to_kinetiqo_sport(type_key="trail_running"), "TrailRun")
        self.assertEqual(garmin_to_kinetiqo_sport(fit_sport=2, fit_sub_sport=58), "VirtualRide")
        self.assertEqual(kinetiqo_to_garmin_fit_sport("GravelRide"), (2, 46))
        self.assertEqual(kinetiqo_to_garmin_connect_type("Run"), "running")

        self.assertEqual(normalize_garmin_cadence(178, "Run", from_connect_json=True), 89.0)
        self.assertEqual(normalize_garmin_cadence(92, "Ride", from_connect_json=True), 92.0)

    def test_encrypt_decrypt_aad_and_redaction(self):
        ct = encrypt_garmin_secret("my-top-secret-password", "master-key-1", profile_id=1, account_id=7)
        self.assertTrue(ct.startswith("v1:"))
        self.assertEqual(
            decrypt_garmin_secret(ct, "master-key-1", profile_id=1, account_id=7),
            "my-top-secret-password",
        )
        # Wrong AAD fails GCM tag verification
        with self.assertRaises(Exception):
            decrypt_garmin_secret(ct, "master-key-1", profile_id=2, account_id=7)

        redacted = redact_secrets(
            "Error Bearer abcdef12345 password=hunter2",
            extra_secrets=("hunter2",),
        )
        self.assertNotIn("abcdef12345", redacted)
        self.assertNotIn("hunter2", redacted)


class TestGarminAndStravaAdapters(unittest.TestCase):
    """Test Personal API, Unofficial Connect + MFA, zip-slip protection, 409 conflict, and Strava adapter."""

    def test_personal_api_token_refresh_and_rate_limit(self):
        sess = MagicMock()
        r_401 = MagicMock(status_code=401)
        r_tok = MagicMock(status_code=200)
        r_tok.json.return_value = {"access_token": "new-acc", "refresh_token": "new-ref"}
        r_ok = MagicMock(status_code=200)
        r_ok.json.return_value = [{"summaryId": "g-1", "activityType": "cycling", "startTimeInSeconds": 1700000000}]
        sess.request.side_effect = [r_401, r_ok]
        sess.post.return_value = r_tok

        client = GarminPersonalApiClient(
            access_token="old-acc",
            refresh_token="old-ref",
            client_id="cid",
            client_secret="csec",
            session=sess,
        )
        items = client.list_activities_since(after_epoch=1699990000)
        self.assertEqual(len(items), 1)
        self.assertEqual(client.access_token, "new-acc")

        sess.request.side_effect = [MagicMock(status_code=429)]
        with self.assertRaises(GarminRateLimitError):
            client.get_user_id()

    def test_unofficial_connect_login_mfa_zip_upload_409_and_metadata(self):
        sess = MagicMock()
        r_form = MagicMock(status_code=200, text='<input name="_csrf" value="c1" />', url="https://sso.garmin.com/sso/signin")
        r_mfa_page = MagicMock(status_code=200, text='<title>MFA</title><input name="_csrf" value="c2" />')
        r_mfa_ok = MagicMock(status_code=200, text='location="https://sso.garmin.com/sso/embed?ticket=ST-123"')
        r_pre = MagicMock(status_code=200, headers={"content-type": "text/plain"}, text="oauth_token=t1&oauth_token_secret=s1")
        r_ex = MagicMock(status_code=200)
        r_ex.json.return_value = {"access_token": "bearer2", "expires_in": 3600}
        r_prof = MagicMock(status_code=200)
        r_prof.json.return_value = {"profileId": "garmin-u1", "displayName": "Athlete One"}

        sess.get.side_effect = [r_form, r_pre]
        sess.post.side_effect = [r_mfa_page, r_mfa_ok, r_ex]
        sess.request.return_value = r_prof

        client = GarminUnofficialClient(session=sess)
        chal = client.login("user@example.com", "pw123")
        self.assertFalse(chal.authenticated)
        self.assertTrue(chal.requires_mfa)

        done = client.submit_mfa("654321", chal.mfa_state)
        self.assertTrue(done.authenticated)
        self.assertEqual(done.user_id, "garmin-u1")

        # ZIP FIT download ignores traversal entry and unpacks safe .fit
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../../evil.fit", b"bad")
            zf.writestr("12345.fit", b"GOODFIT")
        sess.request.return_value = MagicMock(status_code=200, content=buf.getvalue())
        fit_out = client.download_fit("12345")
        self.assertEqual(fit_out, b"GOODFIT")

        # Upload HTTP 409 raises GarminDuplicateError with existing_garmin_id
        sample_fit = encode_fit({"id": 7, "sport_type": "Run", "start_date": datetime(2026, 5, 1, tzinfo=timezone.utc)})
        r_409 = MagicMock(status_code=409)
        r_409.json.return_value = {"detailedImportResult": {"failures": [{"messages": [{"content": "987654"}]}]}}
        sess.request.return_value = r_409
        with self.assertRaises(GarminDuplicateError) as ctx:
            client.upload_fit(sample_fit)
        self.assertEqual(ctx.exception.existing_garmin_id, "987654")

    def test_unofficial_connect_mfa_handoff_preserves_cookies_and_oauth1_signing(self):
        from unittest.mock import patch
        import requests
        from kinetiqo.garmin.crypto import redact_secrets
        from kinetiqo.garmin.unofficial_connect import _build_oauth1_header

        # redact_secrets keeps English prose readable while hiding explicit/keyed secrets
        self.assertEqual(
            redact_secrets("Invalid Garmin Connect MFA code.", ("841889",)),
            "Invalid Garmin Connect MFA code.",
        )
        self.assertEqual(
            redact_secrets("mfa_code=841889 password=secret", ("841889", "secret")),
            "mfa_code=[REDACTED] password=[REDACTED]",
        )

        # RFC 5849 OAuth1 header builds valid HMAC-SHA1 Authorization header
        hdr = _build_oauth1_header(
            "POST",
            "https://connectapi.garmin.com/oauth-service/oauth/exchange/user/2.0",
            "ck",
            "cs",
            oauth_token="tok1",
            oauth_token_secret="sec1",
            extra_params={"mfa_token": "mfa_tok"},
        )
        self.assertTrue(hdr.startswith("OAuth "))
        self.assertIn('oauth_consumer_key="ck"', hdr)
        self.assertIn('oauth_token="tok1"', hdr)
        self.assertIn('oauth_signature_method="HMAC-SHA1"', hdr)

        # Client1 logs in and receives session cookies + MFA challenge; Client2 resumes with mfa_state
        s1 = requests.Session()
        s1.cookies.set("GARMIN-SSO-CUST-GUID", "cookie-abc", domain=".garmin.com", path="/")
        r_form = MagicMock(status_code=200, text='<input name="_csrf" value="c1" />', url="https://sso.garmin.com/sso/signin")
        r_mfa_page = MagicMock(status_code=200, text='<title>MFA</title><input name="_csrf" value="c2" />', url="https://sso.garmin.com/sso/verifyMFA/loginEnterMfaCode")
        with patch.object(s1, "get", return_value=r_form), patch.object(s1, "post", return_value=r_mfa_page):
            c1 = GarminUnofficialClient(session=s1)
            chal = c1.login("user@example.com", "pw123")
        self.assertTrue(chal.requires_mfa)
        self.assertEqual(len(chal.mfa_state["cookies"]), 1)
        self.assertEqual(chal.mfa_state["cookies"][0]["value"], "cookie-abc")

        s2 = requests.Session()
        r_mfa_ok = MagicMock(status_code=200, text='location="https://sso.garmin.com/sso/embed?ticket=ST-999"', url="https://sso.garmin.com/sso/verifyMFA/loginEnterMfaCode")
        r_pre = MagicMock(status_code=200, headers={"content-type": "text/plain"}, text="oauth_token=t1&oauth_token_secret=s1")
        r_ex = MagicMock(status_code=200)
        r_ex.json.return_value = {"access_token": "bearer2", "expires_in": 3600}
        r_prof = MagicMock(status_code=200)
        r_prof.json.return_value = {"profileId": "garmin-u1", "displayName": "Athlete One"}
        with (
            patch.object(s2, "post", side_effect=[r_mfa_ok, r_ex]),
            patch.object(s2, "get", return_value=r_pre),
            patch.object(s2, "request", return_value=r_prof),
        ):
            c2 = GarminUnofficialClient(session=s2)
            done = c2.submit_mfa("654321", chal.mfa_state)
        self.assertTrue(done.authenticated)
        self.assertEqual(s2.cookies.get("GARMIN-SSO-CUST-GUID"), "cookie-abc")

    def test_strava_read_only_adapter_never_writes(self):
        fake_strava = MagicMock()
        fake_strava.get_activities.return_value = [
            {
                "id": 555,
                "name": "Strava Ride",
                "sport_type": "Ride",
                "start_date": "2026-06-01T08:00:00Z",
                "distance": 42000.0,
                "moving_time": 3600,
                "elapsed_time": 3700,
            }
        ]
        fake_strava.get_activity.return_value = {
            "id": 555,
            "name": "Strava Ride",
            "sport_type": "Ride",
            "start_date": "2026-06-01T08:00:00Z",
            "description": "Tempo intervals",
            "calories": 900.0,
        }
        fake_strava.get_activity_streams.return_value = {"time": {"data": [0, 1]}}

        adapter = StravaReadOnlyAdapter(fake_strava)
        items = adapter.list_activities()
        self.assertEqual(len(items), 1)
        norm = adapter.fetch_activity("555", summary_hint=items[0])
        self.assertEqual(norm.summary.description, "Tempo intervals")
        with self.assertRaises(NotImplementedError):
            adapter.upload_activity({}, None)

    def test_garmin_adapter_disables_personal_api_after_401_with_connect_fallback(self):
        from kinetiqo.garmin.personal_api import GarminAuthError

        personal = MagicMock()
        personal.list_activities_since.side_effect = GarminAuthError("Garmin Personal API unauthorized (401).")
        unofficial = MagicMock()
        unofficial.list_activities.return_value = [
            {
                "activityId": 9001,
                "activityTypeDTO": {"typeKey": "cycling"},
                "startTimeGMT": "2026-11-29 10:00:00",
                "activityName": "Connect Ride",
                "distance": 12000.0,
                "duration": 1800,
            }
        ]
        unofficial.get_activity_summary.return_value = {"activityId": 9001, "description": "OK"}
        unofficial.download_fit.return_value = None

        adapter = GarminAdapter(personal_client=personal, unofficial_client=unofficial)
        items = adapter.list_activities(after_epoch=1700000000)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].external_id, "9001")
        # Personal API circuit breaker tripped on list 401 so fetch_activity does not repeat 401 calls
        self.assertIsNone(adapter.personal_client)
        norm = adapter.fetch_activity("9001", summary_hint=items[0])
        self.assertEqual(norm.summary.description, "OK")
        personal.get_activity_detail.assert_not_called()
        personal.download_fit.assert_not_called()

    def test_unofficial_upload_fit_surfaces_http_and_import_failure_details(self):
        from kinetiqo.garmin.personal_api import GarminApiError

        t0 = datetime(2026, 7, 15, 7, 30, 0, tzinfo=timezone.utc)
        fit_bytes = encode_fit(
            {"id": 99, "name": "Spin", "sport": "VirtualRide", "start_date": t0, "distance": 5000.0, "moving_time": 600, "elapsed_time": 600},
            streams=None,
            garmin_sport=2,
            garmin_sub_sport=58,
        )

        # 1. HTTP 400 with detailedImportResult.failures includes exact message and status_code
        sess = MagicMock()
        r_400 = MagicMock(status_code=400, text='{"detailedImportResult":{"failures":[{"messages":[{"content":"Invalid FIT field"}]}]}}')
        r_400.json.return_value = {"detailedImportResult": {"failures": [{"messages": [{"content": "Invalid FIT field"}]}]}}
        sess.request.return_value = r_400
        client = GarminUnofficialClient(tokens={"oauth2_token": {"access_token": "tok"}}, session=sess)
        with self.assertRaises(GarminApiError) as ctx_400:
            client.upload_fit(fit_bytes, filename="test.fit")
        self.assertEqual(ctx_400.exception.status_code, 400)
        self.assertIn("Invalid FIT field", str(ctx_400.exception))

        # 2. HTTP 202 with failures and empty successes surfaces rejection message
        r_202 = MagicMock(status_code=202, text="")
        r_202.json.return_value = {
            "detailedImportResult": {
                "successes": [],
                "failures": [{"messages": [{"content": "Corrupt activity timestamp"}]}],
            }
        }
        sess.request.return_value = r_202
        with self.assertRaises(GarminApiError) as ctx_202:
            client.upload_fit(fit_bytes, filename="test.fit")
        self.assertEqual(ctx_202.exception.status_code, 202)
        self.assertIn("Corrupt activity timestamp", str(ctx_202.exception))

    def test_unofficial_upload_fit_409_ignores_message_text_and_prefers_internal_id(self):
        t0 = datetime(2026, 7, 15, 7, 30, 0, tzinfo=timezone.utc)
        fit_bytes = encode_fit(
            {"id": 99, "name": "Spin", "sport": "VirtualRide", "start_date": t0, "distance": 5000.0, "moving_time": 600, "elapsed_time": 600},
            streams=None,
            garmin_sport=2,
            garmin_sub_sport=58,
        )

        # 1. internalId present alongside "Duplicate Activity." message text -> picks numeric internalId
        sess = MagicMock()
        r_409_id = MagicMock(status_code=409, text="")
        r_409_id.json.return_value = {
            "detailedImportResult": {
                "failures": [{
                    "internalId": 123456789,
                    "messages": [{"code": 202, "content": "Duplicate Activity."}],
                }]
            }
        }
        sess.request.return_value = r_409_id
        client = GarminUnofficialClient(tokens={"oauth2_token": {"access_token": "tok"}}, session=sess)
        with self.assertRaises(GarminDuplicateError) as ctx_with_id:
            client.upload_fit(fit_bytes, filename="test.fit")
        self.assertEqual(ctx_with_id.exception.existing_garmin_id, "123456789")

        # 2. Only text "Duplicate Activity." (no numeric internalId) -> existing_garmin_id stays None
        r_409_text_only = MagicMock(status_code=409, text="")
        r_409_text_only.json.return_value = {
            "detailedImportResult": {
                "failures": [{
                    "messages": [{"code": 202, "content": "Duplicate Activity."}],
                }]
            }
        }
        sess.request.return_value = r_409_text_only
        with self.assertRaises(GarminDuplicateError) as ctx_text_only:
            client.upload_fit(fit_bytes, filename="test.fit")
        self.assertIsNone(ctx_text_only.exception.existing_garmin_id)

    def test_unofficial_upload_fit_polls_upload_id_when_async_202(self):
        from unittest.mock import patch

        t0 = datetime(2026, 12, 1, 10, 35, 0, tzinfo=timezone.utc)
        fit_bytes = encode_fit(
            {"id": 3962, "name": "DBG - metro", "sport": "Hike", "start_date": t0, "distance": 1090.0, "moving_time": 900, "elapsed_time": 900},
            streams=None,
            garmin_sport=17,
            garmin_sub_sport=0,
        )

        sess = MagicMock()
        r_post_202 = MagicMock(status_code=202, content=b"{}")
        r_post_202.json.return_value = {"detailedImportResult": {"uploadId": 555001, "successes": []}}
        r_poll_ok = MagicMock(status_code=200, content=b"{}")
        r_poll_ok.json.return_value = {"detailedImportResult": {"successes": [{"internalId": 25258714671}]}}
        sess.request.side_effect = [r_post_202, r_poll_ok]

        client = GarminUnofficialClient(tokens={"oauth2_token": {"access_token": "tok"}}, session=sess)
        with patch("kinetiqo.garmin.unofficial_connect.time.sleep", return_value=None):
            ext_id = client.upload_fit(fit_bytes, filename="act.fit")
        self.assertEqual(ext_id, "25258714671")

        # GarminAdapter.find_existing_activities delegates to list_activities
        unofficial = MagicMock()
        unofficial.list_activities.return_value = []
        adapter = GarminAdapter(unofficial_client=unofficial)
        self.assertEqual(adapter.find_existing_activities(after_epoch=1700000000), [])
        unofficial.list_activities.assert_called_once()

    def test_update_activity_metadata_includes_activity_id_and_clamps_notes_to_2000_chars(self):
        sess = MagicMock()
        resp = MagicMock(status_code=200, content=b'{"updated":true}')
        resp.json.return_value = {"updated": True}
        sess.request.return_value = resp

        client = GarminUnofficialClient(tokens={"oauth2_token": {"access_token": "tok"}}, session=sess)
        long_note = "N" * 2500
        client.update_activity_metadata("25258714671", {"name": "Short LIDL shopping", "description": long_note})

        call_kw = sess.request.call_args[1]
        sent_body = call_kw["json"]
        self.assertEqual(sent_body["activityId"], 25258714671)
        self.assertEqual(sent_body["activityName"], "Short LIDL shopping")
        self.assertEqual(len(sent_body["description"]), 2000)

        # Adapter reads nested metadataDTO.description when top-level description is absent
        adapter = GarminAdapter(unofficial_client=MagicMock())
        pa = adapter._from_connect_json({
            "activityId": 25258714671,
            "activityName": "Short LIDL shopping",
            "activityTypeDTO": {"typeKey": "hiking"},
            "startTimeGMT": "2026-11-28 11:44:00",
            "metadataDTO": {"description": "Existing Garmin Note"},
        })
        self.assertEqual(pa.description, "Existing Garmin Note")

    def test_garmin_connect_edited_sport_not_overwritten_by_original_fit_sport(self):
        t0 = datetime(2026, 12, 3, 18, 0, 0, tzinfo=timezone.utc)
        # Original FIT recorded on device as outdoor Ride (sport=2, sub_sport=7 -> road_biking -> Ride)
        fit_bytes = encode_fit(
            {
                "id": 77,
                "name": "VO2max #garmin",
                "sport": "Ride",
                "start_date": t0,
                "distance": 32150.0,
                "moving_time": 2631,
                "elapsed_time": 2631,
            },
            streams=None,
            garmin_sport=2,
            garmin_sub_sport=7,
        )

        # 1. User changed type in Garmin Connect to indoor_cycling -> VirtualRide must be preserved
        unofficial = MagicMock()
        unofficial.list_activities.return_value = [
            {
                "activityId": 99001,
                "activityTypeDTO": {"typeKey": "indoor_cycling"},
                "startTimeGMT": "2026-12-03 18:00:00",
                "activityName": "VO2max #garmin",
                "distance": 32150.0,
                "duration": 2631,
            }
        ]
        unofficial.get_activity_summary.return_value = {
            "activityId": 99001,
            "activityTypeDTO": {"typeKey": "indoor_cycling"},
            "description": "Trainer intervals",
        }
        unofficial.download_fit.return_value = fit_bytes

        adapter = GarminAdapter(unofficial_client=unofficial)
        items = adapter.list_activities()
        self.assertEqual(items[0].sport, "VirtualRide")
        norm = adapter.fetch_activity("99001", summary_hint=items[0])
        self.assertEqual(norm.summary.sport, "VirtualRide")

        # 2. When Garmin Connect JSON omits activity type entirely, fall back to FIT sport
        unofficial.list_activities.return_value = [
            {
                "activityId": 99002,
                "startTimeGMT": "2026-12-03 18:00:00",
                "activityName": "Untyped Connect Activity",
            }
        ]
        unofficial.get_activity_summary.return_value = {"activityId": 99002}
        items2 = adapter.list_activities()
        self.assertFalse(items2[0].extra.get("has_explicit_sport"))
        norm2 = adapter.fetch_activity("99002", summary_hint=items2[0])
        self.assertEqual(norm2.summary.sport, "Ride")

        # 3. String activityType (Personal API shape) is handled cleanly
        pa_str = adapter._from_connect_json({
            "summaryId": "g-str-1",
            "activityType": "indoor_cycling",
            "startTimeInSeconds": 1700000000,
        })
        self.assertEqual(pa_str.sport, "VirtualRide")
        self.assertTrue(pa_str.extra.get("has_explicit_sport"))


if __name__ == "__main__":
    unittest.main()
