"""add camera_pitch_deg and detection_skipped_reason to inspection_images

The damage detector now runs only on frames shot square to the facade (gimbal
pitch within FACADE_PITCH_TOLERANCE_DEG of horizontal). A skipped frame keeps the
``completed`` status it always got, so every counter reads as before; these two
columns are what tells it apart from a frame the detector saw and found clean:

* ``camera_pitch_deg`` - the gimbal pitch read from the file (NULL: no tag, or
  not read yet);
* ``detection_skipped_reason`` - ``'camera_pitch'`` when the gate kept the frame
  from the detector, NULL when it was analysed.

Both nullable and without defaults: existing frames are filled, on request, by
``app.cli backfill-pitch-skip``.

Revision ID: a7d4e2c9f1b3
Revises: f3c9a7d2b4e1
Create Date: 2026-11-27 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7d4e2c9f1b3"
down_revision: str | None = "f3c9a7d2b4e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("inspection_images", sa.Column("camera_pitch_deg", sa.Float(), nullable=True))
    op.add_column(
        "inspection_images",
        sa.Column("detection_skipped_reason", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("inspection_images", "detection_skipped_reason")
    op.drop_column("inspection_images", "camera_pitch_deg")
