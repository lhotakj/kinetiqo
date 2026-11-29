"""Abstract provider adapter interface for multi-source synchronization."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Iterable

from kinetiqo.providers.models import (
    NormalizedActivity,
    ProviderActivity,
    ProviderCapabilities,
    UploadResult,
)


class ProviderAdapter(ABC):
    """Protocol implemented by each external fitness provider integration."""

    name: str
    capabilities: ProviderCapabilities

    @abstractmethod
    def list_activities(
        self,
        *,
        after_epoch: int | None = None,
        before_epoch: int | None = None,
        limit: int | None = None,
    ) -> list[ProviderActivity]:
        """List remote activities matching an optional epoch time window."""

    @abstractmethod
    def fetch_activity(
        self,
        external_id: str,
        *,
        summary_hint: ProviderActivity | None = None,
    ) -> NormalizedActivity:
        """Fetch full normalized metadata and stream samples for one activity."""

    def upload_activity(
        self,
        activity: dict,
        streams: list[dict] | dict | None,
    ) -> UploadResult:
        """Upload an activity payload to this remote provider if supported."""
        raise NotImplementedError(f"{self.name} does not support activity uploads.")

    def update_metadata(self, external_id: str, patch: dict) -> dict:
        """Update remote metadata fields if supported by the provider."""
        raise NotImplementedError(f"{self.name} does not support metadata updates.")

    def delete_activity(self, external_id: str) -> None:
        """Delete an activity on the remote provider if supported."""
        raise NotImplementedError(f"{self.name} does not support remote deletion.")

    def verify_connection(self) -> dict:
        """Verify provider credentials/connectivity and return account identity metadata."""
        return {"provider": self.name, "connected": True}

    def close(self) -> None:
        """Release any underlying HTTP/session resources."""
        return None
