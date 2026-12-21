"""Queue metrics for async operations, read from the database once per cleanup pass."""

from collections.abc import Iterator
from typing import Optional

from idegym.api.orchestrator.operations import AsyncOperationStatus
from idegym.orchestrator.database.database import OperationQueueStats, operation_queue_stats
from idegym.utils.logging import get_logger
from opentelemetry.metrics import CallbackOptions, Meter, Observation, get_meter
from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger(__name__)


class OperationMetrics:
    """Gauges read the last snapshot; counters advance by what finished since the previous pass."""

    def __init__(self, meter: Meter) -> None:
        self.snapshot: list[OperationQueueStats] = []
        self.last_scan: Optional[int] = None
        self.expired_passes = 0

        meter.create_observable_gauge(
            "idegym.operations.active",
            callbacks=[self._observe_active],
            unit="{operation}",
            description="Operations waiting for or holding a lease",
        )
        meter.create_observable_gauge(
            "idegym.operations.oldest_active_age",
            callbacks=[self._observe_oldest_active_age],
            unit="s",
            description="Age of the oldest operation that has not finished",
        )
        meter.create_observable_gauge(
            "idegym.operations.expired_leases",
            callbacks=[self._observe_expired_leases],
            unit="{operation}",
            description="Active operations whose lease ran out and that no orchestrator has reclaimed",
        )
        meter.create_observable_gauge(
            "idegym.operations.retrying",
            callbacks=[self._observe_retrying],
            unit="{operation}",
            description="Active operations that have been claimed more than once",
        )
        self.failed = meter.create_counter(
            "idegym.operations.failed", unit="{operation}", description="Operations that ended FAILED"
        )
        self.retries = meter.create_counter(
            "idegym.operations.retries",
            unit="{operation}",
            description="Claims beyond the first of finished operations",
        )

    def _observe_active(self, _options: CallbackOptions) -> Iterator[Observation]:
        for stats in self.snapshot:
            for status, value in (
                (AsyncOperationStatus.SCHEDULED, stats.scheduled),
                (AsyncOperationStatus.IN_PROGRESS, stats.in_progress),
            ):
                yield Observation(value, {"request_type": stats.request_type, "status": str(status)})

    def _observe_oldest_active_age(self, _options: CallbackOptions) -> Iterator[Observation]:
        for stats in self.snapshot:
            yield Observation(stats.oldest_active_ms / 1000, {"request_type": stats.request_type})

    def _observe_expired_leases(self, _options: CallbackOptions) -> Iterator[Observation]:
        for stats in self.snapshot:
            yield Observation(stats.expired_leases, {"request_type": stats.request_type})

    def _observe_retrying(self, _options: CallbackOptions) -> Iterator[Observation]:
        for stats in self.snapshot:
            yield Observation(stats.retrying, {"request_type": stats.request_type})


_metrics = OperationMetrics(get_meter(__name__))


async def record_operation_metrics(db: AsyncSession, current_time: int) -> None:
    """Refresh the queue metrics. A failure is logged and leaves the pass going."""
    metrics = _metrics
    try:
        # The first pass has no earlier scan: an empty window, so nothing finished before the start is counted.
        since = current_time if metrics.last_scan is None else metrics.last_scan
        stats = await operation_queue_stats(db, now=current_time, finished_since=since)
        # Release the read transaction; the pass shares this connection with its advisory lock.
        await db.commit()
    except Exception:
        logger.exception("Error collecting async operation metrics")
        await db.rollback()
        return

    for row in stats:
        attributes = {"request_type": row.request_type}
        metrics.failed.add(row.failed_since, attributes)
        metrics.retries.add(row.retries_since, attributes)
    metrics.snapshot = stats
    metrics.last_scan = current_time

    expired = sum(row.expired_leases for row in stats)
    metrics.expired_passes = metrics.expired_passes + 1 if expired else 0
    if metrics.expired_passes >= 2:
        logger.warning(
            "Operation leases stay expired across cleanup passes; no orchestrator is reclaiming them",
            expired_leases=expired,
        )
