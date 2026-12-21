"""The dashboard's consistency checks: quota counters against servers, Deployments against rows."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Optional

from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.orchestrator.dashboard_health import GRACE_MS, find_orphan_services, find_orphans, quota_drift
from idegym.orchestrator.database.database import RuleUsage

NOW = 1_800_000_000_000
LONG_AGO = NOW - 10 * GRACE_MS


def _rule(rule_id: int = 1, pods: int = 3, cpu: float = 3.0, ram: float = 6.0) -> SimpleNamespace:
    return SimpleNamespace(id=rule_id, current_pods=pods, used_cpu=cpu, used_ram=ram)


def _deployment(name: str, created_ms: int = LONG_AGO, deleting: bool = False) -> SimpleNamespace:
    created = datetime.fromtimestamp(created_ms / 1000, tz=UTC)
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name, creation_timestamp=created, deletion_timestamp=created if deleting else None
        )
    )


def _server(
    name: str,
    availability: AvailabilityStatus = AvailabilityStatus.ALIVE,
    namespace: str = "idegym",
    created_at: int = LONG_AGO,
    last_heartbeat_time: Optional[int] = LONG_AGO,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=hash(name) % 1000,
        generated_name=name,
        availability=availability,
        namespace=namespace,
        created_at=created_at,
        last_heartbeat_time=last_heartbeat_time,
    )


def _orphans(deployments: dict[str, list[Any]], servers: list[Any], **grace: int) -> list[tuple[str, str]]:
    by_name = {server.generated_name: server for server in servers}
    live = [server for server in servers if server.availability in {"ALIVE", "REUSED", "FINISHED"}]
    return [(orphan.name, orphan.problem) for orphan in find_orphans(deployments, by_name, live, now_ms=NOW, **grace)]


def test_matching_counters_are_consistent():
    (drift,) = quota_drift([_rule()], {1: RuleUsage(3, 3.0, 6.0)})

    assert drift.consistent


def test_float_rounding_is_not_drift():
    (drift,) = quota_drift([_rule(cpu=0.3)], {1: RuleUsage(3, 0.1 + 0.2, 6.0)})

    assert drift.consistent


def test_a_leaked_release_shows_as_positive_drift():
    (drift,) = quota_drift([_rule(pods=4, cpu=5.0, ram=10.0)], {1: RuleUsage(3, 3.0, 6.0)})

    assert not drift.consistent
    assert (drift.pods, drift.cpu, drift.ram) == (1, 2.0, 4.0)


def test_a_rule_nobody_falls_under_should_be_empty():
    (drift,) = quota_drift([_rule(rule_id=9, pods=1, cpu=1.0, ram=2.0)], {})

    assert drift.actual == RuleUsage(0, 0.0, 0.0)
    assert drift.pods == 1


def test_a_deployment_without_any_row_is_an_orphan():
    assert _orphans({"idegym": [_deployment("ghost-1")]}, []) == [("ghost-1", "No server row owns this Deployment")]


def test_a_deployment_of_an_ended_server_is_an_orphan():
    server = _server("srv-1", availability=AvailabilityStatus.STOPPED)

    ((name, problem),) = _orphans({"idegym": [_deployment("srv-1")]}, [server])

    assert name == "srv-1"
    assert "STOPPED" in problem


def test_a_server_that_just_stopped_gets_a_grace_period():
    server = _server("srv-1", availability=AvailabilityStatus.STOPPED, last_heartbeat_time=NOW - 1000)

    assert _orphans({"idegym": [_deployment("srv-1")]}, [server]) == []


def test_new_and_deleting_deployments_are_skipped():
    deployments = {"idegym": [_deployment("new", created_ms=NOW - 1000), _deployment("leaving", deleting=True)]}

    assert _orphans(deployments, []) == []


def test_a_live_server_without_a_deployment_is_reported():
    ((name, problem),) = _orphans({"idegym": []}, [_server("srv-2")])

    assert name == "srv-2"
    assert "no Deployment" in problem


def test_a_server_that_is_still_starting_is_not_missing_its_deployment():
    assert _orphans({"idegym": []}, [_server("srv-2", created_at=NOW - 1000)]) == []


def test_a_namespace_that_could_not_be_listed_reports_nothing_missing():
    assert _orphans({}, [_server("srv-3", namespace="restricted")]) == []


def test_healthy_servers_produce_no_orphans():
    servers = [_server("srv-1"), _server("srv-2", availability=AvailabilityStatus.FINISHED)]
    deployments = {"idegym": [_deployment("srv-1"), _deployment("srv-2")]}

    assert _orphans(deployments, servers) == []


def test_a_shorter_grace_reports_what_the_default_still_waits_for():
    deployments = {"idegym": [_deployment("young", created_ms=NOW - 30_000)]}
    servers = [_server("starting", created_at=NOW - 30_000)]

    assert _orphans(deployments, servers) == []
    assert _orphans(deployments, servers, grace_ms=10_000) == [
        ("young", "No server row owns this Deployment"),
        ("starting", "The server is ALIVE, but it has no Deployment"),
    ]


def _service_orphans(services: dict[str, list[Any]], deployments: dict[str, list[Any]], **grace: int) -> list[str]:
    return [orphan.name for orphan in find_orphan_services(services, deployments, now_ms=NOW, **grace)]


def test_a_service_without_its_deployment_is_an_orphan():
    (orphan,) = find_orphan_services({"idegym": [_deployment("srv-1")]}, {"idegym": []}, now_ms=NOW)

    assert (orphan.namespace, orphan.name, orphan.problem) == ("idegym", "srv-1", "No Deployment owns this Service")
    assert orphan.service is not None and orphan.deployment is None and orphan.server is None


def test_a_service_whose_deployment_exists_is_not_an_orphan():
    assert _service_orphans({"idegym": [_deployment("srv-1")]}, {"idegym": [_deployment("srv-1")]}) == []


def test_a_service_is_matched_to_a_deployment_in_its_own_namespace_only():
    assert _service_orphans({"a": [_deployment("srv-1")]}, {"a": [], "b": [_deployment("srv-1")]}) == ["srv-1"]


def test_new_and_deleting_services_are_skipped():
    services = {"idegym": [_deployment("new", created_ms=NOW - 1000), _deployment("leaving", deleting=True)]}

    assert _service_orphans(services, {"idegym": []}) == []
    assert _service_orphans(services, {"idegym": []}, grace_ms=500) == ["new"]


def test_services_in_a_namespace_whose_deployments_were_not_listed_are_not_orphans():
    assert _service_orphans({"restricted": [_deployment("srv-1")]}, {}) == []
