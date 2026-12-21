"""Repair what the dashboard's health checks find: orphaned sandbox resources and drifted quota counters.

Two passes run once per watcher tick, after the timeout-based cleanup:

- :func:`reconcile_sandboxes` lists sandbox Deployments and Services and compares them with the
  server rows (:mod:`idegym.orchestrator.dashboard_health` decides what is an orphan). It deletes
  Deployments and Services nothing should own, settles DELETION_FAILED rows whose Deployment is gone,
  and marks live rows whose Deployment is gone KILLED. It is the only path that settles
  DELETION_FAILED rows on its own.
- :func:`reconcile_rule_usage` rebuilds every limit rule's usage counters from the servers table.
"""

import time
from collections.abc import Awaitable
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Optional

from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.api.type import Duration
from idegym.backend.utils.kubernetes_client import clean_up_server, delete_service, list_sandbox_resources
from idegym.orchestrator.dashboard_health import (
    EXPECTS_DEPLOYMENT,
    SANDBOX_SELECTOR,
    USAGE_EPSILON,
    Orphan,
    created_ms,
    find_orphan_services,
    find_orphans,
)
from idegym.orchestrator.database.database import (
    RuleUsage,
    get_idegym_servers_by_generated_names,
    get_idegym_servers_by_status,
    recalculate_rule_usage,
    settle_deletion_failed_server,
    update_idegym_server_heartbeat,
)
from idegym.orchestrator.database.models import ResourceLimitRule, current_time_millis
from idegym.utils.logging import get_logger
from opentelemetry.metrics import Meter, get_meter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger(__name__)

KILL_REASON = "Deployment not found by the watcher"


class ReconcileMetrics:
    # Every attribute value comes from a fixed set: Prometheus fails the scrape past its label_limit.
    def __init__(self, meter: Meter) -> None:
        self.actions = meter.create_counter(
            "idegym.watcher.reconcile.actions",
            unit="count",
            description="Orphan repairs, by kind (deployment, service, server, deletion_failed) and outcome",
        )
        self.failures = meter.create_counter(
            "idegym.watcher.reconcile.failures",
            unit="count",
            description="Reconciliation steps that failed, by stage (list, delete, settle, kill, usage)",
        )
        self.pending = meter.create_gauge(
            "idegym.watcher.reconcile.pending",
            unit="count",
            description="Orphan repairs left for later ticks by the per-tick batch size",
        )
        self.oldest_pending_age = meter.create_gauge(
            "idegym.watcher.reconcile.oldest_pending_age",
            unit="s",
            description="Age of the oldest orphan repair left for a later tick",
        )
        self.last_success = meter.create_gauge(
            "idegym.watcher.reconcile.last_success",
            unit="s",
            description="Unix time of the last orphan reconciliation pass that finished without a failure",
        )
        self.quota_corrections = meter.create_counter(
            "idegym.watcher.quota.corrections",
            unit="count",
            description="Limit rules whose usage counters the recount changed",
        )


metrics = ReconcileMetrics(get_meter("idegym.watcher"))


class Kind(StrEnum):
    DEPLOYMENT = "deployment"
    SERVICE = "service"
    SERVER = "server"
    DELETION_FAILED = "deletion_failed"


@dataclass(frozen=True)
class _Repair:
    kind: Kind
    namespace: str
    name: str
    # When the two sides started to disagree; the oldest repairs go first.
    since_ms: int
    server: Optional[Any] = None


@dataclass
class ReconcileStats:
    namespaces_listed: int = 0
    actions: int = 0
    pending: int = 0
    failures: int = 0
    oldest_pending_age_s: float = 0.0


def _repair_for(orphan: Orphan, now_ms: int) -> _Repair:
    if orphan.service is not None:
        return _Repair(Kind.SERVICE, orphan.namespace, orphan.name, created_ms(orphan.service) or now_ms)
    if orphan.deployment is None:
        server = orphan.server
        return _Repair(Kind.SERVER, orphan.namespace, orphan.name, server.created_at or now_ms, server)
    if orphan.server is None:
        return _Repair(Kind.DEPLOYMENT, orphan.namespace, orphan.name, created_ms(orphan.deployment) or now_ms)
    server = orphan.server
    return _Repair(Kind.DEPLOYMENT, orphan.namespace, orphan.name, server.last_heartbeat_time or now_ms, server)


async def reconcile_sandboxes(
    db: AsyncSession, namespaces: set[str], grace: Duration, batch_size: int
) -> ReconcileStats:
    """Repair, oldest first and at most ``batch_size`` per pass, where sandbox resources and server rows disagree.

    ``namespaces`` is the watcher's own; every namespace that still holds a live or DELETION_FAILED
    row is listed too. A namespace whose list fails is skipped entirely, so an API error never makes
    its rows look orphaned. No transaction stays open across a Kubernetes call, and a failed repair
    is logged, counted, rolled back and retried next tick while the pass goes on.
    """
    stats = ReconcileStats()
    grace_ms = int(grace.total_seconds() * 1000)

    rows = await get_idegym_servers_by_status(db, EXPECTS_DEPLOYMENT | {AvailabilityStatus.DELETION_FAILED})
    await db.commit()
    live = [row for row in rows if row.availability in EXPECTS_DEPLOYMENT]
    failed = [row for row in rows if row.availability == AvailabilityStatus.DELETION_FAILED]

    deployments: dict[str, list[Any]] = {}
    services: dict[str, list[Any]] = {}
    for namespace in sorted(namespaces | {row.namespace for row in rows if row.namespace}):
        try:
            deployments[namespace], services[namespace] = await list_sandbox_resources(SANDBOX_SELECTOR, namespace)
        except Exception:
            stats.failures += 1
            metrics.failures.add(1, {"stage": "list"})
            logger.warning(
                "Skipping a namespace whose sandbox resources could not be listed", namespace=namespace, exc_info=True
            )
    stats.namespaces_listed = len(deployments)

    names = {deployment.metadata.name for items in deployments.values() for deployment in items}
    owners = {server.generated_name: server for server in await get_idegym_servers_by_generated_names(db, names)}
    await db.commit()

    now_ms = current_time_millis()
    orphans = find_orphans(deployments, owners, live, now_ms, grace_ms=grace_ms)
    orphans += find_orphan_services(services, deployments, now_ms, grace_ms=grace_ms)
    repairs = [_repair_for(orphan, now_ms) for orphan in orphans]

    present = {
        (namespace, deployment.metadata.name) for namespace, items in deployments.items() for deployment in items
    }
    for server in failed:
        if server.namespace in deployments and (server.namespace, server.generated_name) not in present:
            since = server.last_heartbeat_time or now_ms
            repairs.append(_Repair(Kind.DELETION_FAILED, server.namespace, server.generated_name, since, server))

    repairs.sort(key=lambda repair: (repair.since_ms, repair.namespace, repair.name))
    batch, later = repairs[:batch_size], repairs[batch_size:]
    stats.pending = len(later)
    if later:
        stats.oldest_pending_age_s = max(now_ms - later[0].since_ms, 0) / 1000

    for repair in batch:
        await _apply(db, repair, stats)

    metrics.pending.set(stats.pending)
    metrics.oldest_pending_age.set(stats.oldest_pending_age_s)
    if stats.failures == 0:
        metrics.last_success.set(time.time())
    log = logger.info if stats.actions or stats.failures or stats.pending else logger.debug
    log(
        "Reconciled sandbox resources with the database",
        namespaces_listed=stats.namespaces_listed,
        actions=stats.actions,
        failures=stats.failures,
        pending=stats.pending,
        oldest_pending_age_s=stats.oldest_pending_age_s,
    )
    return stats


async def _apply(db: AsyncSession, repair: _Repair, stats: ReconcileStats) -> None:
    logger.info(
        "Repairing an orphan",
        kind=str(repair.kind),
        server_id=repair.server.id if repair.server is not None else None,
        name=repair.name,
        namespace=repair.namespace,
    )
    match repair.kind:
        case Kind.DEPLOYMENT:
            deleted, _ = await _attempt(db, repair, stats, "delete", clean_up_server(repair.name, repair.namespace))
            if not deleted:
                return
            _count(stats, Kind.DEPLOYMENT, "deleted")
            if repair.server is not None and repair.server.availability == AvailabilityStatus.DELETION_FAILED:
                await _settle(db, repair, stats)
        case Kind.SERVICE:
            deleted, _ = await _attempt(db, repair, stats, "delete", delete_service(repair.name, repair.namespace))
            if deleted:
                _count(stats, Kind.SERVICE, "deleted")
        case Kind.SERVER:
            kill = update_idegym_server_heartbeat(db, repair.server.id, AvailabilityStatus.KILLED, details=KILL_REASON)
            _, server = await _attempt(db, repair, stats, "kill", kill)
            # A concurrent stop may have ended the row first; the conditional UPDATE then left it as it was.
            if server is not None and server.availability == AvailabilityStatus.KILLED:
                _count(stats, Kind.SERVER, "killed")
        case Kind.DELETION_FAILED:
            await _settle(db, repair, stats)


async def _settle(db: AsyncSession, repair: _Repair, stats: ReconcileStats) -> None:
    _, server = await _attempt(db, repair, stats, "settle", settle_deletion_failed_server(db, repair.server.id))
    if server is not None and server.availability == AvailabilityStatus.STOPPED:
        _count(stats, Kind.DELETION_FAILED, "settled")


async def _attempt[T](
    db: AsyncSession, repair: _Repair, stats: ReconcileStats, stage: str, action: Awaitable[T]
) -> tuple[bool, Optional[T]]:
    """Await one repair step; on failure count and log it, roll back, and report it as not done."""
    try:
        result = await action
        # The database helpers commit, but on a row they leave alone they re-read it in a new transaction.
        await db.commit()
    except Exception:
        stats.failures += 1
        metrics.failures.add(1, {"stage": stage})
        metrics.actions.add(1, {"kind": str(repair.kind), "outcome": "failed"})
        logger.exception(
            "Orphan repair failed; retrying next tick",
            stage=stage,
            kind=str(repair.kind),
            server_id=repair.server.id if repair.server is not None else None,
            name=repair.name,
            namespace=repair.namespace,
        )
        with suppress(Exception):
            await db.rollback()
        return False, None
    return True, result


def _count(stats: ReconcileStats, kind: Kind, outcome: str) -> None:
    stats.actions += 1
    metrics.actions.add(1, {"kind": str(kind), "outcome": outcome})


def _differs(before: RuleUsage, after: RuleUsage) -> bool:
    return (
        before.pods != after.pods
        or abs(before.cpu - after.cpu) >= USAGE_EPSILON
        or abs(before.ram - after.ram) >= USAGE_EPSILON
    )


async def reconcile_rule_usage(db: AsyncSession) -> int:
    """Rebuild every limit rule's usage counters from the servers table in one committed transaction.

    :func:`recalculate_rule_usage` holds the rule set exclusively, so a reservation or release racing
    the recount is either counted or applied on top of it. Returns how many rules it corrected.
    """
    try:
        changes = await recalculate_rule_usage(db)
        corrected = {rule_id: change for rule_id, change in changes.items() if _differs(*change)}
        regexes: dict[int, str] = {}
        if corrected:
            query = select(ResourceLimitRule.id, ResourceLimitRule.client_name_regex).where(
                ResourceLimitRule.id.in_(list(corrected))
            )
            regexes = {rule_id: regex for rule_id, regex in (await db.execute(query)).all()}
        await db.commit()
    except Exception:
        metrics.failures.add(1, {"stage": "usage"})
        await db.rollback()
        raise

    for rule_id, (before, after) in corrected.items():
        logger.warning(
            "Corrected limit rule usage drift",
            rule_id=rule_id,
            client_name_regex=regexes.get(rule_id),
            pods_before=before.pods,
            pods_after=after.pods,
            cpu_before=before.cpu,
            cpu_after=after.cpu,
            ram_before=before.ram,
            ram_after=after.ram,
        )
    if corrected:
        metrics.quota_corrections.add(len(corrected))
    return len(corrected)
