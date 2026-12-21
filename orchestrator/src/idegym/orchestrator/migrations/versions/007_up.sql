-- The key a client sent with a request, and the hash of that request; NULL for operations sent without one
-- lock_timeout keeps ADD COLUMN, which needs ACCESS EXCLUSIVE, from queueing ahead of API traffic
SET lock_timeout = '2s';
ALTER TABLE async_operations ADD COLUMN IF NOT EXISTS idempotency_key TEXT, ADD COLUMN IF NOT EXISTS request_hash TEXT;

-- CONCURRENTLY waits for older transactions on lock waits of its own; those must not time out,
-- or the build leaves an INVALID index behind. The wait blocks no reader or writer.
SET lock_timeout = 0;
SET statement_timeout = '30min';

-- The predicate must stay as AsyncOperation.__table_args__ in database/models.py spells it, or
-- INSERT ... ON CONFLICT cannot infer the index
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_async_operations_client_idempotency_key
ON async_operations (client_id, idempotency_key)
WHERE idempotency_key IS NOT NULL;

RESET lock_timeout;
RESET statement_timeout;
