"""add facade_polygon to inspection_images

Stores the outline of the building facade the segmenter found on one frame, as
a ring of normalised [0, 1] points. The review screen draws it as the second
view mode, so an inspector can see what the model took for the facade before
trusting the defect masks drawn inside it.

Nullable with no default and nothing backfilled: a frame analysed before this
column existed was never segmented, and NULL is exactly that state - the screen
shows no facade outline for it rather than an invented one.

Revision ID: 7c3f9a2e1d4b
Revises: 4e8a1c0d9b27
Create Date: 2026-10-22 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "7c3f9a2e1d4b"
down_revision: str | None = "4e8a1c0d9b27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "inspection_images",
        sa.Column("facade_polygon", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    # Dropping this loses only the facade outlines; the frames, their status and
    # their defects are unaffected, and the review screen goes back to showing
    # the photo and the defect masks without the facade view.
    op.drop_column("inspection_images", "facade_polygon")
