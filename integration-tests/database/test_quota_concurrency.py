"""Quota reservation and release under concurrent callers, each on its own connection, against a real PostgreSQL.

Where a race needs both writers to contend for the same server row, a third connection holds that
row locked until both are queued on it, so the test exercises the re-check PostgreSQL makes after a
lock wait rather than whichever order the event loop happened to run them in.
"""

import asyncio
import random
from collections.abc import AsyncIterator

import pytest
from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.orchestrator.database.database import (
    check_resources_and_save_server,
    create_client,
    create_resource_limit_rule,
    get_idegym_server,
    recalculate_rule_usage,
    recompute_rule_usage,
    settle_deletion_failed_server,
    update_idegym_server_heartbeat,
)
from idegym.orchestrator.database.models import Client, IdeGYMServer, ResourceLimitRule
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.integration

_NAMESPACE = "idegym"


@pytest.fixture
async def engine(db: AsyncSession, db_url: str) -> AsyncIterator[AsyncEngine]:
    """A pool of its own, so every concurrent caller gets a connection; depends on ``db`` for the schema."""
    engine = create_async_engine(
        db_url,
        pool_size=10,
        max_overflow=20,
        pool_timeout=60,
        connect_args={"server_settings": {"lock_timeout": "5000ms"}},
    )
    yield engine
    await engine.dispose()


@pytest.fixture
def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)


async def _usage(db: AsyncSession, rule_id: int) -> tuple[int, float, float]:
    query = select(ResourceLimitRule.current_pods, ResourceLimitRule.used_cpu, ResourceLimitRule.used_ram).where(
        ResourceLimitRule.id == rule_id
    )
    return tuple((await db.execute(query)).one())


async def _reserve(
    sessions: async_sessionmaker[AsyncSession], client: Client, name: str, cpu: float = 1.0, ram: float = 2.0
):
    async with sessions() as session:
        return await check_resources_and_save_server(
            session, client.id, client.name, name, _NAMESPACE, cpu_request=cpu, ram_request=ram
        )


async def _heartbeat(sessions: async_sessionmaker[AsyncSession], server_id: int, availability: AvailabilityStatus):
    async with sessions() as session:
        return await update_idegym_server_heartbeat(session, server_id, availability)


async def _settle(sessions: async_sessionmaker[AsyncSession], server_id: int):
    async with sessions() as session:
        return await settle_deletion_failed_server(session, server_id)


async def _race_on_locked_row(engine: AsyncEngine, server_id: int, *writers) -> list:
    """Queue ``writers`` behind a lock on the server row in the order given, then let them run."""
    async with engine.connect() as blocker:
        await blocker.execute(text("SELECT id FROM servers WHERE id = :id FOR UPDATE"), {"id": server_id})
        tasks = []
        for writer in writers:
            tasks.append(asyncio.create_task(writer))
            async with asyncio.timeout(10):
                # pg_locks, unlike pg_stat_activity, is not frozen for the rest of the blocker's transaction.
                query = text("SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted")
                while (await blocker.execute(query)).scalar_one() < len(tasks):
                    assert not any(task.done() for task in tasks), "a writer finished while the row was locked"
                    await asyncio.sleep(0.02)
        await blocker.rollback()
    return await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)


async def test_concurrent_reservations_admit_exactly_pods_limit(db: AsyncSession, sessions):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=100, cpu_limit=1e6, ram_limit=1e6, priority=-1)
    client = await create_client(db, "burst-client")

    results = await asyncio.gather(*(_reserve(sessions, client, f"burst-{index}") for index in range(200)))

    admitted = [server for server in results if server is not None]
    assert len(admitted) == 100
    assert len({server.generated_name for server in admitted}) == 100
    assert (await db.execute(select(func.count()).select_from(IdeGYMServer))).scalar_one() == 100
    assert await _usage(db, rule.id) == (100, 100.0, 200.0)


async def test_concurrent_reservations_stop_at_the_cpu_limit(db: AsyncSession, sessions):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=1000, cpu_limit=10.0, ram_limit=1e6, priority=-1)
    client = await create_client(db, "cpu-client")

    results = await asyncio.gather(*(_reserve(sessions, client, f"cpu-{index}", cpu=3.0) for index in range(20)))

    assert sum(server is not None for server in results) == 3
    assert await _usage(db, rule.id) == (3, 9.0, 6.0)


@pytest.mark.parametrize(
    "first, second",
    [
        (AvailabilityStatus.STOPPED, AvailabilityStatus.KILLED),
        (AvailabilityStatus.KILLED, AvailabilityStatus.STOPPED),
    ],
)
async def test_two_terminal_writes_release_the_quota_once(db: AsyncSession, engine, sessions, first, second):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=10, cpu_limit=100.0, ram_limit=100.0, priority=-1)
    client = await create_client(db, "stop-client")
    server = await _reserve(sessions, client, "stopped-twice", cpu=2.0, ram=4.0)
    await _reserve(sessions, client, "bystander", cpu=1.0, ram=1.0)

    results = await _race_on_locked_row(
        engine, server.id, _heartbeat(sessions, server.id, first), _heartbeat(sessions, server.id, second)
    )

    # The loser re-reads the row the winner wrote, so both report the same terminal status.
    assert results[0].availability == results[1].availability
    assert results[0].availability in {first, second}
    assert await _usage(db, rule.id) == (1, 1.0, 1.0)


@pytest.mark.parametrize(
    "first, second",
    [
        (AvailabilityStatus.KILLED, AvailabilityStatus.FINISHED),
        (AvailabilityStatus.FINISHED, AvailabilityStatus.KILLED),
    ],
)
async def test_a_finished_write_never_revives_a_killed_server(db: AsyncSession, engine, sessions, first, second):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=10, cpu_limit=100.0, ram_limit=100.0, priority=-1)
    client = await create_client(db, "finish-client")
    server = await _reserve(sessions, client, "finish-vs-kill", cpu=2.0, ram=4.0)

    # In either order the row ends KILLED: FINISHED first is overwritten, KILLED first makes FINISHED a no-op.
    await _race_on_locked_row(
        engine, server.id, _heartbeat(sessions, server.id, first), _heartbeat(sessions, server.id, second)
    )

    assert (await get_idegym_server(db, server.id)).availability == AvailabilityStatus.KILLED
    assert await _usage(db, rule.id) == (0, 0.0, 0.0)

    # And after KILLED has committed, a late FINISHED leaves it alone.
    late = await _heartbeat(sessions, server.id, AvailabilityStatus.FINISHED)
    assert late.availability == AvailabilityStatus.KILLED
    assert await _usage(db, rule.id) == (0, 0.0, 0.0)


async def test_two_concurrent_settles_release_the_quota_once(db: AsyncSession, engine, sessions):
    rule = await create_resource_limit_rule(db, ".*", pods_limit=10, cpu_limit=100.0, ram_limit=100.0, priority=-1)
    client = await create_client(db, "settle-client")
    server = await _reserve(sessions, client, "deletion-failed", cpu=2.0, ram=4.0)
    await _heartbeat(sessions, server.id, AvailabilityStatus.DELETION_FAILED)
    assert await _usage(db, rule.id) == (1, 2.0, 4.0)

    results = await _race_on_locked_row(engine, server.id, _settle(sessions, server.id), _settle(sessions, server.id))

    assert [result.availability for result in results] == [AvailabilityStatus.STOPPED] * 2
    assert await _usage(db, rule.id) == (0, 0.0, 0.0)


async def test_a_mixed_burst_neither_deadlocks_nor_drifts(db: AsyncSession, sessions):
    """Reservations, releases, settles and recounts at once complete, and leave the counters exact."""
    team = await create_resource_limit_rule(db, "^team-", pods_limit=30, cpu_limit=30.0, ram_limit=60.0, priority=10)
    catch_all = await create_resource_limit_rule(db, ".*", pods_limit=30, cpu_limit=30.0, ram_limit=60.0, priority=-1)
    clients = [await create_client(db, "team-alpha"), await create_client(db, "solo")]

    live = [await _reserve(sessions, clients[index % 2], f"live-{index}") for index in range(16)]
    failed = [await _reserve(sessions, clients[index % 2], f"failed-{index}") for index in range(8)]
    for server in failed:
        await _heartbeat(sessions, server.id, AvailabilityStatus.DELETION_FAILED)

    async def recount():
        async with sessions() as session:
            await recalculate_rule_usage(session)
            await session.commit()

    operations = [_reserve(sessions, clients[index % 2], f"burst-{index}") for index in range(20)]
    operations += [_heartbeat(sessions, server.id, AvailabilityStatus.STOPPED) for server in live[:8]]
    operations += [_heartbeat(sessions, server.id, AvailabilityStatus.KILLED) for server in live[4:12]]
    operations += [_heartbeat(sessions, server.id, AvailabilityStatus.FINISHED) for server in live[10:16]]
    operations += [_settle(sessions, server.id) for server in failed + failed[:4]]
    operations += [recount() for _ in range(2)]
    random.Random(7).shuffle(operations)

    await asyncio.wait_for(asyncio.gather(*operations), timeout=30)

    usage = await recompute_rule_usage(db)
    for rule in (team, catch_all):
        expected = usage.get(rule.id)
        assert expected is not None
        assert await _usage(db, rule.id) == (expected.pods, pytest.approx(expected.cpu), pytest.approx(expected.ram))
