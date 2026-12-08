"""impediment idempotency key and position event time

Revision ID: d8f2a6c4e1b3
Revises: c5e8a2d4f6b1
Create Date: 2026-12-08 09:00:00

Hand-written (project rule — no autogenerate). Two fixes to the field app's sync:

- `impediments.idempotency_key` (UUID, UNIQUE, nullable): a report re-sent after a lost
  response lands on the row it already created instead of a 409 (the point was released by
  the first one). Nullable so an older app that sends no key keeps working; Postgres lets any
  number of NULLs through a UNIQUE constraint.
- `worker_positions.event_at`: when the fix was captured, on the server clock — the device's
  `reported_at` corrected by the offset the app measured, never after `received_at`. The
  out-of-campus release reads it instead of the device clock. Rows recorded before this
  revision carry no offset, so they get `least(reported_at, received_at)`: a device clock
  running ahead can no longer stretch the time outside.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d8f2a6c4e1b3"
down_revision: str | Sequence[str] | None = "c5e8a2d4f6b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "impediments",
        sa.Column("idempotency_key", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_unique_constraint(
        "impediments_idempotency_key_key", "impediments", ["idempotency_key"]
    )

    # Added nullable, backfilled, then made NOT NULL: every row has `reported_at` and
    # `received_at`, so the backfill leaves none empty.
    op.add_column(
        "worker_positions", sa.Column("event_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.execute("UPDATE worker_positions SET event_at = least(reported_at, received_at)")
    op.alter_column("worker_positions", "event_at", nullable=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("worker_positions", "event_at")
    op.drop_constraint("impediments_idempotency_key_key", "impediments", type_="unique")
    op.drop_column("impediments", "idempotency_key")
