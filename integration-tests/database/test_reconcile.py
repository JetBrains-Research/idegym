"""The watcher's reconciler against a real PostgreSQL, with Kubernetes mocked in ``idegym.watcher.reconcile``.

Races between the reconciler and another writer are forced the way ``test_quota_concurrency`` forces
them: a blocker connection holds a lock until every writer is queued on it.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.api.type import Duration
from idegym.orchestrator.database.database import (
    RULE_SET_LOCK_ID,
    check_resources_and_save_server,
    create_client,
    create_resource_limit_rule,
    update_idegym_server_heartbeat,
)
from idegym.orchestrator.database.models import Client, IdeGYMServer, ResourceLimitRule
from idegym.watcher.reconcile import KILL_REASON, reconcile_rule_usage, reconcile_sandboxes
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.integration

_NAMESPACE = "idegym"
# Rows here are seconds old; a zero grace lets the reconciler act on them.
_NO_GRACE = Duration(0)


@pytest.fixture
async def engine(db: AsyncSession, db_url: str) -> AsyncIterator[AsyncEngine]:
    """A pool of its own, so every concurrent caller gets a connection; depends on ``db`` for the schema."""
    engine = create_async_engine(
        db_url, pool_size=5, max_overflow=5, connect_args={"server_settings": {"lock_timeout": "5000ms"}}
    )
    yield engine
    await engine.dispose()


@pytest.fixture
def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)


@pytest.fixture
def kubernetes(mocker) -> SimpleNamespace:
    """No sandbox resources anywhere unless a test lists some; deletions succeed."""
    return SimpleNamespace(
        list=mocker.patch(
            "idegym.watcher.reconcile.list_sandbox_resources", new=mocker.AsyncMock(return_value=([], []))
        ),
        clean_up_server=mocker.patch("idegym.watcher.reconcile.clean_up_server", new=mocker.AsyncMock()),
        delete_service=mocker.patch("idegym.watcher.reconcile.delete_service", new=mocker.AsyncMock()),
    )


def _deployment(name: str) -> SimpleNamespace:
    created = datetime.now(UTC) - timedelta(hours=1)
    return SimpleNamespace(metadata=SimpleNamespace(name=name, creation_timestamp=created, deletion_timestamp=None))


async def _usage(db: AsyncSession, rule_id: int) -> tuple[int, float, float]:
    query = select(ResourceLimitRule.current_pods, ResourceLimitRule.used_cpu, ResourceLimitRule.used_ram).where(
        ResourceLimitRule.id == rule_id
    )
    return tuple((await db.execute(query)).one())


async def _row(db: AsyncSession, server_id: int) -> tuple[str, str]:
    query = select(IdeGYMServer.availability, IdeGYMServer.details).where(IdeGYMServer.id == server_id)
    return tuple((await db.execute(query)).one())


async def _admit(db: AsyncSession, client: Client, name: str, cpu: float = 1.0, ram: float = 2.0) -> IdeGYMServer:
    server = await check_resources_and_save_server(
        db, client.id, client.name, name, _NAMESPACE, cpu_request=cpu, ram_request=ram
    )
    assert server is not None
    return server


async def _inflate(db: AsyncSession, rule_id: int) -> None:
    await db.execute(
        update(ResourceLimitRule)
        .where(ResourceLimitRule.id == rule_id)
        .values(current_pods=50, used_cpu=99.0, used_ram=99.0)
    )
    await db.commit()


async def _reconcile(sessions: async_sessionmaker[AsyncSession]):
    async with sessions() as session:
        return await reconcile_sandboxes(session, {_NAMESPACE}, _NO_GRACE, batch_size=100)


async def _recount(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        return await reconcile_rule_usage(session)


async def _heartbeat(sessions: async_sessionmaker[AsyncSession], server_id: int, availability: AvailabilityStatus):
    async with sessions() as session:
        return await update_idegym_server_heartbeat(session, server_id, availability)


async def _queue_behind(blocker: AsyncConnection, *writers) -> list:
    """Start ``writers`` one by one, each only once the previous is waiting on a lock, then release ``blocker``."""
    tasks = []
    for writer in writers:
        tasks.append(asyncio.create_task(writer))
        async with asyncio.timeout(10):
            # pg_locks, unlike pg_stat_activity, is not frozen for the rest of the blocker's transaction.
            query = text("SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted")
            while (await blocker.execute(query)).scalar_one() < len(tasks):
                assert not any(task.done() for task in tasks), "a writer finished while it should have waited"
                await asyncio.sleep(0.02)
    await blocker.rollback()
    return await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)


async def test_inflated_counters_are_recounted_to_the_live_servers(db: AsyncSession):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=100, cpu_limit=100.0, ram_limit=100.0, priority=-1)
    client = await create_client(db, "recount-client")
    await _admit(db, client, "alive", cpu=1.0, ram=2.0)
    finished = await _admit(db, client, "finished", cpu=2.0, ram=3.0)
    stopped = await _admit(db, client, "stopped", cpu=4.0, ram=4.0)
    await update_idegym_server_heartbeat(db, finished.id, AvailabilityStatus.FINISHED)
    await update_idegym_server_heartbeat(db, stopped.id, AvailabilityStatus.STOPPED)
    await _inflate(db, rule.id)

    assert await reconcile_rule_usage(db) == 1
    assert await _usage(db, rule.id) == (2, 3.0, 5.0)
    assert await reconcile_rule_usage(db) == 0


@pytest.mark.parametrize("first", ["release", "recount"])
async def test_the_recount_stays_exact_when_a_release_commits_concurrently(db: AsyncSession, engine, sessions, first):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=100, cpu_limit=100.0, ram_limit=100.0, priority=-1)
    client = await create_client(db, "race-client")
    await _admit(db, client, "kept", cpu=1.0, ram=2.0)
    leaving = await _admit(db, client, "leaving", cpu=3.0, ram=4.0)
    await _inflate(db, rule.id)

    release = _heartbeat(sessions, leaving.id, AvailabilityStatus.STOPPED)
    async with engine.connect() as blocker:
        if first == "release":
            # The release holds the rule set shared and waits on the server row; the recount queues behind it.
            await blocker.execute(text("SELECT id FROM servers WHERE id = :id FOR UPDATE"), {"id": leaving.id})
            await _queue_behind(blocker, release, _recount(sessions))
        else:
            # The recount waits for the rule set exclusively; the release queues behind it, then subtracts.
            await blocker.execute(text("SELECT pg_advisory_xact_lock_shared(:id)"), {"id": RULE_SET_LOCK_ID})
            await _queue_behind(blocker, _recount(sessions), release)

    assert (await _row(db, leaving.id))[0] == AvailabilityStatus.STOPPED
    assert await _usage(db, rule.id) == (1, 1.0, 2.0)


async def test_a_settle_that_fails_after_the_delete_converges_on_the_next_pass(
    db: AsyncSession, sessions, kubernetes, mocker
):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=10, cpu_limit=100.0, ram_limit=100.0, priority=-1)
    client = await create_client(db, "settle-client")
    bystander = await _admit(db, client, "bystander", cpu=1.0, ram=1.0)
    failed = await _admit(db, client, "failed", cpu=2.0, ram=4.0)
    await update_idegym_server_heartbeat(db, failed.id, AvailabilityStatus.DELETION_FAILED)
    assert await _usage(db, rule.id) == (2, 3.0, 5.0)

    # Pass 1: the Deployment is deleted, then the process dies inside the settling transaction.
    kubernetes.list.return_value = ([_deployment(bystander.generated_name), _deployment(failed.generated_name)], [])
    crash = mocker.patch(
        "idegym.orchestrator.database.database.subtract_resources_from_rule", side_effect=RuntimeError("crash")
    )
    first = await _reconcile(sessions)
    kubernetes.clean_up_server.assert_awaited_once_with(failed.generated_name, _NAMESPACE)
    assert first.failures == 1
    assert (await _row(db, failed.id))[0] == AvailabilityStatus.DELETION_FAILED
    assert await _usage(db, rule.id) == (2, 3.0, 5.0)

    # Pass 2: the Deployment is gone, so the row is settled and its quota released.
    mocker.stop(crash)
    kubernetes.list.return_value = ([_deployment(bystander.generated_name)], [])
    second = await _reconcile(sessions)
    assert (second.actions, second.failures) == (1, 0)
    assert (await _row(db, failed.id))[0] == AvailabilityStatus.STOPPED
    assert await _usage(db, rule.id) == (1, 1.0, 1.0)

    # Pass 3: nothing left to do, and nothing is released twice.
    third = await _reconcile(sessions)
    assert third.actions == 0
    assert await _usage(db, rule.id) == (1, 1.0, 1.0)


async def test_a_kill_that_fails_after_cleanup_deleted_the_deployment_converges(
    db: AsyncSession, sessions, kubernetes, mocker
):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=10, cpu_limit=100.0, ram_limit=100.0, priority=-1)
    client = await create_client(db, "kill-client")
    bystander = await _admit(db, client, "bystander", cpu=1.0, ram=1.0)
    orphaned = await _admit(db, client, "orphaned", cpu=2.0, ram=4.0)
    kubernetes.list.return_value = ([_deployment(bystander.generated_name)], [])

    # Pass 1: cleanup deleted the Deployment, and the process dies inside the KILLED write.
    crash = mocker.patch(
        "idegym.orchestrator.database.database.subtract_resources_from_rule", side_effect=RuntimeError("crash")
    )
    first = await _reconcile(sessions)
    assert first.failures == 1
    assert (await _row(db, orphaned.id))[0] == AvailabilityStatus.ALIVE
    assert await _usage(db, rule.id) == (2, 3.0, 5.0)

    # Pass 2: the Deployment is still absent; the row converges to KILLED and releases once.
    mocker.stop(crash)
    second = await _reconcile(sessions)
    assert (second.actions, second.failures) == (1, 0)
    assert await _row(db, orphaned.id) == (AvailabilityStatus.KILLED, KILL_REASON)
    assert await _usage(db, rule.id) == (1, 1.0, 1.0)

    third = await _reconcile(sessions)
    assert third.actions == 0
    assert await _usage(db, rule.id) == (1, 1.0, 1.0)
    kubernetes.clean_up_server.assert_not_awaited()


@pytest.mark.parametrize("first", ["reconcile", "stop"])
async def test_a_reconcile_kill_racing_a_stop_releases_the_quota_once(
    db: AsyncSession, engine, sessions, kubernetes, first
):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=10, cpu_limit=100.0, ram_limit=100.0, priority=-1)
    client = await create_client(db, "race-stop-client")
    bystander = await _admit(db, client, "bystander", cpu=1.0, ram=1.0)
    stopping = await _admit(db, client, "stopping", cpu=2.0, ram=4.0)
    kubernetes.list.return_value = ([_deployment(bystander.generated_name)], [])

    writers = {"reconcile": _reconcile(sessions), "stop": _heartbeat(sessions, stopping.id, AvailabilityStatus.STOPPED)}
    order = [first, *(name for name in writers if name != first)]
    async with engine.connect() as blocker:
        await blocker.execute(text("SELECT id FROM servers WHERE id = :id FOR UPDATE"), {"id": stopping.id})
        await _queue_behind(blocker, *(writers[name] for name in order))

    assert (await _row(db, stopping.id))[0] == (
        AvailabilityStatus.KILLED if first == "reconcile" else AvailabilityStatus.STOPPED
    )
    assert await _usage(db, rule.id) == (1, 1.0, 1.0)
