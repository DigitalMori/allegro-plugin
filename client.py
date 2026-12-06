"""Minimal Allegro REST client: bearer token with one refresh retry, pagination, 429/5xx backoff, error mapping."""

import logging
import time
from typing import Any, Callable, Dict, Iterator, List, Optional

import httpx

from app.plugins.allegro.auth import TokenProvider
from app.plugins.allegro.config import AllegroConfig
from app.plugins.allegro.errors import AllegroAPIError, AllegroAuthError, AllegroNotConfiguredError, AllegroRateLimitError

logger = logging.getLogger(__name__)

ACCEPT = "application/vnd.allegro.public.v1+json"
TIMEOUT_SECONDS = 20.0
PAGE_SIZE = 100
MAX_PAGES = 200
MAX_ATTEMPTS = 4
MAX_WAIT_SECONDS = 30.0
BASE_BACKOFF_SECONDS = 1.0


class AllegroClient:
    def __init__(
        self,
        config: AllegroConfig,
        tokens: TokenProvider,
        transport: Optional[httpx.BaseTransport] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._config, self._tokens, self._transport, self._sleep = config, tokens, transport, sleep

    @property
    def is_configured(self) -> bool:
        return self._config.configured

    @staticmethod
    def _error_message(response: httpx.Response) -> str:
        message = None
        try:
            body = response.json()
            errors = body.get("errors") if isinstance(body, dict) else None
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                message = errors[0].get("userMessage") or errors[0].get("message")
        except ValueError:
            pass
        return str(message or f"Allegro answered {response.status_code}.")[:300]

    @staticmethod
    def _retry_after(response: httpx.Response, attempt: int) -> float:
        try:
            wait = float(response.headers.get("Retry-After", ""))
        except ValueError:
            wait = BASE_BACKOFF_SECONDS * (2 ** attempt)
        return min(max(wait, 0.0), MAX_WAIT_SECONDS)

    def _send(self, method: str, path: str, token: str, **kwargs: Any) -> httpx.Response:
        headers = {"Accept": ACCEPT, "Authorization": f"Bearer {token}"}
        if kwargs.get("json") is not None:
            headers["Content-Type"] = ACCEPT
        try:
            with httpx.Client(timeout=TIMEOUT_SECONDS, transport=self._transport) as http:
                return http.request(method, f"{self._config.api_base}{path}", headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            logger.warning("Allegro request failed: %s", exc.__class__.__name__)
            raise AllegroAPIError("Could not reach Allegro.") from exc

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        if not self.is_configured:
            raise AllegroNotConfiguredError("Allegro is not configured.")
        token, refreshed = self._tokens.access_token(), False
        response: Optional[httpx.Response] = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = self._send(method, path, token, **kwargs)
            except AllegroAPIError:
                if attempt == MAX_ATTEMPTS - 1:
                    raise
                self._sleep(self._retry_after_default(attempt))
                continue
            if response.status_code == 401 and not refreshed:
                refreshed, token = True, self._tokens.access_token(force=True)
                continue
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < MAX_ATTEMPTS - 1:
                    self._sleep(self._retry_after(response, attempt))
                    continue
            break
        return self._decode(response)

    @staticmethod
    def _retry_after_default(attempt: int) -> float:
        return min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_WAIT_SECONDS)

    def _decode(self, response: Optional[httpx.Response]) -> Any:
        assert response is not None
        code = response.status_code
        if code in (401, 403):
            raise AllegroAuthError(self._error_message(response), code)
        if code == 429:
            raise AllegroRateLimitError("Allegro rate limit reached: try again later.", code)
        if code >= 400:
            raise AllegroAPIError(self._error_message(response), code)
        if code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise AllegroAPIError("Invalid response from Allegro.", code) from exc

    # ---- orders ----------------------------------------------------------------------

    def checkout_forms(self, updated_since: Optional[str] = None, status: str = "READY_FOR_PROCESSING") -> Iterator[Dict[str, Any]]:
        """Every checkout form updated since the given ISO instant, page after page (offset pagination)."""
        offset = 0
        for _ in range(MAX_PAGES):
            params: Dict[str, Any] = {"limit": PAGE_SIZE, "offset": offset, "status": status}
            if updated_since:
                params["updatedAt.gte"] = updated_since
            body = self._request("GET", "/order/checkout-forms", params=params)
            forms = body.get("checkoutForms") if isinstance(body, dict) else None
            forms = [f for f in forms if isinstance(f, dict)] if isinstance(forms, list) else []
            yield from forms
            offset += len(forms)
            total = body.get("totalCount") if isinstance(body, dict) else None
            if not forms or len(forms) < PAGE_SIZE or (isinstance(total, int) and offset >= total):
                return

    def checkout_form(self, form_id: str) -> Dict[str, Any]:
        found = self._request("GET", f"/order/checkout-forms/{_segment(form_id)}")
        return found if isinstance(found, dict) else {}

    def add_shipment(self, form_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        found = self._request("POST", f"/order/checkout-forms/{_segment(form_id)}/shipments", json=body)
        return found if isinstance(found, dict) else {}


def _segment(value: str) -> str:
    text = str(value or "")
    if not text or not all(c.isalnum() or c in "-_" for c in text):
        raise AllegroAPIError("Invalid Allegro order id.")
    return text
