"""Add payloads_expired_at and the retention indexes to async_operations

Retention deletes terminal operations by finished_at and, when enabled, clears their
request/result first. The two partial indexes let it claim each batch without scanning
the table; payloads_expired_at records that a payload was cleared rather than never set.

The indexes are built CONCURRENTLY so a large table keeps taking writes meanwhile. That
cannot run in a transaction, so this revision commits whatever ran before it.

Revision ID: 006
Revises: 005
Create Date: 2026-12-20

"""

from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = "006"
down_revision = "005"
branch_labels = None
depends_on = None

INDEXES = ("ix_async_operations_terminal_finished", "ix_async_operations_payload_retention")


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


def require_valid_indexes() -> None:
    """Fail on an index a failed CONCURRENTLY build left behind.

    Such a build leaves an INVALID index that ``CREATE INDEX ... IF NOT EXISTS`` then keeps,
    so a retry would otherwise succeed with an index the planner never uses.
    """
    for index in INDEXES:
        valid = op.get_bind().scalar(
            text("SELECT indisvalid AND indisready AND indislive FROM pg_index WHERE indexrelid = to_regclass(:index)"),
            {"index": index},
        )
        if not valid:
            raise RuntimeError(
                f"Index {index} is missing or invalid after revision 006; "
                f"run DROP INDEX CONCURRENTLY IF EXISTS {index} and restart to rebuild it"
            )


def upgrade() -> None:
    context = op.get_context()
    with context.autocommit_block():
        execute_sql_file(Path(__file__).parent / "006_up.sql")
    if not context.as_sql:
        require_valid_indexes()


def downgrade() -> None:
    with op.get_context().autocommit_block():
        execute_sql_file(Path(__file__).parent / "006_down.sql")
