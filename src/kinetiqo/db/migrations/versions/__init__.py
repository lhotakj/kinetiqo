"""Ordered immutable schema migrations for Kinetiqo."""

from kinetiqo.db.migrations.versions import (
    v001_profile_identity,
    v002_activity_internal_id,
    v003_provider_account_associations,
    v004_sync_settings,
)

ALL_MIGRATIONS = (
    v001_profile_identity,
    v002_activity_internal_id,
    v003_provider_account_associations,
    v004_sync_settings,
)

__all__ = ["ALL_MIGRATIONS"]
