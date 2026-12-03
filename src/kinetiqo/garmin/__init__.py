"""Garmin integration package: crypto, Official Personal API, Unofficial Connect, and Adapter."""

from kinetiqo.garmin.adapter import GarminAdapter
from kinetiqo.garmin.crypto import (
    decrypt_garmin_secret,
    derive_aes_key,
    encrypt_garmin_secret,
    redact_secrets,
)
from kinetiqo.garmin.personal_api import (
    GarminApiError,
    GarminAuthError,
    GarminPersonalApiClient,
    GarminRateLimitError,
)
from kinetiqo.garmin.unofficial_connect import (
    GarminAuthResult,
    GarminDuplicateError,
    GarminMfaRequiredError,
    GarminUnofficialClient,
)

__all__ = [
    "GarminAdapter",
    "GarminApiError",
    "GarminAuthError",
    "GarminAuthResult",
    "GarminDuplicateError",
    "GarminMfaRequiredError",
    "GarminPersonalApiClient",
    "GarminRateLimitError",
    "GarminUnofficialClient",
    "decrypt_garmin_secret",
    "derive_aes_key",
    "encrypt_garmin_secret",
    "redact_secrets",
]
