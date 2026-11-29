"""add comment to defects

An inspector reviews damage and needs somewhere to write about it: what the
crack looks like, what should be repaired. The comment lives on the defect rows
of one *object* (same frame, same ``object_index``) rather than on a detection
fragment, so the 2D reviewer, the 3D page and the generated report all show one
comment per piece of damage. Nullable and empty by default - an unreviewed
project carries no notes.

Revision ID: 3d5b7c1a9e42
Revises: 9c1e4b2a7d30
Create Date: 2026-11-17 10:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3d5b7c1a9e42"
down_revision: str | None = "9c1e4b2a7d30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # TEXT, nullable: the note is free-form and absent until somebody writes it.
    op.add_column("defects", sa.Column("comment", sa.Text(), nullable=True))


def downgrade() -> None:
    # Drops the reviewers' notes only; the masks, the review state and the 3D
    # projection are untouched.
    op.drop_column("defects", "comment")
