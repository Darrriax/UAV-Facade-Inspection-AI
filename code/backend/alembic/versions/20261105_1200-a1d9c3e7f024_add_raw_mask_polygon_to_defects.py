"""add raw_mask_polygon to defects

Keeps the unfiltered YOLO mask of a detection beside ``mask_polygon``, which now
holds the mask intersected with the facade. Nullable with no backfill: rows
written before facade filtering have no separate raw mask.

Revision ID: a1d9c3e7f024
Revises: 7c3f9a2e1d4b
Create Date: 2026-11-05 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a1d9c3e7f024"
down_revision: str | None = "7c3f9a2e1d4b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "defects",
        sa.Column("raw_mask_polygon", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    # Drops only the debugging copy of the raw YOLO masks; the filtered masks
    # the reviewer edits are untouched.
    op.drop_column("defects", "raw_mask_polygon")
