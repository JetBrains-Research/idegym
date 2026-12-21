import asyncio
import os
import random
import time

from idegym.api.config import WatcherConfig
from idegym.api.status import Status
from idegym.api.type import Duration
from idegym.backend.utils.image_builder.status import get_build_status
from idegym.backend.utils.kubernetes_client import clean_up_server
from idegym.backend.utils.utils import log_exceptions
from idegym.orchestrator.database import database
from idegym.orchestrator.database.database import (
    acquire_advisory_lock,
    get_clients_by_status,
    get_idegym_servers_by_status,
    mark_stale_async_operations_as_finished,
    release_advisory_lock,
    update_client_heartbeat,
    update_idegym_server_heartbeat,
    update_job_status,
)
from idegym.orchestrator.database.models import AvailabilityStatus, JobStatusRecord
from idegym.orchestrator.nodes_holder import change_number_of_spun_nodes
from idegym.utils.logging import get_logger
from idegym.watcher.crash_detector import detect_crashed_servers
from idegym.watcher.operation_metrics import record_operation_metrics
from idegym.watcher.reconcile import reconcile_rule_usage, reconcile_sandboxes
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger(__name__)

CLEANUP_ADVISORY_LOCK_ID = 16082
DEFAULT_ORPHAN_GRACE = Duration(minutes=2)


@log_exceptions("Error cleaning up servers", logger, swallow=True)
async def cleanup_servers(db: AsyncSession, current_time: int, inactive_timeout: Duration, finished_timeout: Duration):
    """
    Remove servers that have exceeded their inactivity or finished-state timeout.
    FINISHED servers use a separate (typically shorter) timeout from ALIVE/REUSED ones.
    """
    statuses = {AvailabilityStatus.ALIVE, AvailabilityStatus.FINISHED, AvailabilityStatus.REUSED}
    servers = await get_idegym_servers_by_status(db, statuses)
    await db.commit()  # Release the read transaction before the Kubernetes calls below.
    logger.debug(f"Found {len(servers)} IdeGYM servers in database with availability in {statuses}")

    for server in servers:
        time_since_last_heartbeat = current_time - server.last_heartbeat_time
        timeout = finished_timeout if server.availability == AvailabilityStatus.FINISHED else inactive_timeout
        timeout = int(timeout.total_seconds() * 1000)

        logger.debug(
            f"Checking IdeGYM server {server.generated_name} with status {server.availability} "
            f"(active: {time_since_last_heartbeat / 1000 / 60:.2f} minutes ago)"
        )

        # An explicit keepalive is the client saying it still holds this server. Request activity
        # is only a proxy for that, and a bad one while an agent thinks or a build runs.
        if server.keepalive_until and server.keepalive_until > current_time:
            logger.debug(
                "Skipping IdeGYM server held by keepalive",
                server=server.generated_name,
                minutes=round((server.keepalive_until - current_time) / 1000 / 60, 2),
            )
            continue

        if time_since_last_heartbeat > timeout:
            logger.info(
                f"Removing IdeGYM server {server.generated_name} with status {server.availability}"
                f" (inactive for {time_since_last_heartbeat / 1000 / 60:.2f} minutes)"
            )

            try:
                await clean_up_server(name=server.generated_name, namespace=server.namespace)
                logger.info(f"Successfully removed IdeGYM server {server.generated_name}")

                await update_idegym_server_heartbeat(db, server.id, AvailabilityStatus.KILLED)
                logger.info(f"Updated IdeGYM server {server.generated_name} status to KILLED")
            except Exception:
                # Whatever went wrong, the pods may still exist. DELETION_FAILED keeps the quota counted
                # until reconciliation sees the Deployment gone.
                logger.exception(f"Error removing IdeGYM server {server.generated_name}")
                try:
                    await db.rollback()
                    await update_idegym_server_heartbeat(db, server.id, AvailabilityStatus.DELETION_FAILED)
                    logger.info(f"Updated IdeGYM server {server.generated_name} status to DELETION_FAILED")
                except Exception:
                    logger.exception(f"Error recording the failed deletion of IdeGYM server {server.generated_name}")


@log_exceptions("Error cleaning up clients", logger, swallow=True)
async def cleanup_clients(db: AsyncSession, current_time: int, inactive_timeout: Duration):
    """Remove clients that have been inactive or finished beyond the configured timeout."""
    statuses = {AvailabilityStatus.ALIVE, AvailabilityStatus.FINISHED}
    clients = await get_clients_by_status(db, statuses)
    logger.info(f"Found {len(clients)} clients in database with availability in {statuses}")

    for client in clients:
        time_since_last_heartbeat = current_time - client.last_heartbeat_time
        timeout = int(inactive_timeout.total_seconds() * 1000)

        logger.debug(
            f"Checking client {client.id} (last active: {time_since_last_heartbeat / 1000 / 60:.2f} minutes ago)",
            client_name=client.name,
            status=client.availability,
        )

        if time_since_last_heartbeat > timeout:
            logger.info(
                f"Client {client.id} is inactive (inactive for {time_since_last_heartbeat / 1000 / 60:.2f} minutes)",
                client_name=client.name,
                status=client.availability,
            )

            try:
                new_status = (
                    AvailabilityStatus.KILLED
                    if client.availability == AvailabilityStatus.ALIVE
                    else AvailabilityStatus.STOPPED
                )
                had_error = await change_number_of_spun_nodes(client_id=client.id, namespace=client.namespace)
                if had_error:
                    new_status = AvailabilityStatus.DELETION_FAILED
                    logger.info(f"Failed to release nodes for client {client.id}")

                await update_client_heartbeat(db, client.id, new_status)
                logger.info(f"Updated client {client.id} status to {new_status}")
            except Exception:
                logger.exception(
                    f"Error processing inactive client {client.id}", client_name=client.name, status=client.availability
                )
                await update_client_heartbeat(db, client.id, AvailabilityStatus.DELETION_FAILED)
                logger.info(f"Updated client {client.id} status to DELETION_FAILED")


@log_exceptions("Error cleaning up async operations", logger, swallow=True)
async def cleanup_requests(db: AsyncSession, current_time: int, stale_inprogress: Duration):
    """Mark stale IN_PROGRESS async operations as FINISHED_BY_WATCHER."""

    await mark_stale_async_operations_as_finished(db, current_time, stale_inprogress)


@log_exceptions("Error checking orphaned builds", logger, swallow=True)
async def check_orphaned_builds(db: AsyncSession):
    """
    Reconcile builds through the backend named by their persisted build context.

    This handles the case where monitor_image_building_job failed or the orchestrator restarted
    before it could record the final status. A record with no build context predates the column
    and stays IN_PROGRESS here; only the orchestrator's own monitor can still finish it.
    """
    query = select(JobStatusRecord).filter(JobStatusRecord.status == Status.IN_PROGRESS)
    result = await db.execute(query)
    in_progress_jobs = result.scalars().all()

    logger.debug(f"Found {len(in_progress_jobs)} jobs marked as IN_PROGRESS in database")

    for job_record in in_progress_jobs:
        if not job_record.build_context:
            continue
        job_name = job_record.job_name
        try:
            build_status = await get_build_status(job_record.build_context)

            if build_status != Status.IN_PROGRESS:
                logger.warning(
                    f"Orphaned job detected: '{job_name}' is IN_PROGRESS in DB but {build_status} in its build backend. Updating..."
                )
                await update_job_status(
                    db, job_name, status=build_status, tag=job_record.tag, request_id=job_record.request_id
                )
                logger.info(f"Updated orphaned job '{job_name}' status to {build_status}")
        except Exception:
            logger.exception(f"Error checking status for job '{job_name}'")


async def _reconcile(db: AsyncSession, what: str, step):
    # Reconciliation must never stop the request and build cleanup that follows it.
    try:
        await step
    except Exception:
        logger.exception(f"Error reconciling {what}")
        await db.rollback()


async def perform_cleanup_operations(
    db: AsyncSession,
    current_time: int,
    inactive_timeout: Duration,
    finished_timeout: Duration,
    requests_stale: Duration,
    crash_detection_enabled: bool = True,
    namespace: str = "idegym",
    orphan_reconcile_enabled: bool = True,
    orphan_grace: Duration = DEFAULT_ORPHAN_GRACE,
    reconcile_batch_size: int = 100,
    usage_reconcile_enabled: bool = True,
):
    # TODO: Parallelize these operations, but be aware of database sessions
    if crash_detection_enabled:
        await detect_crashed_servers(db)
    await cleanup_clients(db, current_time=current_time, inactive_timeout=inactive_timeout)
    await cleanup_servers(
        db, current_time=current_time, inactive_timeout=inactive_timeout, finished_timeout=finished_timeout
    )
    if orphan_reconcile_enabled:
        await _reconcile(db, "sandboxes", reconcile_sandboxes(db, {namespace}, orphan_grace, reconcile_batch_size))
    if usage_reconcile_enabled:
        await _reconcile(db, "rule usage", reconcile_rule_usage(db))
    await cleanup_requests(db, current_time, requests_stale)
    await record_operation_metrics(db, current_time)
    await check_orphaned_builds(db)


async def _wait_for_jitter():
    # Randomized jitter to avoid synchronized retries across replicas when the lock is contended.
    jitter = random.uniform(0.2, 1.0)
    logger.info(f"Cleanup is already running in another process. Skipping this iteration. Adding jitter {jitter:.2f}s")
    await asyncio.sleep(jitter)


async def cleanup_inactive_pods(watcher_config: WatcherConfig):
    """
    Background loop that periodically removes inactive/finished servers and clients.
    Uses a PostgreSQL advisory lock so that only one orchestrator replica performs cleanup at a time.
    """
    while True:
        logger.debug(
            f"Inactive server cleanup timeout: {watcher_config.inactive_timeout}, "
            f"finished server cleanup timeout: {watcher_config.finished_timeout}, "
            f"interval: {watcher_config.cleanup_interval}, "
            f"request stale: {watcher_config.request_stale}"
        )
        await asyncio.sleep(watcher_config.cleanup_interval.total_seconds())
        logger.debug("Checking for inactive and finished IdeGYM servers and clients...")

        current_time = int(time.time() * 1000)

        # The advisory lock belongs to a connection, and every step commits. Pin the session to one
        # connection, or a commit would hand it back to the pool and drop the lock mid-pass.
        async with (
            database.SessionFactory.kw["bind"].connect() as connection,
            AsyncSession(bind=connection, expire_on_commit=False, autoflush=False) as db,
        ):
            lock_acquired = await acquire_advisory_lock(db, CLEANUP_ADVISORY_LOCK_ID)

            if not lock_acquired:
                await _wait_for_jitter()
                continue

            try:
                logger.info("Starting cleanup operations with advisory lock acquired")
                await perform_cleanup_operations(
                    db,
                    current_time,
                    watcher_config.inactive_timeout,
                    watcher_config.finished_timeout,
                    watcher_config.request_stale,
                    crash_detection_enabled=watcher_config.crash_detection_enabled,
                    namespace=os.environ.get("__NAMESPACE", "idegym"),
                    orphan_reconcile_enabled=watcher_config.orphan_reconcile_enabled,
                    orphan_grace=watcher_config.orphan_grace,
                    reconcile_batch_size=watcher_config.reconcile_batch_size,
                    usage_reconcile_enabled=watcher_config.usage_reconcile_enabled,
                )
                logger.info("Completed cleanup operations")
            except Exception:
                logger.exception("Error during cleanup operations")
            finally:
                # A failed statement leaves the transaction aborted, and the unlock would fail in it,
                # leaving the lock held by the pooled connection.
                await db.rollback()
                await release_advisory_lock(db, CLEANUP_ADVISORY_LOCK_ID)
