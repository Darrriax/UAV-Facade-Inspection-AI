"""Data access for the 3D defect groups and their source localizations."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.db.models import DefectGroup3D, DefectMap3D, Model3D
from app.repositories.base import BaseRepository


def _source_count():
    """Correlated ``COUNT(*)`` of a group's source masks, for ordering in SQL."""
    return (
        select(func.count())
        .select_from(DefectMap3D)
        .where(DefectMap3D.group_id == DefectGroup3D.id)
        .correlate(DefectGroup3D)
        .scalar_subquery()
    )


class DefectGroup3DRepository(BaseRepository[DefectGroup3D]):
    """Read the groups the worker projected onto one mesh.

    Every read loads the groups' source links (`DefectMap3D`) in one extra
    query, because ``source_defect_ids`` and ``source_count`` are read from them.
    """

    model = DefectGroup3D

    def list_for_model(self, model_3d_id: uuid.UUID) -> Sequence[DefectGroup3D]:
        """Return a model's groups in a stable drawing order.

        The viewer draws one triangle patch per group, so an unstable order
        would make the same scene look different between requests even though
        nothing changed. Class first, then the source count, then the id gives
        the important patches a fixed position and is deterministic for ties.
        A group whose source masks were all deleted in 2D (its links went with
        them by ``ON DELETE CASCADE``) is left out, so it vanishes from the 3D
        view at once instead of waiting for the debounced re-mapping.
        """
        statement = (
            select(DefectGroup3D)
            .where(DefectGroup3D.model_3d_id == model_3d_id)
            .where(_source_count() > 0)
            .options(selectinload(DefectGroup3D.defect_maps))
            .order_by(
                DefectGroup3D.defect_class,
                _source_count().desc(),
                DefectGroup3D.id,
            )
        )
        return self.session.execute(statement).scalars().all()

    def get_in_model(
        self, group_id: uuid.UUID, model_3d_id: uuid.UUID
    ) -> DefectGroup3D | None:
        """One group, only when it belongs to this model.

        Scoped by model as well as by id: the id alone would let a caller read a
        patch from another project's mesh.
        """
        statement = (
            select(DefectGroup3D)
            .where(
                DefectGroup3D.id == group_id,
                DefectGroup3D.model_3d_id == model_3d_id,
            )
            .options(selectinload(DefectGroup3D.defect_maps))
        )
        return self.session.execute(statement).scalar_one_or_none()

    def count_by_project(
        self, project_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, int]]:
        """Groups per class on each project's *active* mesh.

        Only the newest model counts: a re-run adds a row instead of replacing
        the previous reconstruction, so counting every model would report each
        defect once per rebuild. A project with no model, or one whose mapping
        produced no groups, is absent from the result - which is what lets the
        caller fall back to the per-frame object counts. Groups with no source
        link left are skipped for the same reason as in :meth:`list_for_model`.
        """
        if not project_ids:
            return {}
        # ``DISTINCT ON (project_id)`` with the newest first is Postgres' own
        # "latest row per group"; expressing it as a join avoids counting a
        # project's older models once a re-run has added a second one.
        latest_model_ids = (
            select(Model3D.id)
            .where(Model3D.project_id.in_(project_ids))
            .distinct(Model3D.project_id)
            .order_by(Model3D.project_id, Model3D.created_at.desc())
        )
        statement = (
            select(Model3D.project_id, DefectGroup3D.defect_class, func.count())
            .join(DefectGroup3D, DefectGroup3D.model_3d_id == Model3D.id)
            .where(Model3D.id.in_(latest_model_ids))
            .where(
                select(DefectMap3D.group_id)
                .where(DefectMap3D.group_id == DefectGroup3D.id)
                .exists()
            )
            .group_by(Model3D.project_id, DefectGroup3D.defect_class)
        )
        counts: dict[uuid.UUID, dict[str, int]] = {}
        for project_id, defect_class, count in self.session.execute(statement):
            counts.setdefault(project_id, {})[defect_class.value] = count
        return counts


__all__ = ["DefectGroup3DRepository"]
