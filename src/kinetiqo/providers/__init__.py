"""Provider abstraction models, sport mapping, and adapters."""

from kinetiqo.providers.base import ProviderAdapter
from kinetiqo.providers.models import (
    NormalizedActivity,
    ProviderActivity,
    ProviderCapabilities,
    UploadResult,
)
from kinetiqo.providers.sport_mapping import (
    garmin_to_kinetiqo_sport,
    kinetiqo_to_garmin_connect_type,
    kinetiqo_to_garmin_fit_sport,
    normalize_garmin_cadence,
)

__all__ = [
    "NormalizedActivity",
    "ProviderActivity",
    "ProviderAdapter",
    "ProviderCapabilities",
    "UploadResult",
    "garmin_to_kinetiqo_sport",
    "kinetiqo_to_garmin_connect_type",
    "kinetiqo_to_garmin_fit_sport",
    "normalize_garmin_cadence",
]
