import asyncio
from contextlib import asynccontextmanager
from secrets import token_hex
from unittest.mock import AsyncMock, MagicMock

import pytest
from idegym.api.config import WatcherConfig
from idegym.api.type import Duration
from idegym.watcher import operation_retention
from idegym.watcher.operation_retention import (
    LOCK_TIMEOUT_MS,
    OperationRetentionMetrics,
    retain_operations_once,
    run_operation_retention,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

NOW = 100 * 24 * 60 * 60 * 1000
BATCH = 3


@pytest.fixture
def reader() -> InMemoryMetricReader:
    return InMemoryMetricReader()


@pytest.fixture
def metrics(reader) -> OperationRetentionMetrics:
    return OperationRetentionMetrics(MeterProvider(metric_readers=[reader]).get_meter("test"))


@pytest.fixture
def config() -> WatcherConfig:
    return WatcherConfig(
        request_max_age=Duration(days=14),
        operation_payload_expiration_enabled=True,
        operation_payload_max_age=Duration(days=1),
        operation_retention_batch_size=BATCH,
    )


@pytest.fixture
def db_calls(mocker):
    @asynccontextmanager
    async def session():
        db = MagicMock()
        db.begin.return_value.__aenter__ = AsyncMock()
        db.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        yield db

    mocker.patch.object(operation_retention, "get_db_session", session)
    return {
        "timeouts": mocker.patch.object(operation_retention, "set_local_timeouts", new=AsyncMock()),
        "delete": mocker.patch.object(operation_retention, "delete_finished_operations", new=AsyncMock(return_value=0)),
        "expire": mocker.patch.object(operation_retention, "expire_operation_payloads", new=AsyncMock(return_value=0)),
        "oldest": mocker.patch.object(
            operation_retention, "oldest_retained_finish_times", new=AsyncMock(return_value=(None, None))
        ),
    }


def _points(reader, name):
    data = reader.get_metrics_data()
    if data is None:
        return {}
    for metric in data.resource_metrics[0].scope_metrics[0].metrics:
        if metric.name == name:
            return {next(iter(p.attributes.values())): p.value for p in metric.data.data_points}
    return {}


async def test_cutoffs_are_max_age_before_now(config, metrics, db_calls):
    await retain_operations_once(config, metrics, NOW)

    day = 24 * 60 * 60 * 1000
    db_calls["delete"].assert_awaited_once_with(
        db_calls["delete"].await_args.args[0], finished_before=NOW - 14 * day, batch_size=BATCH
    )
    assert db_calls["expire"].await_args.kwargs == {
        "finished_before": NOW - day,
        "finished_since": NOW - 14 * day,
        "expired_at": NOW,
        "batch_size": BATCH,
    }
    assert db_calls["timeouts"].await_args.kwargs == {
        "statement_timeout_ms": 5000,
        "lock_timeout_ms": LOCK_TIMEOUT_MS,
    }


async def test_payload_expiry_is_skipped_when_disabled(config, metrics, db_calls):
    config = config.model_copy(update={"operation_payload_expiration_enabled": False})

    await retain_operations_once(config, metrics, NOW)

    db_calls["delete"].assert_awaited_once()
    db_calls["expire"].assert_not_awaited()


@pytest.mark.parametrize(("rows", "expected"), [(BATCH, True), (BATCH - 1, False)])
async def test_full_batch_is_reported(config, metrics, db_calls, rows, expected):
    db_calls["delete"].return_value = rows

    assert await retain_operations_once(config, metrics, NOW) is expected


async def test_failed_action_is_counted_and_the_other_still_runs(config, metrics, reader, db_calls):
    db_calls["delete"].side_effect = RuntimeError("boom")
    db_calls["expire"].return_value = 2

    assert await retain_operations_once(config, metrics, NOW) is False

    assert _points(reader, "idegym.watcher.operation_retention.failures") == {"metadata": 1}
    assert _points(reader, "idegym.watcher.operation_retention.rows") == {"payload": 2}


async def test_rows_and_oldest_age_are_recorded(config, metrics, reader, db_calls):
    db_calls["delete"].return_value = 2
    db_calls["oldest"].return_value = (NOW - 60_000, None)

    await retain_operations_once(config, metrics, NOW)

    assert _points(reader, "idegym.watcher.operation_retention.rows") == {"metadata": 2}
    assert _points(reader, "idegym.watcher.operation_retention.oldest_age") == {"metadata": 60, "payload": 0}


async def test_failed_age_read_is_logged_not_counted(config, metrics, reader, db_calls):
    db_calls["oldest"].side_effect = RuntimeError("boom")

    await retain_operations_once(config, metrics, NOW)

    assert _points(reader, "idegym.watcher.operation_retention.failures") == {}
    assert _points(reader, "idegym.watcher.operation_retention.oldest_age") == {}


async def test_failure_logs_carry_no_payload(config, metrics, db_calls):
    secret = token_hex(16)
    db_calls["delete"].side_effect = RuntimeError(f"delete failed for {secret}")
    db_calls["expire"].return_value = 0

    with capture_logs() as records:
        await retain_operations_once(config, metrics, NOW)

    failures = [r for r in records if r["event"] == "Operation retention batch failed"]
    assert [r["action"] for r in failures] == ["metadata"]
    assert all(set(r) <= {"event", "log_level", "action", "exc_info"} for r in failures)
    assert secret not in str(records)


@pytest.mark.parametrize(("full", "pause_is_used"), [(True, True), (False, False)])
async def test_loop_sleeps_pause_after_full_pass_else_interval(mocker, config, metrics, full, pause_is_used):
    mocker.patch.object(operation_retention, "retain_operations_once", new=AsyncMock(return_value=full))
    sleep = mocker.patch.object(operation_retention.asyncio, "sleep", new=AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        await run_operation_retention(config, metrics)

    expected = config.operation_retention_pause if pause_is_used else config.cleanup_interval
    sleep.assert_awaited_once_with(expected.total_seconds())


async def test_loop_survives_a_failed_pass(mocker, config, metrics):
    retain = mocker.patch.object(
        operation_retention, "retain_operations_once", new=AsyncMock(side_effect=[RuntimeError("boom"), False])
    )
    mocker.patch.object(operation_retention.asyncio, "sleep", new=AsyncMock(side_effect=[None, asyncio.CancelledError]))

    with pytest.raises(asyncio.CancelledError):
        await run_operation_retention(config, metrics)

    assert retain.await_count == 2
