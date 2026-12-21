import asyncio
import json
from collections.abc import Collection
from contextlib import asynccontextmanager
from typing import Any, NamedTuple, Optional, cast
from uuid import UUID

from idegym.api.config import SQLAlchemyConfig
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.api.orchestrator.snapshots import SnapshotPipelineJob
from idegym.api.status import Status
from idegym.api.type import Duration
from idegym.orchestrator.database.claims import LeaseLostError
from idegym.orchestrator.database.models import (
    ACTIVE_OPERATION_PREDICATE,
    TERMINAL_OPERATION_PREDICATE,
    AsyncOperation,
    AvailabilityStatus,
    Client,
    IdeGYMServer,
    JobStatusRecord,
    ResourceLimitRule,
    SnapshotJobRecord,
    SnapshotPrepareRequestRecord,
    SnapshotRecord,
    current_time_millis,
)
from idegym.orchestrator.migration_manager import MigrationManager
from idegym.utils.logging import get_logger
from idegym.utils.serializer import serialize_as_json_string
from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor
from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from sqlalchemy import Row, Text, func, literal, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.ext.asyncio import async_sessionmaker as AsyncSessionMaker
from sqlalchemy.orm.attributes import set_committed_value

logger = get_logger(__name__)

SessionFactory: Optional[AsyncSessionMaker[AsyncSession]] = None

# Advisory lock guarding the set of limit rules: shared while quota is reserved or released,
# exclusive while rules are created, edited, or deleted, or their counters rebuilt. The other
# advisory locks in use are MIGRATION_LOCK_ID (42239) and the watcher's cleanup lock (16082).
RULE_SET_LOCK_ID = 51307
# Must exceed the combined 30min statement_timeout of the CONCURRENTLY index builds one upgrade can run
# (two in migration 006, one each in 007 and 008), or the timeout releases the migration lock while an
# uncancellable build keeps running.
MIGRATION_TIMEOUT_SECONDS = 125 * 60.0

# A server's CPU, RAM, and pod slot are counted against its limit rule from the moment it is saved
# until it enters one of these states. FINISHED keeps its share, since a finished server stays
# reusable, and so does DELETION_FAILED, since its Deployment may still be running.
QUOTA_RELEASING_STATUSES = frozenset(
    {
        AvailabilityStatus.STOPPED,
        AvailabilityStatus.KILLED,
        AvailabilityStatus.FAILED_TO_START,
        AvailabilityStatus.CRASHED,
        AvailabilityStatus.RESTART_FAILED,
    }
)


class ClientNodes(NamedTuple):
    name: str
    nodes: int


class OperationQueueStats(NamedTuple):
    request_type: str
    scheduled: int
    in_progress: int
    # Age of the oldest SCHEDULED or IN_PROGRESS operation; 0 when there is none.
    oldest_active_ms: int
    expired_leases: int
    # Active operations claimed more than once.
    retrying: int
    failed_since: int
    # Claims beyond the first, of the operations that reached a terminal status since the cutoff.
    retries_since: int


def connect_db_engine(db_url: str, config: SQLAlchemyConfig) -> AsyncEngine:
    """
    Create the async engine, instrument it, and initialise the module-global ``SessionFactory``.

    Unlike :func:`init_db`, this does not run migrations or seed the default resource limit rule;
    it only establishes a connection. Services that do not own the schema (e.g. the watcher) use
    this to connect to a database the orchestrator has already migrated.
    """
    global SessionFactory
    db_engine: AsyncEngine = create_async_engine(
        url=db_url,
        **config.engine_kwargs(),
    )
    logger.info(
        "Connected to database",
        url=db_engine.url.render_as_string(hide_password=True),
        application_name=config.application_name,
    )

    AsyncPGInstrumentor().instrument()
    Psycopg2Instrumentor().instrument()
    SQLAlchemyInstrumentor().instrument(engine=db_engine.sync_engine)

    SessionFactory = AsyncSessionMaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    return db_engine


async def init_db(
    db_url: str,
    config: SQLAlchemyConfig,
    declared_schema_revision: Optional[str],
    clean_database: bool = False,
):
    db_engine = connect_db_engine(db_url, config)

    migration_manager = MigrationManager(engine=db_engine, db_url=db_url, timeout=MIGRATION_TIMEOUT_SECONDS)
    # A missing declared revision, or one that does not match this image, would leave a later
    # rollback without the right target, so refuse to start rather than migrate.
    migration_manager.verify_declared_revision(declared_schema_revision)

    if clean_database:
        logger.warning("Database cleanup requested before migrations")
        await migration_manager.clean_database()
        logger.warning("Cleaned database before migrations")

    logger.info("Running database migrations...")
    ran_migrations = await migration_manager.run_migrations()

    if not ran_migrations:
        # Another replica holds the migration lock; poll alembic_version until it catches up.
        logger.info("Waiting for migrations to complete...")
        max_wait_time = 300
        poll_interval = 1

        expected_version = migration_manager.head_revision()
        loop = asyncio.get_running_loop()
        start_time = loop.time()

        async with asyncio.timeout(max_wait_time):
            while True:
                await asyncio.sleep(poll_interval)
                elapsed = int(loop.time() - start_time)

                try:
                    async with migration_manager.engine.begin() as conn:
                        result = await conn.execute(text("SELECT version_num FROM alembic_version"))
                        current_version = result.scalar_one_or_none()

                        if current_version == expected_version:
                            logger.info(f"Migrations completed successfully at version {current_version}")
                            break
                        elif elapsed % 10 == 0:
                            logger.info(
                                f"Still waiting for migrations... (current: {current_version}, expected: {expected_version}, {elapsed}s elapsed)"
                            )
                except Exception:  # noqa: BLE001  # migration-wait poll tolerates transient errors
                    if elapsed % 10 == 0:
                        logger.info(f"Still waiting for migrations... ({elapsed}s elapsed)")
                    continue

    logger.info("Database migrations completed")

    async with get_db_session() as db:
        default_rule_query = select(ResourceLimitRule).filter(ResourceLimitRule.client_name_regex == ".*")
        default_rule_result = await db.execute(default_rule_query)
        default_rule_exists = default_rule_result.scalar_one_or_none()

        if not default_rule_exists:
            logger.info("Creating default resource limit rule ('.*')")
            await create_resource_limit_rule(
                db=db,
                client_name_regex=".*",
                pods_limit=50,
                cpu_limit=100.0,
                ram_limit=100.0,
                priority=-1,  # lowest priority — catches all clients not matched by a more specific rule
            )
        logger.info("Default resource limit rule ('.*') is present")


async def get_db():
    """Yield a database session. Intended for use with FastAPI's ``Depends``."""
    assert SessionFactory is not None, "Database engine not initialized!"
    factory = cast(AsyncSessionMaker[AsyncSession], SessionFactory)
    async with factory() as db:
        logger.debug("Getting database connection", id=id(db))
        yield db
        logger.debug("Freeing database connection", id=id(db))


@asynccontextmanager
async def get_db_session():
    """Async context-manager variant of get_db for use outside of FastAPI dependency injection."""
    assert SessionFactory is not None, "Database engine not initialized!"
    factory = cast(AsyncSessionMaker[AsyncSession], SessionFactory)
    async with factory() as db:
        logger.debug("Getting database connection", id=id(db))
        yield db
        logger.debug("Freeing database connection", id=id(db))


async def get_client(db: AsyncSession, client_id: UUID) -> Optional[Client]:
    query = select(Client).filter(Client.id == client_id)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_client_name(db: AsyncSession, client_id: UUID) -> Optional[str]:
    query = select(Client.name).filter(Client.id == client_id)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_client_by_name(db: AsyncSession, name: str) -> Optional[Client]:
    query = select(Client).filter(Client.name == name)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_alive_clients(db: AsyncSession) -> list[Client]:
    query = select(Client).filter(Client.availability == AvailabilityStatus.ALIVE)
    result = await db.execute(query)
    return result.scalars().all()


async def get_finished_clients(db: AsyncSession) -> list[Client]:
    query = select(Client).filter(Client.availability == AvailabilityStatus.FINISHED)
    result = await db.execute(query)
    return result.scalars().all()


async def get_clients_by_status(db: AsyncSession, statuses: set[AvailabilityStatus]) -> list[Client]:
    query = select(Client).filter(Client.availability.in_(statuses))
    result = await db.execute(query)
    return result.scalars().all()


async def create_client(db: AsyncSession, name: str, nodes_count: int = 0, namespace: str = "idegym") -> Client:
    client = Client(name=name, nodes_count=nodes_count, namespace=namespace)
    db.add(client)
    await db.commit()
    return client


async def need_to_spin_up_nodes(db: AsyncSession, client_id: UUID) -> bool:
    client = await get_client(db, client_id)
    if not client:
        return False
    if client.nodes_count == 0:
        return False

    clients_query = select(Client).filter(
        Client.availability.in_([AvailabilityStatus.ALIVE, AvailabilityStatus.FINISHED]),
        Client.name == client.name,
        Client.id != client_id,
        Client.nodes_count >= client.nodes_count,
    )
    clients_result = await db.execute(clients_query)
    clients = clients_result.scalars().all()

    return not clients


async def need_to_release_nodes(db: AsyncSession, client_id: UUID) -> Optional[ClientNodes]:
    """
    Determine how many nodes should remain for the client's name after this client is removed.

    Returns None if the client doesn't exist or holds no nodes.
    Returns ClientNodes with nodes=0 if this was the last client with that name.
    Returns ClientNodes with nodes=-1 if another client with a higher count still exists (no action needed).
    Returns ClientNodes with nodes=N if the holder count should be reduced to N.
    """
    client = await get_client(db, client_id)
    if not client or client.nodes_count == 0:
        return None

    max_nodes_query = select(func.max(Client.nodes_count)).filter(
        Client.availability.in_([AvailabilityStatus.ALIVE, AvailabilityStatus.FINISHED]),
        Client.name == client.name,
        Client.id != client_id,
    )
    max_nodes_result = await db.execute(max_nodes_query)
    max_nodes = max_nodes_result.scalar()

    if max_nodes is None:
        return ClientNodes(name=client.name, nodes=0)

    if max_nodes < client.nodes_count:
        return ClientNodes(name=client.name, nodes=max_nodes)

    return ClientNodes(name=client.name, nodes=-1)


async def update_client_heartbeat(
    db: AsyncSession, client_id: UUID, availability: str = AvailabilityStatus.ALIVE
) -> Optional[Client]:
    client = await get_client(db, client_id)
    if not client:
        return None

    if AvailabilityStatus(client.availability).is_terminal:
        return client

    client.last_heartbeat_time = current_time_millis()
    client.availability = availability
    await db.commit()
    return client


async def get_idegym_server(db: AsyncSession, server_id: int) -> Optional[IdeGYMServer]:
    query = select(IdeGYMServer).filter(IdeGYMServer.id == server_id)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_idegym_server_by_generated_name(db: AsyncSession, generated_name: str) -> Optional[IdeGYMServer]:
    query = select(IdeGYMServer).filter(IdeGYMServer.generated_name == generated_name)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_idegym_servers_by_client_id(db: AsyncSession, client_id: UUID) -> list[IdeGYMServer]:
    query = select(IdeGYMServer).filter(IdeGYMServer.client_id == client_id)
    result = await db.execute(query)
    return result.scalars().all()


async def list_idegym_servers_by_client_id(
    db: AsyncSession, client_id: UUID, include_terminal: bool
) -> list[IdeGYMServer]:
    """Return a client's servers newest first, leaving out terminal ones unless asked.

    Filtered in SQL because a long-lived client accumulates every server it has ever owned.
    """
    query = select(IdeGYMServer).filter(IdeGYMServer.client_id == client_id)
    if not include_terminal:
        query = query.filter(
            IdeGYMServer.availability.not_in([status for status in AvailabilityStatus if status.is_terminal])
        )
    query = query.order_by(IdeGYMServer.created_at.desc().nulls_last(), IdeGYMServer.id.desc())
    result = await db.execute(query)
    return list(result.scalars().all())


async def get_running_idegym_servers(db: AsyncSession) -> list[IdeGYMServer]:
    query = select(IdeGYMServer).filter(
        IdeGYMServer.availability.in_([AvailabilityStatus.ALIVE, AvailabilityStatus.REUSED])
    )
    result = await db.execute(query)
    return result.scalars().all()


async def get_finished_idegym_servers(db: AsyncSession) -> list[IdeGYMServer]:
    query = select(IdeGYMServer).filter(IdeGYMServer.availability == AvailabilityStatus.FINISHED)
    result = await db.execute(query)
    return result.scalars().all()


async def get_idegym_servers_by_status(db: AsyncSession, statuses: set[AvailabilityStatus]) -> list[IdeGYMServer]:
    query = select(IdeGYMServer).filter(IdeGYMServer.availability.in_(statuses))
    result = await db.execute(query)
    return result.scalars().all()


async def get_recent_idegym_servers(
    db: AsyncSession, statuses: Optional[Collection[AvailabilityStatus]] = None, limit: int = 200
) -> list[IdeGYMServer]:
    """The newest servers first, optionally only those in ``statuses``; for the dashboard's history view."""
    query = select(IdeGYMServer).order_by(IdeGYMServer.id.desc()).limit(limit)
    if statuses:
        query = query.filter(IdeGYMServer.availability.in_(list(statuses)))
    result = await db.execute(query)
    return list(result.scalars().all())


async def get_idegym_servers_by_generated_names(db: AsyncSession, names: Collection[str]) -> list[IdeGYMServer]:
    if not names:
        return []
    result = await db.execute(select(IdeGYMServer).filter(IdeGYMServer.generated_name.in_(list(names))))
    return list(result.scalars().all())


async def get_quota_holding_servers(db: AsyncSession) -> list[IdeGYMServer]:
    """Every server whose resources are still counted against a limit rule."""
    query = select(IdeGYMServer).filter(IdeGYMServer.availability.not_in(list(QUOTA_RELEASING_STATUSES)))
    result = await db.execute(query)
    return list(result.scalars().all())


class RuleUsage(NamedTuple):
    pods: int
    cpu: float
    ram: float


async def recompute_rule_usage(db: AsyncSession) -> dict[int, RuleUsage]:
    """What each rule's usage counters would be if rebuilt from the servers table.

    Servers are attributed by ``client_name``, as reserving and releasing do (a reused server keeps
    the name it was created under), and each distinct name is matched by the database with the same
    query quota enforcement uses, so PostgreSQL's regex dialect decides here as it does there. Rules
    no server falls under are absent from the result, meaning zero usage.
    """
    servers = await get_quota_holding_servers(db)
    rule_ids: dict[str, Optional[int]] = {}
    for name in {server.client_name for server in servers if server.client_name}:
        rule = await find_matching_resource_limit_rule(db, name)
        rule_ids[name] = rule.id if rule else None

    usage: dict[int, RuleUsage] = {}
    for server in servers:
        rule_id = rule_ids.get(server.client_name)
        if rule_id is None:
            continue
        pods, cpu, ram = usage.get(rule_id, RuleUsage(0, 0.0, 0.0))
        usage[rule_id] = RuleUsage(pods + 1, cpu + (server.cpu or 0.0), ram + (server.ram or 0.0))
    return usage


async def has_pending_start_server_operations(
    db: AsyncSession,
    client_name: str,
    image_tag: str,
    container_runtime: str,
    run_as_root: bool,
    server_kind: str,
    server_name: Optional[str] = None,
    scheduled_before: Optional[int] = None,
) -> bool:
    """Check whether any SCHEDULED START_SERVER operation for matching criteria was scheduled before the given time."""
    if scheduled_before is None:
        scheduled_before = current_time_millis()

    client_result = await db.execute(select(Client).filter(Client.name == client_name))
    client = client_result.scalar_one_or_none()

    if not client:
        return False

    query = select(AsyncOperation).filter(
        AsyncOperation.request_type == AsyncOperationType.START_SERVER,
        AsyncOperation.status == AsyncOperationStatus.SCHEDULED,
        AsyncOperation.scheduled_at < scheduled_before,
        AsyncOperation.client_id == client.id,
    )

    result = await db.execute(query)
    operations = result.scalars().all()

    for op in operations:
        if op.request:
            try:
                request_data = json.loads(op.request)
                # StartServerRequest uses runtime_class_name, mapped here as container_runtime
                if (
                    request_data.get("image_tag") == image_tag
                    and request_data.get("runtime_class_name") == container_runtime
                    and request_data.get("run_as_root") == run_as_root
                    and request_data.get("server_kind") == server_kind
                    # If server_name is specified, it must match too
                    and (server_name is None or request_data.get("server_name") == server_name)
                ):
                    return True
            except (json.JSONDecodeError, KeyError):
                continue

    return False


class ServerReuseLookupResult(NamedTuple):
    server: Optional[IdeGYMServer]
    blocked_by_fifo: bool


async def find_matching_finished_server(
    db: AsyncSession,
    client_name: str,
    server_name: Optional[str],
    image_tag: str,
    container_runtime: Optional[str],
    run_as_root: bool,
    server_kind: str,
    enable_fifo_check: bool = False,
) -> ServerReuseLookupResult:
    """
    Find a FINISHED server that can be reused, optionally respecting FIFO ordering.

    When enable_fifo_check is True, a SCHEDULED START_SERVER operation that was created
    before this call will block reuse and signal the caller to wait its turn in the queue.
    The selected server is locked with FOR UPDATE SKIP LOCKED to prevent two concurrent
    callers from claiming the same server.

    Returns a ServerReuseLookupResult where blocked_by_fifo=True means a matching server
    exists but this request must wait for older queued operations to proceed first.
    """

    def build_query(with_lock: bool = False):
        query = select(IdeGYMServer).filter(
            IdeGYMServer.client_name == client_name,
            IdeGYMServer.image_tag == image_tag,
            IdeGYMServer.availability == AvailabilityStatus.FINISHED,
            IdeGYMServer.container_runtime == container_runtime,
            IdeGYMServer.run_as_root == run_as_root,
            IdeGYMServer.server_kind == server_kind,
        )
        if server_name:
            query = query.filter(IdeGYMServer.server_name == server_name)

        if with_lock:
            # SKIP LOCKED lets concurrent callers each pick a different server rather than blocking.
            query = query.order_by(IdeGYMServer.last_heartbeat_time.desc()).limit(1).with_for_update(skip_locked=True)
        else:
            query = query.limit(1)

        return query

    if enable_fifo_check:
        has_pending = await has_pending_start_server_operations(
            db=db,
            client_name=client_name,
            image_tag=image_tag,
            container_runtime=container_runtime,
            run_as_root=run_as_root,
            server_kind=server_kind,
            server_name=server_name,
        )
        if has_pending:
            result = await db.execute(build_query(with_lock=False))
            has_finished_server = result.scalar_one_or_none() is not None
            return ServerReuseLookupResult(server=None, blocked_by_fifo=has_finished_server)

    result = await db.execute(build_query(with_lock=True))
    server = result.scalar_one_or_none()

    if server:
        server.last_heartbeat_time = current_time_millis()
        server.availability = AvailabilityStatus.REUSED
        await db.commit()
    return ServerReuseLookupResult(server=server, blocked_by_fifo=False)


async def save_idegym_server(
    db: AsyncSession,
    client_id: UUID,
    client_name: str,
    server_name: Optional[str],
    namespace: str,
    image_tag: Optional[str] = None,
    container_runtime: Optional[str] = None,
    cpu: float = 0.0,
    ram: float = 0.0,
    run_as_root: bool = False,
    server_kind: str = "idegym",
    service_port: int = 80,
    max_restarts: int = 0,
) -> IdeGYMServer:
    # Insert first to obtain an auto-increment ID, then derive generated_name from it.
    server = IdeGYMServer(
        client_id=client_id,
        client_name=client_name,
        server_name=server_name,
        namespace=namespace,
        image_tag=image_tag,
        container_runtime=container_runtime,
        cpu=cpu,
        ram=ram,
        run_as_root=run_as_root,
        server_kind=server_kind,
        service_port=service_port,
        max_restarts=max_restarts,
    )
    db.add(server)
    await db.flush()  # assigns ID without committing

    base_name = server_name if server_name else "idegym-server"
    server.generated_name = f"{base_name}-{server.id}"
    await db.commit()
    return server


async def extend_idegym_server_keepalive(
    db: AsyncSession, server_id: int, client_id: UUID, until: int
) -> Optional[IdeGYMServer]:
    """Hold a client's own live server against the inactivity reaper until ``until`` epoch millis.

    The window is only ever extended, so concurrent holders cannot cut each other short. It must be
    one ``UPDATE``: a read-then-write lets a shorter request commit last, while a blocked update
    re-evaluates ``GREATEST`` against the committed row under ``READ COMMITTED``.

    Returns ``None`` when the server is missing, foreign or terminal; a terminal server is never
    revived by keepalive.
    """
    query = (
        update(IdeGYMServer)
        .where(
            IdeGYMServer.id == server_id,
            IdeGYMServer.client_id == client_id,
            IdeGYMServer.availability.not_in([status for status in AvailabilityStatus if status.is_terminal]),
        )
        .values(keepalive_until=func.greatest(func.coalesce(IdeGYMServer.keepalive_until, 0), until))
        .returning(IdeGYMServer)
        .execution_options(synchronize_session="fetch")
    )
    result = await db.execute(query)
    server = result.scalar_one_or_none()
    await db.commit()
    return server


async def update_idegym_server_heartbeat(
    db: AsyncSession,
    server_id: int,
    availability: str = AvailabilityStatus.ALIVE,
    details: Optional[str] = None,
) -> Optional[IdeGYMServer]:
    """Move a live server to ``availability``; a terminal server is returned untouched.

    One conditional ``UPDATE``: a writer that waited on the row re-checks its terminal guard against
    the committed row, so two terminal writes cannot both release the quota, and a FINISHED write
    cannot bring back a server that was just KILLED. Quota is released only by the write that moved
    the row into a releasing status, after the rule set lock is taken (see
    :func:`lock_resource_limit_rules` for the lock order).
    """
    releasing = availability in QUOTA_RELEASING_STATUSES
    if releasing:
        await lock_rule_set_shared(db)

    values: dict[str, Any] = {"availability": availability, "last_heartbeat_time": current_time_millis()}
    if details is not None:
        values["details"] = details
    query = (
        update(IdeGYMServer)
        .where(
            IdeGYMServer.id == server_id,
            IdeGYMServer.availability.not_in([status for status in AvailabilityStatus if status.is_terminal]),
        )
        .values(**values)
        .returning(IdeGYMServer)
        .execution_options(populate_existing=True)
    )
    server = (await db.execute(query)).scalar_one_or_none()
    if server is None:
        await db.commit()
        return await db.get(IdeGYMServer, server_id, populate_existing=True)

    if releasing:
        await subtract_resources_from_rule(db, server.client_name, server.cpu, server.ram)

    await db.commit()
    return server


async def settle_deletion_failed_server(db: AsyncSession, server_id: int) -> Optional[IdeGYMServer]:
    """Mark a DELETION_FAILED server STOPPED and release its quota, once its Deployment is gone.

    DELETION_FAILED keeps its quota because its Deployment may still be running, and as a terminal
    status nothing moves it on, so a server whose Deployment was later deleted by hand would hold
    its CPU, RAM, and pod slot forever. Any other status is returned untouched.

    The transition is one conditional ``UPDATE`` taken in the same lock order as every release, so
    of two concurrent callers only the one that moved the row releases the quota.
    """
    await lock_rule_set_shared(db)
    query = (
        update(IdeGYMServer)
        .where(IdeGYMServer.id == server_id, IdeGYMServer.availability == AvailabilityStatus.DELETION_FAILED)
        .values(availability=AvailabilityStatus.STOPPED, last_heartbeat_time=current_time_millis())
        .returning(IdeGYMServer)
        .execution_options(populate_existing=True)
    )
    server = (await db.execute(query)).scalar_one_or_none()
    if server is None:
        await db.commit()
        return await db.get(IdeGYMServer, server_id, populate_existing=True)

    await subtract_resources_from_rule(db, server.client_name, server.cpu, server.ram)
    await db.commit()
    return server


async def subtract_resources_from_rule(
    db: AsyncSession, client_name: str, cpu_amount: Optional[float], ram_amount: Optional[float]
) -> None:
    matching_rule = await find_matching_resource_limit_rule(db, client_name, lock_rule_set=True)
    if not matching_rule:
        return

    # GREATEST skips a NULL argument, so a server row without cpu or ram must subtract 0, not clear the counter.
    cpu_amount = cpu_amount or 0.0
    ram_amount = ram_amount or 0.0
    release = (
        update(ResourceLimitRule)
        .where(ResourceLimitRule.id == matching_rule.id)
        .values(
            used_cpu=func.greatest(0.0, ResourceLimitRule.used_cpu - cpu_amount),
            used_ram=func.greatest(0.0, ResourceLimitRule.used_ram - ram_amount),
            current_pods=func.greatest(0, ResourceLimitRule.current_pods - 1),
        )
        .returning(ResourceLimitRule.used_cpu, ResourceLimitRule.used_ram, ResourceLimitRule.current_pods)
        .execution_options(synchronize_session=False)
    )
    released = (await db.execute(release)).one()
    _set_rule_usage(matching_rule, released)
    logger.info(
        f"Subtracted {cpu_amount} CPU and {ram_amount} RAM from rule {matching_rule.client_name_regex}. "
        f"New usage: {matching_rule.used_cpu}/{matching_rule.cpu_limit} CPU, "
        f"{matching_rule.used_ram}/{matching_rule.ram_limit} RAM, "
        f"{matching_rule.current_pods}/{matching_rule.pods_limit} pods"
    )


def _set_rule_usage(rule: ResourceLimitRule, usage: Row[tuple[float, float, int]]) -> None:
    """Align the in-session rule with the counters an ``UPDATE ... RETURNING`` wrote past the ORM."""
    set_committed_value(rule, "used_cpu", usage.used_cpu)
    set_committed_value(rule, "used_ram", usage.used_ram)
    set_committed_value(rule, "current_pods", usage.current_pods)


async def _link_operation_to_server(
    db: AsyncSession,
    async_operation_id: int,
    server_id: int,
    lease_owner: Optional[str],
    attempt: Optional[int],
) -> None:
    """Record the server an operation created or reused, in the caller's transaction.

    Fenced on the claim when one is given, and refused when the operation already has a server, so
    a superseded attempt cannot attach a second server. Raises :class:`LeaseLostError` instead, and
    the caller's transaction must roll back with it.
    """
    conditions = [AsyncOperation.id == async_operation_id, AsyncOperation.server_id.is_(None)]
    if lease_owner is not None:
        conditions += [AsyncOperation.lease_owner == lease_owner, AsyncOperation.attempts == attempt]
    linked = await db.execute(
        update(AsyncOperation).where(*conditions).values(server_id=server_id).returning(AsyncOperation.id)
    )
    if linked.scalar_one_or_none() is None:
        raise LeaseLostError(
            f"Operation {async_operation_id} is no longer held by {lease_owner} at attempt {attempt}, "
            f"or already has a server; not linking server {server_id}"
        )


async def update_idegym_server_owner(
    db: AsyncSession,
    server_id: int,
    client_id: UUID,
    async_operation_id: Optional[int] = None,
    lease_owner: Optional[str] = None,
    attempt: Optional[int] = None,
) -> Optional[IdeGYMServer]:
    """Hand a reused server to a new client, clearing the previous owner's keepalive hold.

    With ``async_operation_id``, the operation is linked to the server in the same transaction; see
    :func:`_link_operation_to_server` for when that raises :class:`LeaseLostError`.
    """
    server = await get_idegym_server(db, server_id)
    if not server:
        return None

    if async_operation_id is not None:
        try:
            await _link_operation_to_server(db, async_operation_id, server_id, lease_owner, attempt)
        except LeaseLostError:
            await db.rollback()
            raise

    server.client_id = client_id
    server.keepalive_until = None
    await db.commit()
    return server


async def get_async_operation(db: AsyncSession, async_operation_id: int) -> Optional[AsyncOperation]:
    result = await db.execute(select(AsyncOperation).filter(AsyncOperation.id == async_operation_id))
    return result.scalar_one_or_none()


async def get_recent_async_operations(
    db: AsyncSession,
    server_id: Optional[int] = None,
    client_id: Optional[UUID] = None,
    statuses: Optional[Collection[AsyncOperationStatus]] = None,
    request_types: Optional[Collection[AsyncOperationType]] = None,
    limit: int = 50,
) -> list[AsyncOperation]:
    """The newest operations first, narrowed by whichever filters are given."""
    query = select(AsyncOperation).order_by(AsyncOperation.id.desc()).limit(limit)
    if server_id is not None:
        query = query.filter(AsyncOperation.server_id == server_id)
    if client_id is not None:
        query = query.filter(AsyncOperation.client_id == client_id)
    if statuses:
        query = query.filter(AsyncOperation.status.in_(list(statuses)))
    if request_types:
        query = query.filter(AsyncOperation.request_type.in_(list(request_types)))
    result = await db.execute(query)
    return list(result.scalars().all())


async def save_async_operation(
    db: AsyncSession,
    async_operation_type: AsyncOperationType,
    client_id: Optional[UUID] = None,
    server_id: Optional[int] = None,
    request: Optional[Any] = None,
    idempotency_key: Optional[str] = None,
    request_hash: Optional[str] = None,
    lease_owner: Optional[str] = None,
    lease_expires_at: Optional[int] = None,
    deadline_at: Optional[int] = None,
) -> AsyncOperation:
    """Save a SCHEDULED operation; with ``lease_owner``, already claimed by it as attempt 1."""
    async_operation = AsyncOperation(
        request_type=str(async_operation_type),
        status=AsyncOperationStatus.SCHEDULED,
        client_id=client_id,
        server_id=server_id,
        request=serialize_as_json_string(request),
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        attempts=1 if lease_owner is not None else 0,
        lease_owner=lease_owner,
        lease_expires_at=lease_expires_at,
        deadline_at=deadline_at,
    )
    db.add(async_operation)
    await db.commit()
    return async_operation


async def save_async_operation_once(
    db: AsyncSession,
    async_operation_type: AsyncOperationType,
    client_id: UUID,
    idempotency_key: str,
    request_hash: str,
    server_id: Optional[int] = None,
    request: Optional[Any] = None,
    lease_owner: Optional[str] = None,
    lease_expires_at: Optional[int] = None,
    deadline_at: Optional[int] = None,
) -> tuple[AsyncOperation, bool]:
    """Save the operation unless the client already saved one under ``idempotency_key``.

    Returns the operation and whether this call created it. A concurrent call with the same key
    waits on the unique index until the first one commits or rolls back, so exactly one creates
    the row. The existing row is returned as it is: the caller compares its ``request_hash`` to
    tell a retry from a key reused for a different request.

    A created operation is claimed by ``lease_owner`` as attempt 1 when one is given; an existing
    one keeps its own claim.
    """
    insert_operation = (
        insert(AsyncOperation)
        .values(
            request_type=str(async_operation_type),
            status=AsyncOperationStatus.SCHEDULED,
            client_id=client_id,
            server_id=server_id,
            request=serialize_as_json_string(request),
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            attempts=1 if lease_owner is not None else 0,
            lease_owner=lease_owner,
            lease_expires_at=lease_expires_at,
            deadline_at=deadline_at,
        )
        .on_conflict_do_nothing(
            index_elements=[AsyncOperation.client_id, AsyncOperation.idempotency_key],
            index_where=AsyncOperation.idempotency_key.isnot(None),
        )
        .returning(AsyncOperation)
    )
    existing_operation = select(AsyncOperation).filter(
        AsyncOperation.client_id == client_id, AsyncOperation.idempotency_key == idempotency_key
    )
    # Retention can delete the conflicting row between the two statements; the next insert then succeeds.
    while True:
        created = (await db.execute(insert_operation)).scalar_one_or_none()
        if created is not None:
            await db.commit()
            return created, True
        existing = (await db.execute(existing_operation)).scalar_one_or_none()
        if existing is not None:
            await db.commit()
            return existing, False


async def update_async_operation(
    db: AsyncSession,
    async_operation_id: int,
    async_operation_status: str,
    orchestrator_pod: Optional[str] = None,
    result: Optional[Any] = None,
    lease_owner: Optional[str] = None,
    attempt: Optional[int] = None,
) -> Optional[AsyncOperation]:
    """Move an operation to ``async_operation_status``.

    Given a ``lease_owner`` and ``attempt``, the write is fenced on that claim: when another claim
    has superseded it, nothing changes and ``None`` is returned, as for an unknown operation.
    """
    query = select(AsyncOperation).filter(AsyncOperation.id == async_operation_id).with_for_update()
    if lease_owner is not None:
        query = query.filter(AsyncOperation.lease_owner == lease_owner, AsyncOperation.attempts == attempt)
    result_query = await db.execute(query)
    async_operation = result_query.scalar_one_or_none()
    if not async_operation:
        return None

    async_operation.status = async_operation_status
    async_operation.orchestrator_pod = orchestrator_pod if orchestrator_pod else async_operation.orchestrator_pod

    if result is not None:
        async_operation.result = serialize_as_json_string(result)

    if async_operation_status is AsyncOperationStatus.IN_PROGRESS and async_operation.finished_at is None:
        async_operation.started_at = current_time_millis()

    if async_operation_status in [
        AsyncOperationStatus.SUCCEEDED,
        AsyncOperationStatus.FAILED,
        AsyncOperationStatus.CANCELLED,
    ]:
        async_operation.finished_at = current_time_millis()

    await db.commit()
    return async_operation


async def renew_operation_leases(db: AsyncSession, owner: str, operation_ids: Collection[int], until: int) -> set[int]:
    """Extend ``owner``'s leases on ``operation_ids`` to ``until``; returns the ids it still holds.

    An id missing from the result was claimed by another process, deferred, or has finished.
    """
    if not operation_ids:
        return set()
    query = (
        update(AsyncOperation)
        .where(
            AsyncOperation.id.in_(list(operation_ids)),
            AsyncOperation.lease_owner == owner,
            text(ACTIVE_OPERATION_PREDICATE),
        )
        .values(lease_expires_at=until)
        .returning(AsyncOperation.id)
    )
    renewed = set((await db.execute(query)).scalars().all())
    await db.commit()
    return renewed


async def claim_expired_operations(
    db: AsyncSession, owner: str, now: int, until: int, limit: int
) -> list[AsyncOperation]:
    """Claim up to ``limit`` active operations whose lease expired before ``now``, oldest lease first.

    Each claimed row gets ``owner``, a lease until ``until``, and one more attempt, which fences off
    its previous owner. ``orchestrator_pod`` still names the process that last ran it. SKIP LOCKED
    lets concurrent claimers take disjoint rows. Rows without a lease are never claimed.
    """
    # A CTE with FOR UPDATE is never inlined, so the candidates are selected and locked exactly once.
    candidates = (
        select(AsyncOperation.id)
        .where(text(ACTIVE_OPERATION_PREDICATE), AsyncOperation.lease_expires_at < now)
        .order_by(AsyncOperation.lease_expires_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .cte("candidates")
    )
    query = (
        update(AsyncOperation)
        .where(AsyncOperation.id.in_(select(candidates.c.id)))
        .values(lease_owner=owner, lease_expires_at=until, attempts=AsyncOperation.attempts + 1)
        .returning(AsyncOperation)
        .execution_options(populate_existing=True)
    )
    claimed = list((await db.execute(query)).scalars().all())
    await db.commit()
    return claimed


async def defer_operation(
    db: AsyncSession, operation_id: int, owner: str, attempt: int, retry_at: int, error: str
) -> bool:
    """Hand a claimed operation back for any process to claim again from ``retry_at``.

    Fenced on the claim; returns whether it still held. The owner is cleared, so neither its lease
    renewal nor its shutdown release can cut the wait short.
    """
    query = (
        update(AsyncOperation)
        .where(
            AsyncOperation.id == operation_id,
            AsyncOperation.lease_owner == owner,
            AsyncOperation.attempts == attempt,
            text(ACTIVE_OPERATION_PREDICATE),
        )
        .values(lease_owner=None, lease_expires_at=retry_at, last_error=error)
        .returning(AsyncOperation.id)
    )
    deferred = (await db.execute(query)).scalar_one_or_none() is not None
    await db.commit()
    return deferred


async def release_operation_leases(db: AsyncSession, owner: str, now: int) -> int:
    """Expire every active lease ``owner`` holds at ``now``, so other processes claim them at once."""
    query = update(AsyncOperation).where(
        AsyncOperation.lease_owner == owner,
        AsyncOperation.lease_expires_at > now,
        text(ACTIVE_OPERATION_PREDICATE),
    )
    released = (await db.execute(query.values(lease_expires_at=now))).rowcount or 0
    await db.commit()
    return released


# Active rows come through ix_async_operations_active_lease and recently finished ones through
# ix_async_operations_terminal_finished, so both predicates are inlined as their indexes spell them.
_OPERATION_QUEUE_STATS = text(
    f"""
    SELECT
        request_type,
        count(*) FILTER (WHERE status = 'SCHEDULED') AS scheduled,
        count(*) FILTER (WHERE status = 'IN_PROGRESS') AS in_progress,
        coalesce(greatest(0, :now - min(scheduled_at) FILTER (WHERE {ACTIVE_OPERATION_PREDICATE})), 0)
            AS oldest_active_ms,
        count(*) FILTER (WHERE {ACTIVE_OPERATION_PREDICATE} AND lease_expires_at < :now) AS expired_leases,
        count(*) FILTER (WHERE {ACTIVE_OPERATION_PREDICATE} AND attempts > 1) AS retrying,
        count(*) FILTER (
            WHERE status = 'FAILED' AND finished_at > :finished_since AND finished_at <= :now
        ) AS failed_since,
        coalesce(sum(attempts - 1) FILTER (
            WHERE {TERMINAL_OPERATION_PREDICATE} AND attempts > 1
            AND finished_at > :finished_since AND finished_at <= :now
        ), 0) AS retries_since
    FROM async_operations
    WHERE {ACTIVE_OPERATION_PREDICATE}
        OR ({TERMINAL_OPERATION_PREDICATE} AND finished_at > :finished_since AND finished_at <= :now)
    GROUP BY request_type
    ORDER BY request_type
    """
)


async def operation_queue_stats(db: AsyncSession, now: int, finished_since: int) -> list[OperationQueueStats]:
    """Per request type, the active operations at ``now`` and what finished in ``(finished_since, now]``.

    Runs in the caller's transaction. Types with neither are left out.
    """
    rows = await db.execute(_OPERATION_QUEUE_STATS, {"now": now, "finished_since": finished_since})
    return [OperationQueueStats(*row) for row in rows]


async def get_job_status(db: AsyncSession, job_name: str) -> Optional[JobStatusRecord]:
    query = select(JobStatusRecord).filter(JobStatusRecord.job_name == job_name)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_recent_job_statuses(db: AsyncSession, limit: int = 100) -> list[JobStatusRecord]:
    """The newest image builds first."""
    result = await db.execute(select(JobStatusRecord).order_by(JobStatusRecord.id.desc()).limit(limit))
    return list(result.scalars().all())


async def get_job_status_by_id(db: AsyncSession, job_id: int) -> Optional[JobStatusRecord]:
    query = select(JobStatusRecord).filter(JobStatusRecord.id == job_id)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def save_job_status(
    db: AsyncSession,
    job_name: str,
    tag: str,
    status: str = Status.IN_PROGRESS,
    details: Optional[str] = None,
    request_id: Optional[str] = None,
    build_context: Optional[str] = None,
) -> JobStatusRecord:
    existing_record = await get_job_status(db, job_name)
    if existing_record:
        if build_context is not None:
            existing_record.build_context = build_context
        return await update_job_status(db, job_name, status, tag, details, request_id)

    job_status = JobStatusRecord(
        job_name=job_name, status=status, details=details, tag=tag, request_id=request_id, build_context=build_context
    )
    db.add(job_status)
    await db.commit()
    return job_status


async def update_job_status(
    db: AsyncSession,
    job_name: str,
    status: str,
    tag: str,
    details: Optional[str] = None,
    request_id: Optional[str] = None,
) -> Optional[JobStatusRecord]:
    job_status = await get_job_status(db, job_name)
    if not job_status:
        return None

    job_status.tag = tag
    job_status.status = status
    job_status.updated_at = current_time_millis()

    if details is not None:
        job_status.details = details

    if request_id is not None:
        job_status.request_id = request_id

    await db.commit()
    return job_status


async def create_resource_limit_rule(
    db: AsyncSession,
    client_name_regex: str,
    pods_limit: int,
    cpu_limit: float,
    ram_limit: float,
    priority: int = 0,
    used_cpu: float = 0.0,
    used_ram: float = 0.0,
    current_pods: int = 0,
) -> ResourceLimitRule:
    rule = ResourceLimitRule(
        client_name_regex=client_name_regex,
        pods_limit=pods_limit,
        cpu_limit=cpu_limit,
        ram_limit=ram_limit,
        used_cpu=used_cpu,
        used_ram=used_ram,
        current_pods=current_pods,
        priority=priority,
    )
    db.add(rule)
    await db.commit()
    return rule


async def get_resource_limit_rule(db: AsyncSession, rule_id: int) -> Optional[ResourceLimitRule]:
    query = select(ResourceLimitRule).filter(ResourceLimitRule.id == rule_id)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def update_resource_limit_rule(
    db: AsyncSession, rule_id: int, pods_limit: int, cpu_limit: float, ram_limit: float, priority: int
) -> Optional[ResourceLimitRule]:
    rule = await get_resource_limit_rule(db, rule_id)
    if not rule:
        return None

    rule.pods_limit = pods_limit
    rule.cpu_limit = cpu_limit
    rule.ram_limit = ram_limit
    rule.priority = priority

    await db.commit()
    return rule


async def lock_rule_set_shared(db: AsyncSession) -> None:
    """Hold the rule set in shared mode until the transaction ends, before reserving or releasing quota.

    Every reservation and release takes its locks in one order: this lock, then the server row it
    moves, then the limit rule row it adjusts. It runs as a statement of its own, so the statements
    after it read a snapshot taken after any rule edit in flight has committed.
    """
    await db.execute(select(func.pg_advisory_xact_lock_shared(RULE_SET_LOCK_ID)))


async def lock_resource_limit_rules(db: AsyncSession) -> list[ResourceLimitRule]:
    """Take the rule set for this transaction: no quota is reserved or released until it ends.

    Every reservation and release holds the rule set lock in shared mode for its whole transaction
    (:func:`lock_rule_set_shared`); taking it exclusively here waits for those in flight to commit
    and holds back new ones until this transaction does. So the servers read after this point are
    final, and a reservation that follows matches against the rules as this transaction leaves
    them. The rows are locked too, so they read as current.
    """
    await db.execute(select(func.pg_advisory_xact_lock(RULE_SET_LOCK_ID)))
    result = await db.execute(select(ResourceLimitRule).order_by(ResourceLimitRule.id).with_for_update())
    return list(result.scalars().all())


async def recalculate_rule_usage(db: AsyncSession) -> dict[int, tuple[RuleUsage, RuleUsage]]:
    """Rebuild every rule's usage counters from the servers table, inside the caller's transaction.

    The rule set is locked first, so a reservation or release racing this one either committed
    before the servers were read (and is counted) or waits for this commit (and then adjusts the
    rebuilt counters under the rules as they now stand), so the result is exact. Returns each rule's
    counters before and after.
    """
    rules = await lock_resource_limit_rules(db)
    usage = await recompute_rule_usage(db)
    changes: dict[int, tuple[RuleUsage, RuleUsage]] = {}
    for rule in rules:
        before = RuleUsage(rule.current_pods, rule.used_cpu, rule.used_ram)
        after = usage.get(rule.id, RuleUsage(0, 0.0, 0.0))
        rule.current_pods, rule.used_cpu, rule.used_ram = after
        changes[rule.id] = (before, after)
    return changes


async def regex_error(db: AsyncSession, regex: str) -> Optional[str]:
    """PostgreSQL's complaint about ``regex``, or ``None`` if it compiles.

    Quota enforcement matches with PostgreSQL's ``~``, whose dialect differs from Python's ``re``,
    so only PostgreSQL can say whether a rule's regex is usable.
    """
    try:
        async with db.begin_nested():
            await db.execute(select(literal("", Text).op("~")(regex)))
    except DBAPIError as error:
        return str(error.orig).splitlines()[-1] if error.orig else str(error)
    return None


async def save_resource_limit_rule(
    db: AsyncSession,
    rule_id: Optional[int],
    client_name_regex: str,
    pods_limit: int,
    cpu_limit: float,
    ram_limit: float,
    priority: int,
) -> Optional[ResourceLimitRule]:
    """Create a rule (``rule_id`` of ``None``) or update one, then rebuild every rule's counters.

    A new rule, a changed regex, or a changed priority moves servers from one rule to another, and
    their eventual release is charged to whichever rule matches then; rebuilding the counters in
    the same transaction keeps both sides in step. Returns ``None`` for an unknown ``rule_id``.
    """
    rules = {rule.id: rule for rule in await lock_resource_limit_rules(db)}
    if rule_id is None:
        rule = ResourceLimitRule(
            client_name_regex=client_name_regex,
            pods_limit=pods_limit,
            cpu_limit=cpu_limit,
            ram_limit=ram_limit,
            priority=priority,
        )
        db.add(rule)
    else:
        rule = rules.get(rule_id)
        if rule is None:
            return None
        rule.client_name_regex = client_name_regex
        rule.pods_limit = pods_limit
        rule.cpu_limit = cpu_limit
        rule.ram_limit = ram_limit
        rule.priority = priority
    await db.flush()
    await recalculate_rule_usage(db)
    await db.commit()
    await db.refresh(rule)
    return rule


async def delete_resource_limit_rule(db: AsyncSession, rule_id: int) -> bool:
    """Delete a rule and hand its servers to whichever rule matches them now."""
    rules = {rule.id: rule for rule in await lock_resource_limit_rules(db)}
    rule = rules.get(rule_id)
    if rule is None:
        return False
    await db.delete(rule)
    await db.flush()
    await recalculate_rule_usage(db)
    await db.commit()
    return True


async def find_matching_resource_limit_rule(
    db: AsyncSession, client_name: str, lock_rule_set: bool = False
) -> Optional[ResourceLimitRule]:
    """
    Return the highest-priority ResourceLimitRule whose regex matches client_name.

    Uses PostgreSQL's ~ operator for regex matching and orders by priority descending, then by id,
    so that more specific rules win over the catch-all ".*" default and ties resolve the same way
    every time.

    Pass ``lock_rule_set=True`` when about to reserve or release quota: the rule set lock is taken in
    shared mode first (:func:`lock_rule_set_shared`), so the match reads the rules as the last edit
    left them and no edit can outrank the rule before this transaction ends. The row itself is not
    locked; the caller adjusts it with one conditional ``UPDATE``.
    """
    query = (
        select(ResourceLimitRule)
        .where(func.cast(client_name, Text).op("~")(ResourceLimitRule.client_name_regex))
        .order_by(ResourceLimitRule.priority.desc(), ResourceLimitRule.id)
        .limit(1)
    )

    if lock_rule_set:
        await lock_rule_set_shared(db)

    result = await db.execute(query)
    return result.scalar_one_or_none()


async def check_resources_and_save_server(
    db: AsyncSession,
    client_id: UUID,
    client_name: str,
    server_name: str,
    namespace: str,
    cpu_request: float,
    ram_request: float,
    image_tag: Optional[str] = None,
    container_runtime: Optional[str] = None,
    run_as_root: bool = False,
    server_kind: str = "idegym",
    service_port: int = 80,
    snapshot_id: Optional[str] = None,
    max_restarts: int = 0,
    async_operation_id: Optional[int] = None,
    lease_owner: Optional[str] = None,
    attempt: Optional[int] = None,
) -> Optional[IdeGYMServer]:
    """
    Atomically reserve quota on the matching ResourceLimitRule and create the server record.

    The reservation is one conditional ``UPDATE ... WHERE used + request <= limit RETURNING``: an
    ``UPDATE`` that waited on the rule row re-checks its ``WHERE`` against the committed row, so
    concurrent callers never over-admit, and no Python round trip runs while the row is locked.
    Returns None if any resource limit (CPU, RAM, or pod count) would be exceeded.

    With ``async_operation_id``, the operation is linked to the new server in the same transaction,
    so a resumed operation finds the server its earlier attempt reserved. If the link is refused
    (see :func:`_link_operation_to_server`), :class:`LeaseLostError` propagates and neither the
    reservation nor the server is kept.
    """
    async with db.begin():
        matching_rule = await find_matching_resource_limit_rule(db, client_name, lock_rule_set=True)

        if not matching_rule:
            logger.error(f"No matching resource limit rule found for client {client_name}")
            return None

        reservation = (
            update(ResourceLimitRule)
            .where(
                ResourceLimitRule.id == matching_rule.id,
                ResourceLimitRule.used_cpu + cpu_request <= ResourceLimitRule.cpu_limit,
                ResourceLimitRule.used_ram + ram_request <= ResourceLimitRule.ram_limit,
                ResourceLimitRule.current_pods + 1 <= ResourceLimitRule.pods_limit,
            )
            .values(
                used_cpu=ResourceLimitRule.used_cpu + cpu_request,
                used_ram=ResourceLimitRule.used_ram + ram_request,
                current_pods=ResourceLimitRule.current_pods + 1,
            )
            .returning(ResourceLimitRule.used_cpu, ResourceLimitRule.used_ram, ResourceLimitRule.current_pods)
            .execution_options(synchronize_session=False)
        )
        reserved = (await db.execute(reservation)).one_or_none()
        if reserved is None:
            await _log_exhausted_limit(db, matching_rule.id, client_name, cpu_request, ram_request)
            return None
        _set_rule_usage(matching_rule, reserved)

        server = IdeGYMServer(
            client_id=client_id,
            client_name=client_name,
            server_name=server_name,
            namespace=namespace,
            image_tag=image_tag,
            container_runtime=container_runtime,
            cpu=cpu_request,
            ram=ram_request,
            run_as_root=run_as_root,
            server_kind=server_kind,
            service_port=service_port,
            max_restarts=max_restarts,
        )
        db.add(server)
        await db.flush()  # assigns ID without committing

        server.generated_name = f"{server_name}-{server.id}"
        # Mirror the pod's idegym.jetbrains.com/snapshot-id label: the restored-from id, or own name when fresh.
        server.snapshot_id = snapshot_id or server.generated_name

        if async_operation_id is not None:
            await _link_operation_to_server(db, async_operation_id, server.id, lease_owner, attempt)

        # Transaction commits on context exit; rolls back on exception.
    logger.info(
        f"Created server for client {client_name} with {cpu_request} CPU, {ram_request} RAM. "
        f"Rule {matching_rule.client_name_regex} now has {matching_rule.used_cpu}/{matching_rule.cpu_limit} CPU, "
        f"{matching_rule.used_ram}/{matching_rule.ram_limit} RAM, "
        f"{matching_rule.current_pods}/{matching_rule.pods_limit} pods"
    )
    return server


async def _log_exhausted_limit(
    db: AsyncSession, rule_id: int, client_name: str, cpu_request: float, ram_request: float
) -> None:
    """Re-read the rule after a refused reservation and log every limit the request would exceed."""
    query = select(ResourceLimitRule).filter(ResourceLimitRule.id == rule_id).execution_options(populate_existing=True)
    rule = (await db.execute(query)).scalar_one()
    exceeded = []
    if rule.used_cpu + cpu_request > rule.cpu_limit:
        exceeded.append(f"CPU {rule.used_cpu + cpu_request}/{rule.cpu_limit}")
    if rule.used_ram + ram_request > rule.ram_limit:
        exceeded.append(f"RAM {rule.used_ram + ram_request}/{rule.ram_limit}")
    if rule.current_pods + 1 > rule.pods_limit:
        exceeded.append(f"pods {rule.current_pods + 1}/{rule.pods_limit}")
    logger.warning(
        f"Client {client_name} has reached the limit of rule {rule.client_name_regex}: {', '.join(exceeded)}"
    )


async def acquire_advisory_lock(db: AsyncSession, lock_id: int) -> bool:
    """Attempt to acquire a PostgreSQL session-level advisory lock. Returns True if acquired."""
    try:
        result = await db.execute(text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": lock_id})
        acquired = result.scalar()
        if acquired:
            logger.info(f"Successfully acquired advisory lock {lock_id}")
        else:
            logger.info(f"Advisory lock {lock_id} is already taken by another process")
        return acquired
    except Exception as e:  # noqa: BLE001  # advisory-lock acquire is best-effort
        logger.error(f"Failed to acquire advisory lock {lock_id}: {e}")
        return False


async def release_advisory_lock(db: AsyncSession, lock_id: int) -> bool:
    """Release a PostgreSQL session-level advisory lock. Returns True if released."""
    try:
        result = await db.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": lock_id})
        released = result.scalar()
        if released:
            logger.info(f"Successfully released advisory lock {lock_id}")
        else:
            logger.warning(f"Failed to release advisory lock {lock_id} - may not have been held by this session")
        return released
    except Exception as e:  # noqa: BLE001  # advisory-lock release is best-effort
        logger.error(f"Failed to release advisory lock {lock_id}: {e}")
        return False


async def save_snapshot(
    db: AsyncSession,
    snapshot_name: str,
    request_hash: str,
    namespace: str,
    image_tag: str,
    server_name: str,
    runtime_class_name: Optional[str],
    run_as_root: bool,
    server_kind: str,
    pod_snapshot_name: Optional[str] = None,
) -> SnapshotRecord:
    record = SnapshotRecord(
        snapshot_name=snapshot_name,
        pod_snapshot_name=pod_snapshot_name,
        request_hash=request_hash,
        namespace=namespace,
        image_tag=image_tag,
        server_name=server_name,
        runtime_class_name=runtime_class_name,
        run_as_root=run_as_root,
        server_kind=server_kind,
    )
    db.add(record)
    await db.commit()
    return record


async def find_snapshot_by_request_hash(db: AsyncSession, request_hash: str) -> Optional[SnapshotRecord]:
    """Return the most recent snapshot for the given request hash."""
    query = (
        select(SnapshotRecord)
        .filter(SnapshotRecord.request_hash == request_hash)
        .order_by(SnapshotRecord.created_at.desc())
        .limit(1)
    )
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def save_snapshot_job(
    db: AsyncSession,
    job_id: str,
    request_hash: str,
    request: str,
    prepare_request_id: Optional[UUID] = None,
) -> SnapshotJobRecord:
    record = SnapshotJobRecord(
        job_id=job_id,
        status=Status.IN_PROGRESS,
        request_hash=request_hash,
        request=request,
        prepare_request_id=prepare_request_id,
    )
    db.add(record)
    await db.commit()
    return record


async def update_snapshot_job(
    db: AsyncSession,
    job_id: str,
    status: str,
    snapshot_id: Optional[int] = None,
    details: Optional[str] = None,
) -> Optional[SnapshotJobRecord]:
    record = await get_snapshot_job(db, job_id)
    if not record:
        return None

    record.status = status
    record.updated_at = current_time_millis()

    if snapshot_id is not None:
        record.snapshot_id = snapshot_id

    if details is not None:
        record.details = details

    await db.commit()
    return record


async def get_recent_snapshot_jobs(db: AsyncSession, limit: int = 100) -> list[SnapshotJobRecord]:
    """The newest snapshot jobs first."""
    result = await db.execute(select(SnapshotJobRecord).order_by(SnapshotJobRecord.id.desc()).limit(limit))
    return list(result.scalars().all())


async def get_recent_snapshots(db: AsyncSession, limit: int = 100) -> list[SnapshotRecord]:
    """The most recently updated snapshots first."""
    result = await db.execute(select(SnapshotRecord).order_by(SnapshotRecord.updated_at.desc()).limit(limit))
    return list(result.scalars().all())


async def get_snapshot_job(db: AsyncSession, job_id: str) -> Optional[SnapshotJobRecord]:
    query = select(SnapshotJobRecord).filter(SnapshotJobRecord.job_id == job_id)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_snapshot_job_with_name(
    db: AsyncSession, job_id: str
) -> Optional[tuple[SnapshotJobRecord, Optional[str], Optional[str]]]:
    """Return a job record with the snapshot_name and pod_snapshot_name from the linked row (if any)."""
    query = (
        select(SnapshotJobRecord, SnapshotRecord.snapshot_name, SnapshotRecord.pod_snapshot_name)
        .outerjoin(SnapshotRecord, SnapshotJobRecord.snapshot_id == SnapshotRecord.id)
        .filter(SnapshotJobRecord.job_id == job_id)
    )
    result = await db.execute(query)
    row = result.one_or_none()
    if row is None:
        return None
    job, snapshot_name, pod_snapshot_name = row
    return job, snapshot_name, pod_snapshot_name


async def save_snapshot_prepare_request(
    db: AsyncSession,
    request_id: UUID,
    total_requested: int,
) -> SnapshotPrepareRequestRecord:
    record = SnapshotPrepareRequestRecord(
        id=request_id,
        total_requested=total_requested,
    )
    db.add(record)
    await db.commit()
    return record


async def save_snapshot_prepare_batch(
    db: AsyncSession,
    request_id: UUID,
    jobs: list[SnapshotPipelineJob],
) -> SnapshotPrepareRequestRecord:
    """Create a prepare request and all its jobs atomically in a single transaction."""
    prepare_record = SnapshotPrepareRequestRecord(
        id=request_id,
        total_requested=len(jobs),
    )
    db.add(prepare_record)
    await db.flush()
    for job in jobs:
        db.add(
            SnapshotJobRecord(
                job_id=job.job_id,
                status=Status.IN_PROGRESS,
                request_hash=job.request_hash,
                request=job.serialized_request,
                prepare_request_id=request_id,
            )
        )
    await db.commit()
    return prepare_record


async def increment_snapshot_prepare_succeeded(db: AsyncSession, request_id: UUID) -> None:
    await db.execute(
        update(SnapshotPrepareRequestRecord)
        .where(SnapshotPrepareRequestRecord.id == request_id)
        .values(succeeded=SnapshotPrepareRequestRecord.succeeded + 1, updated_at=current_time_millis())
    )
    await db.commit()


async def increment_snapshot_prepare_failed(db: AsyncSession, request_id: UUID) -> None:
    await db.execute(
        update(SnapshotPrepareRequestRecord)
        .where(SnapshotPrepareRequestRecord.id == request_id)
        .values(failed=SnapshotPrepareRequestRecord.failed + 1, updated_at=current_time_millis())
    )
    await db.commit()


async def get_snapshot_prepare_request(db: AsyncSession, request_id: UUID) -> Optional[SnapshotPrepareRequestRecord]:
    result = await db.execute(
        select(SnapshotPrepareRequestRecord).filter(SnapshotPrepareRequestRecord.id == request_id)
    )
    return result.scalar_one_or_none()


async def get_snapshot_prepare_request_with_results(
    db: AsyncSession, request_id: UUID
) -> Optional[tuple[SnapshotPrepareRequestRecord, list[tuple[str, str, Optional[str], Optional[str], Optional[str]]]]]:
    """
    Return the prepare request record along with per-job results for all jobs in the batch.

    Each job result is a tuple of
    (request_hash, status, snapshot_name_or_none, pod_snapshot_name_or_none, details_or_none).
    snapshot_name and pod_snapshot_name are populated only for successful jobs.
    """
    prepare = await get_snapshot_prepare_request(db, request_id)
    if prepare is None:
        return None

    query = (
        select(
            SnapshotJobRecord.request_hash,
            SnapshotJobRecord.status,
            SnapshotRecord.snapshot_name,
            SnapshotRecord.pod_snapshot_name,
            SnapshotJobRecord.details,
        )
        .outerjoin(SnapshotRecord, SnapshotJobRecord.snapshot_id == SnapshotRecord.id)
        .filter(SnapshotJobRecord.prepare_request_id == request_id)
    )
    result = await db.execute(query)
    job_results = [(row[0], row[1], row[2], row[3], row[4]) for row in result.all()]
    return prepare, job_results


async def mark_stale_async_operations_as_finished(
    db: AsyncSession, current_time: int, stale_inprogress: Duration
) -> int:
    """
    Mark IN_PROGRESS operations that started more than stale_inprogress ago as FINISHED_BY_WATCHER.

    This handles cases where the orchestrator restarted mid-operation and the task
    will never complete on its own. Only operations without a lease qualify, i.e. those the
    release before leases wrote: a leased operation is reclaimed or failed by the orchestrators.
    Returns the number of updated rows.
    """
    try:
        stale_inprogress_ms = int(stale_inprogress.total_seconds() * 1000)
        result = await db.execute(
            update(AsyncOperation)
            .where(
                AsyncOperation.started_at < (current_time - stale_inprogress_ms),
                AsyncOperation.status == AsyncOperationStatus.IN_PROGRESS,
                AsyncOperation.lease_expires_at.is_(None),
            )
            .values(status=AsyncOperationStatus.FINISHED_BY_WATCHER, finished_at=current_time)
        )
        updated_count = result.rowcount or 0
        if updated_count:
            await db.commit()
        logger.info(f"Marked {updated_count} stale IN_PROGRESS async operations as FINISHED_BY_WATCHER")
        return updated_count
    except Exception:
        logger.exception("Error marking stale async operations as FINISHED_BY_WATCHER")
        await db.rollback()
        return 0
