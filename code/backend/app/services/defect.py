"""Defect business logic: the review list, the review edit and hand-drawn masks.

The workspace reads defects, edits one per reviewer decision, and - in the
annotation tools - lets an inspector draw a mask the model missed, rub part of
one out, or drop one it should not have found. Those are the only writes: a
detection is never re-classified in place, because the model's output and the
human's review are different facts and the review record keeps both.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import NotFoundError
from app.core.storage import StorageBackend
from app.db.models import Defect, DefectGroup3D, DefectMap3D, Model3D
from app.repositories.defect import DefectRepository
from app.repositories.image import InspectionImageRepository
from app.schemas.defect import (
    DefectBatchCreate,
    DefectBatchDelete,
    DefectBatchRequest,
    DefectBatchRestore,
    DefectBatchUpdate,
    DefectCreate,
    DefectRead,
    DefectUpdate,
    MaskPoint,
)

logger = logging.getLogger(__name__)

#: Confidence recorded for a mask a human drew. There is no model probability
#: behind it, and a neutral 1.0 keeps the review list's column meaningful
#: without inventing a number the detector never produced.
HUMAN_MASK_CONFIDENCE = 1.0


class DefectService:
    def __init__(self, session: Session, storage: StorageBackend) -> None:
        self.session = session
        self.defects = DefectRepository(session)
        # Used to check that a mask is drawn on a frame of the addressed project.
        self.images = InspectionImageRepository(session)
        self.storage = storage

    # ------------------------------------------------------------------ read
    def list_by_project(
        self,
        project_id: uuid.UUID,
        *,
        offset: int,
        limit: int,
        image_id: uuid.UUID | None = None,
    ) -> tuple[Sequence[Defect], int]:
        """Page a project's detections, optionally for one frame.

        The workspace passes ``image_id`` because it reviews one frame at a
        time; the unfiltered form remains for callers that need the whole
        project.
        """
        return (
            self.defects.get_many_by_project(
                project_id, offset=offset, limit=limit, image_id=image_id
            ),
            self.defects.count_by_project(project_id, image_id=image_id),
        )

    def present_many(self, defects: Sequence[Defect]) -> list[DefectRead]:
        """Attach each defect's frame metadata and a presigned image URL.

        URLs are signed **once per distinct frame**, not once per defect: a
        single cracked panel can carry a dozen detections and signing costs an
        HMAC each time. Doing it here also means the browser never sees a bucket
        credential - it only ever gets a URL that expires.
        """
        if not defects:
            return []

        urls = self._sign_frames(defects)
        photo_counts = self._group_photo_counts(defects)
        readings: list[DefectRead] = []
        for defect in defects:
            image = defect.image
            readings.append(
                DefectRead.model_validate(defect).model_copy(
                    update={
                        "image_file_path": image.file_path if image is not None else "",
                        "image_url": urls.get(defect.image_id),
                        "image_url_expires_in": settings.S3_PRESIGNED_URL_TTL_SECONDS,
                        "group_photo_count": photo_counts.get(defect.id),
                    }
                )
            )
        return readings

    def _group_photo_counts(self, defects: Sequence[Defect]) -> dict[uuid.UUID, int]:
        """Defect id -> photos of its physical defect, on each project's newest model.

        Two queries for the whole list, not per defect: the newest model of each
        project involved, then the map rows of these defects on those models. A
        mask that is not on the current model (not confirmed yet, or dropped by
        the mapping) simply has no entry.
        """
        project_ids = {defect.image.project_id for defect in defects if defect.image is not None}
        if not project_ids:
            return {}
        latest: dict[uuid.UUID, uuid.UUID] = {}
        for model_id, project_id in self.session.execute(
            select(Model3D.id, Model3D.project_id)
            .where(Model3D.project_id.in_(project_ids))
            .order_by(Model3D.created_at.desc(), Model3D.id)
        ):
            latest.setdefault(project_id, model_id)
        if not latest:
            return {}
        # A group's photo count is the number of its source links.
        sizes = (
            select(DefectMap3D.group_id, func.count().label("source_count"))
            .group_by(DefectMap3D.group_id)
            .subquery()
        )
        rows = self.session.execute(
            select(DefectMap3D.defect_id, sizes.c.source_count)
            .join(DefectGroup3D, DefectGroup3D.id == DefectMap3D.group_id)
            .join(sizes, sizes.c.group_id == DefectMap3D.group_id)
            .where(
                DefectMap3D.defect_id.in_([defect.id for defect in defects]),
                DefectGroup3D.model_3d_id.in_(list(latest.values())),
            )
        )
        return {defect_id: count for defect_id, count in rows}

    def present(self, defect: Defect) -> DefectRead:
        """The single-defect shape, used by the verification response."""
        return self.present_many([defect])[0]

    def _sign_frames(self, defects: Sequence[Defect]) -> dict[uuid.UUID, str]:
        """One signed URL per distinct frame that has an object key.

        A signing failure is logged and the frame is left without a URL rather
        than failing the whole list: one unreadable object must not blank out
        the review screen, and the card renders without a preview.
        """
        urls: dict[uuid.UUID, str] = {}
        for defect in defects:
            image = defect.image
            if image is None or not image.s3_path or image.id in urls:
                continue
            try:
                urls[image.id] = self.storage.presigned_url(image.s3_path)
            except Exception:  # noqa: BLE001 - one frame, not the whole response
                logger.error("Could not sign a URL for image %s", image.id, exc_info=True)
        return urls

    # ----------------------------------------------------------------- write
    def update(
        self,
        project_id: uuid.UUID,
        defect_id: uuid.UUID,
        payload: DefectUpdate,
        *,
        commit: bool = True,
    ) -> Defect:
        """Record a reviewer's decision about one detection, its geometry and note.

        Three things a human corrects: whether the detection is right
        (``is_verified``), *where* it is right (``mask_polygon``, rewritten by the
        eraser) and what they want to say about it (``comment``).

        A comment is written to every row of the same object, not only to the one
        addressed: the note describes the damage, and the reviewer should not
        have to learn which fragment of a merged object happens to be the row
        that carries it. The response is still the addressed row, now holding the
        note it shares with its siblings.

        Scoped by project as well as by defect id: the id alone would let a
        caller edit a detection on a campaign they cannot even see. Ownership is
        the caller's job (the route checks it before getting here) - this only
        guarantees the defect is inside the project being addressed.
        """
        defect = self.defects.get_in_project(defect_id, project_id)
        if defect is None:
            raise NotFoundError(f"Defect {defect_id} was not found in this project.")

        changes: dict[str, object] = {}
        if payload.is_verified is not None:
            changes["is_verified"] = payload.is_verified
        if payload.mask_polygon is not None:
            changes["mask_polygon"] = [
                [{"x": point.x, "y": point.y} for point in ring]
                for ring in payload.mask_polygon
            ]
        writes_comment = "comment" in payload.model_fields_set
        if writes_comment:
            changes["comment"] = payload.comment
        if payload.defect_class is not None:
            changes["defect_class"] = payload.defect_class

        if changes:
            defect = self.defects.update(defect, changes)
            if writes_comment or payload.defect_class is not None:
                # The note and the class describe the damage, not one fragment
                # of it, so the object's other rows change in the same
                # transaction as the addressed one.
                for sibling in self.defects.siblings_in_object(defect):
                    if writes_comment:
                        sibling.comment = payload.comment
                    if payload.defect_class is not None:
                        sibling.defect_class = payload.defect_class
            if commit:
                self.session.commit()
        return defect

    def create(
        self,
        project_id: uuid.UUID,
        image_id: uuid.UUID,
        payload: DefectCreate,
        *,
        commit: bool = True,
    ) -> Defect:
        """Store a mask drawn by a human on one frame of a project.

        The frame is looked up scoped to the project, so a mask can only ever
        land on the campaign it was drawn in - an image id from another project
        is a 404, not a cross-tenant write.
        """
        image = self.images.get_in_project(image_id, project_id)
        if image is None:
            raise NotFoundError(f"Image {image_id} was not found in this project.")

        defect = self.defects.create(
            {
                "image_id": image.id,
                "defect_class": payload.defect_class,
                "confidence_score": HUMAN_MASK_CONFIDENCE,
                "mask_polygon": [
                    [{"x": point.x, "y": point.y} for point in ring]
                    for ring in payload.mask_polygon
                ],
                # A hand-drawn mask is the review, not something awaiting one.
                "is_verified": True,
                # Its own object, rather than a join to whatever the model
                # happened to report nearby: the human drew one shape, and the
                # grouping the model's fragments were given is not a decision to
                # revisit when a second shape is drawn next to it.
                "object_index": self.defects.max_object_index(image.id) + 1,
            }
        )
        if commit:
            self.session.commit()
        else:
            self.session.flush()
        return defect

    def delete(self, project_id: uuid.UUID, defect_id: uuid.UUID, *, commit: bool = True) -> None:
        """Remove one detection from a project.

        A hard delete on purpose: the mask is annotation data, and a flag
        "edited" row would keep showing up in the counts the project is judged
        by. A 3D localization of this defect goes with it through the foreign
        key's ON DELETE CASCADE.
        """
        defect = self.defects.get_in_project(defect_id, project_id)
        if defect is None:
            raise NotFoundError(f"Defect {defect_id} was not found in this project.")
        self.defects.delete(defect)
        if commit:
            self.session.commit()
        else:
            self.session.flush()

    def apply_batch(
        self, project_id: uuid.UUID, request: DefectBatchRequest
    ) -> tuple[list[Defect], list[uuid.UUID], bool]:
        """Apply one user action's edits atomically.

        Returns the rows updated or created, the ids deleted, and whether
        anything *other than comments* changed - the caller re-maps the 3D
        overlay only then, because a note does not move a mask. Any failing
        operation rolls the whole batch back: undo/redo relies on an action
        having happened completely or not at all.
        """
        touched: dict[uuid.UUID, Defect] = {}
        deleted: list[uuid.UUID] = []
        affects_geometry = False
        #: (image, old object index) -> index the restored rows are given.
        restored_index: dict[tuple[uuid.UUID, int], int] = {}
        try:
            for operation in request.operations:
                if isinstance(operation, DefectBatchDelete):
                    self.delete(project_id, operation.id, commit=False)
                    touched.pop(operation.id, None)
                    deleted.append(operation.id)
                    affects_geometry = True
                elif isinstance(operation, DefectBatchUpdate):
                    fields = operation.model_fields_set - {"op", "id"}
                    payload = DefectUpdate.model_validate(
                        operation.model_dump(include=fields)
                    )
                    defect = self.update(project_id, operation.id, payload, commit=False)
                    touched[defect.id] = defect
                    if fields - {"comment"}:
                        affects_geometry = True
                elif isinstance(operation, DefectBatchCreate):
                    defect = self.create(
                        project_id,
                        operation.image_id,
                        DefectCreate(
                            defect_class=operation.defect_class,
                            mask_polygon=operation.mask_polygon,
                        ),
                        commit=False,
                    )
                    touched[defect.id] = defect
                    affects_geometry = True
                else:
                    defect = self._restore(project_id, operation, restored_index)
                    touched[defect.id] = defect
                    affects_geometry = True
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise
        for defect in touched.values():
            self.session.refresh(defect)
        return list(touched.values()), deleted, affects_geometry

    def _restore(
        self,
        project_id: uuid.UUID,
        operation: DefectBatchRestore,
        restored_index: dict[tuple[uuid.UUID, int], int],
    ) -> Defect:
        """Re-create a row removed by a delete that is being undone."""
        image = self.images.get_in_project(operation.image_id, project_id)
        if image is None:
            raise NotFoundError(f"Image {operation.image_id} was not found in this project.")
        key = (image.id, operation.object_index)
        if operation.join_object:
            restored_index[key] = operation.object_index
        elif key not in restored_index:
            # Keep the original index unless a new object took it after the delete.
            taken = self.defects.object_index_in_use(image.id, operation.object_index)
            restored_index[key] = (
                self.defects.max_object_index(image.id) + 1 if taken else operation.object_index
            )
        defect = self.defects.create(
            {
                "image_id": image.id,
                "defect_class": operation.defect_class,
                "predicted_class": operation.predicted_class,
                "confidence_score": operation.confidence_score,
                "mask_polygon": _rings(operation.mask_polygon),
                "is_verified": operation.is_verified,
                "object_index": restored_index[key],
                "comment": operation.comment,
            }
        )
        self.session.flush()
        return defect


def _rings(rings: Sequence[Sequence[MaskPoint]]) -> list[list[dict[str, float]]]:
    return [[{"x": point.x, "y": point.y} for point in ring] for ring in rings]
