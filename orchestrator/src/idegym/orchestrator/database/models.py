import time
from uuid import uuid4

from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.api.orchestrator.operations import AsyncOperationStatus
from idegym.api.status import Status
from sqlalchemy import BigInteger, Boolean, Column, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase


def current_time_millis():
    return int(time.time() * 1000)


TERMINAL_OPERATION_STATUSES: tuple[AsyncOperationStatus, ...] = (
    AsyncOperationStatus.SUCCEEDED,
    AsyncOperationStatus.FAILED,
    AsyncOperationStatus.CANCELLED,
    AsyncOperationStatus.FINISHED_BY_WATCHER,
)

# Inlined into SQL rather than bound: under asyncpg's generic prepared plans the planner can
# only match the partial indexes below against literal values. Migration 006 spells it out too.
TERMINAL_OPERATION_PREDICATE = "status IN ({}) AND finished_at IS NOT NULL".format(
    ", ".join(f"'{status}'" for status in TERMINAL_OPERATION_STATUSES)
)

ACTIVE_OPERATION_STATUSES: tuple[AsyncOperationStatus, ...] = (
    AsyncOperationStatus.SCHEDULED,
    AsyncOperationStatus.IN_PROGRESS,
)

# Inlined for the same reason; migration 008 spells it out for ix_async_operations_active_lease.
ACTIVE_OPERATION_PREDICATE = "status IN ({})".format(", ".join(f"'{status}'" for status in ACTIVE_OPERATION_STATUSES))


class Base(AsyncAttrs, DeclarativeBase):
    pass


class Client(Base):
    __tablename__ = "clients"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name = Column(String, index=True)
    namespace = Column(String, default="idegym")

    created_at = Column(BigInteger, default=current_time_millis)
    last_heartbeat_time = Column(BigInteger, default=current_time_millis)
    availability = Column(String, default=AvailabilityStatus.ALIVE)

    nodes_count = Column(BigInteger, default=0)


class IdeGYMServer(Base):
    __tablename__ = "servers"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    client_id = Column(UUID(as_uuid=True), ForeignKey("clients.id"), nullable=False)
    client_name = Column(String)

    server_name = Column(String)
    generated_name = Column(String, index=True, unique=True)
    namespace = Column(String, default="idegym")

    created_at = Column(BigInteger, default=current_time_millis)
    last_heartbeat_time = Column(BigInteger, default=current_time_millis)
    availability = Column(String, default=AvailabilityStatus.ALIVE)

    image_tag = Column(String, nullable=True)
    container_runtime = Column(String, nullable=True)
    cpu = Column(Float, default=0.0)  # cores
    ram = Column(Float, default=0.0)  # GB
    run_as_root = Column(Boolean, default=False, nullable=False)
    server_kind = Column(String, default="idegym", nullable=False)
    service_port = Column(Integer, default=80, nullable=False)

    # GKE snapshot group id (the idegym.jetbrains.com/snapshot-id pod label): the restored-from id
    # for servers started from a snapshot, otherwise the server's own generated_name.
    snapshot_id = Column(String, index=True, nullable=True)

    # Epoch millis until which an explicit keepalive holds this server against the inactivity reaper.
    # Distinct from last_heartbeat_time, which only ever means "a request finished at this point":
    # a sandbox can be legitimately in use and quiet, and only the client knows that.
    keepalive_until = Column(BigInteger, nullable=True)

    # Restarts tolerated before the watcher marks the server CRASHED and tears it down (0 = fail on first crash).
    max_restarts = Column(Integer, default=0, nullable=False)
    # Human-readable reason populated on terminal failures (e.g. the crash/OOM/eviction cause).
    details = Column(Text, nullable=True)

    @property
    def snapshot_name(self) -> str:
        return self.snapshot_id or self.generated_name


class ResourceLimitRule(Base):
    __tablename__ = "resource_limit_rules"

    id = Column(BigInteger, primary_key=True, autoincrement=True)

    client_name_regex = Column(String, index=True, unique=True, nullable=False)
    pods_limit = Column(Integer, nullable=False)
    cpu_limit = Column(Float, nullable=False)  # cores
    ram_limit = Column(Float, nullable=False)  # GB
    used_cpu = Column(Float, default=0.0, nullable=False)
    used_ram = Column(Float, default=0.0, nullable=False)
    current_pods = Column(Integer, default=0, nullable=False)
    priority = Column(Integer, default=0, nullable=False)  # higher priority rules win over lower ones


class JobStatusRecord(Base):
    __tablename__ = "job_statuses"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    job_name = Column(String, index=True, unique=True, nullable=False)
    # '<backend>://<location>' naming where the build runs, so the watcher can reconcile it.
    build_context = Column(String, nullable=True)

    details = Column(Text, nullable=True)
    tag = Column(String, nullable=False)
    request_id = Column(String, nullable=True)

    status = Column(String, default=Status.IN_PROGRESS)
    created_at = Column(BigInteger, default=current_time_millis)
    updated_at = Column(BigInteger, default=current_time_millis)


class SnapshotPrepareRequestRecord(Base):
    __tablename__ = "snapshot_prepare_requests"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    total_requested = Column(Integer, nullable=False)
    succeeded = Column(Integer, nullable=False, default=0)
    failed = Column(Integer, nullable=False, default=0)
    created_at = Column(BigInteger, default=current_time_millis)
    updated_at = Column(BigInteger, default=current_time_millis)


class SnapshotRecord(Base):
    __tablename__ = "snapshots"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    snapshot_name = Column(String, nullable=False)
    pod_snapshot_name = Column(String, nullable=True)
    request_hash = Column(String, index=True, nullable=False)
    namespace = Column(String, nullable=False)
    image_tag = Column(String, nullable=False)
    server_name = Column(String, nullable=False)
    runtime_class_name = Column(String, nullable=True)
    run_as_root = Column(Boolean, nullable=False, default=False)
    server_kind = Column(String, nullable=False)
    created_at = Column(BigInteger, default=current_time_millis)
    updated_at = Column(BigInteger, default=current_time_millis)


class SnapshotJobRecord(Base):
    __tablename__ = "snapshot_jobs"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    job_id = Column(String, index=True, unique=True, nullable=False)

    status = Column(String, default=Status.IN_PROGRESS)
    request_hash = Column(String, index=True, nullable=False)
    request = Column(Text, nullable=False)
    snapshot_id = Column(BigInteger, ForeignKey("snapshots.id"), nullable=True)
    prepare_request_id = Column(UUID(as_uuid=True), ForeignKey("snapshot_prepare_requests.id"), nullable=True)
    details = Column(Text, nullable=True)

    created_at = Column(BigInteger, default=current_time_millis)
    updated_at = Column(BigInteger, default=current_time_millis)


class AsyncOperation(Base):
    __tablename__ = "async_operations"

    id = Column(BigInteger, primary_key=True, autoincrement=True)

    request_type = Column(String, nullable=False)
    status = Column(String, default=AsyncOperationStatus.SCHEDULED)

    request = Column(Text, nullable=True)
    result = Column(Text, nullable=True)

    client_id = Column(UUID(as_uuid=True), ForeignKey("clients.id"))
    server_id = Column(BigInteger, ForeignKey("servers.id"), nullable=True)

    orchestrator_pod = Column(String, nullable=True)

    scheduled_at = Column(BigInteger, default=current_time_millis)
    started_at = Column(BigInteger, nullable=True)
    finished_at = Column(BigInteger, nullable=True)
    payloads_expired_at = Column(BigInteger, nullable=True)

    idempotency_key = Column(Text, nullable=True)
    request_hash = Column(Text, nullable=True)

    # Claims so far; each claim increments it, so (lease_owner, attempts) fences off a superseded owner.
    # 0 with a NULL lease marks a row the previous release wrote, which is never claimed.
    attempts = Column(Integer, nullable=False, default=0, server_default=text("0"))
    lease_owner = Column(Text, nullable=True)
    # Epoch millis after which any orchestrator process may claim the operation again.
    lease_expires_at = Column(BigInteger, nullable=True)
    deadline_at = Column(BigInteger, nullable=True)
    last_error = Column(Text, nullable=True)

    __table_args__ = (
        Index(
            "ix_async_operations_terminal_finished",
            "finished_at",
            "id",
            postgresql_where=text(TERMINAL_OPERATION_PREDICATE),
        ),
        Index(
            "ix_async_operations_payload_retention",
            "finished_at",
            "id",
            postgresql_where=text(f"{TERMINAL_OPERATION_PREDICATE} AND payloads_expired_at IS NULL"),
        ),
        # Migration 007 spells out the same predicate; ON CONFLICT names it to infer this index.
        Index(
            "uq_async_operations_client_idempotency_key",
            "client_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "ix_async_operations_active_lease",
            "lease_expires_at",
            postgresql_where=text(ACTIVE_OPERATION_PREDICATE),
        ),
    )
