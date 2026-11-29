"""add uav_type to users

The inspection report names the drone the sortie was flown with. It is a
property of the inspector's equipment rather than of one project, so it lives on
the profile (a short free-text label such as "DJI Mavic 3E") and the report reads
it from the project owner.

Revision ID: f3c9a7d2b4e1
Revises: e5b7d3a1c9f2
Create Date: 2026-11-27 11:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f3c9a7d2b4e1"
down_revision: str | None = "e5b7d3a1c9f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("uav_type", sa.String(length=100), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "uav_type")
