"""Integration tests for the watcher cleanup loop against a real PostgreSQL instance.

The cleanup functions live in :mod:`idegym.watcher.cleanup` (extracted from the orchestrator).
They are exercised directly against a testcontainers PostgreSQL database; the Kubernetes-facing
helpers they import are mocked in the ``idegym.watcher.cleanup`` namespace so the tests stay
purely at the database layer.
"""

import asyncio
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from idegym.api.config import WatcherConfig
from idegym.api.exceptions import ResourceDeletionFailedException
from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.api.status import Status
from idegym.api.type import Duration
from idegym.orchestrator.database.database import extend_idegym_server_keepalive
from idegym.orchestrator.database.models import AsyncOperation, Client, IdeGYMServer, JobStatusRecord
from idegym.watcher.cleanup import (
    CLEANUP_ADVISORY_LOCK_ID,
    check_orphaned_builds,
    cleanup_clients,
    cleanup_inactive_pods,
    cleanup_requests,
    cleanup_servers,
    perform_cleanup_operations,
)
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.integration

DAY_MS = 24 * 60 * 60 * 1000


@pytest.fixture
def mock_k8s(mocker):
    """Mock every Kubernetes / node helper cleanup reaches, directly or through a build context."""
    return {
        "clean_up_server": mocker.patch(
            "idegym.watcher.cleanup.clean_up_server", new=mocker.AsyncMock(return_value=None)
        ),
        # Reached via get_build_status' kaniko branch, so patched where that branch resolves it.
        "get_job_status": mocker.patch(
            "idegym.backend.utils.image_builder.status.get_job_status",
            new=mocker.AsyncMock(return_value=Status.SUCCESS),
        ),
        "change_number_of_spun_nodes": mocker.patch(
            "idegym.watcher.cleanup.change_number_of_spun_nodes", new=mocker.AsyncMock(return_value=False)
        ),
    }


async def _make_client(db: AsyncSession, *, last_heartbeat_time: int, availability=AvailabilityStatus.ALIVE) -> Client:
    client = Client(
        id=uuid4(),
        name="watcher-test",
        namespace="idegym",
        last_heartbeat_time=last_heartbeat_time,
        availability=availability,
        nodes_count=0,
    )
    db.add(client)
    await db.commit()
    return client


async def _reload(db: AsyncSession, model, ident):
    db.expire_all()
    result = await db.execute(select(model).where(model.id == ident))
    return result.scalar_one()


async def test_cleanup_servers_marks_inactive_server_killed(db: AsyncSession, mock_k8s):
    now = int(time.time() * 1000)
    client = await _make_client(db, last_heartbeat_time=now)
    server = IdeGYMServer(
        client_id=client.id,
        client_name=client.name,
        server_name="srv",
        generated_name=f"srv-{uuid4().hex[:8]}",
        namespace="idegym",
        last_heartbeat_time=now - 30 * 60 * 1000,  # 30 minutes ago
        availability=AvailabilityStatus.ALIVE,
    )
    db.add(server)
    await db.commit()
    server_id = server.id

    await cleanup_servers(
        db,
        current_time=now,
        inactive_timeout=Duration(minutes=10),
        finished_timeout=Duration(minutes=5),
    )

    reloaded = await _reload(db, IdeGYMServer, server_id)
    assert reloaded.availability == AvailabilityStatus.KILLED
    mock_k8s["clean_up_server"].assert_awaited_once()


async def _make_stale_server(db: AsyncSession, client: Client, now: int) -> IdeGYMServer:
    server = IdeGYMServer(
        client_id=client.id,
        client_name=client.name,
        server_name="srv",
        generated_name=f"srv-{uuid4().hex[:8]}",
        namespace="idegym",
        last_heartbeat_time=now - 30 * 60 * 1000,
        availability=AvailabilityStatus.ALIVE,
    )
    db.add(server)
    await db.commit()
    return server


async def test_cleanup_servers_records_a_failed_deletion_and_goes_on(db: AsyncSession, mock_k8s):
    now = int(time.time() * 1000)
    client = await _make_client(db, last_heartbeat_time=now)
    first = await _make_stale_server(db, client, now)
    second = await _make_stale_server(db, client, now)
    first_id, second_id = first.id, second.id
    mock_k8s["clean_up_server"].side_effect = [ResourceDeletionFailedException("boom"), None]

    await cleanup_servers(
        db,
        current_time=now,
        inactive_timeout=Duration(minutes=10),
        finished_timeout=Duration(minutes=5),
    )

    statuses = {
        (await _reload(db, IdeGYMServer, first_id)).availability,
        (await _reload(db, IdeGYMServer, second_id)).availability,
    }
    assert statuses == {AvailabilityStatus.DELETION_FAILED, AvailabilityStatus.KILLED}


async def test_perform_cleanup_operations_survives_a_failing_reconciliation(db: AsyncSession, mock_k8s, mocker):
    order = []
    mocker.patch(
        "idegym.watcher.cleanup.cleanup_servers",
        new=mocker.AsyncMock(side_effect=lambda *a, **k: order.append("servers")),
    )
    mocker.patch(
        "idegym.watcher.cleanup.reconcile_sandboxes",
        new=mocker.AsyncMock(side_effect=lambda *a, **k: (order.append("sandboxes"), 1 / 0)),
    )
    mocker.patch(
        "idegym.watcher.cleanup.reconcile_rule_usage",
        new=mocker.AsyncMock(side_effect=lambda *a: order.append("usage")),
    )
    mocker.patch(
        "idegym.watcher.cleanup.cleanup_requests", new=mocker.AsyncMock(side_effect=lambda *a: order.append("requests"))
    )
    mocker.patch(
        "idegym.watcher.cleanup.check_orphaned_builds",
        new=mocker.AsyncMock(side_effect=lambda *a: order.append("builds")),
    )

    await perform_cleanup_operations(
        db, 0, Duration(minutes=10), Duration(minutes=5), Duration(minutes=5), crash_detection_enabled=False
    )

    assert order == ["servers", "sandboxes", "usage", "requests", "builds"]


async def test_perform_cleanup_operations_skips_disabled_reconciliation(db: AsyncSession, mock_k8s, mocker):
    sandboxes = mocker.patch("idegym.watcher.cleanup.reconcile_sandboxes", new=mocker.AsyncMock())
    usage = mocker.patch("idegym.watcher.cleanup.reconcile_rule_usage", new=mocker.AsyncMock())

    await perform_cleanup_operations(
        db,
        0,
        Duration(minutes=10),
        Duration(minutes=5),
        Duration(minutes=5),
        crash_detection_enabled=False,
        orphan_reconcile_enabled=False,
        usage_reconcile_enabled=False,
    )

    sandboxes.assert_not_awaited()
    usage.assert_not_awaited()


async def test_cleanup_servers_leaves_a_server_held_by_keepalive(db: AsyncSession, mock_k8s):
    """The keepalive window is the client saying it still holds the server, idle or not."""
    now = int(time.time() * 1000)
    client = await _make_client(db, last_heartbeat_time=now)
    server = IdeGYMServer(
        client_id=client.id,
        client_name=client.name,
        server_name="srv",
        generated_name=f"srv-{uuid4().hex[:8]}",
        namespace="idegym",
        last_heartbeat_time=now - 30 * 60 * 1000,
        keepalive_until=now + 10 * 60 * 1000,
        availability=AvailabilityStatus.ALIVE,
    )
    db.add(server)
    await db.commit()
    server_id = server.id

    await cleanup_servers(
        db,
        current_time=now,
        inactive_timeout=Duration(minutes=10),
        finished_timeout=Duration(minutes=5),
    )

    reloaded = await _reload(db, IdeGYMServer, server_id)
    assert reloaded.availability == AvailabilityStatus.ALIVE
    mock_k8s["clean_up_server"].assert_not_awaited()


async def test_extend_keepalive_only_ever_lengthens_the_window(db: AsyncSession):
    """Two holders of one server must not be able to cut each other short."""
    now = int(time.time() * 1000)
    client = await _make_client(db, last_heartbeat_time=now)
    server = IdeGYMServer(
        client_id=client.id,
        client_name=client.name,
        server_name="srv",
        generated_name=f"srv-{uuid4().hex[:8]}",
        namespace="idegym",
        last_heartbeat_time=now,
        availability=AvailabilityStatus.ALIVE,
    )
    db.add(server)
    await db.commit()

    long_hold = await extend_idegym_server_keepalive(db, server.id, client.id, now + 60 * 60 * 1000)
    short_hold = await extend_idegym_server_keepalive(db, server.id, client.id, now + 60 * 1000)

    assert long_hold.keepalive_until == now + 60 * 60 * 1000
    assert short_hold.keepalive_until == now + 60 * 60 * 1000


async def test_extend_keepalive_does_not_revive_a_terminal_server(db: AsyncSession):
    now = int(time.time() * 1000)
    client = await _make_client(db, last_heartbeat_time=now)
    server = IdeGYMServer(
        client_id=client.id,
        client_name=client.name,
        server_name="srv",
        generated_name=f"srv-{uuid4().hex[:8]}",
        namespace="idegym",
        last_heartbeat_time=now,
        availability=AvailabilityStatus.KILLED,
    )
    db.add(server)
    await db.commit()

    result = await extend_idegym_server_keepalive(db, server.id, client.id, now + 60 * 60 * 1000)

    assert result is None
    reloaded = await _reload(db, IdeGYMServer, server.id)
    assert reloaded.keepalive_until is None


async def test_extend_keepalive_reports_a_missing_server(db: AsyncSession):
    client = await _make_client(db, last_heartbeat_time=int(time.time() * 1000))
    assert await extend_idegym_server_keepalive(db, 999_999, client.id, 1) is None


async def test_extend_keepalive_does_not_touch_another_clients_server(db: AsyncSession):
    now = int(time.time() * 1000)
    owner = await _make_client(db, last_heartbeat_time=now)
    stranger = await _make_client(db, last_heartbeat_time=now)
    server = IdeGYMServer(
        client_id=owner.id,
        client_name=owner.name,
        server_name="srv",
        generated_name=f"srv-{uuid4().hex[:8]}",
        namespace="idegym",
        last_heartbeat_time=now,
        availability=AvailabilityStatus.ALIVE,
    )
    db.add(server)
    await db.commit()

    assert await extend_idegym_server_keepalive(db, server.id, stranger.id, now + 60 * 1000) is None
    reloaded = await _reload(db, IdeGYMServer, server.id)
    assert reloaded.keepalive_until is None


async def test_a_concurrent_shorter_keepalive_cannot_shorten_the_hold(db: AsyncSession, db_url: str):
    """The lost update: a short keepalive queued behind the row lock of an uncommitted long one.

    A read-modify-write would have read the old NULL and, once unblocked, overwritten the long hold.
    """
    now = int(time.time() * 1000)
    long_until = now + 60 * 60 * 1000
    short_until = now + 15 * 60 * 1000
    client = await _make_client(db, last_heartbeat_time=now)
    server = IdeGYMServer(
        client_id=client.id,
        client_name=client.name,
        server_name="srv",
        generated_name=f"srv-{uuid4().hex[:8]}",
        namespace="idegym",
        last_heartbeat_time=now,
        availability=AvailabilityStatus.ALIVE,
    )
    db.add(server)
    await db.commit()

    engine = create_async_engine(db_url, pool_size=3, max_overflow=0)
    sessions = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with sessions() as holder, sessions() as racer, sessions() as observer:
            await holder.execute(
                update(IdeGYMServer).where(IdeGYMServer.id == server.id).values(keepalive_until=long_until)
            )
            short = asyncio.create_task(extend_idegym_server_keepalive(racer, server.id, client.id, short_until))

            # Commit only once the short keepalive is provably queued behind the row lock.
            for _ in range(100):
                waiting = await observer.scalar(
                    text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
                )
                await observer.rollback()
                if waiting:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("the concurrent keepalive never blocked on the row lock")

            await holder.commit()
            result = await short
    finally:
        await engine.dispose()

    assert result.keepalive_until == long_until
    reloaded = await _reload(db, IdeGYMServer, server.id)
    assert reloaded.keepalive_until == long_until


async def test_cleanup_clients_marks_inactive_client_killed(db: AsyncSession, mock_k8s):
    now = int(time.time() * 1000)
    client = await _make_client(db, last_heartbeat_time=now - 30 * 60 * 1000)

    await cleanup_clients(db, current_time=now, inactive_timeout=Duration(minutes=10))

    reloaded = await _reload(db, Client, client.id)
    assert reloaded.availability == AvailabilityStatus.KILLED
    mock_k8s["change_number_of_spun_nodes"].assert_awaited_once()


async def test_cleanup_requests_marks_stale(db: AsyncSession, mock_k8s):
    now = int(time.time() * 1000)
    client = await _make_client(db, last_heartbeat_time=now)

    old_op = AsyncOperation(
        request_type=AsyncOperationType.START_SERVER,
        status=AsyncOperationStatus.SUCCEEDED,
        client_id=client.id,
        started_at=now - 15 * DAY_MS,
        finished_at=now - 15 * DAY_MS,  # old, but retention owns deletion now
    )
    stale_op = AsyncOperation(
        request_type=AsyncOperationType.START_SERVER,
        status=AsyncOperationStatus.IN_PROGRESS,
        client_id=client.id,
        started_at=now - 25 * 60 * 60 * 1000,  # 25h ago, older than stale (24h) -> finished by watcher
    )
    db.add_all([old_op, stale_op])
    await db.commit()
    old_id, stale_id = old_op.id, stale_op.id

    await cleanup_requests(
        db,
        now,
        stale_inprogress=Duration(hours=24),
    )

    db.expire_all()
    assert await _reload(db, AsyncOperation, old_id) is not None
    reloaded_stale = await _reload(db, AsyncOperation, stale_id)
    assert reloaded_stale.status == AsyncOperationStatus.FINISHED_BY_WATCHER


async def test_check_orphaned_builds_reconciles_status(db: AsyncSession, mock_k8s):
    job_name = f"kaniko-build-{uuid4().hex[:8]}"
    job = JobStatusRecord(
        job_name=job_name,
        build_context=f"kaniko://original-namespace/{job_name}",
        tag="example:latest",
        status=Status.IN_PROGRESS,
    )
    db.add(job)
    await db.commit()
    job_id = job.id

    # Kubernetes reports the job already finished successfully.
    await check_orphaned_builds(db)

    reloaded = await _reload(db, JobStatusRecord, job_id)
    assert reloaded.status == Status.SUCCESS
    # The namespace comes from the build context, not from the watcher's own deployment.
    mock_k8s["get_job_status"].assert_awaited_once_with(job_name, "original-namespace")


@pytest.mark.parametrize("backend_status", [Status.IN_PROGRESS, Status.SUCCESS, Status.FAILURE])
async def test_reconcile_cloud_build_after_restart(db, mock_k8s, mocker, backend_status):
    context = f"cloudbuild_gke://project/us-central1/{uuid4()}"
    job = JobStatusRecord(
        job_name=context.rsplit("/", 1)[1], build_context=context, tag="example:latest", status=Status.IN_PROGRESS
    )
    db.add(job)
    await db.commit()
    job_id = job.id
    status = mocker.patch("idegym.watcher.cleanup.get_build_status", return_value=backend_status)
    await check_orphaned_builds(db)
    assert (await _reload(db, JobStatusRecord, job_id)).status == backend_status
    status.assert_awaited_once_with(context)
    mock_k8s["get_job_status"].assert_not_awaited()


async def test_build_without_a_context_is_left_to_the_orchestrator(db, mock_k8s, mocker):
    """A record predating the column names no backend, so the watcher cannot reconcile it."""
    job = JobStatusRecord(job_name=str(uuid4()), tag="example:latest", status=Status.IN_PROGRESS)
    db.add(job)
    await db.commit()
    job_id = job.id
    status = mocker.patch("idegym.watcher.cleanup.get_build_status")
    await check_orphaned_builds(db)
    assert (await _reload(db, JobStatusRecord, job_id)).status == Status.IN_PROGRESS
    status.assert_not_awaited()
    mock_k8s["get_job_status"].assert_not_awaited()


async def test_status_query_error_leaves_build_in_progress(db, mocker):
    job = JobStatusRecord(
        job_name=str(uuid4()),
        build_context="cloudbuild_gke://project/region/id",
        tag="example:latest",
        status=Status.IN_PROGRESS,
    )
    db.add(job)
    await db.commit()
    job_id = job.id
    mocker.patch("idegym.watcher.cleanup.get_build_status", side_effect=ConnectionError("unavailable"))
    await check_orphaned_builds(db)
    assert (await _reload(db, JobStatusRecord, job_id)).status == Status.IN_PROGRESS


async def _run_one_tick(mocker, db_url: str, during_tick) -> bool:
    """Run one pass of ``cleanup_inactive_pods`` with ``during_tick`` as its work.

    Returns whether the cleanup lock was free once the pass had ended.
    """

    async def work(db, *args, **kwargs):
        await during_tick(db)
        raise asyncio.CancelledError  # not an Exception, so it ends the loop after the finally block

    engine = create_async_engine(db_url)
    try:
        mocker.patch("idegym.watcher.cleanup.database.SessionFactory", SimpleNamespace(kw={"bind": engine}))
        mocker.patch("idegym.watcher.cleanup.perform_cleanup_operations", side_effect=work)
        config = WatcherConfig(cleanup_interval=Duration(seconds=0))
        with pytest.raises(asyncio.CancelledError):
            await cleanup_inactive_pods(config)
        # Probe from another engine while the watcher's pool is still alive: a lock left on its pooled
        # connection must show up as held, and the pool could hand that same connection back to a probe.
        probe_engine = create_async_engine(db_url)
        try:
            async with probe_engine.connect() as probe:
                free = (
                    await probe.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": CLEANUP_ADVISORY_LOCK_ID})
                ).scalar()
                await probe.execute(text("SELECT pg_advisory_unlock_all()"))
        finally:
            await probe_engine.dispose()
        return free
    finally:
        await engine.dispose()


async def test_cleanup_lock_survives_commits_and_is_released_after_the_pass(db_url: str, mocker):
    held_after_commit = []

    async def during_tick(db: AsyncSession):
        await db.commit()
        await db.commit()
        engine = create_async_engine(db_url)
        try:
            async with engine.connect() as probe:
                free = (
                    await probe.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": CLEANUP_ADVISORY_LOCK_ID})
                ).scalar()
                await probe.execute(text("SELECT pg_advisory_unlock_all()"))
            held_after_commit.append(not free)
        finally:
            await engine.dispose()

    assert await _run_one_tick(mocker, db_url, during_tick)
    assert held_after_commit == [True]


async def test_cleanup_lock_is_released_after_a_failed_statement(db_url: str, mocker):
    async def during_tick(db: AsyncSession):
        with pytest.raises(Exception):
            await db.execute(text("SELECT 1/0"))

    assert await _run_one_tick(mocker, db_url, during_tick)
