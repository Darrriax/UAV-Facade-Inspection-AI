"""profile: add password_changed_at, drop age and country

* ``password_changed_at`` - when the password last changed. Tokens issued
  before it are refused, so a password change signs out every other session
  instead of leaving them valid for the rest of their lifetime.
* ``age`` and ``country`` - removed from the profile: an inspection report has
  no use for either, and a field nobody reads is a field to keep valid for
  nothing. ``ck_users_age_range`` goes with ``age``. The values are dropped;
  the downgrade restores empty columns.

Revision ID: c2e8f4a6b1d9
Revises: a7d4e2c9f1b3
Create Date: 2026-11-27 13:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c2e8f4a6b1d9"
down_revision: str | None = "a7d4e2c9f1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.drop_constraint(op.f("ck_users_age_range"), "users", type_="check")
    op.drop_column("users", "age")
    op.drop_column("users", "country")


def downgrade() -> None:
    op.add_column("users", sa.Column("country", sa.String(length=2), nullable=True))
    op.add_column("users", sa.Column("age", sa.Integer(), nullable=True))
    op.create_check_constraint(
        op.f("ck_users_age_range"), "users", "age IS NULL OR (age >= 0 AND age <= 120)"
    )
    op.drop_column("users", "password_changed_at")
