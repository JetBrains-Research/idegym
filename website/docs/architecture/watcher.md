---
title: Watcher
description: The background cleanup / reconcile loop that keeps the database and the cluster in sync.
---

# Watcher

Disposable environments only stay cheap if dead ones actually go away. The **watcher** is
the background loop that guarantees this: it periodically reconciles the database against
the live Kubernetes cluster, evicts stale or crashed servers, and reclaims quota — with
no manual teardown.

## The reconcile loop (click a node for source)

```mermaid
flowchart TB
    timer["<b>⏱️ Tick · ~60s</b>"]:::infra
    lock["<b>🔒 Advisory lock</b>"]:::infra
    crash("<b>💥 Crash detection</b>"):::tool
    cleanup("<b>🧹 Cleanup / reconcile</b>"):::tool
    db[("<b>🗄️ PostgreSQL</b>")]:::store
    kapi["<b>☸️ Kubernetes</b>"]:::infra

    timer --> lock --> crash --> cleanup
    crash --> db
    crash --> kapi
    cleanup --> db
    cleanup --> kapi

    classDef tool fill:#e23b3b,stroke:#c02626,color:#fff;
    classDef store fill:#0891b2,stroke:#0e7490,color:#fff;
    classDef infra fill:#475569,stroke:#334155,color:#fff;

    click timer "https://github.com/JetBrains-Research/idegym/blob/main/watcher/src/idegym/watcher/main.py" "View the watcher loop source on GitHub."
    click crash "https://github.com/JetBrains-Research/idegym/blob/main/watcher/src/idegym/watcher/crash_detector.py" "View the crash-detector source on GitHub."
    click cleanup "https://github.com/JetBrains-Research/idegym/blob/main/watcher/src/idegym/watcher/cleanup.py" "View the cleanup / reconcile source on GitHub."
    click lock "https://github.com/JetBrains-Research/idegym/blob/main/watcher/src/idegym/watcher/cleanup.py" "See how the advisory lock is taken in cleanup on GitHub."
```

## What it does each tick

Under a Postgres **advisory lock** (so only one reconciler runs at a time), the watcher:

1. **Detects crashed servers.** Server pods are Deployments forced to
   `restartPolicy: Always`, so a crashing container would otherwise restart forever
   silently. `evaluate_pod_crash(pod, max_restarts)` (a pure function) flags a pod whose
   restart count exceeds its budget, or that is `Failed` / `Evicted`. `detect_crashed_servers`
   lists pods **once per namespace** (label selector `app.kubernetes.io/part-of=idegym`)
   — never per-server, no Events API.
2. **Tears down and records.** On a crash it deletes the Deployment first, then marks the
   server `CRASHED` (or `DELETION_FAILED` if teardown fails), recording the reason in the
   server's `details` column. The next client `forward` sees *why* in the 410 GONE detail.
3. **Cleans up the rest.** It evicts servers whose clients are gone or that have been idle
   past their timeout, and frees their quota. A server whose teardown fails is recorded as
   `DELETION_FAILED`, which keeps holding quota until reconciliation settles it.
4. **Reconciles sandboxes.** It compares the sandbox Deployments and Services in the cluster
   with the `servers` table and repairs the differences (see [Orphan
   reconciliation](#orphan-reconciliation)).
5. **Recounts limit-rule usage.** It rebuilds every resource limit rule's usage counters from
   the `servers` table, so a counter that drifted is corrected.

Each reconcile step runs on its own: if one fails, it is logged and rolled back, and the tick
carries on with the next step. The lock is held on one pinned database connection for the whole
tick, so it survives the commits in between.

## Orphan reconciliation

Each sandbox is one Deployment plus one Service (and a PDB owned by the Deployment). The
reconciler lists the Deployments and Services carrying the sandbox label in the watcher's own
namespace and in every namespace that still holds a live or `DELETION_FAILED` server row, then
repairs four kinds of disagreement:

| Kind | Found when | Repair |
|------|------------|--------|
| `deployment` | A Deployment has no server row, or its row is terminal | Delete the Deployment (its Service and PDB follow through owner references). If the row was `DELETION_FAILED`, settle it as well |
| `service` | A Service has no Deployment in its namespace | Delete the Service |
| `server` | A live row has no Deployment | Mark the server `KILLED` with the reason `Deployment not found by the watcher` |
| `deletion_failed` | A `DELETION_FAILED` row's Deployment is gone | Move it to `STOPPED` and release its quota |

Rules that keep this safe:

- **Grace.** A Deployment or Service must be older than `orphan_grace`, and a server row must have
  kept its status that long, before the disagreement counts. This covers a sandbox being created
  or stopped while the watcher looks.
- **Unlisted namespaces are skipped.** If listing a namespace fails, nothing in it is repaired that
  tick, so an API outage never makes live rows look orphaned. The failure is counted.
- **Bounded batches.** At most `reconcile_batch_size` repairs run per tick, oldest disagreement
  first. The rest wait for later ticks and show up in the `pending` metrics.
- **No open transaction across a Kubernetes call**, and a failed repair is rolled back and retried
  next tick without stopping the pass.
- **Quota moves once.** Settling and killing use conditional updates, so a stop, a finish and the
  watcher racing on one server release its quota exactly once.

### Configuration

| Variable | Default | Meaning |
|----------|---------|---------|
| `IDEGYM_WATCHER_ORPHAN_RECONCILE_ENABLED` | `true` | Sandbox reconciliation (step 4) |
| `IDEGYM_WATCHER_ORPHAN_GRACE` | 2 minutes | Age a disagreement needs before it is repaired |
| `IDEGYM_WATCHER_RECONCILE_BATCH_SIZE` | 100 | Most repairs one tick makes |
| `IDEGYM_WATCHER_USAGE_RECONCILE_ENABLED` | `true` | Limit-rule usage recount (step 5) |

### Metrics

| Metric | Labels | Meaning |
|--------|--------|---------|
| `idegym_watcher_reconcile_actions_count_total` | `kind` (`deployment`, `service`, `server`, `deletion_failed`), `outcome` (`deleted`, `killed`, `settled`, `failed`) | Repairs by kind and outcome |
| `idegym_watcher_reconcile_failures_count_total` | `stage` (`list`, `delete`, `settle`, `kill`, `usage`) | Reconciliation steps that failed |
| `idegym_watcher_reconcile_pending_count` | | Repairs the batch size left for later ticks |
| `idegym_watcher_reconcile_oldest_pending_age_seconds` | | Age of the oldest repair left for a later tick |
| `idegym_watcher_reconcile_last_success_seconds` | | Unix time of the last pass that finished without a failure |
| `idegym_watcher_quota_corrections_count_total` | | Limit rules whose counters the recount changed |

The chart ships no alert rules or dashboard; these are examples to adapt:

```yaml
- alert: SandboxReconcileFailing
  expr: increase(idegym_watcher_reconcile_failures_count_total[30m]) > 0
- alert: SandboxReconcileStalled
  # cleanup_interval is ~60s; a pass that keeps failing stops updating this
  expr: time() - idegym_watcher_reconcile_last_success_seconds > 900
- alert: SandboxReconcileLagging
  expr: idegym_watcher_reconcile_oldest_pending_age_seconds > 1800
- alert: QuotaCounterDrift
  expr: increase(idegym_watcher_quota_corrections_count_total[1h]) > 0
```

### Rolling back

Reconciliation needs no schema migration. To turn it off without changing the image, set
`IDEGYM_WATCHER_ORPHAN_RECONCILE_ENABLED=False` and
`IDEGYM_WATCHER_USAGE_RECONCILE_ENABLED=False` on the watcher. Rolling the image back alone is
also safe.

## Inactivity and the keepalive hold

A server is reaped once `inactive_timeout` (or `finished_timeout`, for a `FINISHED` one) has
passed since its `last_heartbeat_time` — which advances only when a request against it
completes. That timestamp answers "when did work last finish here", not "is anybody holding
this", and the two diverge whenever a sandbox is legitimately quiet: an agent thinking, a long
local build, a human reading a stack trace.

A client that knows it still holds a server says so with
`POST /api/idegym-servers/keepalive`, which writes an expiry into the server's
`keepalive_until` column. The watcher skips any server whose hold has not expired, before it
looks at the timeout at all. The hold is stored separately from `last_heartbeat_time` on
purpose: pushing the heartbeat into the future would keep the server alive but make "last
active" a lie, and would extend the hold by a further `inactive_timeout`.

A hold also protects a `FINISHED` server, since its owner may be about to reuse it. It is cleared
when the server is handed to another client for reuse, so a new owner never inherits a hold it
did not ask for.

## Operation retention

Every async operation leaves a row in `async_operations`, holding the serialized request and
result. Retention bounds that table with two windows, both measured from the operation's
`finished_at`:

- **Payload window** (`operation_payload_max_age`, default 1 day): the row keeps its status and
  timestamps, but `request` and `result` are cleared and `payloads_expired_at` records when.
- **Record window** (`request_max_age`, default 14 days): the row is deleted.

The windows are separate because the payloads are the bulk of the storage while the status is
what pollers and dashboards still look at. Operations that are still `SCHEDULED` or
`IN_PROGRESS` are never touched.

| Variable | Default | Meaning |
|----------|---------|---------|
| `IDEGYM_WATCHER_OPERATION_RETENTION_ENABLED` | `true` | Master switch. `false` turns off both deletion and payload expiry |
| `IDEGYM_WATCHER_REQUEST_MAX_AGE` | 14 days | How long a finished operation's record is kept after `finished_at` |
| `IDEGYM_WATCHER_OPERATION_PAYLOAD_EXPIRATION_ENABLED` | `false` | Clear `request` and `result` of finished operations. Off by default |
| `IDEGYM_WATCHER_OPERATION_PAYLOAD_MAX_AGE` | 1 day | How long a finished operation keeps its `request` and `result` |
| `IDEGYM_WATCHER_OPERATION_RETENTION_BATCH_SIZE` | 500 | Most rows one transaction deletes or clears |
| `IDEGYM_WATCHER_OPERATION_RETENTION_STATEMENT_TIMEOUT` | 5 s | Statement timeout for each batch |
| `IDEGYM_WATCHER_OPERATION_RETENTION_PAUSE` | 100 ms | Sleep between batches while a backlog remains |

To stop retention entirely, set `IDEGYM_WATCHER_OPERATION_RETENTION_ENABLED=false`. To keep
deleting old records but never clear payloads, leave payload expiry at its default (`false`).

### Replay and reward recomputation

After the payload window a finished operation keeps its status and timestamps but not its
request or result, so it can neither be replayed nor have its reward recomputed from the stored
response. `GET /api/operations/status/{id}` then reports `payloads_expired_at` (epoch
milliseconds; `null` while the payloads are kept), and the Python client raises
`IdeGYMNotFoundError` with status `410` when it waits on such an operation. After the record
window the row is gone and the status endpoint returns `404`. A caller that needs the request or
the result must persist it client-side within the payload window.

### Concurrency

Retention runs in its own loop, outside the cleanup advisory lock. Each pass works in batches of
at most `operation_retention_batch_size` rows per transaction, with the configured statement
timeout and a 500 ms lock timeout, and skips rows another cleaner holds (`FOR UPDATE SKIP
LOCKED`). Several watcher replicas can therefore run it at once. After a full batch the loop
sleeps `operation_retention_pause`; after a partial one it waits `cleanup_interval`. A failed
batch is logged and counted, and never stops the loop.

### Metrics

| Metric | Labels | Meaning |
|--------|--------|---------|
| `idegym_watcher_operation_retention_rows_count_total` | `action` (`metadata`, `payload`) | Rows deleted or cleared |
| `idegym_watcher_operation_retention_failures_count_total` | `action` | Failed batches |
| `idegym_watcher_operation_retention_oldest_age_seconds` | `kind` (`metadata`, `payload`) | Age of the oldest finished operation still awaiting deletion or payload expiry |

The chart ships no alert rules; these are examples to adapt:

```yaml
- alert: OperationRetentionFailing
  expr: increase(idegym_watcher_operation_retention_failures_count_total[30m]) > 0
- alert: OperationRetentionBacklog
  # request_max_age is 14 days by default; allow a day of margin
  expr: idegym_watcher_operation_retention_oldest_age_seconds{kind="metadata"} > 15 * 24 * 3600
```

### Upgrading and rolling back

Schema revision `006` adds the nullable `payloads_expired_at` column and builds two partial
indexes `CONCURRENTLY` when the orchestrator starts. On a very large table you can apply
`006_up.sql` beforehand with `psql -v ON_ERROR_STOP=1` (without `--single-transaction`, which
`CREATE INDEX CONCURRENTLY` rejects). An invalid index left by an interrupted build stops
startup with a message naming it; drop it and start again. Enable payload expiry only once every
orchestrator replica runs the new image.

To roll back, disable payload expiry first. The downgrade to `005` drops `payloads_expired_at`
and both indexes. Payloads already cleared stay `NULL`, so an older reader sees them as a
missing result. Deleted records cannot be restored. See [Database
Rollback](/reference/database_rollback).

## Operation queue metrics

After the retention step, each cleanup pass reads the state of `async_operations` and exports it
through OpenTelemetry. The numbers come from the database, so every watcher replica reports the
same queue and a dashboard should read one of them (or take a `max`).

| Metric | Labels | Meaning |
|--------|--------|---------|
| `idegym_operations_active` | `request_type`, `status` (`SCHEDULED`, `IN_PROGRESS`) | Operations waiting for or holding a lease |
| `idegym_operations_oldest_active_age` | `request_type` | Age in seconds of the oldest operation that has not finished |
| `idegym_operations_expired_leases` | `request_type` | Active operations whose lease ran out and that no orchestrator has reclaimed |
| `idegym_operations_retrying` | `request_type` | Active operations claimed more than once |
| `idegym_operations_failed_total` | `request_type` | Operations that ended `FAILED` since the watcher started |
| `idegym_operations_retries_total` | `request_type` | Claims beyond the first of operations that finished since the watcher started |

A nonzero `expired_leases` is normal for up to `lease_ttl` after an orchestrator stops. If it
stays up, no orchestrator is reclaiming: the watcher logs a warning once two consecutive passes
see it. The counters start from zero when the watcher starts, so use `increase()` or `rate()`.
A failure to collect the metrics is logged and does not stop the cleanup pass.

Example alerts to adapt:

```yaml
- alert: OperationLeasesNotReclaimed
  expr: max(idegym_operations_expired_leases) > 0
  for: 5m
- alert: OperationQueueStalled
  expr: max(idegym_operations_oldest_active_age) > 3600
- alert: OperationsFailing
  expr: sum(increase(idegym_operations_failed_total[15m])) > 0
```

## Restart budget

The crash policy is **per-server**: `StartServerRequest.max_restarts` (default `0` = fail
on first crash) is plumbed client → API → orchestrator → DB. It is **not** a global
orchestrator setting, so different workloads can tolerate different flakiness. Detection
latency is roughly one `cleanup_interval`.

Crash detection is gated on `WatcherConfig.crash_detection_enabled` (default on) and runs
**first** within `perform_cleanup_operations`, under the same advisory lock as the rest of
cleanup.

## Why it's a separate component

Keeping reconciliation out of the request path means the orchestrator stays responsive
while a steady background process owns convergence. The watcher reads the same
[PostgreSQL](/architecture/orchestrator) state the orchestrator writes, and acts on the
same cluster the orchestrator provisions into.

## View source

- Loop → [`watcher/src/idegym/watcher/main.py`](https://github.com/JetBrains-Research/idegym/blob/main/watcher/src/idegym/watcher/main.py)
- Cleanup / reconcile → [`watcher/src/idegym/watcher/cleanup.py`](https://github.com/JetBrains-Research/idegym/blob/main/watcher/src/idegym/watcher/cleanup.py)
- Crash detection → [`watcher/src/idegym/watcher/crash_detector.py`](https://github.com/JetBrains-Research/idegym/blob/main/watcher/src/idegym/watcher/crash_detector.py)
