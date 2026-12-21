"""The watcher's async operation queue metrics, from seeded rows to the Prometheus exposition."""

import pytest
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.orchestrator.database.database import create_client
from idegym.orchestrator.database.models import AsyncOperation
from idegym.watcher import operation_metrics
from idegym.watcher.operation_metrics import OperationMetrics, record_operation_metrics
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.sdk.metrics import MeterProvider
from prometheus_client import REGISTRY
from prometheus_client.openmetrics.exposition import generate_latest
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

NOW = 1_000_000


@pytest.fixture
def exposition(monkeypatch):
    reader = PrometheusMetricReader(scope_info_enabled=False)
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(operation_metrics, "_metrics", OperationMetrics(provider.get_meter("test")))
    yield lambda: generate_latest(REGISTRY).decode()
    provider.shutdown()


async def _seed(db: AsyncSession, **fields) -> None:
    client = await create_client(db, name=f"client-{fields.get('attempts')}-{fields.get('status')}", namespace="idegym")
    values = {
        "request_type": str(AsyncOperationType.START_SERVER),
        "status": AsyncOperationStatus.IN_PROGRESS,
        "client_id": client.id,
        "lease_owner": "pod-a:1",
        "lease_expires_at": NOW + 60_000,
        "attempts": 1,
        "scheduled_at": NOW - 1_000,
    }
    db.add(AsyncOperation(**{**values, **fields}))
    await db.commit()


def _line(text: str, prefix: str) -> str:
    return next(line for line in text.splitlines() if line.startswith(prefix))


async def test_pass_exports_gauges_and_counts_each_failure_once(db: AsyncSession, exposition):
    await record_operation_metrics(db, NOW - 10_000)  # the first pass only sets the scan time
    await _seed(db, lease_expires_at=NOW - 1, attempts=2, scheduled_at=NOW - 5_000)
    await _seed(db, status=AsyncOperationStatus.FAILED, attempts=3, finished_at=NOW - 10)

    await record_operation_metrics(db, NOW)
    text = exposition()

    for name in ("active", "oldest_active_age", "expired_leases", "retrying", "failed", "retries"):
        assert f"idegym_operations_{name}" in text
    assert 'request_type="START_SERVER"' in _line(text, "idegym_operations_expired_leases")
    assert _line(text, "idegym_operations_expired_leases").endswith(" 1.0")
    assert _line(text, "idegym_operations_oldest_active_age").endswith(" 5.0")
    assert _line(text, 'idegym_operations_active{request_type="START_SERVER",status="IN_PROGRESS"').endswith(" 1.0")
    assert _line(text, "idegym_operations_failed_total").split()[-1] in {"1", "1.0"}
    assert _line(text, "idegym_operations_retries_total").split()[-1] in {"2", "2.0"}

    await record_operation_metrics(db, NOW + 1_000)

    assert _line(exposition(), "idegym_operations_failed_total").split()[-1] in {"1", "1.0"}


async def test_warns_only_when_leases_stay_expired_across_passes(db: AsyncSession, exposition, mocker):
    warning = mocker.patch.object(operation_metrics.logger, "warning")
    await _seed(db, lease_expires_at=NOW - 1)

    await record_operation_metrics(db, NOW)
    warning.assert_not_called()

    await record_operation_metrics(db, NOW + 1_000)
    warning.assert_called_once()


async def test_a_metrics_error_is_logged_and_does_not_raise(db: AsyncSession, exposition, mocker):
    mocker.patch.object(operation_metrics, "operation_queue_stats", side_effect=RuntimeError("boom"))

    await record_operation_metrics(db, NOW)

    assert operation_metrics._metrics.last_scan is None
