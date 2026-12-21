-- Lease and retry state of each async operation. Rows the previous release writes keep attempts = 0
-- and a NULL lease, so the new release never claims them.
-- lock_timeout keeps ADD COLUMN, which needs ACCESS EXCLUSIVE, from queueing ahead of API traffic.
-- A constant DEFAULT is stored in the catalog, so adding the NOT NULL column rewrites no rows.
SET lock_timeout = '2s';
ALTER TABLE async_operations
ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0,
ADD COLUMN IF NOT EXISTS lease_owner TEXT,
ADD COLUMN IF NOT EXISTS lease_expires_at BIGINT,
ADD COLUMN IF NOT EXISTS deadline_at BIGINT,
ADD COLUMN IF NOT EXISTS last_error TEXT;

-- CONCURRENTLY waits for older transactions on lock waits of its own; those must not time out,
-- or the build leaves an INVALID index behind. The wait blocks no reader or writer.
SET lock_timeout = 0;
SET statement_timeout = '30min';

-- The predicate must stay as ACTIVE_OPERATION_PREDICATE in database/models.py spells it
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_async_operations_active_lease
ON async_operations (lease_expires_at)
WHERE status IN ('SCHEDULED', 'IN_PROGRESS');

RESET lock_timeout;
RESET statement_timeout;
