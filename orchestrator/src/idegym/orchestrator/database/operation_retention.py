"""Bounded retention of finished async operations.

Every function runs in the caller's transaction and never commits. All timestamps are epoch
milliseconds, and every cutoff is strict. Request and result payloads are never bound or
returned, so a database error raised from here cannot carry them into a log.
"""

from typing import Optional

from idegym.orchestrator.database.models import TERMINAL_OPERATION_PREDICATE
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_PAYLOAD_RETENTION_PREDICATE = f"{TERMINAL_OPERATION_PREDICATE} AND payloads_expired_at IS NULL"

# The predicates are inlined so the planner can match the partial indexes from migration 006.
# SKIP LOCKED lets concurrent cleaners claim disjoint batches instead of queueing on each other.
_DELETE_CANDIDATES_SQL = (
    f"SELECT id FROM async_operations WHERE {TERMINAL_OPERATION_PREDICATE} AND finished_at < :finished_before "
    "ORDER BY finished_at, id LIMIT :batch_size FOR UPDATE SKIP LOCKED"
)

_EXPIRE_CANDIDATES_SQL = (
    f"SELECT id FROM async_operations WHERE {_PAYLOAD_RETENTION_PREDICATE} "
    "AND finished_at < :finished_before AND finished_at >= :finished_since "
    "ORDER BY finished_at, id LIMIT :batch_size FOR UPDATE SKIP LOCKED"
)

_DELETE_FINISHED_OPERATIONS = text(
    f"WITH candidates AS ({_DELETE_CANDIDATES_SQL}) DELETE FROM async_operations WHERE id IN (SELECT id FROM candidates)"
)

_EXPIRE_OPERATION_PAYLOADS = text(
    f"WITH candidates AS ({_EXPIRE_CANDIDATES_SQL}) "
    "UPDATE async_operations SET request = NULL, result = NULL, payloads_expired_at = :expired_at "
    "WHERE id IN (SELECT id FROM candidates)"
)

_OLDEST_RETAINED_FINISH_TIMES = text(
    f"SELECT (SELECT min(finished_at) FROM async_operations WHERE {TERMINAL_OPERATION_PREDICATE}), "
    f"(SELECT min(finished_at) FROM async_operations WHERE {_PAYLOAD_RETENTION_PREDICATE})"
)


async def set_local_timeouts(db: AsyncSession, *, statement_timeout_ms: int, lock_timeout_ms: int) -> None:
    """Bound every statement of the current transaction; the settings end with it."""
    # SET LOCAL takes no bind parameters, so the values go through set_config(..., is_local => true).
    await db.execute(
        text(
            "SELECT set_config('statement_timeout', :statement_timeout, true), set_config('lock_timeout', :lock_timeout, true)"
        ),
        {"statement_timeout": str(statement_timeout_ms), "lock_timeout": str(lock_timeout_ms)},
    )


async def delete_finished_operations(db: AsyncSession, *, finished_before: int, batch_size: int) -> int:
    """Delete up to batch_size terminal operations finished before the cutoff, oldest first."""
    _check_batch_size(batch_size)
    result = await db.execute(
        _DELETE_FINISHED_OPERATIONS, {"finished_before": finished_before, "batch_size": batch_size}
    )
    return result.rowcount or 0


async def expire_operation_payloads(
    db: AsyncSession, *, finished_before: int, finished_since: int, expired_at: int, batch_size: int
) -> int:
    """
    Clear request and result of up to batch_size terminal operations finished in [finished_since, finished_before).

    Rows finished before finished_since are left alone: they are due for deletion, and rewriting them first
    would only add write load.
    """
    _check_batch_size(batch_size)
    result = await db.execute(
        _EXPIRE_OPERATION_PAYLOADS,
        {
            "finished_before": finished_before,
            "finished_since": finished_since,
            "expired_at": expired_at,
            "batch_size": batch_size,
        },
    )
    return result.rowcount or 0


async def oldest_retained_finish_times(db: AsyncSession) -> tuple[Optional[int], Optional[int]]:
    """Return the oldest finished_at of all terminal operations and of those whose payloads are still kept."""
    row = (await db.execute(_OLDEST_RETAINED_FINISH_TIMES)).one()
    return row[0], row[1]


def _check_batch_size(batch_size: int) -> None:
    if batch_size < 1:
        raise ValueError(f"batch_size must be positive, got {batch_size}")
