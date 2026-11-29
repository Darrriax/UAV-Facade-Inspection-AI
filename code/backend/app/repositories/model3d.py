"""Model3D data access."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select

from app.db.models import Model3D
from app.repositories.base import BaseRepository


class Model3DRepository(BaseRepository[Model3D]):
    model = Model3D

    def project_ids_with_model(self, project_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        """Which of these projects have a reconstructed mesh.

        One query for a whole page of projects, so the dashboard's "3D ready"
        badge costs a single query however many cards it draws, rather than a
        ``get_for_project`` call per card.
        """
        if not project_ids:
            return set()
        statement = select(Model3D.project_id).where(Model3D.project_id.in_(project_ids))
        return set(self.session.execute(statement).scalars().all())

    def get_for_project(self, project_id: uuid.UUID) -> Model3D | None:
        """The project's mesh; ``models_3d.project_id`` is unique, so at most one."""
        statement = select(Model3D).where(Model3D.project_id == project_id)
        return self.session.execute(statement).scalar_one_or_none()


__all__ = ["Model3DRepository"]
