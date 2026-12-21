-- Discards the lease and retry state; revision 007 code runs operations in-process and reads none of it.
-- Operations a lease was keeping alive fall back to the watcher's stale IN_PROGRESS handling.
SET statement_timeout = '30min';
DROP INDEX CONCURRENTLY IF EXISTS ix_async_operations_active_lease;

SET lock_timeout = '2s';
ALTER TABLE async_operations
DROP COLUMN IF EXISTS last_error,
DROP COLUMN IF EXISTS deadline_at,
DROP COLUMN IF EXISTS lease_expires_at,
DROP COLUMN IF EXISTS lease_owner,
DROP COLUMN IF EXISTS attempts;

RESET lock_timeout;
RESET statement_timeout;
