"""Add idempotency_key and request_hash to async_operations

A client that retries a request after a lost response must get the operation its first
attempt created, not a second one. The partial unique index makes (client_id,
idempotency_key) the identity of such a request, so concurrent retries resolve to one row
through INSERT ... ON CONFLICT; request_hash tells a retry from a key reused for another
request. Operations sent without a key keep NULL and are never deduplicated.

The index is built CONCURRENTLY so the table keeps taking writes meanwhile. That cannot
run in a transaction, so this revision commits whatever ran before it.

Revision ID: 007
Revises: 006
Create Date: 2026-12-21

"""

from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = "007"
down_revision = "006"
branch_labels = None
depends_on = None

INDEX = "uq_async_operations_client_idempotency_key"


def execute_sql_file(sql_file_path: Path) -> None:
    with open(sql_file_path, "r") as f:
        sql_content = f.read()

    if not sql_content.strip():
        return

    lines = []
    for line in sql_content.split("\n"):
        line = line.strip()
        if line and not line.startswith("--"):
            lines.append(line)

    clean_sql = " ".join(lines)
    statements = [stmt.strip() for stmt in clean_sql.split(";") if stmt.strip()]

    for statement in statements:
        if statement:
            op.execute(statement)


def require_valid_index() -> None:
    """Fail on an index a failed CONCURRENTLY build left behind.

    Such a build leaves an INVALID index that ``CREATE INDEX ... IF NOT EXISTS`` then keeps,
    so a retry would otherwise succeed with an index ON CONFLICT cannot use.
    """
    valid = op.get_bind().scalar(
        text("SELECT indisvalid AND indisready AND indislive FROM pg_index WHERE indexrelid = to_regclass(:index)"),
        {"index": INDEX},
    )
    if not valid:
        raise RuntimeError(
            f"Index {INDEX} is missing or invalid after revision 007; "
            f"run DROP INDEX CONCURRENTLY IF EXISTS {INDEX} and restart to rebuild it"
        )


def upgrade() -> None:
    context = op.get_context()
    with context.autocommit_block():
        execute_sql_file(Path(__file__).parent / "007_up.sql")
    if not context.as_sql:
        require_valid_index()


def downgrade() -> None:
    with op.get_context().autocommit_block():
        execute_sql_file(Path(__file__).parent / "007_down.sql")
