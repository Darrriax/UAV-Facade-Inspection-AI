"""add defect_groups_3d and group_id to defect_maps_3d

The 2D detector reports one physical crack once per overlapping frame. The 2D
workspace already folds the fragments *on one frame* into an object index; this
migration adds the cross-frame result of projecting the verified masks onto the
reconstructed mesh: one ``defect_groups_3d`` row per physical damage, holding a
small triangle patch in the GLB's local coordinate frame. Existing
``defect_maps_3d`` rows become the per-source-defect localizations and gain a
nullable ``group_id`` - NULL until the worker's next mapping pass, which is the
honest state for a row written before this feature existed.

Revision ID: 9c1e4b2a7d30
Revises: a1d9c3e7f024
Create Date: 2026-11-11 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "9c1e4b2a7d30"
down_revision: str | None = "a1d9c3e7f024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "defect_groups_3d",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("model_3d_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "defect_class",
            postgresql.ENUM(name="defect_class", create_type=False),
            nullable=False,
        ),
        sa.Column("center_x", sa.Float(), nullable=False),
        sa.Column("center_y", sa.Float(), nullable=False),
        sa.Column("center_z", sa.Float(), nullable=False),
        sa.Column("source_count", sa.Integer(), nullable=False),
        sa.Column("vertices", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("faces", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "source_defect_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["model_3d_id"],
            ["models_3d.id"],
            name=op.f("fk_defect_groups_3d_model_3d_id_models_3d"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_defect_groups_3d")),
    )
    op.create_index(
        op.f("ix_defect_groups_3d_model_3d_id"),
        "defect_groups_3d",
        ["model_3d_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_defect_groups_3d_defect_class"),
        "defect_groups_3d",
        ["defect_class"],
        unique=False,
    )

    op.add_column(
        "defect_maps_3d",
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_defect_maps_3d_group_id_defect_groups_3d"),
        "defect_maps_3d",
        "defect_groups_3d",
        ["group_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        op.f("ix_defect_maps_3d_group_id"),
        "defect_maps_3d",
        ["group_id"],
        unique=False,
    )


def downgrade() -> None:
    # Drops the derived 3D grouping and the per-defect patch association. The
    # 2D masks and the 3D model are untouched; the next mapping pass can rebuild
    # the groups from them.
    op.drop_index(op.f("ix_defect_maps_3d_group_id"), table_name="defect_maps_3d")
    op.drop_constraint(
        op.f("fk_defect_maps_3d_group_id_defect_groups_3d"),
        "defect_maps_3d",
        type_="foreignkey",
    )
    op.drop_column("defect_maps_3d", "group_id")
    op.drop_index(
        op.f("ix_defect_groups_3d_defect_class"), table_name="defect_groups_3d"
    )
    op.drop_index(
        op.f("ix_defect_groups_3d_model_3d_id"), table_name="defect_groups_3d"
    )
    op.drop_table("defect_groups_3d")
