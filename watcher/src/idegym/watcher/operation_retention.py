"""Drain operation retention in bounded batches, independently of pod cleanup."""

import asyncio
from typing import Optional

from idegym.api.config import WatcherConfig
from idegym.api.type import Duration
from idegym.orchestrator.database.database import get_db_session
from idegym.orchestrator.database.models import current_time_millis
from idegym.orchestrator.database.operation_retention import (
    delete_finished_operations,
    expire_operation_payloads,
    oldest_retained_finish_times,
    set_local_timeouts,
)
from idegym.utils.logging import get_logger
from opentelemetry.metrics import Meter

logger = get_logger(__name__)

# A retention batch should give way to API writers, not queue behind them.
LOCK_TIMEOUT_MS = 500


class OperationRetentionMetrics:
    def __init__(self, meter: Meter) -> None:
        self.rows = meter.create_counter(
            "idegym.watcher.operation_retention.rows",
            unit="count",
            description="Operations deleted (metadata) or cleared (payload) by retention",
        )
        self.failures = meter.create_counter(
            "idegym.watcher.operation_retention.failures",
            unit="count",
            description="Retention batches that failed",
        )
        self.oldest_age = meter.create_gauge(
            "idegym.watcher.operation_retention.oldest_age",
            unit="s",
            description="Age of the oldest finished operation still awaiting deletion or payload expiry",
        )


def _millis(duration: Duration) -> int:
    return int(duration.total_seconds() * 1000)


async def _run_action(config: WatcherConfig, metrics: OperationRetentionMetrics, action: str, batch) -> int:
    try:
        async with get_db_session() as db, db.begin():
            await set_local_timeouts(
                db,
                statement_timeout_ms=_millis(config.operation_retention_statement_timeout),
                lock_timeout_ms=LOCK_TIMEOUT_MS,
            )
            rows = await batch(db)
    except Exception:
        metrics.failures.add(1, {"action": action})
        logger.exception("Operation retention batch failed", action=action)
        return 0
    logger.debug("Operation retention batch committed", action=action, rows=rows)
    if rows:
        metrics.rows.add(rows, {"action": action})
        logger.info("Operation retention processed rows", action=action, rows=rows)
    return rows


def _age_seconds(oldest: Optional[int], now: int) -> float:
    return 0 if oldest is None else max(now - oldest, 0) / 1000


async def _record_oldest_age(config: WatcherConfig, metrics: OperationRetentionMetrics, now: int) -> None:
    try:
        async with get_db_session() as db, db.begin():
            oldest_metadata, oldest_payload = await oldest_retained_finish_times(db)
    except Exception:
        logger.exception("Reading the oldest retained operation failed")
        return
    metrics.oldest_age.set(_age_seconds(oldest_metadata, now), {"kind": "metadata"})
    if config.operation_payload_expiration_enabled:
        metrics.oldest_age.set(_age_seconds(oldest_payload, now), {"kind": "payload"})


async def retain_operations_once(config: WatcherConfig, metrics: OperationRetentionMetrics, now: int) -> bool:
    """Run one batch per enabled action. Return whether any batch came back full."""
    batch_size = config.operation_retention_batch_size
    metadata_cutoff = now - _millis(config.request_max_age)

    async def delete_batch(db):
        return await delete_finished_operations(db, finished_before=metadata_cutoff, batch_size=batch_size)

    async def expire_batch(db):
        return await expire_operation_payloads(
            db,
            finished_before=now - _millis(config.operation_payload_max_age),
            finished_since=metadata_cutoff,
            expired_at=now,
            batch_size=batch_size,
        )

    full = await _run_action(config, metrics, "metadata", delete_batch) == batch_size
    if config.operation_payload_expiration_enabled:
        full |= await _run_action(config, metrics, "payload", expire_batch) == batch_size

    await _record_oldest_age(config, metrics, now)
    return full


async def run_operation_retention(config: WatcherConfig, metrics: OperationRetentionMetrics) -> None:
    """Loop forever: pause briefly while batches come back full, otherwise sleep cleanup_interval."""
    while True:
        full = False
        try:
            full = await retain_operations_once(config, metrics, current_time_millis())
        except Exception:
            logger.exception("Operation retention pass failed")
        delay = config.operation_retention_pause if full else config.cleanup_interval
        await asyncio.sleep(delay.total_seconds())
