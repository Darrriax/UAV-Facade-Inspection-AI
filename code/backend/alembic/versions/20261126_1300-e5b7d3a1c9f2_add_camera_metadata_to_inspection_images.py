"""add camera_metadata to inspection_images

The 2D->3D mapping needs each frame's camera (GPS, altitude, gimbal angles,
focal length). It used to download every frame with a verified defect - about
11 MB each - on every re-mapping, only to read the EXIF/XMP header, which made a
re-mapping after a single edit take minutes. The header values are now read once
and stored here; ``app.cli backfill-camera-metadata`` fills existing frames.

Nullable JSONB: NULL means "not read yet", ``{"missing": true}`` means "read,
and the frame has no usable metadata".

Revision ID: e5b7d3a1c9f2
Revises: c4a8e2f71b39
Create Date: 2026-11-26 13:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e5b7d3a1c9f2"
down_revision: str | None = "c4a8e2f71b39"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "inspection_images",
        sa.Column("camera_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("inspection_images", "camera_metadata")
