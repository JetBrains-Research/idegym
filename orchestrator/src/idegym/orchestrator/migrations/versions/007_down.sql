-- Discards the keys and request hashes; revision 006 code neither reads nor deduplicates on them
SET statement_timeout = '30min';
DROP INDEX CONCURRENTLY IF EXISTS uq_async_operations_client_idempotency_key;

SET lock_timeout = '2s';
ALTER TABLE async_operations DROP COLUMN IF EXISTS request_hash, DROP COLUMN IF EXISTS idempotency_key;

RESET lock_timeout;
RESET statement_timeout;
