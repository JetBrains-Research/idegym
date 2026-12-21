---
title: Async operations
description: How the orchestrator runs long-running calls in the background, what an idempotency key guarantees, and what does not survive a restart.
---

# Async operations

Starting, stopping and restarting servers, registering clients with nodes, forwarding and
snapshots take longer than a request should stay open. The orchestrator answers `202 Accepted`
with an `operation_id` and finishes the work in the background; the client polls
`GET /api/operations/status/{operation_id}` (see
[HTTP error codes](/reference/http_error_codes#async-operation-pattern-orchestrator)).

PostgreSQL is the queue. Each operation is a row in `async_operations`, claimed by an
orchestrator process under a renewable lease. The work itself still runs as an in-process task of
the process that accepted the request, but when that process dies another one takes the row over.
No broker is involved.

## Lifecycle of an operation

1. **Created and claimed.** The endpoint commits one `SCHEDULED` row to `async_operations` in its
   own transaction (`create_async_operation` in
   [`helpers.py`](https://github.com/JetBrains-Research/idegym/blob/main/orchestrator/src/idegym/orchestrator/database/helpers.py)).
   The same `INSERT` records the claim: `lease_owner` (one per uvicorn process), `lease_expires_at`
   and `deadline_at`. It then starts an `asyncio` task in that process.
2. **Run.** The task moves the row to `IN_PROGRESS`, does the work and writes `SUCCEEDED` or
   `FAILED`. A `START_SERVER` operation stays `SCHEDULED` until its FIFO reuse check has passed,
   because the check counts earlier `SCHEDULED` starts.
3. **Renewed.** Every `poll_interval` the owning process extends the lease of each operation it
   runs. Every status write is fenced on the owner and the attempt number, so a process that lost
   its lease cannot overwrite what the new owner wrote; it notices, cancels its task and stops
   without writing. No transaction is held open across a Kubernetes call.
4. **Reclaimed.** Every orchestrator process, every `poll_interval`, claims operations whose lease
   expired (`FOR UPDATE SKIP LOCKED`, so processes never take the same row) and counts one more
   attempt. A clean shutdown expires its own leases at once, so a rollout hands work over without
   waiting out the TTL. After a crash the wait is up to `lease_ttl`.
5. **Resumed or failed.** A reclaimed operation of a resumable type runs again through its
   handler. The handlers adopt what the earlier attempt left (the Deployment, the server row and
   its quota reservation) instead of creating it twice. An operation that is not resumable, is out
   of attempts or is past its deadline becomes `FAILED` with an `ErrorResponse` that names the
   operation, the attempts made, the process that last ran it and the last error. An abandoned
   start also deletes its Kubernetes objects, as a failed start does.
6. **Retried.** A transient error (a Kubernetes `408`, `429` or `5xx`, a database connection
   failure, a dropped connection) in a resumable operation does not fail it. The operation goes
   back to the queue with a backoff of `retry_backoff`, doubled on every further retry, and
   `last_error` records the reason. Any other error is final and becomes `FAILED` straight away.

Resumable types are server start, stop and restart, client stop, and node registration.
Forwarding and snapshot operations are not: they may have side effects inside the pod that cannot
be repeated safely, so an interrupted one is failed with that explanation and the caller sends the
request again.

No API cancels an operation. When an orchestrator shuts down, a resumable operation is handed
back to the queue for another process to resume at once. A non-resumable one is written
`CANCELLED`, as before.

### Deadlines

`deadline_at` is set when the operation is accepted. A start or restart gets at least its own
wait timeout, the others `deadline`. An operation past its deadline is failed with `504`, not
resumed or retried. A resumed start waits for readiness only for what is left of its deadline
(never less than one second).

### Configuration

Settings live under `IDEGYM_OPERATIONS_`, as `OperationQueueConfig` in
[`config.py`](https://github.com/JetBrains-Research/idegym/blob/main/api/src/idegym/api/config.py).

| Setting | Default | Meaning |
|---|---|---|
| `lease_ttl` | 60 s | How long a claim holds without renewal; the longest an orphaned operation waits |
| `poll_interval` | 15 s | Interval between renewals and between reclaims; at most half of `lease_ttl` |
| `max_attempts` | 3 | Most runs of one operation, the first included |
| `retry_backoff` | 10 s | Wait before the first retry, doubled each time |
| `deadline` | 30 min | How long after acceptance an operation may still be resumed or retried |
| `reclaim_batch_size` | 20 | Most expired operations one process claims per poll |

Schema revision `008` adds the lease columns (`lease_owner`, `lease_expires_at`, `deadline_at`,
`last_error`) and the index that finds expired leases. Roll it back with the `008` down script
(see [Database Rollback](/reference/database_rollback)).

### Stranded rows from before the queue

The [watcher](/architecture/watcher) still moves `IN_PROGRESS` rows older than the stale limit
(24 hours) to `FINISHED_BY_WATCHER`. The Python client treats that status as final and raises
instead of waiting out its deadline.

## Idempotency key

`POST /api/idegym-servers` accepts an optional `idempotency_key` (1 to 128 characters). It exists
so that a client that lost the response, for example to a dropped connection, can repeat the
request without starting a second server.

- The key is scoped to the client. The first request with a key creates the operation; a repeat
  returns the **same** `operation_id` and starts no new work.
- The server compares a hash of the request body, ignoring the key and the order of labels and
  annotations. The same key with a different body gets `409 Conflict`.
- The key identifies the operation, whatever its outcome. A start that failed comes back under
  the same key, so send a new key to try again. A `429` is also an outcome, which is why the
  [Python client](/reference/client#start_server--stop_server--finish_server) suffixes the key
  on each re-attempt.
- A key can be reused once retention deletes its operation.
- A request without a key behaves as before.

## Builds are not operation work

`POST /api/build-push-images` is synchronous. It submits a Kaniko or Cloud Build job, which
Kubernetes or Cloud Build then runs durably, and tracks it in `job_statuses`. Builds never occupy
the orchestrator's background tasks, so there is nothing to separate into build and provisioning
lanes.

## Queue metrics

The watcher computes queue metrics from the database on each cleanup pass, so they describe every
orchestrator process, not one. See [watcher metrics](/architecture/watcher#operation-queue-metrics).

## Guarantees and gaps

| Topic | Today | Remaining work |
|---|---|---|
| Operation record | Committed with its claim before the task starts; visible to every orchestrator | None |
| Duplicate server start | Prevented by `idempotency_key`, and by adopting the earlier attempt's Deployment and quota reservation on resume | None |
| Execution | In-process task under a renewable lease; no concurrency cap | None |
| Restart or crash | Another process resumes the operation, or fails it with a reason | Forwarding and snapshot operations are failed, not resumed |
| Errors | Transient errors are retried up to `max_attempts`; the rest end `FAILED` with detail | None |
| Observability | Queue depth, age, expired leases and retries from the watcher | None |
| Build submission | Not idempotent: each call gets a new request id | Future |
| Snapshot prepare batches | Run in-process, outside `async_operations` | Future |

Build-submission idempotency and snapshot prepare batches are recorded but not scheduled.
