"""OAuth2 token handling: access token cache and refresh-token rotation (SRP: tokens only).

Allegro refresh tokens are single use: every refresh returns a new one, which must be kept. The store is a port
(``IRefreshTokenStore``) so this module knows nothing about the database.
"""

import base64
import logging
import time
from typing import Callable, Optional, Protocol
from urllib.parse import urlencode

import httpx

from app.plugins.allegro.config import AllegroConfig
from app.plugins.allegro.errors import AllegroAPIError, AllegroAuthError, AllegroNotConfiguredError

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 20.0
EXPIRY_MARGIN_SECONDS = 60


class IRefreshTokenStore(Protocol):
    def load(self) -> str: ...

    def save(self, refresh_token: str) -> None: ...


class TokenProvider:
    def __init__(
        self,
        config: AllegroConfig,
        store: IRefreshTokenStore,
        transport: Optional[httpx.BaseTransport] = None,
        clock: Callable[[], float] = time.time,
    ):
        self._config, self._store, self._transport, self._clock = config, store, transport, clock
        self._access: str = ""
        self._expires_at: float = 0.0

    def authorize_url(self, state: str) -> str:
        if not self._config.configured:
            raise AllegroNotConfiguredError("Allegro is not configured.")
        query = {"response_type": "code", "client_id": self._config.client_id, "state": state}
        if self._config.redirect_uri:
            query["redirect_uri"] = self._config.redirect_uri
        return f"{self._config.auth_base}/auth/oauth/authorize?{urlencode(query)}"

    def access_token(self, force: bool = False) -> str:
        if not force and self._access and self._clock() < self._expires_at - EXPIRY_MARGIN_SECONDS:
            return self._access
        refresh = self._store.load()
        if not refresh:
            raise AllegroAuthError("Allegro is not authorized yet: connect the account first.")
        body = {"grant_type": "refresh_token", "refresh_token": refresh}
        if self._config.redirect_uri:
            body["redirect_uri"] = self._config.redirect_uri
        self._take(self._token_request(body))
        return self._access

    def exchange_code(self, code: str) -> None:
        """Trade the authorization code for the first tokens (the redirect URI must be the one of the authorization)."""
        body = {"grant_type": "authorization_code", "code": code}
        if self._config.redirect_uri:
            body["redirect_uri"] = self._config.redirect_uri
        self._take(self._token_request(body))

    def invalidate(self) -> None:
        self._access, self._expires_at = "", 0.0

    def _take(self, payload: dict) -> None:
        access, refresh = payload.get("access_token"), payload.get("refresh_token")
        if not access:
            raise AllegroAuthError("Allegro did not return an access token.")
        self._access = str(access)
        self._expires_at = self._clock() + float(payload.get("expires_in") or 0)
        if refresh:
            self._store.save(str(refresh))

    def _token_request(self, form: dict) -> dict:
        if not self._config.configured:
            raise AllegroNotConfiguredError("Allegro is not configured.")
        raw = f"{self._config.client_id}:{self._config.client_secret}".encode("utf-8")
        headers = {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii"), "Accept": "application/json"}
        try:
            with httpx.Client(timeout=TIMEOUT_SECONDS, transport=self._transport) as http:
                response = http.post(f"{self._config.auth_base}/auth/oauth/token", data=form, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Allegro token request failed: %s", exc.__class__.__name__)
            raise AllegroAPIError("Could not reach Allegro.") from exc
        if response.status_code in (400, 401, 403):
            raise AllegroAuthError("Allegro refused the credentials or the authorization: connect the account again.", response.status_code)
        if response.status_code >= 400:
            raise AllegroAPIError(f"Allegro token endpoint answered {response.status_code}.", response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise AllegroAPIError("Invalid response from Allegro.", response.status_code) from exc
        return payload if isinstance(payload, dict) else {}
