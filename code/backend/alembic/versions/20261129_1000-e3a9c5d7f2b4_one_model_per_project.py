"""one 3D model per project: models_3d.project_id becomes unique

A rebuild used to add a ``models_3d`` row and every reader picked the newest
one, so older rows (and their defect groups) stayed in the database although
nothing showed them. A rebuild now updates the project's row in place
(``Model3DService.register``), and the schema says so.

Data: for each project, every row except the newest (by ``created_at``, ties by
``id``) is deleted; their ``defect_groups_3d`` and ``defect_maps_3d`` rows go
with them by ``ON DELETE CASCADE``. Object storage is not touched: mesh keys are
per project, so the kept row already points at the current file
(``python -m app.cli prune-orphan-models`` lists leftovers).

The downgrade only turns the unique index back into a plain one. The deleted
rows cannot come back.

Revision ID: e3a9c5d7f2b4
Revises: d8f2b6a4c1e7
Create Date: 2026-11-29 10:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e3a9c5d7f2b4"
down_revision: str | None = "d8f2b6a4c1e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM models_3d
        WHERE id IN (
            SELECT id FROM (
                SELECT id,
                       row_number() OVER (
                           PARTITION BY project_id ORDER BY created_at DESC, id
                       ) AS position
                FROM models_3d
            ) ranked
            WHERE ranked.position > 1
        )
        """
    )
    op.drop_index("ix_models_3d_project_id", table_name="models_3d")
    op.create_index("ix_models_3d_project_id", "models_3d", ["project_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_models_3d_project_id", table_name="models_3d")
    op.create_index("ix_models_3d_project_id", "models_3d", ["project_id"], unique=False)
