"""Run async operations under PostgreSQL leases, so the operations of a process that died are not lost.

The process that accepts an operation claims it in the INSERT that creates it, runs it as a task, and
renews the lease every ``poll_interval`` while the task runs. Every orchestrator process also claims
operations whose lease expired. A type registered with :func:`resumes` is run again through its
handler; any other type, or an operation out of attempts or past its deadline, is failed with the
reason. Leases are per uvicorn process (see ``WORKER_ID``), so the in-memory state here is too.
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Optional

from aiohttp import ClientConnectionError
from fastapi import status
from idegym.api.config import Config, OperationQueueConfig
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.api.orchestrator.servers import ErrorResponse
from idegym.api.type import Duration
from idegym.orchestrator.database.claims import WORKER_ID, Claim, LeaseLostError, current_claim
from idegym.orchestrator.database.database import (
    claim_expired_operations,
    defer_operation,
    get_async_operation,
    get_db_session,
    release_operation_leases,
    renew_operation_leases,
    update_async_operation,
)
from idegym.orchestrator.database.models import ACTIVE_OPERATION_STATUSES, AsyncOperation, current_time_millis
from idegym.utils.logging import get_logger
from kubernetes_asyncio.client import ApiException
from sqlalchemy.exc import DBAPIError, OperationalError

logger = get_logger(__name__)

Resume = Callable[[AsyncOperation, Config], Coroutine[Any, Any, None]]
Abandon = Callable[[AsyncOperation], Awaitable[None]]


@dataclass(frozen=True)
class _Handler:
    resume: Resume
    on_abandon: Optional[Abandon]


@dataclass(frozen=True)
class _Running:
    claim: Claim
    task: asyncio.Task


_handlers: dict[str, _Handler] = {}
_running: dict[int, _Running] = {}
_abandoning: set[asyncio.Task] = set()
# Replaced by run_operation_queue; the defaults serve the operations created before it starts.
_settings = OperationQueueConfig()


def resumes(operation_type: AsyncOperationType, on_abandon: Optional[Abandon] = None):
    """Register the handler that runs an operation of ``operation_type`` again after its lease expired.

    Registering a type declares that running it twice is safe. ``on_abandon`` undoes the side effects
    of an operation that is failed instead of resumed, as the type's own failure handling would.
    """

    def register(resume: Resume) -> Resume:
        _handlers[str(operation_type)] = _Handler(resume=resume, on_abandon=on_abandon)
        return resume

    return register


def new_lease(deadline_ms: Optional[int] = None) -> tuple[int, int]:
    """The ``(lease_expires_at, deadline_at)`` of an operation created now.

    ``deadline_ms`` is how long the operation itself may wait, e.g. a server start's wait timeout;
    the configured deadline applies when it is longer.
    """
    now = current_time_millis()
    budget = _millis(_settings.deadline)
    if deadline_ms is not None:
        budget = max(budget, deadline_ms)
    return now + _millis(_settings.lease_ttl), now + budget


def submit_operation(operation_id: int, operation_type: AsyncOperationType, coroutine: Coroutine) -> asyncio.Task:
    """Run an operation this process has just created, under the claim the creating INSERT took."""
    claim = Claim(operation_id=operation_id, owner=WORKER_ID, attempt=1, replayable=str(operation_type) in _handlers)
    return resume_operation(claim, coroutine)


def resume_operation(claim: Claim, coroutine: Coroutine) -> asyncio.Task:
    task = asyncio.create_task(_run(claim, coroutine), name=f"idegym-operation-{claim.operation_id}")
    _running[claim.operation_id] = _Running(claim=claim, task=task)
    task.add_done_callback(lambda done: _forget(claim.operation_id, done))
    return task


async def _run(claim: Claim, coroutine: Coroutine) -> None:
    # The task runs in a copy of the creator's context, so this claim is seen only by the operation.
    current_claim.set(claim)
    try:
        await coroutine
    except LeaseLostError as error:
        logger.warning("Stopped an operation another process took over", operation_id=claim.operation_id, error=error)
    except Exception:
        logger.exception("Operation failed outside its own error handling", operation_id=claim.operation_id)


def _forget(operation_id: int, task: asyncio.Task) -> None:
    # A newer claim of the same operation may have replaced this task already.
    running = _running.get(operation_id)
    if running is not None and running.task is task:
        del _running[operation_id]


def is_transient_error(error: BaseException) -> bool:
    """Whether running the operation again later may succeed where this attempt failed."""
    if isinstance(error, ApiException):
        return error.status in (408, 429) or (error.status or 0) >= 500
    if isinstance(error, DBAPIError):
        return isinstance(error, OperationalError) or error.connection_invalidated
    return isinstance(error, (ClientConnectionError, ConnectionError))


async def retry_later(error: BaseException) -> bool:
    """Hand the current operation back to be run again after a backoff, if ``error`` deserves it.

    Only a replayable operation that failed transiently and has attempts left is deferred. True means
    it was, and the caller must skip its failure handling, which would undo what the retry builds on.
    Raises :class:`LeaseLostError` when another process holds the operation by now.
    """
    claim = current_claim.get()
    if claim is None or not claim.replayable or not is_transient_error(error):
        return False
    if claim.attempt >= _settings.max_attempts:
        return False

    retry_at = current_time_millis() + _millis(_settings.retry_backoff * 2 ** (claim.attempt - 1))
    async with get_db_session() as db:
        deferred = await defer_operation(
            db, claim.operation_id, claim.owner, claim.attempt, retry_at, f"{type(error).__name__}: {error}"
        )
    if not deferred:
        raise LeaseLostError(f"Operation {claim.operation_id} is no longer held by {claim.owner}; not retrying it")
    logger.warning(
        "Operation failed transiently; retrying it later",
        operation_id=claim.operation_id,
        attempt=claim.attempt,
        max_attempts=_settings.max_attempts,
        retry_at=retry_at,
        error=f"{type(error).__name__}: {error}",
    )
    return True


async def run_operation_queue(config: Config) -> None:
    """Every ``poll_interval``, renew the leases of this process's operations and claim expired ones."""
    global _settings
    _settings = config.orchestrator.operations
    while True:
        await asyncio.sleep(_settings.poll_interval.total_seconds())
        try:
            await _renew_leases()
        except Exception:
            logger.exception("Failed to renew operation leases")
        try:
            await _reclaim(config)
        except Exception:
            logger.exception("Failed to claim expired operations")


async def stop_operation_queue() -> None:
    """Cancel this process's operations and expire their leases, so another process claims them at once.

    If this never runs, the leases simply expire after ``lease_ttl``.
    """
    tasks = [running.task for running in _running.values()] + list(_abandoning)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    try:
        async with get_db_session() as db:
            released = await release_operation_leases(db, WORKER_ID, current_time_millis())
        logger.info("Released operation leases", owner=WORKER_ID, released=released, cancelled=len(tasks))
    except Exception:
        logger.exception("Failed to release operation leases; they expire after the lease TTL", owner=WORKER_ID)


async def _renew_leases() -> None:
    held = {operation_id: running for operation_id, running in _running.items() if not running.task.done()}
    if not held:
        return
    async with get_db_session() as db:
        renewed = await renew_operation_leases(db, WORKER_ID, held.keys(), current_time_millis() + _ttl_ms())
        for operation_id, running in held.items():
            if operation_id in renewed:
                continue
            # Not renewed also when the task just finished or deferred the operation, and is still
            # running what follows; only a takeover cancels it.
            operation = await get_async_operation(db, operation_id)
            if _taken_over(operation, running.claim):
                logger.warning(
                    "Lost the lease on an operation; cancelling it",
                    operation_id=operation_id,
                    owner=operation.lease_owner,
                    attempt=operation.attempts,
                )
                running.task.cancel()
        await db.commit()


def _taken_over(operation: Optional[AsyncOperation], claim: Claim) -> bool:
    return (
        operation is not None
        and operation.status in ACTIVE_OPERATION_STATUSES
        and operation.lease_owner is not None
        and (operation.lease_owner, operation.attempts) != (claim.owner, claim.attempt)
    )


async def _reclaim(config: Config) -> None:
    now = current_time_millis()
    async with get_db_session() as db:
        claimed = await claim_expired_operations(db, WORKER_ID, now, now + _ttl_ms(), _settings.reclaim_batch_size)
    # The claims are committed before any handler starts, and no session stays open while one runs.
    for operation in claimed:
        handler = _handlers.get(operation.request_type)
        claim = Claim(
            operation_id=operation.id, owner=WORKER_ID, attempt=operation.attempts, replayable=handler is not None
        )
        try:
            failure = _abandon_reason(operation, handler is not None, now)
            if failure is None:
                logger.info("Resuming an operation", operation_id=operation.id, attempt=operation.attempts)
                resume_operation(claim, handler.resume(operation, config))
            else:
                await _abandon(operation, claim, handler, *failure)
        except Exception:
            # Left claimed; the lease expires and the next claim counts one more attempt.
            logger.exception("Failed to take over an operation", operation_id=operation.id)


def _abandon_reason(operation: AsyncOperation, replayable: bool, now: int) -> Optional[tuple[int, str]]:
    name = f"Operation {operation.id} ({operation.request_type})"
    previous = operation.orchestrator_pod or "an orchestrator process"
    last_error = f" Last error: {operation.last_error}" if operation.last_error else ""
    if not replayable:
        body = (
            f"{name} was interrupted when {previous} stopped running it, and was not replayed: "
            f"{operation.request_type} is not safe to run twice. Send the request again if it is still needed."
        )
        return status.HTTP_500_INTERNAL_SERVER_ERROR, body + last_error
    if operation.attempts > _settings.max_attempts:
        body = (
            f"{name} failed after {operation.attempts - 1} attempts, the most allowed "
            f"(IDEGYM_OPERATIONS_MAX_ATTEMPTS), last run by {previous}."
        )
        return status.HTTP_500_INTERNAL_SERVER_ERROR, body + last_error
    if operation.deadline_at is not None and now > operation.deadline_at:
        body = (
            f"{name} passed its deadline after {operation.attempts - 1} attempts, last run by {previous}, "
            f"and was not run again."
        )
        return status.HTTP_504_GATEWAY_TIMEOUT, body + last_error
    return None


async def _abandon(
    operation: AsyncOperation, claim: Claim, handler: Optional[_Handler], status_code: int, body: str
) -> None:
    async with get_db_session() as db:
        failed = await update_async_operation(
            db,
            operation.id,
            AsyncOperationStatus.FAILED,
            result=ErrorResponse(status_code=status_code, body=body),
            lease_owner=claim.owner,
            attempt=claim.attempt,
        )
    if failed is None:
        return
    logger.warning("Failed an operation instead of resuming it", operation_id=operation.id, reason=body)
    if handler is not None and handler.on_abandon is not None:
        # Off the loop: a slow cleanup must not delay renewing the leases this process holds.
        task = asyncio.create_task(handler.on_abandon(operation), name=f"idegym-abandon-{operation.id}")
        _abandoning.add(task)
        task.add_done_callback(_after_abandon)


def _after_abandon(task: asyncio.Task) -> None:
    _abandoning.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.error("Cleanup of an abandoned operation failed", exc_info=task.exception())


def _ttl_ms() -> int:
    return _millis(_settings.lease_ttl)


def _millis(duration: Duration) -> int:
    return int(duration.total_seconds() * 1000)
