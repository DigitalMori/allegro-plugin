from typing import Any, Dict, List, Optional

from fastapi import APIRouter
from sqlalchemy.orm import Session

from app.core.background import PeriodicJob
from app.core.i18n import N_
from app.core.plugins import BasePlugin
from app.plugins.allegro import runtime
from app.plugins.allegro.config import (
    CLIENT_ID_KEY, CLIENT_SECRET_KEY, INITIAL_DAYS_KEY, MARKETPLACE_KEY, REDIRECT_URI_KEY, REFRESH_TOKEN_KEY, SANDBOX_KEY,
)
from app.plugins.allegro.models import AllegroShipmentORM, AllegroSyncStateORM
from app.plugins.allegro.router import MANAGE_PERMISSION, router as allegro_router

ADMIN_TEMPLATE = "allegro/templates/admin.jinja2"


class AllegroPlugin(BasePlugin):
    """Imports Allegro orders into ZenShop and confirms shipments (tracking number) back to Allegro."""

    id = "allegro"
    name = "Allegro"
    version = "1.0.0"
    description = "Import paid Allegro orders as ZenShop orders and send tracking numbers back to Allegro."
    author = "ZenShop Team"

    def __init__(self) -> None:
        runtime.subscribe()

    def on_uninstall(self, session: Session) -> None:
        runtime.unsubscribe()

    def get_models(self) -> List[Any]:
        return [AllegroSyncStateORM, AllegroShipmentORM]

    def get_api_router(self) -> Optional[APIRouter]:
        return allegro_router

    def get_background_jobs(self) -> List[Any]:
        """The core runs the import on one worker process per period, only while the plugin is enabled."""
        return [PeriodicJob(name="allegro-import", run=runtime.run_import, interval_seconds=runtime.INTERVAL_SECONDS, first_delay_seconds=90)]

    def get_navigation_items(self) -> List[Dict[str, Any]]:
        return [{
            "url": "/backoffice/plugins/allegro/overview",
            "title": N_("Allegro"),
            "icon": "ti ti-shopping-bag",
            "active_view": "allegro",
            "permission": MANAGE_PERMISSION,
        }]

    def get_backoffice_pages(self) -> List[Dict[str, Any]]:
        return [{"slug": "overview", "template": ADMIN_TEMPLATE, "permission": MANAGE_PERMISSION, "active_view": "allegro"}]

    def get_extra_settings_schema(self) -> List[Dict[str, Any]]:
        return [
            {"key": CLIENT_ID_KEY, "label": N_("Allegro client ID"), "type": "text", "default": "",
             "description": N_("Client ID of your application registered at apps.developer.allegro.pl.")},
            {"key": CLIENT_SECRET_KEY, "label": N_("Allegro client secret"), "type": "password", "default": "",
             "description": N_("Client secret of the same application. Stored encrypted.")},
            {"key": REFRESH_TOKEN_KEY, "label": N_("Allegro refresh token"), "type": "password", "default": "",
             "description": N_("Optional. A refresh token you already have; otherwise connect the account from the Allegro page. Stored encrypted.")},
            {"key": REDIRECT_URI_KEY, "label": N_("Allegro redirect URI"), "type": "text", "default": "",
             "description": N_("The redirect URI registered for the application. Used when connecting the account.")},
            {"key": SANDBOX_KEY, "label": N_("Use the Allegro sandbox"), "type": "boolean", "default": False,
             "description": N_("Talk to the Allegro sandbox (allegrosandbox.pl) instead of the real marketplace.")},
            {"key": MARKETPLACE_KEY, "label": N_("Allegro marketplace"), "type": "text", "default": "",
             "description": N_("Optional. Import only this marketplace: allegro-pl, allegro-cz, allegro-sk, allegro-hu or allegro-business-pl. Empty imports all.")},
            {"key": INITIAL_DAYS_KEY, "label": N_("First import: days back"), "type": "text", "default": "7",
             "description": N_("How many days of orders the first import reads. From 1 to 30.")},
        ]
