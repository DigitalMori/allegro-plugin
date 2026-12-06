"""Composition root: wires client, importer and notifier over a session, the periodic job and the shipped hook."""

import logging
from typing import Any, Callable, Optional

import httpx

from app.core.collaborators import get_event_bus
from app.plugins.allegro import core_adapter as core
from app.plugins.allegro.auth import TokenProvider
from app.plugins.allegro.client import AllegroClient
from app.plugins.allegro.config import AllegroConfig
from app.plugins.allegro.errors import AllegroError
from app.plugins.allegro.importer import OrderImportService, SyncReport
from app.plugins.allegro.mapper import CheckoutFormMapper
from app.plugins.allegro.repository import DbRefreshTokenStore, ShipmentRepository, SyncStateRepository
from app.plugins.allegro.shipments import ShipmentNotifier

logger = logging.getLogger(__name__)

STATUS_CHANGED = "order.status_changed"
SHIPPED = "shipped"
INTERVAL_SECONDS = 600

# Tests inject a mock transport here; production leaves it None.
transport: Optional[httpx.BaseTransport] = None
sleep: Optional[Callable[[float], None]] = None


class _StateAdapter:
    def __init__(self, repo: SyncStateRepository):
        self._repo = repo

    def cursor(self) -> Optional[str]:
        return self._repo.get().cursor

    def record(self, cursor, summary, error) -> None:
        self._repo.record(cursor, summary, error)


def tokens_for(session: Any, config: AllegroConfig) -> TokenProvider:
    return TokenProvider(config, DbRefreshTokenStore(SyncStateRepository(session), config.refresh_token), transport=transport)


def client_for(session: Any, config: AllegroConfig, tokens: Optional[TokenProvider] = None) -> AllegroClient:
    extra = {"sleep": sleep} if sleep is not None else {}
    return AllegroClient(config, tokens or tokens_for(session, config), transport=transport, **extra)


def import_service(session: Any, config: AllegroConfig) -> OrderImportService:
    client = client_for(session, config)

    class _Source:
        def checkout_forms(self, updated_since=None):
            return client.checkout_forms(updated_since)

    return OrderImportService(
        _Source(), CheckoutFormMapper(config.marketplace), core.order_importer(session),
        _StateAdapter(SyncStateRepository(session)), initial_days=config.initial_import_days,
    )


def notifier(session: Any, config: AllegroConfig) -> ShipmentNotifier:
    return ShipmentNotifier(
        client_for(session, config), ShipmentRepository(session),
        reference_of=lambda order_id: core.allegro_reference(session, order_id),
        tracking_of=lambda order_id: core.shipment_tracking(session, order_id),
    )


def run_import() -> Optional[SyncReport]:
    """One import pass (the periodic job). ``None`` while the plugin is disabled or not configured."""
    with core.unit_of_work() as uow:
        session = uow.session
        if not core.plugin_enabled(session):
            return None
        config = core.config_of(session)
        if not config.configured:
            return None
        return import_service(session, config).run()


def on_status_changed(**event: Any) -> None:
    """Order moved to *shipped*: confirm carrier and tracking to Allegro. Never raises (the order flow must not break)."""
    if event.get("new_status") != SHIPPED:
        return
    try:
        with core.unit_of_work() as uow:
            session = uow.session
            if not core.plugin_enabled(session):
                return
            config = core.config_of(session)
            if config.configured:
                notifier(session, config).notify(int(event["order_id"]))
    except AllegroError as exc:
        logger.warning("Allegro shipment confirmation failed: %s", exc)
    except Exception:
        logger.error("Allegro shipment confirmation crashed", exc_info=True)


def subscribe(bus: Optional[Any] = None) -> None:
    (bus or get_event_bus()).subscribe(STATUS_CHANGED, on_status_changed)


def unsubscribe(bus: Optional[Any] = None) -> None:
    (bus or get_event_bus()).unsubscribe(STATUS_CHANGED, on_status_changed)
