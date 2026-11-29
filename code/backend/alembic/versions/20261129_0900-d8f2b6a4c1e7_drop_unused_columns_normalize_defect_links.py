"""drop unused columns, make defect_maps_3d a pure defect <-> group link

Unused columns (nothing in the application reads them):

* ``inspection_images.facade_polygon`` - never written since the facade
  segmenter was removed; every row is NULL.
* ``defects.raw_mask_polygon`` - the unfiltered YOLO mask, written "for
  debugging" and never read or returned by the API.
* ``defect_maps_3d.point_x/point_y/point_z`` - a per-mask centroid on the mesh,
  written by the mapping pass and never read.

Normalisation of the 3D defect provenance:

* ``defect_groups_3d.source_defect_ids`` (a JSONB list of ids) and
  ``defect_groups_3d.source_count`` repeated what ``defect_maps_3d`` already
  holds - one row per (defect, group). The list kept the ids of masks deleted
  later and the count stopped matching it. Both are now read from the link rows.
* ``defect_maps_3d.model_3d_id`` is determined by the group
  (``group_id -> defect_groups_3d.model_3d_id``), a transitive dependency, so it
  is dropped. ``group_id`` becomes NOT NULL and, with ``defect_id``, the primary
  key; the surrogate ``id`` and the audit timestamps of a link row go.

Data: before the columns go, every id in ``source_defect_ids`` whose defect
still exists gets a link row if it has none, so no provenance is lost. Link rows
with ``group_id IS NULL`` (written before cross-frame grouping existed, and read
by nothing) are deleted; the next mapping pass rebuilds the groups anyway.

The downgrade restores every column: ``source_defect_ids``/``source_count`` and
``model_3d_id`` are rebuilt from the links; the dropped centroids are restored
as the group's centre (the closest value still known); ``raw_mask_polygon`` and
``facade_polygon`` come back empty.

Revision ID: d8f2b6a4c1e7
Revises: c2e8f4a6b1d9
Create Date: 2026-11-29 09:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d8f2b6a4c1e7"
down_revision: str | None = "c2e8f4a6b1d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # --- unused columns ------------------------------------------------------
    op.drop_column("inspection_images", "facade_polygon")
    op.drop_column("defects", "raw_mask_polygon")

    # --- defect_maps_3d: carry the provenance over, then reshape --------------
    # Legacy links without a group are read by nothing.
    op.execute("DELETE FROM defect_maps_3d WHERE group_id IS NULL")
    # Any source id listed on a group but missing as a link row (should not
    # happen, both were written together) becomes a link, if the defect exists.
    op.execute(
        """
        INSERT INTO defect_maps_3d (defect_id, model_3d_id, group_id, point_x, point_y, point_z)
        SELECT DISTINCT d.id, g.model_3d_id, g.id, g.center_x, g.center_y, g.center_z
        FROM defect_groups_3d AS g
        CROSS JOIN LATERAL jsonb_array_elements_text(g.source_defect_ids) AS src(value)
        JOIN defects AS d ON d.id::text = src.value
        WHERE NOT EXISTS (
            SELECT 1 FROM defect_maps_3d AS m
            WHERE m.group_id = g.id AND m.defect_id = d.id
        )
        """
    )
    # A (group, defect) pair becomes the key: keep one row per pair.
    op.execute(
        """
        DELETE FROM defect_maps_3d AS m
        USING defect_maps_3d AS keep
        WHERE m.group_id = keep.group_id
          AND m.defect_id = keep.defect_id
          AND m.id > keep.id
        """
    )

    op.drop_index("ix_defect_maps_3d_model_3d_id_defect_id", table_name="defect_maps_3d")
    op.drop_index(op.f("ix_defect_maps_3d_model_3d_id"), table_name="defect_maps_3d")
    op.drop_index(op.f("ix_defect_maps_3d_group_id"), table_name="defect_maps_3d")
    op.drop_constraint(
        op.f("fk_defect_maps_3d_model_3d_id_models_3d"), "defect_maps_3d", type_="foreignkey"
    )
    op.drop_constraint(op.f("pk_defect_maps_3d"), "defect_maps_3d", type_="primary")
    for column in ("model_3d_id", "point_x", "point_y", "point_z", "id", "created_at", "updated_at"):
        op.drop_column("defect_maps_3d", column)
    op.alter_column("defect_maps_3d", "group_id", nullable=False)
    op.create_primary_key(op.f("pk_defect_maps_3d"), "defect_maps_3d", ["group_id", "defect_id"])

    # --- defect_groups_3d: derived columns go --------------------------------
    op.drop_column("defect_groups_3d", "source_defect_ids")
    op.drop_column("defect_groups_3d", "source_count")


def downgrade() -> None:
    # --- defect_groups_3d ----------------------------------------------------
    op.add_column("defect_groups_3d", sa.Column("source_count", sa.Integer(), nullable=True))
    op.add_column(
        "defect_groups_3d",
        sa.Column("source_defect_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.execute("UPDATE defect_groups_3d SET source_count = 0, source_defect_ids = '[]'::jsonb")
    op.execute(
        """
        UPDATE defect_groups_3d AS g
        SET source_count = links.n,
            source_defect_ids = links.ids
        FROM (
            SELECT group_id, count(*) AS n, jsonb_agg(defect_id::text ORDER BY defect_id) AS ids
            FROM defect_maps_3d
            GROUP BY group_id
        ) AS links
        WHERE links.group_id = g.id
        """
    )
    op.alter_column("defect_groups_3d", "source_count", nullable=False)
    op.alter_column("defect_groups_3d", "source_defect_ids", nullable=False)

    # --- defect_maps_3d ------------------------------------------------------
    op.drop_constraint(op.f("pk_defect_maps_3d"), "defect_maps_3d", type_="primary")
    op.alter_column("defect_maps_3d", "group_id", nullable=True)
    op.add_column(
        "defect_maps_3d",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
    )
    for column in ("created_at", "updated_at"):
        op.add_column(
            "defect_maps_3d",
            sa.Column(
                column,
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
        )
    op.add_column("defect_maps_3d", sa.Column("model_3d_id", postgresql.UUID(as_uuid=True), nullable=True))
    for column in ("point_x", "point_y", "point_z"):
        op.add_column("defect_maps_3d", sa.Column(column, sa.Float(), nullable=True))
    op.execute(
        """
        UPDATE defect_maps_3d AS m
        SET model_3d_id = g.model_3d_id,
            point_x = g.center_x,
            point_y = g.center_y,
            point_z = g.center_z
        FROM defect_groups_3d AS g
        WHERE g.id = m.group_id
        """
    )
    for column in ("model_3d_id", "point_x", "point_y", "point_z"):
        op.alter_column("defect_maps_3d", column, nullable=False)
    op.create_primary_key(op.f("pk_defect_maps_3d"), "defect_maps_3d", ["id"])
    op.create_foreign_key(
        op.f("fk_defect_maps_3d_model_3d_id_models_3d"),
        "defect_maps_3d",
        "models_3d",
        ["model_3d_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(op.f("ix_defect_maps_3d_group_id"), "defect_maps_3d", ["group_id"], unique=False)
    op.create_index(
        op.f("ix_defect_maps_3d_model_3d_id"), "defect_maps_3d", ["model_3d_id"], unique=False
    )
    op.create_index(
        "ix_defect_maps_3d_model_3d_id_defect_id",
        "defect_maps_3d",
        ["model_3d_id", "defect_id"],
        unique=False,
    )

    # --- unused columns come back empty ---------------------------------------
    op.add_column(
        "defects",
        sa.Column("raw_mask_polygon", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "inspection_images",
        sa.Column("facade_polygon", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
