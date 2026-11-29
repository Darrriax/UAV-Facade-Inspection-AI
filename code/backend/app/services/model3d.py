"""Model3D business logic."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.storage import StorageBackend, preview_object_key
from app.db.models import Defect, DefectGroup3D, InspectionImage, Model3D
from app.repositories.defect import DefectRepository
from app.repositories.defect_mapping import DefectGroup3DRepository
from app.repositories.model3d import Model3DRepository
from app.schemas.defect import DefectRead
from app.schemas.model3d import DefectGroup3DRead, DefectGroups3DRead, Model3DRead
from app.schemas.report import ReportDefectRead
from app.services.defect import HUMAN_MASK_CONFIDENCE, DefectService
from app.services.mesh_view import defect_view_key


logger = logging.getLogger(__name__)


def _patch_normal(vertices: object, faces: object) -> list[float] | None:
    """Unit normal of a patch: the area-weighted sum of its face normals.

    Plain Python on purpose - the API has no numpy, and a patch is a few hundred
    faces. The sign is whatever the faces' winding gives; the report page turns
    it away from the building's centre, which it knows and the API does not.
    """
    if not isinstance(vertices, list) or not isinstance(faces, list):
        return None
    nx = ny = nz = 0.0
    for face in faces:
        try:
            p, q, r = (vertices[int(index)] for index in face[:3])
            ax, ay, az = (float(q[i]) - float(p[i]) for i in range(3))
            bx, by, bz = (float(r[i]) - float(p[i]) for i in range(3))
        except (IndexError, TypeError, ValueError):
            continue
        # Cross product: its length is twice the triangle's area.
        nx += ay * bz - az * by
        ny += az * bx - ax * bz
        nz += ax * by - ay * bx
    length = (nx * nx + ny * ny + nz * nz) ** 0.5
    if length < 1e-12:
        return None
    return [nx / length, ny / length, nz / length]


def merge_comments(notes: list[tuple[str, int, str | None]]) -> str | None:
    """One note per physical defect, from the notes on its photos.

    ``notes`` are ``(file name, object index, comment)`` of the defect's masks.
    A comment is written in 2D to one photo's object, while the 3D page and the
    report show the physical defect - so they show every distinct note its
    photos carry, one per line, in photo order (stable: it does not move when a
    mask is confirmed or re-drawn). Duplicates are dropped comparing trimmed,
    case-insensitive text; ``None`` when no photo has a note.
    """
    seen: set[str] = set()
    lines: list[str] = []
    for _, _, comment in sorted(notes, key=lambda note: (note[0], note[1])):
        text = (comment or "").strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            lines.append(text)
    return "\n".join(lines) or None


def _notes_of(defects: list[Defect]) -> list[tuple[str, int, str | None]]:
    return [
        (defect.image.file_path if defect.image is not None else "", defect.object_index, defect.comment)
        for defect in defects
    ]


def _is_hand_drawn(defect: Defect) -> bool:
    """A mask the inspector drew: no model prediction, and the fixed confidence."""
    return defect.predicted_class is None and defect.confidence_score >= HUMAN_MASK_CONFIDENCE


def _mask_area(mask: object) -> float:
    """Area covered by a normalized mask, in [0, 1] image units.

    The shoelace formula over every ring, summed: a mask split into two parts
    covers both, and the detector does not emit holes. Every frame of a project
    shares its resolution and aspect ratio, so comparing two frames by this
    number compares the same thing - which is what makes it a fair "which photo
    shows this defect largest" test.
    """
    if not isinstance(mask, (list, tuple)):
        return 0.0
    total = 0.0
    for ring in mask:
        if not isinstance(ring, (list, tuple)) or len(ring) < 3:
            continue
        try:
            points = [(float(point["x"]), float(point["y"])) for point in ring]
        except (KeyError, TypeError, ValueError):
            # A legacy or hand-edited ring that is not {x, y} points cannot be
            # measured; it simply loses to a well-formed one.
            continue
        area = 0.0
        for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
            area += x1 * y2 - x2 * y1
        total += abs(area) / 2.0
    return total


class Model3DService:
    """Registration, lookup and delivery of reconstructed 3D models."""

    def __init__(
        self,
        session: Session,
        storage: StorageBackend,
        defect_service: DefectService,
    ) -> None:
        self.session = session
        self.models_3d = Model3DRepository(session)
        self.defect_groups = DefectGroup3DRepository(session)
        self.defects = DefectRepository(session)
        # The defect reader owns the frame-URL contract (a signed link plus the
        # row's own fields), so the 3D page reuses it rather than re-deriving it.
        self.defect_reader = defect_service
        # The models bucket, not the images one: a reconstruction
        # is a different object class with its own lifecycle.
        self.storage = storage

    def register(self, project_id: uuid.UUID, s3_path: str) -> Model3D:
        """Record a reconstructed mesh that has already been stored.

        The object is uploaded before this is called, so that a failed upload
        never leaves a row pointing at nothing.

        A project has one model at most: a rebuild updates the existing row in
        place instead of adding a second one. Its old groups are deleted in the
        same transaction (they were projected onto the previous mesh, and the
        re-mapping that follows a build creates new ones), and ``created_at`` is
        moved to now so the row reads as the build it now describes.

        Only the report stills of the deleted groups are removed from storage
        afterwards. Every other object under ``projects/<id>/3d/`` (the mesh,
        its untrimmed copy, the camera files) is keyed by project, not by model,
        so the new build has already overwritten it and it must stay.
        """
        prefix = f"projects/{project_id}/3d/"
        if not s3_path.startswith(prefix):
            raise ValidationError(f"3D model key must live under '{prefix}'.")

        model = self.models_3d.get_for_project(project_id)
        if model is None:
            model = self.models_3d.create({"project_id": project_id, "s3_path": s3_path})
            self.session.commit()
            return model

        stale_group_ids = list(
            self.session.execute(
                select(DefectGroup3D.id).where(DefectGroup3D.model_3d_id == model.id)
            ).scalars()
        )
        # The links go with their groups (ON DELETE CASCADE).
        self.session.execute(delete(DefectGroup3D).where(DefectGroup3D.model_3d_id == model.id))
        model.s3_path = s3_path
        model.created_at = func.now()
        model.updated_at = func.now()
        self.session.commit()
        self.session.refresh(model)

        for group_id in stale_group_ids:
            key = defect_view_key(project_id, group_id)
            try:
                self.storage.delete(key)
            except Exception:  # noqa: BLE001 - a leftover still costs storage only
                logger.warning("Could not delete stale 3D view %s", key, exc_info=True)
        return model

    def get_for_project(self, project_id: uuid.UUID) -> Model3D | None:
        """The project's active mesh (one per project at most)."""
        return self.models_3d.get_for_project(project_id)

    def present(self, model: Model3D) -> Model3DRead:
        """Attach a presigned URL for the mesh so a browser can load it.

        The viewer has no S3 credential: the API signs a URL for the .glb and
        the bytes go straight from the storage endpoint to the GPU.
        """
        return Model3DRead.model_validate(model).model_copy(
            update={
                "url": self.storage.presigned_url(model.s3_path),
                "url_expires_in": settings.S3_PRESIGNED_URL_TTL_SECONDS,
            }
        )

    def present_mapping(self, model: Model3D) -> DefectGroups3DRead:
        """Return the cross-frame 3D patches for one mesh.

        An empty list is a normal answer for a project with no verified masks
        (or one whose frames had no camera metadata). Nothing here touches
        object storage: the worker already projected the masks and stored a
        small triangle patch per physical defect.
        """
        groups = self.defect_groups.list_for_model(model.id)
        # One query for every group's note: a comment lives on the 2D defect rows
        # (one note per object, per photo), and a group shows all of them merged.
        source_ids = {defect_id for group in groups for defect_id in group.source_defect_ids}
        notes: dict[str, tuple[str, int, str | None]] = {}
        if source_ids:
            rows = self.session.execute(
                select(Defect.id, InspectionImage.file_path, Defect.object_index, Defect.comment)
                .join(InspectionImage, InspectionImage.id == Defect.image_id)
                .where(Defect.id.in_(source_ids), Defect.comment.is_not(None))
            )
            notes = {
                str(defect_id): (file_path, object_index, comment)
                for defect_id, file_path, object_index, comment in rows
            }
        readings = []
        for group in groups:
            note = merge_comments(
                [notes[str(value)] for value in group.source_defect_ids if str(value) in notes]
            )
            readings.append(DefectGroup3DRead.model_validate(group).model_copy(update={"comment": note}))
        return DefectGroups3DRead(
            model_3d_id=model.id,
            groups=readings,
            mapped_defects=sum(group.source_count for group in groups),
        )

    def best_source_photo(self, model: Model3D, group_id: uuid.UUID) -> DefectRead:
        """The frame that shows one 3D defect best, as a review-ready row.

        "Best" is literal: among the masks the group was built from, the one
        covering the largest share of its frame. The same damage seen from
        farther away is a smaller mask, and it is also the photo a person can
        inspect least - so the largest one is both the most visible and the most
        useful answer to "show me this defect".

        The result is the ordinary defect shape, signed frame URL included, so
        the 3D page draws it with the same overlay component the 2D reviewer
        uses instead of growing its own image pipeline.
        """
        group = self.defect_groups.get_in_model(group_id, model.id)
        if group is None:
            raise NotFoundError("This defect is not on the project's active 3D model.")
        candidates = self.defects.list_by_ids(group.source_defect_ids)
        if not candidates:
            raise NotFoundError("The 3D patch has no source photos left to show.")
        best = max(candidates, key=lambda defect: _mask_area(defect.mask_polygon))
        reading = self.defect_reader.present(best)
        # The panel shows the preview; the original is for the full-screen view.
        preview_url: str | None = None
        try:
            # The frames live in the images bucket, which the defect service signs.
            preview_url = self.defect_reader.storage.presigned_url(
                preview_object_key(best.image.project_id, best.image_id)
            )
        except Exception:  # noqa: BLE001 - the original is still there to show
            logger.warning("Could not sign the preview of image %s", best.image_id, exc_info=True)
        # The note of the physical defect, not of this one photo; the panel saves
        # it back to every mask of the group (`group_defect_ids`).
        return reading.model_copy(
            update={
                "preview_url": preview_url,
                "comment": merge_comments(_notes_of(candidates)),
                "group_defect_ids": [defect.id for defect in candidates],
            }
        )

    # ------------------------------------------------------------- report
    def report_entries(self, model: Model3D) -> list[ReportEntry]:
        """One report entry per physical defect on a model.

        The same "best photo" rule the 3D page uses when a mask is clicked -
        the source mask covering the largest share of its frame - applied to
        every group at once. Two consequences matter:

        * The report and the 3D page open the *same* photograph for a defect, so
          a note written on one is read on the other.
        * Candidates for every group are loaded in a single query and their frame
          URLs signed in a second pass, instead of resolving each group on its
          own: a building can carry dozens of defects, and the report is one
          document.

        A group whose source rows are gone is skipped rather than printed as an
        empty card - the masks it was built from no longer exist, so there is
        nothing to report about it.
        """
        groups = self.defect_groups.list_for_model(model.id)
        parsed: list[tuple[DefectGroup3D, list[uuid.UUID]]] = []
        all_ids: list[uuid.UUID] = []

        for group in groups:
            ids = group.source_defect_ids
            parsed.append((group, ids))
            all_ids.extend(ids)

        if not parsed:
            return []

        by_id = {defect.id: defect for defect in self.defects.list_by_ids(all_ids)}
        bests: list[tuple[DefectGroup3D, Defect, list[Defect]]] = []
        for group, ids in parsed:
            rows = [by_id[defect_id] for defect_id in ids if defect_id in by_id]
            if rows:
                bests.append(
                    (group, max(rows, key=lambda defect: _mask_area(defect.mask_polygon)), rows)
                )

        if not bests:
            return []

        presented = {
            reading.id: reading
            for reading in self.defect_reader.present_many([defect for _, defect, _ in bests])
        }

        entries: list[ReportEntry] = []
        for group, defect, rows in bests:
            reading = presented.get(defect.id)
            if reading is None:
                continue
            model_scores = [row.confidence_score for row in rows if not _is_hand_drawn(row)]
            preview_key = (
                preview_object_key(defect.image.project_id, defect.image_id)
                if defect.image is not None
                else None
            )
            preview_url: str | None = None
            if preview_key is not None:
                try:
                    preview_url = self.defect_reader.storage.presigned_url(preview_key)
                except Exception:  # noqa: BLE001 - the original is still there to show
                    logger.warning("Could not sign the preview of image %s", defect.image_id)
            entries.append(
                ReportEntry(
                    read=ReportDefectRead(
                        defect_id=reading.id,
                        group_id=group.id,
                        defect_class=group.defect_class,
                        comment=merge_comments(_notes_of(rows)),
                        source_defect_ids=[row.id for row in rows],
                        hand_drawn=not model_scores,
                        confidence_score=max(model_scores) if model_scores else None,
                        source_count=group.source_count,
                        image_file_path=reading.image_file_path,
                        image_url=reading.image_url,
                        preview_url=preview_url,
                        mask_polygon=reading.mask_polygon,
                        center_x=group.center_x,
                        center_y=group.center_y,
                        center_z=group.center_z,
                        normal=_patch_normal(group.vertices, group.faces),
                    ),
                    image_key=defect.image.s3_path if defect.image is not None else None,
                    preview_key=preview_key,
                )
            )
        return entries


@dataclass(frozen=True)
class ReportEntry:
    """One report row plus the object key its photo lives under.

    The key travels with the presentation because printing the report needs the
    image *bytes*, not the signed URL a browser would follow. Keeping both here
    means the storage object the report reads is the same one the URL points at
    - they cannot drift.
    """

    read: ReportDefectRead
    image_key: str | None
    #: The 1920 px copy the PDF prints; the original is the fallback.
    preview_key: str | None = None


__all__ = ["Model3DService", "ReportEntry"]
