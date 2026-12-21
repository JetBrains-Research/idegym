"""Add lease, retry and deadline columns to async_operations

An operation used to live only as a task in the process that accepted it. The lease columns
let any orchestrator process claim an operation whose owner stopped renewing it, and attempts
fences the writes of an owner that lost its claim. The partial index finds expired leases
among the active operations without scanning the table.

Rows the previous release inserts during the rollout get attempts = 0 and no lease, so they are
never claimed and keep their old fate.

The index is built CONCURRENTLY so the table keeps taking writes meanwhile. That cannot run in
a transaction, so this revision commits whatever ran before it.

Revision ID: 008
Revises: 007
Create Date: 2026-12-21

"""

from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = "008"
down_revision = "007"
branch_labels = None
depends_on = None

INDEX = "ix_async_operations_active_lease"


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
    so a retry would otherwise succeed with an index the planner never uses.
    """
    valid = op.get_bind().scalar(
        text("SELECT indisvalid AND indisready AND indislive FROM pg_index WHERE indexrelid = to_regclass(:index)"),
        {"index": INDEX},
    )
    if not valid:
        raise RuntimeError(
            f"Index {INDEX} is missing or invalid after revision 008; "
            f"run DROP INDEX CONCURRENTLY IF EXISTS {INDEX} and restart to rebuild it"
        )


def upgrade() -> None:
    context = op.get_context()
    with context.autocommit_block():
        execute_sql_file(Path(__file__).parent / "008_up.sql")
    if not context.as_sql:
        require_valid_index()


def downgrade() -> None:
    with op.get_context().autocommit_block():
        execute_sql_file(Path(__file__).parent / "008_down.sql")
