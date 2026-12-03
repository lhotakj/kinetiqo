"""AES-256-GCM encryption and log redaction for Garmin credentials and OAuth tokens."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
from typing import Iterable

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_DEFAULT_SALT = b"kinetiqo-garmin-credential-kdf-v1"


def resolve_garmin_key_material(config: object = None) -> str:
    """Resolve encryption key material from ``GARMIN_CREDENTIALS_KEY`` or app ``SECRET_KEY``."""
    env_key = os.getenv("GARMIN_CREDENTIALS_KEY", "").strip()
    if env_key:
        return env_key
    if config is not None:
        cfg_garmin_key = str(getattr(config, "garmin_credentials_key", "") or "").strip()
        if cfg_garmin_key:
            return cfg_garmin_key
        cfg_secret = str(getattr(config, "secret_key", "") or "").strip()
        if cfg_secret:
            return cfg_secret
    env_secret = os.getenv("SECRET_KEY", "").strip()
    if env_secret:
        return env_secret
    raise RuntimeError(
        "GARMIN_CREDENTIALS_KEY or SECRET_KEY must be configured to encrypt/decrypt Garmin secrets."
    )


def derive_aes_key(key_material: str) -> bytes:
    """Derive a 32-byte AES-256 key from arbitrary secret material via PBKDF2-HMAC-SHA256."""
    if not key_material:
        raise ValueError("Encryption key material must be non-empty.")
    raw = str(key_material).encode("utf-8")
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_DEFAULT_SALT,
        iterations=120_000,
    )
    return kdf.derive(raw)


def _build_aad(profile_id: int | str, account_id: int | str = "primary") -> bytes:
    return f"kinetiqo:garmin:{profile_id}:{account_id}".encode("utf-8")


def encrypt_garmin_secret(
    plaintext: str,
    key_material: str,
    *,
    profile_id: int | str = 1,
    account_id: int | str = "primary",
) -> str:
    """Encrypt *plaintext* with AES-256-GCM using a 96-bit ``secrets`` nonce and context AAD."""
    if plaintext is None:
        raise ValueError("Plaintext cannot be None.")
    key = derive_aes_key(key_material)
    nonce = secrets.token_bytes(12)
    aad = _build_aad(profile_id, account_id)
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return "v1:{}:{}".format(
        base64.urlsafe_b64encode(nonce).decode("ascii"),
        base64.urlsafe_b64encode(ct).decode("ascii"),
    )


def decrypt_garmin_secret(
    ciphertext: str,
    key_material: str,
    *,
    profile_id: int | str = 1,
    account_id: int | str = "primary",
) -> str:
    """Decrypt a payload created by :func:`encrypt_garmin_secret`."""
    if not ciphertext or not isinstance(ciphertext, str):
        raise ValueError("Ciphertext must be a non-empty string.")
    parts = ciphertext.split(":", 2)
    if len(parts) != 3 or parts[0] != "v1":
        raise ValueError("Unsupported encrypted Garmin secret envelope.")
    nonce = base64.urlsafe_b64decode(parts[1].encode("ascii"))
    ct = base64.urlsafe_b64decode(parts[2].encode("ascii"))
    key = derive_aes_key(key_material)
    aad = _build_aad(profile_id, account_id)
    pt = AESGCM(key).decrypt(nonce, ct, aad)
    return pt.decode("utf-8")


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Mask passwords, bearer/OAuth tokens, MFA codes, and explicit secret strings."""
    if not text:
        return text
    masked = str(text)
    for secret in extra_secrets:
        if secret and len(str(secret)) >= 4:
            masked = masked.replace(str(secret), "[REDACTED]")
    masked = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/=]+", r"\1[REDACTED]", masked)
    masked = re.sub(
        r"(?i)(oauth_(?:token|token_secret|verifier)|password|mfa_code|mfa-code|refresh_token|access_token)"
        r"([\"'=:\s]+)([^&\s\"',}]+)",
        r"\1\2[REDACTED]",
        masked,
    )
    masked = re.sub(
        r"(?i)(mfa)([:=]+)([^&\s\"',}]+)",
        r"\1\2[REDACTED]",
        masked,
    )
    return masked


def fingerprint_secret(value: str) -> str:
    """Return a short non-reversible SHA-256 prefix for diagnostics without leaking secrets."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
