"""Unofficial Garmin Connect adapter (SSO/MFA auth, garth token format, FIT download/upload, metadata updates)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urljoin

import requests

from kinetiqo.fit.validator import FitValidationError, validate_fit_bytes
from kinetiqo.garmin.crypto import redact_secrets
from kinetiqo.garmin.personal_api import GarminApiError, GarminAuthError, GarminRateLimitError

logger = logging.getLogger("kinetiqo")

_CONNECT_USER_AGENT = "GCM-iOS-5.7.2.1"
_OAUTH_CONSUMER_URL = "https://thegarth.s3.amazonaws.com/oauth_consumer.json"
_OAUTH_CONSUMER_CACHE: tuple[str, str] | None = None


def _rfc5849_encode(val: str) -> str:
    return quote(str(val), safe="~-._")


def _build_oauth1_header(
    method: str,
    url: str,
    consumer_key: str,
    consumer_secret: str,
    *,
    oauth_token: str | None = None,
    oauth_token_secret: str | None = None,
    extra_params: dict[str, Any] | None = None,
) -> str:
    """Construct an RFC 5849 OAuth 1.0a HMAC-SHA1 Authorization header."""
    oauth_params: dict[str, str] = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_version": "1.0",
    }
    if oauth_token:
        oauth_params["oauth_token"] = oauth_token

    all_pairs: list[tuple[str, str]] = []
    for k, v in oauth_params.items():
        all_pairs.append((_rfc5849_encode(k), _rfc5849_encode(v)))
    if extra_params:
        for k, v in extra_params.items():
            if v is not None:
                all_pairs.append((_rfc5849_encode(k), _rfc5849_encode(v)))
    all_pairs.sort()
    param_str = "&".join(f"{k}={v}" for k, v in all_pairs)

    base_url = url.split("?", 1)[0]
    base_string = "&".join([
        _rfc5849_encode(method.upper()),
        _rfc5849_encode(base_url),
        _rfc5849_encode(param_str),
    ])
    signing_key = f"{_rfc5849_encode(consumer_secret)}&{_rfc5849_encode(oauth_token_secret or '')}"
    sig_raw = hmac.new(signing_key.encode("ascii"), base_string.encode("ascii"), hashlib.sha1).digest()
    oauth_params["oauth_signature"] = base64.b64encode(sig_raw).decode("ascii")

    header_parts = [f'{k}="{_rfc5849_encode(v)}"' for k, v in sorted(oauth_params.items())]
    return "OAuth " + ", ".join(header_parts)


def _resolve_oauth_consumer() -> tuple[str, str] | None:
    """Resolve Garmin OAuth1 consumer key/secret from env or thegarth consumer endpoint."""
    global _OAUTH_CONSUMER_CACHE
    env_key = (os.getenv("GARMIN_OAUTH_CONSUMER_KEY") or "").strip()
    env_sec = (os.getenv("GARMIN_OAUTH_CONSUMER_SECRET") or "").strip()
    if env_key and env_sec:
        return env_key, env_sec
    if _OAUTH_CONSUMER_CACHE is not None:
        return _OAUTH_CONSUMER_CACHE
    try:
        r = requests.get(_OAUTH_CONSUMER_URL, timeout=10)
        r.raise_for_status()
        data = r.json() or {}
        ck = str(data.get("consumer_key") or "").strip()
        cs = str(data.get("consumer_secret") or "").strip()
        if ck and cs:
            _OAUTH_CONSUMER_CACHE = (ck, cs)
            return _OAUTH_CONSUMER_CACHE
    except Exception as exc:
        logger.warning("Could not load Garmin OAuth consumer credentials: %s", exc)
    return None


def _extract_sso_ticket(resp: Any) -> str | None:
    """Extract Garmin SSO service ticket from response URL or HTML/JS body."""
    url_str = str(getattr(resp, "url", "") or "")
    text_str = str(getattr(resp, "text", "") or "")
    for haystack in (url_str, text_str):
        for pat in (
            r'embed\?ticket=([^"\'&\s\\<>]+)',
            r'[?&]ticket=(ST-[^"\'&\s\\<>]+)',
            r'\\u002Fembed\\u003Fticket=(ST-[^"\'&\s\\<>]+)',
        ):
            m = re.search(pat, haystack)
            if m:
                return m.group(1)
    return None


def _extract_html_error_summary(html_text: str) -> str:
    """Extract short sanitized <title> / alert summary from a Garmin SSO HTML response."""
    if not html_text:
        return ""
    title_m = re.search(r"<title>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
    title = html.unescape(title_m.group(1).strip()) if title_m else ""
    alert_m = re.search(
        r'class="[^"]*(?:alert|error|message)[^"]*"[^>]*>(.*?)<',
        html_text,
        re.IGNORECASE | re.DOTALL,
    )
    alert = html.unescape(re.sub(r"\s+", " ", alert_m.group(1)).strip()) if alert_m else ""
    parts = [p for p in (title, alert) if p]
    return " — ".join(parts)[:200]


def _extract_upload_failure_detail(resp: requests.Response) -> str:
    """Extract a concise sanitized error summary from a Garmin upload response."""
    messages: list[str] = []
    try:
        body = resp.json() or {}
    except Exception:
        body = {}
    if isinstance(body, dict):
        import_res = body.get("detailedImportResult") or {}
        if isinstance(import_res, dict):
            for failure in import_res.get("failures") or []:
                if not isinstance(failure, dict):
                    continue
                for msg in failure.get("messages") or []:
                    if isinstance(msg, dict) and msg.get("content"):
                        messages.append(str(msg["content"]).strip())
                    elif isinstance(msg, str) and msg.strip():
                        messages.append(msg.strip())
                if not (failure.get("messages")) and failure.get("message"):
                    messages.append(str(failure["message"]).strip())
        for key in ("message", "error", "errorMessage"):
            if body.get(key):
                messages.append(str(body[key]).strip())
    if not messages:
        raw_text = re.sub(r"\s+", " ", str(getattr(resp, "text", "") or "")).strip()
        if raw_text:
            messages.append(raw_text[:200])
    detail = "; ".join(dict.fromkeys(m for m in messages if m))
    return redact_secrets(detail[:300]) if detail else ""


class GarminMfaRequiredError(GarminApiError):
    """Raised when Garmin Connect login challenges for MFA code."""

    def __init__(self, message: str, mfa_state: dict[str, Any]) -> None:
        super().__init__(message)
        self.mfa_state = mfa_state


class GarminDuplicateError(GarminApiError):
    """Raised when Garmin Connect rejects FIT upload as HTTP 409 duplicate."""

    def __init__(self, message: str, existing_garmin_id: str | None = None) -> None:
        super().__init__(message)
        self.existing_garmin_id = existing_garmin_id


@dataclass
class GarminAuthResult:
    """Outcome of Connect login / MFA verification."""

    authenticated: bool
    requires_mfa: bool = False
    mfa_state: dict[str, Any] = field(default_factory=dict)
    tokens: dict[str, Any] = field(default_factory=dict)
    user_id: str = ""
    display_name: str = ""


class GarminUnofficialClient:
    """Direct HTTP client for Garmin Connect supporting ``garth``-format OAuth1/OAuth2 tokens."""

    def __init__(
        self,
        *,
        domain: str = "garmin.com",
        tokens: dict[str, Any] | None = None,
        timeout: int = 30,
        session: requests.Session | None = None,
        on_tokens_updated: Any = None,
    ) -> None:
        self.domain = "garmin.cn" if str(domain).strip().lower() == "garmin.cn" else "garmin.com"
        self.sso_base = f"https://sso.{self.domain}/sso"
        self.connect_api_base = f"https://connectapi.{self.domain}"
        self.timeout = timeout
        self._uses_default_session = session is None
        self.session = session or requests.Session()
        self.tokens: dict[str, Any] = dict(tokens or {})
        self.on_tokens_updated = on_tokens_updated

    def _serialize_cookies(self) -> list[dict[str, Any]]:
        """Serialize active ``requests.Session`` cookie jar so MFA step-up preserves session state."""
        cookies_attr = getattr(self.session, "cookies", None)
        if cookies_attr is None:
            return []
        serialized: list[dict[str, Any]] = []
        try:
            for c in cookies_attr:
                name = getattr(c, "name", None)
                if not name:
                    continue
                serialized.append({
                    "name": str(name),
                    "value": str(getattr(c, "value", "") or ""),
                    "domain": str(getattr(c, "domain", "") or ""),
                    "path": str(getattr(c, "path", "/") or "/"),
                    "secure": bool(getattr(c, "secure", False)),
                })
        except TypeError:
            return []
        return serialized

    def _restore_cookies(self, cookies: list[dict[str, Any]] | None) -> int:
        """Restore serialized cookies into ``self.session.cookies``."""
        if not cookies:
            return 0
        count = 0
        for item in cookies:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            cookie_obj = requests.cookies.create_cookie(
                name=str(item["name"]),
                value=str(item.get("value") or ""),
                domain=str(item.get("domain") or ""),
                path=str(item.get("path") or "/"),
                secure=bool(item.get("secure", False)),
            )
            self.session.cookies.set_cookie(cookie_obj)
            count += 1
        return count

    def _oauth1_headers(
        self,
        method: str,
        url: str,
        *,
        oauth_token: str | None = None,
        oauth_token_secret: str | None = None,
        extra_params: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        headers = {"User-Agent": _CONNECT_USER_AGENT}
        if not self._uses_default_session and not (
            os.getenv("GARMIN_OAUTH_CONSUMER_KEY") and os.getenv("GARMIN_OAUTH_CONSUMER_SECRET")
        ):
            return headers
        consumer = _resolve_oauth_consumer()
        if consumer:
            ck, cs = consumer
            headers["Authorization"] = _build_oauth1_header(
                method,
                url,
                ck,
                cs,
                oauth_token=oauth_token,
                oauth_token_secret=oauth_token_secret,
                extra_params=extra_params,
            )
        return headers

    def _bearer_token(self) -> str:
        oauth2 = self.tokens.get("oauth2_token") or {}
        return str(oauth2.get("access_token") or "")

    def _is_oauth2_expired(self) -> bool:
        oauth2 = self.tokens.get("oauth2_token") or {}
        if not oauth2.get("access_token"):
            return True
        expires_at = oauth2.get("expires_at")
        if expires_at is None:
            return False
        return float(expires_at) <= (time.time() + 30.0)

    def _save_tokens(self, tokens: dict[str, Any]) -> None:
        self.tokens = tokens
        if callable(self.on_tokens_updated):
            self.on_tokens_updated(tokens)

    def exchange_oauth2(self) -> dict[str, Any]:
        """Exchange stored OAuth1 token for a fresh OAuth2 bearer token."""
        oauth1 = self.tokens.get("oauth1_token") or {}
        if not oauth1.get("oauth_token") or not oauth1.get("oauth_token_secret"):
            raise GarminAuthError("Missing Garmin Connect OAuth1 token for OAuth2 refresh.")
        url = f"{self.connect_api_base}/oauth-service/oauth/exchange/user/2.0"
        post_data: dict[str, str] = {}
        if oauth1.get("mfa_token"):
            post_data["mfa_token"] = str(oauth1["mfa_token"])
        headers = self._oauth1_headers(
            "POST",
            url,
            oauth_token=str(oauth1["oauth_token"]),
            oauth_token_secret=str(oauth1["oauth_token_secret"]),
            extra_params=post_data or None,
        )
        resp = self.session.post(
            url,
            headers=headers,
            data=post_data or None,
            timeout=self.timeout,
        )
        if resp.status_code in (401, 403):
            raise GarminAuthError("Garmin Connect OAuth1 -> OAuth2 exchange unauthorized.")
        if resp.status_code == 429:
            raise GarminRateLimitError("Garmin Connect rate limited during token exchange.")
        resp.raise_for_status()
        oauth2 = resp.json() or {}
        if "expires_in" in oauth2 and "expires_at" not in oauth2:
            oauth2["expires_at"] = int(time.time()) + int(oauth2["expires_in"])
        updated = {"oauth1_token": oauth1, "oauth2_token": oauth2}
        self._save_tokens(updated)
        return updated

    def _complete_sso_ticket(self, ticket: str) -> GarminAuthResult:
        """Complete SSO ticket exchange into garth-compatible OAuth1 + OAuth2 tokens."""
        pre_url = f"{self.connect_api_base}/oauth-service/oauth/preauthorized"
        pre_params = {
            "ticket": ticket,
            "login-url": f"{self.sso_base}/embed",
            "accepts-mfa-tokens": "true",
        }
        headers = self._oauth1_headers("GET", pre_url, extra_params=pre_params)
        resp = self.session.get(
            pre_url,
            params=pre_params,
            headers=headers,
            timeout=self.timeout,
        )
        if resp.status_code in (401, 403):
            raise GarminAuthError(
                f"Garmin Connect SSO preauthorized token exchange failed (HTTP {resp.status_code})."
            )
        resp.raise_for_status()

        # Preauthorized returns form-encoded or JSON oauth_token & oauth_token_secret
        oauth1: dict[str, Any]
        if resp.headers.get("content-type", "").startswith("application/json"):
            oauth1 = dict(resp.json() or {})
        else:
            parsed = parse_qs(resp.text)
            oauth1 = {k: v[0] for k, v in parsed.items() if v}
        oauth1.setdefault("domain", self.domain)
        self.tokens = {"oauth1_token": oauth1, "oauth2_token": {}}
        updated = self.exchange_oauth2()
        profile = self.verify_session()
        return GarminAuthResult(
            authenticated=True,
            requires_mfa=False,
            tokens=updated,
            user_id=profile.get("user_id", ""),
            display_name=profile.get("display_name", ""),
        )

    def login(self, email: str, password: str, *, mfa_code: str | None = None) -> GarminAuthResult:
        """Authenticate against Garmin Connect SSO, returning MFA challenge state if required."""
        if not email or not password:
            raise GarminAuthError("Garmin Connect email and password are required.")
        try:
            embed_url = f"{self.sso_base}/embed"
            signin_params = {
                "id": "gauth-widget",
                "embedWidget": "true",
                "gauthHost": self.sso_base,
                "service": embed_url,
                "source": embed_url,
                "redirectAfterAccountLoginUrl": embed_url,
                "redirectAfterAccountCreationUrl": embed_url,
            }
            r_form = self.session.get(
                f"{self.sso_base}/signin",
                params=signin_params,
                headers={"User-Agent": _CONNECT_USER_AGENT},
                timeout=self.timeout,
            )
            r_form.raise_for_status()
            csrf_match = re.search(r'name="_csrf"\s+value="([^"]+)"', r_form.text)
            csrf_token = csrf_match.group(1) if csrf_match else ""

            r_login = self.session.post(
                f"{self.sso_base}/signin",
                params=signin_params,
                data={
                    "username": email,
                    "password": password,
                    "embed": "true",
                    "_csrf": csrf_token,
                },
                headers={
                    "Referer": str(getattr(r_form, "url", "") or f"{self.sso_base}/signin"),
                    "Origin": f"https://sso.{self.domain}",
                    "User-Agent": _CONNECT_USER_AGENT,
                },
                timeout=self.timeout,
            )
            if r_login.status_code == 429:
                raise GarminRateLimitError("Garmin Connect login rate-limited (429).")
            if r_login.status_code in (401, 403):
                raise GarminAuthError(
                    f"Garmin Connect login rejected credentials or blocked request (HTTP {r_login.status_code})."
                )
            r_login.raise_for_status()

            title_m = re.search(r"<title>(.*?)</title>", r_login.text, re.IGNORECASE | re.DOTALL)
            title = title_m.group(1).strip() if title_m else ""
            if "MFA" in title.upper():
                mfa_csrf_m = re.search(r'name="_csrf"\s+value="([^"]+)"', r_login.text)
                mfa_csrf = mfa_csrf_m.group(1) if mfa_csrf_m else csrf_token
                action_m = re.search(r'<form[^>]+action="([^"]*verifyMFA[^"]*)"', r_login.text, re.IGNORECASE)
                login_url = str(getattr(r_login, "url", "") or f"{self.sso_base}/signin")
                mfa_url = urljoin(login_url, html.unescape(action_m.group(1))) if action_m else f"{self.sso_base}/verifyMFA/loginEnterMfaCode"
                mfa_state = {
                    "signin_params": signin_params,
                    "csrf": mfa_csrf,
                    "domain": self.domain,
                    "cookies": self._serialize_cookies(),
                    "mfa_url": mfa_url,
                    "referer": login_url,
                }
                if not mfa_code:
                    return GarminAuthResult(authenticated=False, requires_mfa=True, mfa_state=mfa_state)
                return self.submit_mfa(mfa_code, mfa_state)

            ticket = _extract_sso_ticket(r_login)
            if not ticket:
                if "ACCOUNT LOCKED" in r_login.text.upper():
                    raise GarminAuthError("Garmin Connect account temporarily locked.")
                summary = _extract_html_error_summary(r_login.text)
                raise GarminAuthError(
                    f"Garmin Connect login did not return a service ticket ({summary or 'unexpected SSO response'})."
                )
            return self._complete_sso_ticket(ticket)
        except GarminApiError:
            raise
        except Exception as exc:
            raise GarminAuthError(
                redact_secrets(f"Garmin Connect authentication failed: {exc}", (password, mfa_code or ""))
            ) from exc

    def submit_mfa(self, mfa_code: str, mfa_state: dict[str, Any]) -> GarminAuthResult:
        """Complete an interactive MFA verification challenge."""
        if not mfa_code or not str(mfa_code).strip():
            raise GarminAuthError("MFA verification code is required.")
        signin_params = mfa_state.get("signin_params") or {}
        csrf_token = mfa_state.get("csrf") or ""
        restored_cookies = self._restore_cookies(mfa_state.get("cookies"))
        mfa_url = str(mfa_state.get("mfa_url") or f"{self.sso_base}/verifyMFA/loginEnterMfaCode")
        if not mfa_url.startswith("http"):
            mfa_url = f"{self.sso_base}/verifyMFA/loginEnterMfaCode"
        referer = str(mfa_state.get("referer") or f"{self.sso_base}/signin")

        resp = self.session.post(
            mfa_url,
            params=signin_params,
            data={
                "mfa-code": str(mfa_code).strip(),
                "embed": "true",
                "_csrf": csrf_token,
                "fromPage": "setupEnterMfaCode",
            },
            headers={
                "User-Agent": _CONNECT_USER_AGENT,
                "Referer": referer,
                "Origin": f"https://sso.{self.domain}",
            },
            timeout=self.timeout,
        )
        if resp.status_code == 429:
            raise GarminRateLimitError("Garmin Connect MFA verification rate-limited (429).")
        if resp.status_code in (401, 403):
            raise GarminAuthError(f"Garmin Connect MFA verification rejected (HTTP {resp.status_code}).")
        resp.raise_for_status()

        ticket = _extract_sso_ticket(resp)
        if not ticket:
            summary = redact_secrets(_extract_html_error_summary(getattr(resp, "text", "") or ""), (str(mfa_code),))
            logger.warning(
                "Garmin Connect MFA step returned HTTP %s without service ticket (cookies_restored=%d, csrf_present=%s, page=%r).",
                resp.status_code,
                restored_cookies,
                bool(csrf_token),
                summary,
            )
            detail = f" ({summary})" if summary else ""
            raise GarminAuthError(f"Garmin Connect MFA verification failed — no ticket returned{detail}.")
        return self._complete_sso_ticket(ticket)

    def _connect_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> requests.Response:
        if self._is_oauth2_expired():
            self.exchange_oauth2()
        url = f"{self.connect_api_base}{path}"
        headers = {
            "Authorization": f"Bearer {self._bearer_token()}",
            "User-Agent": _CONNECT_USER_AGENT,
        }
        if extra_headers:
            headers.update(extra_headers)
        resp = self.session.request(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
            files=files,
            timeout=self.timeout,
        )
        if resp.status_code == 401 and (self.tokens.get("oauth1_token") or {}).get("oauth_token"):
            self.exchange_oauth2()
            headers["Authorization"] = f"Bearer {self._bearer_token()}"
            resp = self.session.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                files=files,
                timeout=self.timeout,
            )
        if resp.status_code in (401, 403):
            raise GarminAuthError(f"Garmin Connect HTTP {resp.status_code} on {path}.")
        if resp.status_code == 429:
            raise GarminRateLimitError("Garmin Connect rate limited (429).")
        return resp

    def verify_session(self) -> dict[str, str]:
        """Fetch current Garmin Connect profile to validate session and extract stable user ID."""
        resp = self._connect_request("GET", "/userprofile-service/socialProfile")
        if resp.status_code >= 400:
            raise GarminApiError(f"Garmin Connect profile lookup failed ({resp.status_code}).")
        data = resp.json() or {}
        uid = str(data.get("profileId") or data.get("userProfileId") or data.get("id") or "")
        display_name = str(data.get("displayName") or data.get("fullName") or data.get("userName") or "")
        return {"user_id": uid, "display_name": display_name}

    def list_activities(self, *, start: int = 0, limit: int = 100, start_date: str | None = None) -> list[dict[str, Any]]:
        """List Connect activities with pagination."""
        params: dict[str, Any] = {"start": int(start), "limit": int(limit)}
        if start_date:
            params["startDate"] = start_date
        resp = self._connect_request(
            "GET",
            "/activitylist-service/activities/search/activities",
            params=params,
        )
        if resp.status_code >= 400:
            raise GarminApiError(f"Garmin Connect activity search failed ({resp.status_code}).")
        payload = resp.json()
        return payload if isinstance(payload, list) else []

    def get_activity_summary(self, garmin_activity_id: str) -> dict[str, Any]:
        """Fetch Connect JSON activity detail."""
        resp = self._connect_request("GET", f"/activity-service/activity/{garmin_activity_id}")
        if resp.status_code >= 400:
            raise GarminApiError(
                f"Garmin Connect detail failed ({resp.status_code}) for {garmin_activity_id}.",
                status_code=resp.status_code,
            )
        return resp.json() or {}

    def download_fit(self, garmin_activity_id: str) -> bytes | None:
        """Download original FIT bytes from Garmin Connect (safely unpacking ZIP wrapper)."""
        resp = self._connect_request(
            "GET",
            f"/download-service/files/activity/{garmin_activity_id}",
        )
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise GarminApiError(f"Garmin FIT download failed ({resp.status_code}) for {garmin_activity_id}.")

        content = resp.content or b""
        if not content:
            return None

        # Zip container signature PK\x03\x04
        if content[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    safe_name = Path(info.filename).name
                    if ".." in Path(info.filename).parts or not safe_name.lower().endswith(".fit"):
                        continue
                    extracted = zf.read(info)
                    if extracted:
                        return extracted
            return None
        return content

    def upload_fit(self, fit_bytes: bytes, *, filename: str = "activity.fit") -> str:
        """Validate and upload FIT bytes to Garmin Connect, returning created Garmin activity ID.

        Raises :class:`GarminDuplicateError` on HTTP 409 conflict with existing Garmin ID if returned.
        """
        validate_fit_bytes(fit_bytes)
        resp = self._connect_request(
            "POST",
            "/upload-service/upload/.fit",
            files={"file": (filename, fit_bytes, "application/octet-stream")},
        )
        if resp.status_code == 409:
            existing_id = None
            try:
                body = resp.json() or {}
                failures = (body.get("detailedImportResult") or {}).get("failures") or []
                for f in failures:
                    if not isinstance(f, dict):
                        continue
                    for key in ("internalId", "externalId", "activityId"):
                        raw_val = f.get(key)
                        if raw_val is not None and re.fullmatch(r"\d+", str(raw_val).strip()):
                            existing_id = str(raw_val).strip()
                            break
                    if existing_id:
                        break
                    for m in f.get("messages") or []:
                        if isinstance(m, dict) and m.get("content") is not None:
                            txt = str(m["content"]).strip()
                            if re.fullmatch(r"\d+", txt):
                                existing_id = txt
                                break
                    if existing_id:
                        break
                if not existing_id and body.get("activityId") is not None:
                    txt = str(body["activityId"]).strip()
                    if re.fullmatch(r"\d+", txt):
                        existing_id = txt
            except Exception:
                pass
            raise GarminDuplicateError(
                "Garmin Connect reported duplicate FIT upload (HTTP 409).",
                existing_garmin_id=existing_id,
            )
        if resp.status_code >= 400:
            detail = _extract_upload_failure_detail(resp)
            suffix = f": {detail}" if detail else ""
            raise GarminApiError(
                f"Garmin Connect FIT upload failed ({resp.status_code}){suffix}.",
                status_code=resp.status_code,
            )

        body = resp.json() or {}
        import_res = body.get("detailedImportResult") or {}
        successes = import_res.get("successes") or []
        if successes and isinstance(successes, list):
            ext_id = successes[0].get("internalId") or successes[0].get("externalId")
            if ext_id is not None and re.fullmatch(r"\d+", str(ext_id).strip()):
                return str(ext_id).strip()
        if body.get("activityId") is not None and re.fullmatch(r"\d+", str(body["activityId"]).strip()):
            return str(body["activityId"]).strip()

        upload_id = import_res.get("uploadId")
        if upload_id is not None and re.fullmatch(r"\d+", str(upload_id).strip()):
            uid_str = str(upload_id).strip()
            for _poll in range(3):
                time.sleep(0.75)
                try:
                    status_resp = self._connect_request("GET", f"/upload-service/upload/json/{uid_str}")
                    if status_resp.status_code < 400 and getattr(status_resp, "content", None):
                        status_body = status_resp.json() or {}
                        st_res = status_body.get("detailedImportResult") or status_body
                        st_succ = (st_res.get("successes") or []) if isinstance(st_res, dict) else []
                        if st_succ and isinstance(st_succ, list):
                            ext_id = st_succ[0].get("internalId") or st_succ[0].get("externalId")
                            if ext_id is not None and re.fullmatch(r"\d+", str(ext_id).strip()):
                                return str(ext_id).strip()
                except Exception:
                    break

        detail = _extract_upload_failure_detail(resp)
        if detail:
            raise GarminApiError(
                f"Garmin Connect FIT upload rejected ({resp.status_code}): {detail}.",
                status_code=resp.status_code,
            )
        raise GarminApiError(
            "Garmin Connect FIT upload succeeded without returning activity ID.",
            status_code=resp.status_code,
        )

    def update_activity_metadata(self, garmin_activity_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Update Garmin Connect metadata fields only (never replaces FIT stream data)."""
        payload: dict[str, Any] = {}
        if "name" in patch and patch["name"] is not None:
            payload["activityName"] = str(patch["name"])
        if "description" in patch and patch["description"] is not None:
            # Garmin Connect Notes UI accepts up to 2000 characters
            payload["description"] = str(patch["description"])[:2000]
        if "sport" in patch and patch["sport"]:
            from kinetiqo.providers.sport_mapping import kinetiqo_to_garmin_connect_type

            payload["activityTypeDTO"] = {"typeKey": kinetiqo_to_garmin_connect_type(str(patch["sport"]))}
        if "commute" in patch and patch["commute"] is not None:
            payload["commute"] = bool(patch["commute"])
        if "visibility" in patch and patch["visibility"] is not None:
            payload["privacy"] = {"typeKey": str(patch["visibility"])}

        if not payload:
            return {"updated": False}

        gid_str = str(garmin_activity_id).strip()
        if gid_str.isdigit():
            payload["activityId"] = int(gid_str)

        resp = self._connect_request(
            "PUT",
            f"/activity-service/activity/{garmin_activity_id}",
            json_body=payload,
        )
        if resp.status_code >= 400:
            raise GarminApiError(f"Garmin Connect metadata update failed ({resp.status_code}) for {garmin_activity_id}.")
        return resp.json() if resp.content else {"updated": True}

    def delete_activity(self, garmin_activity_id: str) -> None:
        """Delete one activity on Garmin Connect."""
        resp = self._connect_request("DELETE", f"/activity-service/activity/{garmin_activity_id}")
        if resp.status_code not in (200, 204, 404):
            raise GarminApiError(f"Garmin Connect delete failed ({resp.status_code}) for {garmin_activity_id}.")
