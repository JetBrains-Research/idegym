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
3. **Cleans up the rest.** It reconciles the database against live cluster state — evicting
   servers whose clients are gone and reclaiming orphaned resources — and frees quota.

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
