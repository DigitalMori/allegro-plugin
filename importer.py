"""Import service: fetch the orders changed since the cursor and hand them to the core port (SRP: orchestration).

Idempotency comes from the core (``(source, reference)`` is unique), so an order can be offered again safely. That is
how failures are retried: the cursor never moves past an order that could not be imported (but never back more
than ``MAX_LOOKBACK``, so one permanently broken order cannot make every run re-read weeks of history).
"""

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol

from app.core.exceptions import BusinessRuleViolationError, DomainValidationError
from app.plugins.allegro.errors import AllegroError, InvalidOrder, SkippedOrder
from app.services.marketplace.models import ExternalOrder, ImportResult, UnmatchedSkuError

logger = logging.getLogger(__name__)

MAX_LOOKBACK = timedelta(days=14)


class IOrderSource(Protocol):
    def checkout_forms(self, updated_since: Optional[str] = None) -> Iterable[Dict[str, Any]]: ...


class IOrderMapper(Protocol):
    def map(self, form: Dict[str, Any]) -> ExternalOrder: ...


class IExternalOrderImporter(Protocol):
    def import_order(self, external: ExternalOrder) -> ImportResult: ...


class ISyncState(Protocol):
    def cursor(self) -> Optional[str]: ...

    def record(self, cursor: Optional[str], summary: Dict[str, Any], error: Optional[str]) -> None: ...


@dataclass
class SyncReport:
    imported: int = 0
    duplicates: int = 0
    skipped: int = 0
    failed: int = 0
    unmatched_skus: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)
    error: Optional[str] = None
    cursor: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def parse_instant(value: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def format_instant(moment: datetime) -> str:
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


class OrderImportService:
    def __init__(
        self,
        source: IOrderSource,
        mapper: IOrderMapper,
        importer: IExternalOrderImporter,
        state: ISyncState,
        initial_days: int = 7,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._source, self._mapper, self._importer, self._state = source, mapper, importer, state
        self._initial_days, self._clock = initial_days, clock

    def run(self) -> SyncReport:
        now = self._clock()
        floor = now - MAX_LOOKBACK
        previous = self._state.cursor()
        since = parse_instant(previous) or now - timedelta(days=self._initial_days)
        report = SyncReport(cursor=previous)
        newest: Optional[datetime] = None
        oldest_open: Optional[datetime] = None
        unmatched = set()
        try:
            for form in self._source.checkout_forms(format_instant(since)):
                moment = parse_instant(form.get("updatedAt")) or since
                newest = max(newest, moment) if newest else moment
                if not self._one(form, report, unmatched):
                    oldest_open = min(oldest_open, moment) if oldest_open else moment
        except AllegroError as exc:
            report.error = str(exc)
            logger.warning("Allegro import stopped: %s", exc.__class__.__name__)
            self._state.record(previous, self._summary(report, unmatched), report.error)
            return report
        report.unmatched_skus = sorted(unmatched)
        target = oldest_open if oldest_open is not None else (newest or since)
        report.cursor = format_instant(max(target, floor))
        self._state.record(report.cursor, report.as_dict(), None)
        return report

    @staticmethod
    def _summary(report: SyncReport, unmatched: set) -> Dict[str, Any]:
        report.unmatched_skus = sorted(unmatched)
        return report.as_dict()

    def _one(self, form: Dict[str, Any], report: SyncReport, unmatched: set) -> bool:
        """Handle one order; ``False`` when it must be offered again on the next run."""
        try:
            external = self._mapper.map(form)
        except SkippedOrder:
            report.skipped += 1
            return True
        except InvalidOrder as exc:
            return self._fail(report, str(exc))
        try:
            result = self._importer.import_order(external)
        except UnmatchedSkuError as exc:
            unmatched.update(exc.skus)
            report.failed += 1
            report.problems.append(f"{external.reference}: unknown SKU {', '.join(exc.skus)}")
            return False
        except (BusinessRuleViolationError, DomainValidationError) as exc:
            return self._fail(report, f"{external.reference}: {exc}")
        except Exception as exc:  # one broken order must not stop the batch
            logger.error("Allegro order import failed: %s", exc.__class__.__name__, exc_info=True)
            return self._fail(report, f"{external.reference}: unexpected error")
        if result.duplicate:
            report.duplicates += 1
        else:
            report.imported += 1
        return True

    @staticmethod
    def _fail(report: SyncReport, problem: str) -> bool:
        report.failed += 1
        report.problems.append(problem[:300])
        return False
