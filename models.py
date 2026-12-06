"""Tables owned by the plugin: the sync state (one row) and the shipments already confirmed to Allegro."""

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String, Text

from app.core.utils import utc_now
from app.db.base import Base


class AllegroSyncStateORM(Base):
    __tablename__ = "allegro_sync_state"

    id = Column(Integer, primary_key=True, autoincrement=True)
    cursor = Column(String(40), nullable=True)               # ISO instant: orders updated since then are fetched next
    last_run_at = Column(DateTime, nullable=True)
    last_ok = Column(Integer, nullable=False, default=0)    # 1 when the last run finished without failures
    imported = Column(Integer, nullable=False, default=0)
    duplicates = Column(Integer, nullable=False, default=0)
    skipped = Column(Integer, nullable=False, default=0)
    failed = Column(Integer, nullable=False, default=0)
    unmatched_skus = Column(JSON, nullable=False, default=list)
    last_error = Column(Text, nullable=True)
    refresh_token = Column(Text, nullable=True)              # encrypted; Allegro rotates it on every refresh
    seed_fingerprint = Column(String(64), nullable=True)     # which settings token the stored one came from
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)


class AllegroShipmentORM(Base):
    __tablename__ = "allegro_shipments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    waybill = Column(String(120), nullable=False)
    carrier = Column(String(80), nullable=True)
    sent_at = Column(DateTime, nullable=False, default=utc_now)
