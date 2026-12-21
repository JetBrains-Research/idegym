"""The watcher's orphan reconciler, with its Kubernetes and database helpers mocked in ``idegym.watcher.reconcile``.

The decisions come from the real ``dashboard_health`` functions; Deployments, Services and server
rows are duck-typed. The database mock tracks whether a transaction is open, so every Kubernetes
call can assert that none is.
"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from idegym.api.exceptions import ResourceDeletionFailedException
from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.api.type import Duration
from idegym.orchestrator.database.database import RuleUsage
from idegym.watcher import reconcile
from idegym.watcher.reconcile import KILL_REASON, ReconcileMetrics, reconcile_rule_usage, reconcile_sandboxes
from kubernetes_asyncio.client.exceptions import ApiException
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from structlog.testing import capture_logs

NOW = 1_800_000_000_000
GRACE = Duration(minutes=2)
OLD = NOW - 60 * 60 * 1000
NAMESPACE = "idegym"


def _resource(name: str, created_ms: int = OLD, deleting: bool = False) -> SimpleNamespace:
    created = datetime.fromtimestamp(created_ms / 1000, tz=UTC)
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name, creation_timestamp=created, deletion_timestamp=created if deleting else None
        )
    )


def _server(
    server_id: int,
    name: str,
    availability: AvailabilityStatus,
    namespace: str = NAMESPACE,
    created_at: int = OLD,
    last_heartbeat_time: int = OLD,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=server_id,
        generated_name=name,
        availability=availability,
        namespace=namespace,
        created_at=created_at,
        last_heartbeat_time=last_heartbeat_time,
    )


@pytest.fixture
def reader(mocker) -> InMemoryMetricReader:
    reader = InMemoryMetricReader()
    mocker.patch.object(reconcile, "metrics", ReconcileMetrics(MeterProvider(metric_readers=[reader]).get_meter("t")))
    return reader


def _points(reader: InMemoryMetricReader, name: str) -> dict[tuple, Any]:
    data = reader.get_metrics_data()
    if data is None:
        return {}
    for metric in data.resource_metrics[0].scope_metrics[0].metrics:
        if metric.name == name:
            return {tuple(sorted(point.attributes.values())): point.value for point in metric.data.data_points}
    return {}


class Cluster:
    """The mocked Kubernetes and database sides of one reconcile pass."""

    def __init__(self, mocker) -> None:
        self.transaction_open = False
        self.rows: list[SimpleNamespace] = []
        self.listing: dict[str, Any] = {NAMESPACE: ([], [])}
        self.db = mocker.MagicMock()
        self.db.commit = mocker.AsyncMock(side_effect=self._end)
        self.db.rollback = mocker.AsyncMock(side_effect=self._end)

        mocker.patch.object(reconcile, "current_time_millis", return_value=NOW)
        mocker.patch.object(
            reconcile, "get_idegym_servers_by_status", new=mocker.AsyncMock(side_effect=self._by_status)
        )
        mocker.patch.object(
            reconcile, "get_idegym_servers_by_generated_names", new=mocker.AsyncMock(side_effect=self._by_names)
        )
        mocker.patch.object(reconcile, "list_sandbox_resources", new=mocker.AsyncMock(side_effect=self._list))
        self.clean_up_server = mocker.patch.object(
            reconcile, "clean_up_server", new=mocker.AsyncMock(side_effect=self._kubernetes)
        )
        self.delete_service = mocker.patch.object(
            reconcile, "delete_service", new=mocker.AsyncMock(side_effect=self._kubernetes)
        )
        self.settle = mocker.patch.object(
            reconcile, "settle_deletion_failed_server", new=mocker.AsyncMock(side_effect=self._settle)
        )
        self.heartbeat = mocker.patch.object(
            reconcile, "update_idegym_server_heartbeat", new=mocker.AsyncMock(side_effect=self._heartbeat)
        )

    async def _end(self) -> None:
        self.transaction_open = False

    def _read(self) -> None:
        self.transaction_open = True

    async def _by_status(self, db, statuses) -> list[SimpleNamespace]:
        self._read()
        return [row for row in self.rows if row.availability in statuses]

    async def _by_names(self, db, names) -> list[SimpleNamespace]:
        self._read()
        return [row for row in self.rows if row.generated_name in names]

    async def _list(self, selector: str, namespace: str) -> tuple[list, list]:
        assert not self.transaction_open, "a transaction was open across a Kubernetes call"
        assert selector == reconcile.SANDBOX_SELECTOR
        listing = self.listing.get(namespace, ([], []))
        if isinstance(listing, BaseException):
            raise listing
        return listing

    async def _kubernetes(self, name: str, namespace: str) -> None:
        assert not self.transaction_open, "a transaction was open across a Kubernetes call"

    async def _settle(self, db, server_id: int) -> Optional[SimpleNamespace]:
        self._read()
        return SimpleNamespace(id=server_id, availability=AvailabilityStatus.STOPPED)

    async def _heartbeat(self, db, server_id: int, availability, details=None) -> Optional[SimpleNamespace]:
        self._read()
        return SimpleNamespace(id=server_id, availability=availability)

    def deploy(self, *names: str, namespace: str = NAMESPACE, **kwargs) -> None:
        self.listing[namespace][0].extend(_resource(name, **kwargs) for name in names)

    def expose(self, *names: str, namespace: str = NAMESPACE, **kwargs) -> None:
        self.listing[namespace][1].extend(_resource(name, **kwargs) for name in names)

    async def reconcile(self, batch_size: int = 100, namespaces: Optional[set[str]] = None):
        return await reconcile_sandboxes(self.db, namespaces or {NAMESPACE}, GRACE, batch_size)

    def deleted(self) -> list[str]:
        return [call.args[0] for call in self.clean_up_server.await_args_list]


@pytest.fixture
def cluster(mocker, reader) -> Cluster:
    return Cluster(mocker)


async def test_a_deployment_without_a_row_is_deleted(cluster, reader):
    cluster.deploy("ghost")

    stats = await cluster.reconcile()

    cluster.clean_up_server.assert_awaited_once_with("ghost", NAMESPACE)
    assert (stats.actions, stats.failures, stats.pending, stats.namespaces_listed) == (1, 0, 0, 1)
    assert _points(reader, "idegym.watcher.reconcile.actions") == {("deleted", "deployment"): 1}
    assert _points(reader, "idegym.watcher.reconcile.pending") == {(): 0}
    assert _points(reader, "idegym.watcher.reconcile.last_success") != {}


@pytest.mark.parametrize("availability", [AvailabilityStatus.STOPPED, AvailabilityStatus.KILLED])
async def test_the_deployment_of_an_ended_server_is_deleted(cluster, availability):
    cluster.rows = [_server(1, "srv-1", availability)]
    cluster.deploy("srv-1")

    await cluster.reconcile()

    assert cluster.deleted() == ["srv-1"]
    cluster.settle.assert_not_awaited()


@pytest.mark.parametrize(
    ("server", "deployment"),
    [
        pytest.param({"last_heartbeat_time": NOW - 1000}, {}, id="row-changed-within-grace"),
        pytest.param({}, {"created_ms": NOW - 1000}, id="deployment-created-within-grace"),
        pytest.param({}, {"deleting": True}, id="deployment-terminating"),
    ],
)
async def test_an_ended_server_deployment_is_left_alone(cluster, reader, server, deployment):
    cluster.rows = [_server(1, "srv-1", AvailabilityStatus.STOPPED, **server)]
    cluster.deploy("srv-1", **deployment)

    stats = await cluster.reconcile()

    cluster.clean_up_server.assert_not_awaited()
    assert stats.actions == 0
    assert _points(reader, "idegym.watcher.reconcile.actions") == {}


async def test_a_deletion_failed_deployment_is_deleted_then_settled(cluster, reader):
    cluster.rows = [_server(7, "srv-7", AvailabilityStatus.DELETION_FAILED)]
    cluster.deploy("srv-7")

    stats = await cluster.reconcile()

    assert cluster.deleted() == ["srv-7"]
    cluster.settle.assert_awaited_once_with(cluster.db, 7)
    assert stats.actions == 2
    assert _points(reader, "idegym.watcher.reconcile.actions") == {
        ("deleted", "deployment"): 1,
        ("deletion_failed", "settled"): 1,
    }


async def test_a_failed_delete_is_not_settled_and_the_pass_goes_on(cluster, reader):
    cluster.rows = [_server(7, "srv-7", AvailabilityStatus.DELETION_FAILED, last_heartbeat_time=OLD - 1)]
    cluster.deploy("srv-7")
    cluster.deploy("ghost")

    async def delete(name: str, namespace: str) -> None:
        if name == "srv-7":
            raise ResourceDeletionFailedException("api down")

    cluster.clean_up_server.side_effect = delete

    stats = await cluster.reconcile()

    assert cluster.deleted() == ["srv-7", "ghost"]
    cluster.settle.assert_not_awaited()
    cluster.db.rollback.assert_awaited()
    assert (stats.actions, stats.failures) == (1, 1)
    assert _points(reader, "idegym.watcher.reconcile.failures") == {("delete",): 1}
    assert _points(reader, "idegym.watcher.reconcile.actions") == {
        ("deployment", "failed"): 1,
        ("deleted", "deployment"): 1,
    }
    assert _points(reader, "idegym.watcher.reconcile.last_success") == {}


async def test_a_deletion_failed_row_without_a_deployment_is_settled(cluster):
    cluster.rows = [_server(7, "srv-7", AvailabilityStatus.DELETION_FAILED)]

    stats = await cluster.reconcile()

    cluster.clean_up_server.assert_not_awaited()
    cluster.settle.assert_awaited_once_with(cluster.db, 7)
    assert stats.actions == 1


async def test_a_namespace_that_cannot_be_listed_is_left_untouched(cluster, reader):
    cluster.rows = [
        _server(7, "srv-7", AvailabilityStatus.DELETION_FAILED, namespace="restricted"),
        _server(8, "srv-8", AvailabilityStatus.ALIVE, namespace="restricted"),
    ]
    cluster.listing["restricted"] = ApiException(status=500, reason="Internal Server Error")

    stats = await cluster.reconcile()

    cluster.settle.assert_not_awaited()
    cluster.heartbeat.assert_not_awaited()
    assert (stats.namespaces_listed, stats.failures, stats.actions) == (1, 1, 0)
    assert _points(reader, "idegym.watcher.reconcile.failures") == {("list",): 1}


async def test_namespaces_holding_rows_are_listed_besides_the_watchers_own(cluster):
    cluster.rows = [_server(8, "srv-8", AvailabilityStatus.ALIVE, namespace="team")]
    cluster.listing["team"] = ([_resource("srv-8")], [])

    await cluster.reconcile()

    listed = sorted(call.args[1] for call in reconcile.list_sandbox_resources.await_args_list)
    assert listed == [NAMESPACE, "team"]


async def test_a_live_server_whose_deployment_exists_is_left_alone(cluster):
    # The reconciler never looks at pods: a Deployment whose pods are gone is the crash detector's business.
    cluster.rows = [_server(1, "srv-1", AvailabilityStatus.ALIVE), _server(2, "srv-2", AvailabilityStatus.FINISHED)]
    cluster.deploy("srv-1", "srv-2")
    cluster.expose("srv-1", "srv-2")

    stats = await cluster.reconcile()

    cluster.clean_up_server.assert_not_awaited()
    cluster.delete_service.assert_not_awaited()
    cluster.heartbeat.assert_not_awaited()
    assert stats.actions == 0


async def test_a_live_server_without_a_deployment_is_killed(cluster, reader):
    cluster.rows = [_server(3, "srv-3", AvailabilityStatus.REUSED)]

    stats = await cluster.reconcile()

    cluster.heartbeat.assert_awaited_once_with(cluster.db, 3, AvailabilityStatus.KILLED, details=KILL_REASON)
    assert stats.actions == 1
    assert _points(reader, "idegym.watcher.reconcile.actions") == {("killed", "server"): 1}


async def test_a_server_that_ended_concurrently_is_not_counted_as_killed(cluster, reader):
    cluster.rows = [_server(3, "srv-3", AvailabilityStatus.ALIVE)]
    cluster.heartbeat.side_effect = None
    cluster.heartbeat.return_value = SimpleNamespace(id=3, availability=AvailabilityStatus.STOPPED)

    stats = await cluster.reconcile()

    assert (stats.actions, stats.failures) == (0, 0)
    assert _points(reader, "idegym.watcher.reconcile.actions") == {}


async def test_a_starting_server_without_a_deployment_is_left_alone(cluster):
    cluster.rows = [_server(3, "srv-3", AvailabilityStatus.ALIVE, created_at=NOW - 1000)]

    await cluster.reconcile()

    cluster.heartbeat.assert_not_awaited()


async def test_a_failed_kill_is_counted_and_rolled_back(cluster, reader):
    cluster.rows = [_server(3, "srv-3", AvailabilityStatus.ALIVE)]
    cluster.heartbeat.side_effect = RuntimeError("lock timeout")

    stats = await cluster.reconcile()

    assert stats.failures == 1
    cluster.db.rollback.assert_awaited()
    assert _points(reader, "idegym.watcher.reconcile.failures") == {("kill",): 1}


async def test_a_service_without_a_deployment_is_deleted(cluster, reader):
    cluster.expose("leftover")

    await cluster.reconcile()

    cluster.delete_service.assert_awaited_once_with("leftover", NAMESPACE)
    cluster.clean_up_server.assert_not_awaited()
    assert _points(reader, "idegym.watcher.reconcile.actions") == {("deleted", "service"): 1}


async def test_a_young_service_without_a_deployment_is_left_alone(cluster):
    cluster.expose("starting", created_ms=NOW - 1000)

    await cluster.reconcile()

    cluster.delete_service.assert_not_awaited()


async def test_only_the_oldest_repairs_run_and_the_rest_are_reported_pending(cluster, reader):
    minute = 60 * 1000
    cluster.deploy("ghost-3", created_ms=OLD - 3 * minute)
    cluster.deploy("ghost-1", created_ms=OLD - 5 * minute)
    cluster.deploy("ghost-5", created_ms=OLD - 1 * minute)
    cluster.expose("svc-2", created_ms=OLD - 4 * minute)
    cluster.rows = [_server(4, "srv-4", AvailabilityStatus.ALIVE, created_at=OLD - 2 * minute)]

    stats = await cluster.reconcile(batch_size=2)

    assert cluster.deleted() == ["ghost-1"]
    cluster.delete_service.assert_awaited_once_with("svc-2", NAMESPACE)
    cluster.heartbeat.assert_not_awaited()
    assert stats.pending == 3
    assert stats.oldest_pending_age_s == (NOW - (OLD - 3 * minute)) / 1000
    assert _points(reader, "idegym.watcher.reconcile.pending") == {(): 3}
    assert _points(reader, "idegym.watcher.reconcile.oldest_pending_age") == {(): stats.oldest_pending_age_s}


async def test_cancellation_is_not_swallowed(cluster):
    cluster.deploy("ghost")
    cluster.clean_up_server.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await cluster.reconcile()


async def test_logs_name_servers_but_carry_no_request_data(cluster):
    cluster.rows = [_server(3, "srv-3", AvailabilityStatus.ALIVE)]
    cluster.rows[0].request_body = "secret-body"
    cluster.deploy("ghost")

    with capture_logs() as logs:
        await cluster.reconcile()

    repairs = [entry for entry in logs if entry["event"] == "Repairing an orphan"]
    assert {(entry["kind"], entry["name"], entry["namespace"]) for entry in repairs} == {
        ("deployment", "ghost", NAMESPACE),
        ("server", "srv-3", NAMESPACE),
    }
    assert "secret-body" not in repr(logs)


async def test_rule_usage_corrections_are_committed_counted_and_logged(mocker, reader):
    changes = {
        1: (RuleUsage(5, 5.0, 10.0), RuleUsage(2, 2.0, 4.0)),
        2: (RuleUsage(1, 0.30000000000000004, 1.0), RuleUsage(1, 0.3, 1.0)),
    }
    mocker.patch.object(reconcile, "recalculate_rule_usage", new=mocker.AsyncMock(return_value=changes))
    db = mocker.MagicMock(commit=mocker.AsyncMock(), rollback=mocker.AsyncMock())
    db.execute = mocker.AsyncMock(return_value=mocker.MagicMock(all=lambda: [(1, "^team-.*")]))

    with capture_logs() as logs:
        corrected = await reconcile_rule_usage(db)

    assert corrected == 1
    db.commit.assert_awaited_once()
    (entry,) = [entry for entry in logs if entry["event"] == "Corrected limit rule usage drift"]
    assert (entry["rule_id"], entry["client_name_regex"], entry["pods_before"], entry["pods_after"]) == (
        1,
        "^team-.*",
        5,
        2,
    )
    assert _points(reader, "idegym.watcher.quota.corrections") == {(): 1}


async def test_a_failed_recount_is_rolled_back_counted_and_raised(mocker, reader):
    mocker.patch.object(reconcile, "recalculate_rule_usage", new=mocker.AsyncMock(side_effect=RuntimeError("boom")))
    db = mocker.MagicMock(commit=mocker.AsyncMock(), rollback=mocker.AsyncMock())

    with pytest.raises(RuntimeError):
        await reconcile_rule_usage(db)

    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    assert _points(reader, "idegym.watcher.reconcile.failures") == {("usage",): 1}


async def test_no_transaction_stays_open_from_a_database_repair_into_a_later_deletion(cluster):
    # Settling and killing re-read a row they leave alone, which opens a transaction of its own.
    cluster.rows = [
        _server(7, "srv-7", AvailabilityStatus.DELETION_FAILED, last_heartbeat_time=OLD - 2),
        _server(3, "srv-3", AvailabilityStatus.ALIVE, created_at=OLD - 1),
    ]
    cluster.deploy("ghost")
    cluster.expose("leftover")

    stats = await cluster.reconcile()

    assert (stats.actions, stats.failures) == (4, 0)
