-- Epoch milliseconds at which retention cleared request/result; NULL while the payload is kept
-- lock_timeout keeps ADD COLUMN, which needs ACCESS EXCLUSIVE, from queueing ahead of API traffic
SET lock_timeout = '2s';
ALTER TABLE async_operations ADD COLUMN IF NOT EXISTS payloads_expired_at BIGINT;

-- CONCURRENTLY waits for older transactions on lock waits of its own; those must not time out,
-- or the build leaves an INVALID index behind. The wait blocks no reader or writer.
SET lock_timeout = 0;
SET statement_timeout = '30min';

-- The predicates must stay as TERMINAL_OPERATION_PREDICATE in database/models.py spells them
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_async_operations_terminal_finished
ON async_operations (finished_at, id)
WHERE status IN ('SUCCEEDED', 'FAILED', 'CANCELLED', 'FINISHED_BY_WATCHER') AND finished_at IS NOT NULL;

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_async_operations_payload_retention
ON async_operations (finished_at, id)
WHERE status IN ('SUCCEEDED', 'FAILED', 'CANCELLED', 'FINISHED_BY_WATCHER') AND finished_at IS NOT NULL
AND payloads_expired_at IS NULL;

RESET lock_timeout;
RESET statement_timeout;
