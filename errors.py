"""Failures of the Allegro integration (SRP: only the exception types)."""


class AllegroError(Exception):
    """Base of every error the plugin raises on purpose; messages are safe to show to staff (no secrets)."""

    def __init__(self, message: str, status_code: int = 0):
        super().__init__(message)
        self.status_code = status_code


class AllegroNotConfiguredError(AllegroError):
    pass


class AllegroAuthError(AllegroError):
    """The credentials or the refresh token were refused: staff must authorize the application again."""


class AllegroRateLimitError(AllegroError):
    """Allegro kept answering 429 after the allowed retries."""


class AllegroAPIError(AllegroError):
    """Any other refusal or network failure."""


class SkippedOrder(Exception):
    """The order must not be imported (cancelled, unpaid...). Not a failure."""


class InvalidOrder(Exception):
    """The order payload lacks what the core needs (no SKU, no address...)."""
