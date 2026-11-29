"""add frame size, synthetic flag and 3D build heartbeat

Three small columns for three fixes in the creation wizard:

* ``inspection_images.file_size`` - with the filename it recognises a frame
  that is uploaded twice (a retried chunk), so the duplicate is skipped.
* ``inspection_images.is_synthetic`` - marks defects fabricated by the
  synthetic fallback, so the UI can say the results are not real.
* ``projects.model3d_heartbeat_at`` - the last sign of life of a running 3D
  build, so a build whose worker died can be recognised as failed instead of
  showing "building" forever.

All additive and nullable (or with a server default), so existing rows need no
backfill.

Revision ID: 7b2e4f9c1d58
Revises: 3d5b7c1a9e42
Create Date: 2026-11-25 17:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7b2e4f9c1d58"
down_revision: str | None = "3d5b7c1a9e42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("inspection_images", sa.Column("file_size", sa.BigInteger(), nullable=True))
    op.add_column(
        "inspection_images",
        sa.Column("is_synthetic", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "projects",
        sa.Column("model3d_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("projects", "model3d_heartbeat_at")
    op.drop_column("inspection_images", "is_synthetic")
    op.drop_column("inspection_images", "file_size")
