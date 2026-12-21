-- Discards the expiry markers. Payloads retention already cleared stay NULL, and revision 005
-- reads such a row as an operation with an empty result: disable payload expiration first.
SET statement_timeout = '30min';
DROP INDEX CONCURRENTLY IF EXISTS ix_async_operations_payload_retention;
DROP INDEX CONCURRENTLY IF EXISTS ix_async_operations_terminal_finished;

SET lock_timeout = '2s';
ALTER TABLE async_operations DROP COLUMN IF EXISTS payloads_expired_at;

RESET lock_timeout;
RESET statement_timeout;
