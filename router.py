"""HTTP adapter of the Allegro plugin, mounted under /api/v1/plugins/allegro (staff only)."""

import secrets
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.permissions import require_permission
from app.db.session import get_db
from app.plugins.allegro import core_adapter as core
from app.plugins.allegro import runtime
from app.plugins.allegro.auth import TokenProvider
from app.plugins.allegro.config import AllegroConfig
from app.plugins.allegro.errors import AllegroAuthError, AllegroError, AllegroNotConfiguredError
from app.plugins.allegro.importer import OrderImportService
from app.plugins.allegro.repository import SyncStateRepository
from app.plugins.allegro.shipments import ShipmentNotifier

router = APIRouter(prefix="/allegro", tags=["Plugin: Allegro"])

MANAGE_PERMISSION = "orders:manage"


class CodeBody(BaseModel):
    code: str = Field(min_length=1, max_length=2000)


class ShipmentBody(BaseModel):
    waybill: str = Field(default="", max_length=64)
    carrier: str = Field(default="", max_length=80)


def get_config(db: Session = Depends(get_db)) -> AllegroConfig:
    return core.config_of(db)


def get_import_service(db: Session = Depends(get_db), config: AllegroConfig = Depends(get_config)) -> OrderImportService:
    return runtime.import_service(db, config)


def get_notifier(db: Session = Depends(get_db), config: AllegroConfig = Depends(get_config)) -> ShipmentNotifier:
    return runtime.notifier(db, config)


def get_tokens(db: Session = Depends(get_db), config: AllegroConfig = Depends(get_config)) -> TokenProvider:
    return runtime.tokens_for(db, config)


def _http_error(exc: AllegroError) -> HTTPException:
    if isinstance(exc, (AllegroNotConfiguredError, AllegroAuthError)):
        return HTTPException(status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc))


def _require_configured(config: AllegroConfig) -> None:
    if not config.configured:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Allegro is not configured.")


@router.get("/status", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def sync_status(db: Session = Depends(get_db), config: AllegroConfig = Depends(get_config)) -> Dict[str, Any]:
    row = SyncStateRepository(db).get()
    return {
        "configured": config.configured,
        "authorized": bool(row.refresh_token or config.refresh_token),
        "sandbox": config.sandbox,
        "marketplace": config.marketplace,
        "cursor": row.cursor,
        "last_run_at": row.last_run_at.isoformat() if row.last_run_at else None,
        "last_ok": bool(row.last_ok),
        "imported": row.imported, "duplicates": row.duplicates, "skipped": row.skipped, "failed": row.failed,
        "unmatched_skus": list(row.unmatched_skus or []),
        "last_error": row.last_error,
    }


@router.post("/import", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def import_orders(config: AllegroConfig = Depends(get_config), service: OrderImportService = Depends(get_import_service)) -> Dict[str, Any]:
    _require_configured(config)
    report = service.run()
    return report.as_dict()


@router.get("/auth/url", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def authorize_url(tokens: TokenProvider = Depends(get_tokens)) -> Dict[str, str]:
    state = secrets.token_urlsafe(16)
    try:
        return {"url": tokens.authorize_url(state), "state": state}
    except AllegroError as exc:
        raise _http_error(exc)


@router.post("/auth/exchange", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def exchange_code(body: CodeBody, tokens: TokenProvider = Depends(get_tokens)) -> Dict[str, bool]:
    try:
        tokens.exchange_code(body.code.strip())
    except AllegroError as exc:
        raise _http_error(exc)
    return {"authorized": True}


@router.post("/orders/{order_id}/shipment", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def confirm_shipment(order_id: int, body: Optional[ShipmentBody] = None, notifier: ShipmentNotifier = Depends(get_notifier)) -> Dict[str, str]:
    """Send (or resend after a failure) the tracking number of a shipped Allegro order; a waybill may be given by hand."""
    body = body or ShipmentBody()
    try:
        outcome = notifier.notify(order_id, body.waybill.strip(), body.carrier.strip())
    except AllegroError as exc:
        raise _http_error(exc)
    if outcome == "not_allegro":
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="This order does not come from Allegro.")
    return {"result": outcome}
