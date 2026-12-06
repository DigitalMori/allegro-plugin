"""The only module of the plugin that touches ZenShop internals (settings, plugin manager, orders, import port)."""

from typing import Any, Dict, Optional

from app.core.collaborators import external_order_importer_for, get_plugin_manager
from app.core.uow import SqlAlchemyUnitOfWork
from app.db.models import OrderORM
from app.plugins.allegro.config import AllegroConfig
from app.plugins.allegro.mapper import SOURCE

PLUGIN_ID = "allegro"


def unit_of_work() -> SqlAlchemyUnitOfWork:
    return SqlAlchemyUnitOfWork()


def plugin_enabled(session: Any) -> bool:
    return get_plugin_manager().is_enabled(PLUGIN_ID, session=session)


def config_of(session: Any) -> AllegroConfig:
    from app.repositories.settings import SettingsRepository
    store = SettingsRepository(session).get_settings(1)
    return AllegroConfig.from_settings(getattr(store, "extra_settings", None) or {})


def order_importer(session: Any) -> Any:
    return external_order_importer_for(session)


def allegro_reference(session: Any, order_id: int) -> Optional[str]:
    """The Allegro order id of a ZenShop order, or ``None`` when it did not come from Allegro."""
    row = session.query(OrderORM.external_source, OrderORM.external_reference).filter(OrderORM.id == order_id).first()
    return row[1] if row is not None and row[0] == SOURCE and row[1] else None


def shipment_tracking(session: Any, order_id: int) -> Optional[Dict[str, str]]:
    """Carrier and tracking code another plugin (a shipping label plugin) stored for the order."""
    return get_plugin_manager().shipment_tracking(order_id, session)
