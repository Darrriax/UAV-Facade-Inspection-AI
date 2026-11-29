"""add predicted_class to defects

Inspectors can now change a defect's class (crack <-> spalling). The class the
model originally predicted is kept in its own column, so a correction never
erases what the model said: that is the audit trail a thesis evaluation of the
detector needs.

Backfill: rows the model produced (confidence below 1.0) get their current
class; hand-drawn masks (confidence exactly 1.0, see
``DefectService.create``) have no prediction and stay NULL.

Revision ID: c4a8e2f71b39
Revises: 7b2e4f9c1d58
Create Date: 2026-11-26 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c4a8e2f71b39"
down_revision: str | None = "7b2e4f9c1d58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The enum type already exists (defects.defect_class); reuse it, never recreate.
    defect_class = postgresql.ENUM("crack", "spalling", name="defect_class", create_type=False)
    op.add_column("defects", sa.Column("predicted_class", defect_class, nullable=True))
    op.execute(
        "UPDATE defects SET predicted_class = defect_class WHERE confidence_score < 1.0"
    )


def downgrade() -> None:
    op.drop_column("defects", "predicted_class")
