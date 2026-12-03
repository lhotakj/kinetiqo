import unittest
from unittest.mock import patch, MagicMock
from click.testing import CliRunner

from kinetiqo.cli import cli
from kinetiqo.strava import StravaFetchError

# --- Mock Data ---
MOCK_ACTIVITIES_PAGE_1 = [
    {"id": 1001, "name": "Recent Ride", "sport_type": "Ride", "start_date": "2024-03-10T08:00:00Z", "athlete": {"id": 123}},
    {"id": 1002, "name": "Recent Run", "sport_type": "Run", "start_date": "2024-03-11T12:00:00Z", "athlete": {"id": 123}},
]
MOCK_ACTIVITIES_OLD = [
    {"id": 901, "name": "Very Old Ride", "sport_type": "Ride", "start_date": "2023-01-01T10:00:00Z", "athlete": {"id": 123}},
]
MOCK_STREAMS = {"time": {"data": [1, 2, 3]}, "watts": {"data": [100, 110, 120]}}
DB_TYPES = ['postgresql', 'mysql', 'firebird']

class TestSyncMatrix(unittest.TestCase):
    """A matrix of unit tests for sync logic against mocked databases."""

    def setUp(self):
        self.runner = CliRunner()
        self.validate_patcher = patch('kinetiqo.cli.validate_config')
        self.validate_patcher.start()
        self.env_patcher = patch.dict('os.environ', {
            'STRAVA_CLIENT_ID': '12345',
            'STRAVA_CLIENT_SECRET': 'secret',
            'STRAVA_REFRESH_TOKEN': 'token',
        })
        self.env_patcher.start()

    def tearDown(self):
        self.env_patcher.stop()
        self.validate_patcher.stop()

    @patch('kinetiqo.sync.StravaClient')
    @patch('kinetiqo.cli.create_repository')
    @patch('kinetiqo.sync.create_repository')
    def test_full_sync_adds_new_activities(self, mock_sync_repo, mock_cli_repo, mock_strava_client):
        """Full sync should add all activities to an empty database."""
        for db_type in DB_TYPES:
            with self.subTest(db_type=db_type):
                # Arrange
                mock_repo = MagicMock()
                mock_repo.get_synced_activity_ids.return_value = set()
                mock_cli_repo.return_value = mock_sync_repo.return_value = mock_repo

                mock_strava_instance = mock_strava_client.return_value
                mock_strava_instance.get_activities.return_value = iter([MOCK_ACTIVITIES_PAGE_1])
                mock_strava_instance.get_streams.return_value = MOCK_STREAMS

                # Act
                result = self.runner.invoke(cli, ['--database', db_type, 'sync', '--full-sync'], catch_exceptions=False)

                # Assert
                self.assertEqual(result.exit_code, 0)
                self.assertEqual(mock_repo.write_activity.call_count, 2)
                mock_repo.delete_activities.assert_not_called()
                mock_repo.update_statistics.assert_called_once()

    @patch('kinetiqo.sync.StravaClient')
    @patch('kinetiqo.cli.create_repository')
    @patch('kinetiqo.sync.create_repository')
    def test_full_sync_removes_deleted_activities(self, mock_sync_repo, mock_cli_repo, mock_strava_client):
        """Full sync should delete activities from DB that are not on Strava."""
        for db_type in DB_TYPES:
            with self.subTest(db_type=db_type):
                # Arrange
                mock_repo = MagicMock()
                mock_repo.get_synced_activity_ids.return_value = {'1001', '9999'}  # DB has a stale activity
                mock_cli_repo.return_value = mock_sync_repo.return_value = mock_repo

                mock_strava_instance = mock_strava_client.return_value
                mock_strava_instance.get_activities.return_value = iter([MOCK_ACTIVITIES_PAGE_1]) # Strava only has 1001 and 1002
                mock_strava_instance.get_streams.return_value = MOCK_STREAMS

                # Act
                result = self.runner.invoke(cli, ['--database', db_type, 'sync', '--full-sync'], catch_exceptions=False)

                # Assert
                self.assertEqual(result.exit_code, 0)
                # 1 existing (1001 metadata update) + 1 new (1002 full sync) = 2 writes
                self.assertEqual(mock_repo.write_activity.call_count, 2)
                # Only 1 new activity fetches streams
                self.assertEqual(mock_strava_instance.get_streams.call_count, 1)
                mock_repo.delete_activities.assert_called_once_with(['9999'])

    @patch('kinetiqo.sync.StravaClient')
    @patch('kinetiqo.cli.create_repository')
    @patch('kinetiqo.sync.create_repository')
    def test_fast_sync_deletes_stale_activities_in_scope(self, mock_sync_repo, mock_cli_repo, mock_strava_client):
        """Fast sync should delete activities that are in the fetched time window but missing from Strava."""
        for db_type in DB_TYPES:
            with self.subTest(db_type=db_type):
                # Arrange
                mock_repo = MagicMock()
                mock_repo.get_synced_activity_ids.return_value = {'1001', '9999'}
                mock_repo.get_latest_activity_time.return_value = 1700000000 # A time before our mock activities
                # 9999 falls inside the scoped window — it should be deleted
                mock_repo.get_synced_activity_ids_since.return_value = {'1001', '9999'}
                mock_cli_repo.return_value = mock_sync_repo.return_value = mock_repo

                mock_strava_instance = mock_strava_client.return_value
                mock_strava_instance.get_activities.return_value = iter([MOCK_ACTIVITIES_PAGE_1])
                mock_strava_instance.get_streams.return_value = MOCK_STREAMS

                # Act
                result = self.runner.invoke(cli, ['--database', db_type, 'sync', '--fast-sync'], catch_exceptions=False)

                # Assert
                self.assertEqual(result.exit_code, 0)
                self.assertEqual(mock_repo.write_activity.call_count, 2)
                mock_repo.delete_activities.assert_called_once_with(['9999'])
                mock_repo.update_statistics.assert_not_called()

    @patch('kinetiqo.sync.StravaClient')
    @patch('kinetiqo.cli.create_repository')
    @patch('kinetiqo.sync.create_repository')
    def test_full_sync_with_period_limit_does_not_delete_outside_scope(self, mock_sync_repo, mock_cli_repo, mock_strava_client):
        """Full sync with a --period limit should NOT delete activities outside that period."""
        for db_type in DB_TYPES:
            with self.subTest(db_type=db_type):
                # Arrange
                mock_repo = MagicMock()
                mock_repo.get_synced_activity_ids.return_value = {'901'} # A very old activity
                # 901 is outside the scoped window — get_synced_activity_ids_since returns empty
                mock_repo.get_synced_activity_ids_since.return_value = set()
                mock_cli_repo.return_value = mock_sync_repo.return_value = mock_repo

                mock_strava_instance = mock_strava_client.return_value
                # Strava client will return recent activities + the old one
                mock_strava_instance.get_activities.return_value = iter([MOCK_ACTIVITIES_PAGE_1 + MOCK_ACTIVITIES_OLD])
                mock_strava_instance.get_streams.return_value = MOCK_STREAMS

                # Act: Run a full sync limited to the last 7 days
                result = self.runner.invoke(cli, ['--database', db_type, 'sync', '--full-sync', '--period', '7d'], catch_exceptions=False)

                # Assert
                self.assertEqual(result.exit_code, 0)
                # 1 existing (901 metadata update) + 2 new (1001, 1002 full sync) = 3 writes
                self.assertEqual(mock_repo.write_activity.call_count, 3)
                mock_repo.delete_activities.assert_not_called() # Should not delete the old activity 901

    @patch('kinetiqo.sync.StravaClient')
    @patch('kinetiqo.cli.create_repository')
    @patch('kinetiqo.sync.create_repository')
    def test_sync_skips_deletion_when_strava_fetch_fails(self, mock_sync_repo, mock_cli_repo, mock_strava_client):
        """If Strava is unreachable / returns 401, sync must NOT delete any local
        activities — the fetched (empty/partial) list must never be treated as the
        authoritative current state on Strava.
        """
        def _failing_get_activities(*args, **kwargs):
            yield "Warning: Strava API request failed (attempt 1): 401 Client Error: Unauthorized"
            yield "Error: Failed to fetch activities from Strava after 3 attempts: 401 Client Error: Unauthorized"
            raise StravaFetchError("401 Client Error: Unauthorized")

        for db_type in DB_TYPES:
            with self.subTest(db_type=db_type):
                # Arrange: DB has activities that would look "stale" if the (failed)
                # fetch's empty result were trusted.
                mock_repo = MagicMock()
                mock_repo.get_synced_activity_ids.return_value = {'1001', '1002'}
                mock_cli_repo.return_value = mock_sync_repo.return_value = mock_repo

                mock_strava_instance = mock_strava_client.return_value
                mock_strava_instance.get_activities.side_effect = _failing_get_activities

                # Act
                result = self.runner.invoke(cli, ['--database', db_type, 'sync', '--full-sync'], catch_exceptions=False)

                # Assert
                self.assertEqual(result.exit_code, 0)
                mock_repo.delete_activities.assert_not_called()
                mock_repo.write_activity.assert_not_called()

    @patch('kinetiqo.sync.StravaClient')
    @patch('kinetiqo.cli.create_repository')
    @patch('kinetiqo.sync.create_repository')
    def test_sync_with_no_new_activities(self, mock_sync_repo, mock_cli_repo, mock_strava_client):
        """Sync should do nothing if no new activities are found."""
        for db_type in DB_TYPES:
            with self.subTest(db_type=db_type):
                # Arrange
                mock_repo = MagicMock()
                mock_repo.get_synced_activity_ids.return_value = {'1001', '1002'} # DB is up to date
                mock_cli_repo.return_value = mock_sync_repo.return_value = mock_repo

                mock_strava_instance = mock_strava_client.return_value
                mock_strava_instance.get_activities.return_value = iter([MOCK_ACTIVITIES_PAGE_1])
                mock_strava_instance.get_streams.return_value = MOCK_STREAMS

                # Act
                result = self.runner.invoke(cli, ['--database', db_type, 'sync', '--full-sync'], catch_exceptions=False)

                # Assert
                self.assertEqual(result.exit_code, 0)
                # Both activities are existing — metadata updated, no streams fetched
                self.assertEqual(mock_repo.write_activity.call_count, 2)
                mock_strava_instance.get_streams.assert_not_called()
                mock_repo.delete_activities.assert_not_called()

    @patch('kinetiqo.sync.save_verified_koms')
    @patch('kinetiqo.sync.StravaClient')
    @patch('kinetiqo.cli.create_repository')
    @patch('kinetiqo.sync.create_repository')
    def test_sync_fetches_and_persists_athlete_koms(self, mock_sync_repo, mock_cli_repo, mock_strava_client, mock_save_koms):
        """Sync should fetch athlete KOMs in Phase 3 and persist them grouped by activity."""
        mock_repo = MagicMock()
        mock_repo.get_synced_activity_ids.return_value = set()
        mock_cli_repo.return_value = mock_sync_repo.return_value = mock_repo

        mock_strava_instance = mock_strava_client.return_value
        mock_strava_instance.get_activities.return_value = iter([[]])
        mock_strava_instance.get_athlete.return_value = {"id": 98765}
        mock_strava_instance.get_athlete_koms.return_value = [
            {"id": 1, "activity": {"id": 1001}},
            {"id": 2, "activity": {"id": 1001}},
            {"id": 3, "activity": {"id": 1002}},
        ]

        result = self.runner.invoke(cli, ['sync', '--full-sync'], catch_exceptions=False)

        self.assertEqual(result.exit_code, 0)
        mock_strava_instance.get_athlete_koms.assert_called_once_with(98765)
        mock_save_koms.assert_called_once_with({"1001": 2, "1002": 1})

    @patch('kinetiqo.sync.StravaClient')
    @patch('kinetiqo.cli.create_repository')
    @patch('kinetiqo.sync.create_repository')
    def test_fast_sync_uses_strava_id_map_without_deleting_unchanged_activities(
        self, mock_sync_repo, mock_cli_repo, mock_strava_client
    ):
        """Fast sync compares Strava external IDs cleanly and never deletes/redownloads unchanged rows."""
        mock_repo = MagicMock()
        # Simulate external Strava IDs mapped to internal DB PKs (e.g. 3933, 3934)
        mock_repo.get_synced_strava_id_map.return_value = {'1001': '3933', '1002': '3934'}
        mock_repo.get_latest_activity_time.return_value = 1795880537
        mock_repo.get_profile.return_value = {'id': 1}
        mock_cli_repo.return_value = mock_sync_repo.return_value = mock_repo

        mock_strava_instance = mock_strava_client.return_value
        mock_strava_instance.get_activities.return_value = iter([MOCK_ACTIVITIES_PAGE_1])
        mock_strava_instance.get_streams.return_value = MOCK_STREAMS

        with self.assertLogs('kinetiqo', level='INFO') as cm:
            result = self.runner.invoke(cli, ['sync', '--fast-sync'], catch_exceptions=False)

        self.assertEqual(result.exit_code, 0)
        joined = '\n'.join(cm.output)
        self.assertIn('Identified 0 new and 2 existing activities.', joined)
        self.assertIn('No stale activities to delete.', joined)
        mock_strava_instance.get_streams.assert_not_called()
        mock_repo.delete_activities.assert_not_called()

        # When '1002' is genuinely removed on Strava, deletion uses internal DB PK '3934'
        mock_repo.reset_mock()
        mock_strava_instance.get_activities.return_value = iter([[MOCK_ACTIVITIES_PAGE_1[0]]])
        result2 = self.runner.invoke(cli, ['sync', '--fast-sync'], catch_exceptions=False)
        self.assertEqual(result2.exit_code, 0)
        mock_repo.delete_activities.assert_called_once_with(['3934'])

    @patch('kinetiqo.sync.StravaClient')
    @patch('kinetiqo.cli.create_repository')
    @patch('kinetiqo.sync.create_repository')
    def test_sync_skips_strava_when_disabled_in_sync_settings(
        self, mock_sync_repo, mock_cli_repo, mock_strava_client
    ):
        """When providers.strava.enabled is False, Strava fetch and stale cleanup are skipped."""
        from kinetiqo.sync_settings import default_sync_settings

        settings = default_sync_settings(strava_enabled=False)
        mock_repo = MagicMock()
        mock_repo.get_profile.return_value = {'id': 1}
        mock_repo.get_sync_settings.return_value = settings
        mock_repo.get_synced_strava_id_map.return_value = {'1001': '3933'}
        mock_cli_repo.return_value = mock_sync_repo.return_value = mock_repo

        with self.assertLogs('kinetiqo', level='INFO') as cm:
            result = self.runner.invoke(cli, ['sync', '--fast-sync'], catch_exceptions=False)

        self.assertEqual(result.exit_code, 0)
        self.assertIn('Strava -> Kinetiqo synchronization is disabled in Sync Options', '\n'.join(cm.output))
        mock_strava_client.return_value.get_activities.assert_not_called()
        mock_repo.delete_activities.assert_not_called()

