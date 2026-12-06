"""Persistence of the plugin tables (SRP: queries only)."""

import hashlib
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.core.security import decrypt_field, encrypt_field
from app.core.utils import utc_now
from app.plugins.allegro.models import AllegroShipmentORM, AllegroSyncStateORM


def fingerprint(seed: str) -> str:
    return hashlib.sha256((seed or "").encode("utf-8")).hexdigest()


class SyncStateRepository:
    def __init__(self, db: Session):
        self.db = db

    def get(self) -> AllegroSyncStateORM:
        row = self.db.query(AllegroSyncStateORM).order_by(AllegroSyncStateORM.id).first()
        if row is None:
            row = AllegroSyncStateORM(unmatched_skus=[])
            self.db.add(row)
            self.db.flush()
        return row

    def record(self, cursor: Optional[str], summary: Dict[str, Any], error: Optional[str], now: Optional[datetime] = None) -> None:
        row = self.get()
        row.cursor = cursor
        row.last_run_at = now or utc_now()
        row.imported, row.duplicates = summary.get("imported", 0), summary.get("duplicates", 0)
        row.skipped, row.failed = summary.get("skipped", 0), summary.get("failed", 0)
        row.unmatched_skus = list(summary.get("unmatched_skus", []))
        row.last_error = (error or None) and str(error)[:500]
        row.last_ok = 0 if (error or row.failed) else 1
        self.db.commit()


class DbRefreshTokenStore:
    """``IRefreshTokenStore`` over the sync state; the settings token is only the seed."""

    def __init__(self, repo: SyncStateRepository, seed: str):
        self._repo, self._seed = repo, seed

    def load(self) -> str:
        row = self._repo.get()
        if row.refresh_token and row.seed_fingerprint == fingerprint(self._seed):
            return (decrypt_field(row.refresh_token) or "").strip()
        return self._seed

    def save(self, refresh_token: str) -> None:
        row = self._repo.get()
        row.refresh_token = encrypt_field(refresh_token)
        row.seed_fingerprint = fingerprint(self._seed)
        self._repo.db.commit()


class ShipmentRepository:
    def __init__(self, db: Session):
        self.db = db

    def for_order(self, order_id: int) -> Optional[AllegroShipmentORM]:
        return self.db.query(AllegroShipmentORM).filter(AllegroShipmentORM.order_id == order_id).first()

    def add(self, order_id: int, waybill: str, carrier: str) -> AllegroShipmentORM:
        row = AllegroShipmentORM(order_id=order_id, waybill=waybill[:120], carrier=(carrier or "")[:80])
        self.db.add(row)
        self.db.commit()
        return row
