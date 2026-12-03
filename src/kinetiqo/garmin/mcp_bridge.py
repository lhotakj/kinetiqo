"""Materialize GARMINTOKENS ephemeral credentials from DB-stored AES-256-GCM tokens."""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import Any

from kinetiqo.config import get_default_garmintokens_dir
from kinetiqo.garmin.crypto import (
    decrypt_garmin_secret,
    encrypt_garmin_secret,
    resolve_garmin_key_material,
)

logger = logging.getLogger("kinetiqo")

_TOKENS_LOCK = threading.Lock()
_DEFAULT_TOKENS_DIR = "/tmp/kinetiqo-garmintokens"


def get_garmintokens_dir() -> Path:
    """Resolve and sanitize the ephemeral ``GARMINTOKENS`` directory path."""
    raw = os.getenv("GARMINTOKENS", "").strip()
    path = Path(raw).expanduser().resolve() if raw else get_default_garmintokens_dir().resolve()
    if os.getenv("KINETIQO_PRODUCTION") == "1" and str(path) in ("/", "/tmp", "/etc"):
        raise ValueError("GARMINTOKENS must point to a dedicated subdirectory.")
    return path


def wipe_garmintokens_dir(tokens_dir: Path | None = None) -> None:
    """Securely wipe the ephemeral ``GARMINTOKENS`` token directory on disconnect or error."""
    target = tokens_dir or get_garmintokens_dir()
    with _TOKENS_LOCK:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)


def materialize_garmintokens(
    config: Any,
    repo: Any,
    *,
    profile_id: int = 1,
    tokens_dir: Path | None = None,
) -> Path | None:
    """Decrypt Garmin Connect tokens from DB and write ``oauth1_token.json`` / ``oauth2_token.json``.

    Returns the populated directory path or ``None`` if no active Garmin Connect tokens exist.
    """
    acct = (
        repo.get_active_provider_account(profile_id, "garmin")
        if hasattr(repo, "get_active_provider_account")
        else None
    )
    if not isinstance(acct, dict) or not acct.get("oauth_tokens_enc"):
        return None

    key_mat = resolve_garmin_key_material(config)
    raw_json = None
    last_err: Exception | None = None
    for aid in ("primary", acct.get("id") or "primary"):
        try:
            raw_json = decrypt_garmin_secret(
                str(acct["oauth_tokens_enc"]),
                key_mat,
                profile_id=profile_id,
                account_id=aid,
            )
            break
        except Exception as err:
            last_err = err
    if raw_json is None:
        raise last_err or ValueError("Failed to decrypt Garmin tokens")
    tokens = json.loads(raw_json)
    oauth1 = tokens.get("oauth1_token")
    oauth2 = tokens.get("oauth2_token")
    if not isinstance(oauth1, dict) or not isinstance(oauth2, dict):
        return None

    target = tokens_dir or get_garmintokens_dir()
    with _TOKENS_LOCK:
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except Exception:
            pass
        for fname, payload in (("oauth1_token.json", oauth1), ("oauth2_token.json", oauth2)):
            fpath = (target / fname).resolve()
            if not fpath.is_relative_to(target.resolve()):
                raise ValueError("Unsafe token path traversal detected.")
            fpath.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            try:
                os.chmod(fpath, 0o600)
            except Exception:
                pass
    return target


def writeback_refreshed_garmintokens(
    config: Any,
    repo: Any,
    *,
    profile_id: int = 1,
    tokens_dir: Path | None = None,
) -> bool:
    """Re-encrypt and persist updated ``garth`` token files after ``garmin_mcp`` tool calls."""
    target = tokens_dir or get_garmintokens_dir()
    p1 = (target / "oauth1_token.json").resolve()
    p2 = (target / "oauth2_token.json").resolve()
    if not (p1.exists() and p2.exists()):
        return False

    acct = (
        repo.get_active_provider_account(profile_id, "garmin")
        if hasattr(repo, "get_active_provider_account")
        else None
    )
    if not isinstance(acct, dict):
        return False

    with _TOKENS_LOCK:
        oauth1 = json.loads(p1.read_text(encoding="utf-8"))
        oauth2 = json.loads(p2.read_text(encoding="utf-8"))

    key_mat = resolve_garmin_key_material(config)
    enc = encrypt_garmin_secret(
        json.dumps({"oauth1_token": oauth1, "oauth2_token": oauth2}, separators=(",", ":")),
        key_mat,
        profile_id=profile_id,
        account_id="primary",
    )
    region = str(acct.get("personal_api_region") or "com").strip().lower()
    repo.upsert_provider_account(
        profile_id=profile_id,
        provider="garmin",
        external_account_id=acct.get("external_account_id") or acct.get("external_user_id"),
        personal_api_region="cn" if region == "cn" or "cn" in str(acct.get("domain") or "").lower() else "com",
        status="connected",
        oauth_tokens_enc=enc,
    )
    return True
