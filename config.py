"""Plugin configuration read from the store ``extra_settings`` (SRP: parsing only, no I/O)."""

from dataclasses import dataclass
from typing import Any, Mapping

from app.core.security import decrypt_field

CLIENT_ID_KEY = "allegro_client_id"
CLIENT_SECRET_KEY = "allegro_client_secret"      # "secret" in the name: stored encrypted
REFRESH_TOKEN_KEY = "allegro_refresh_token"      # "token" in the name: stored encrypted
REDIRECT_URI_KEY = "allegro_redirect_uri"
SANDBOX_KEY = "allegro_sandbox"
MARKETPLACE_KEY = "allegro_marketplace"
INITIAL_DAYS_KEY = "allegro_initial_import_days"

MARKETPLACES = ("allegro-pl", "allegro-cz", "allegro-sk", "allegro-hu", "allegro-business-pl")
DEFAULT_INITIAL_DAYS = 7
MAX_INITIAL_DAYS = 30

PRODUCTION_API = "https://api.allegro.pl"
PRODUCTION_AUTH = "https://allegro.pl"
SANDBOX_API = "https://api.allegro.pl.allegrosandbox.pl"
SANDBOX_AUTH = "https://allegro.pl.allegrosandbox.pl"


def _flag(value: Any) -> bool:
    return value in (True, "true", "True", "1", 1)


def _days(value: Any) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_INITIAL_DAYS
    return min(max(number, 1), MAX_INITIAL_DAYS)


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


@dataclass(frozen=True)
class AllegroConfig:
    client_id: str = ""
    client_secret: str = ""
    refresh_token: str = ""   # seed obtained when the application was authorized; Allegro rotates it (see state)
    redirect_uri: str = ""
    sandbox: bool = False
    marketplace: str = ""     # "" = every marketplace of the account
    initial_import_days: int = DEFAULT_INITIAL_DAYS

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def api_base(self) -> str:
        return SANDBOX_API if self.sandbox else PRODUCTION_API

    @property
    def auth_base(self) -> str:
        return SANDBOX_AUTH if self.sandbox else PRODUCTION_AUTH

    @classmethod
    def from_settings(cls, extra: Mapping[str, Any]) -> "AllegroConfig":
        marketplace = _text(extra.get(MARKETPLACE_KEY)).lower()
        return cls(
            client_id=_text(extra.get(CLIENT_ID_KEY)),
            client_secret=(decrypt_field(extra.get(CLIENT_SECRET_KEY, "")) or "").strip(),
            refresh_token=(decrypt_field(extra.get(REFRESH_TOKEN_KEY, "")) or "").strip(),
            redirect_uri=_text(extra.get(REDIRECT_URI_KEY)),
            sandbox=_flag(extra.get(SANDBOX_KEY)),
            marketplace=marketplace if marketplace in MARKETPLACES else "",
            initial_import_days=_days(extra.get(INITIAL_DAYS_KEY)),
        )
