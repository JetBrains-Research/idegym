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

This is **not a durable queue**. PostgreSQL records each operation, but the work itself runs as
an in-process task of the orchestrator that accepted the request. This page states what that
gives you and what it does not.

## Lifecycle of an operation

1. **Created.** The endpoint commits one `SCHEDULED` row to `async_operations` in its own
   transaction (`create_async_operation` in
   [`helpers.py`](https://github.com/JetBrains-Research/idegym/blob/main/orchestrator/src/idegym/orchestrator/database/helpers.py)),
   then starts an `asyncio` task in the same process. The row records the orchestrator pod only
   as information.
2. **Run.** The task moves the row to `IN_PROGRESS`, does the work and writes `SUCCEEDED` or
   `FAILED`. A `START_SERVER` operation stays `SCHEDULED` until its FIFO reuse check has passed,
   because the check counts earlier `SCHEDULED` starts.
3. **Updated.** Every status write is its own short transaction. No transaction is held open
   across a Kubernetes call.
4. **Failed.** Any exception becomes `FAILED`, with no retry. A failed start also deletes its
   Kubernetes objects and marks the server `FAILED_TO_START`.
5. **Cancelled.** No API cancels an operation. `CANCELLED` is written only when the task itself
   is cancelled, which happens when the orchestrator shuts down.
6. **Lost on restart.** Nothing resumes work. An operation in flight during a rollout becomes
   `CANCELLED`; one whose process died without a clean shutdown stays `SCHEDULED` or
   `IN_PROGRESS`. The [watcher](/architecture/watcher) moves `IN_PROGRESS` rows older than the
   stale limit (24 hours) to `FINISHED_BY_WATCHER`, which the client does not treat as final, so
   it waits out its own deadline. A stranded `SCHEDULED` start also blocks later matching starts
   while FIFO reuse is on, until retention removes it.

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

## Guarantees and gaps

| Topic | Today | Remaining work |
|---|---|---|
| Operation record | Committed before the task starts; visible to every orchestrator | None |
| Duplicate server start | Prevented by `idempotency_key` | None |
| Execution | In-process task, no claim, lease or concurrency cap | Leases, lease renewal and reclaim by any orchestrator (next PR) |
| Restart or crash | Work is lost; rows end `CANCELLED` or stay open | Resumable handlers, so a start cannot duplicate a Deployment or a quota reservation (next PR) |
| Errors | Straight to `FAILED`, no retry | Bounded retries for transient errors, deadlines, actionable failure detail (next PR) |
| Observability | No queue metrics | Queue depth and age metrics from the watcher (next PR) |
| Build submission | Not idempotent: each call gets a new request id | Future |
| Snapshot prepare batches | Run in-process, outside `async_operations` | Future |

More queue work is needed for the operation to be durable: leases, reclaim, retries and metrics
are planned as a follow-up. Build-submission idempotency and snapshot prepare batches are
recorded but not scheduled.
