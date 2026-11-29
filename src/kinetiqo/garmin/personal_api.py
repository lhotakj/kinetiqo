"""Garmin Official Personal Activity / Developer API HTTP client (read path)."""

from __future__ import annotations

import logging
from typing import Any

import requests

from kinetiqo.garmin.crypto import redact_secrets

logger = logging.getLogger("kinetiqo")


class GarminApiError(RuntimeError):
    """Base error raised by Garmin clients."""

    def __init__(self, message: str = "", *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GarminAuthError(GarminApiError):
    """Raised on HTTP 401/403 authentication/authorization failures."""


class GarminRateLimitError(GarminApiError):
    """Raised when Garmin responds with HTTP 429 rate-limit throttling."""


class GarminPersonalApiClient:
    """Official Garmin Personal API client supporting global (.com) and China (.cn) domains."""

    def __init__(
        self,
        *,
        access_token: str = "",
        refresh_token: str = "",
        client_id: str = "",
        client_secret: str = "",
        domain: str = "garmin.com",
        timeout: int = 30,
        session: requests.Session | None = None,
        on_tokens_refreshed: Any = None,
    ) -> None:
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.client_id = client_id
        self.client_secret = client_secret
        self.domain = "garmin.cn" if str(domain).strip().lower() == "garmin.cn" else "garmin.com"
        self.base_url = f"https://apis.{self.domain}"
        self.timeout = timeout
        self.session = session or requests.Session()
        self.on_tokens_refreshed = on_tokens_refreshed

    def _headers(self) -> dict[str, str]:
        if not self.access_token:
            raise GarminAuthError("Garmin Personal API access token is missing.")
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
        }

    def refresh_access_token(self) -> dict[str, Any]:
        """Refresh OAuth2 token pair when client credentials and refresh_token exist."""
        if not (self.refresh_token and self.client_id and self.client_secret):
            raise GarminAuthError("Cannot refresh Garmin Personal API token without client credentials and refresh token.")
        url = f"{self.base_url}/oauth-service/oauth/token"
        resp = self.session.post(
            url,
            data={
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
            },
            timeout=self.timeout,
        )
        if resp.status_code in (401, 403):
            raise GarminAuthError("Garmin Personal API token refresh rejected.")
        if resp.status_code == 429:
            raise GarminRateLimitError("Garmin Personal API rate limit during token refresh.")
        resp.raise_for_status()
        payload = resp.json()
        self.access_token = str(payload.get("access_token") or self.access_token)
        if payload.get("refresh_token"):
            self.refresh_token = str(payload["refresh_token"])
        if callable(self.on_tokens_refreshed):
            self.on_tokens_refreshed(payload)
        return payload

    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None, accept: str | None = None) -> requests.Response:
        url = f"{self.base_url}{path}"
        headers = self._headers()
        if accept:
            headers["Accept"] = accept
        resp = self.session.request(method, url, headers=headers, params=params, timeout=self.timeout)
        if resp.status_code == 401 and self.refresh_token and self.client_id and self.client_secret:
            self.refresh_access_token()
            headers = self._headers()
            if accept:
                headers["Accept"] = accept
            resp = self.session.request(method, url, headers=headers, params=params, timeout=self.timeout)
        if resp.status_code in (401, 403):
            raise GarminAuthError(f"Garmin Personal API unauthorized ({resp.status_code}).")
        if resp.status_code == 429:
            raise GarminRateLimitError("Garmin Personal API rate limit exceeded (429).")
        if resp.status_code >= 400:
            raise GarminApiError(
                redact_secrets(
                    f"Garmin Personal API HTTP {resp.status_code} on {path}",
                    (self.access_token, self.refresh_token, self.client_secret),
                )
            )
        return resp

    def get_user_id(self) -> str:
        """Fetch Garmin Personal API user ID string."""
        resp = self._request("GET", "/wellness-api/rest/user/id")
        data = resp.json() or {}
        uid = data.get("userId") or data.get("id") or ""
        return str(uid)

    def list_activities_since(
        self,
        *,
        after_epoch: int,
        before_epoch: int | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve Garmin Personal API activity summaries in upload/start time window."""
        params: dict[str, Any] = {"uploadStartTimeInSeconds": int(after_epoch)}
        if before_epoch is not None:
            params["uploadEndTimeInSeconds"] = int(before_epoch)
        resp = self._request("GET", "/wellness-api/rest/activities", params=params)
        data = resp.json()
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("activities"), list):
            return data["activities"]
        return []

    def get_activity_detail(self, garmin_activity_id: str) -> dict[str, Any]:
        """Fetch activity detail JSON from Personal API."""
        resp = self._request("GET", f"/wellness-api/rest/activities/{garmin_activity_id}")
        return resp.json() or {}

    def download_fit(self, garmin_activity_id: str) -> bytes | None:
        """Download original FIT payload from Personal API if exposed."""
        try:
            resp = self._request(
                "GET",
                f"/wellness-api/rest/activityDetails/{garmin_activity_id}/fit",
                accept="application/octet-stream",
            )
            return resp.content or None
        except GarminAuthError:
            raise
        except GarminApiError:
            return None
