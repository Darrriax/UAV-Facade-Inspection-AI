"""``/projects/{id}/defects``: drawn masks, listing, edits and deletes."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.api.deps import DefectServiceDep, PaginationDep
from app.api.v1._project_common import OwnedProjectDep, VisibleProjectDep, queue_defect_mapping
from app.schemas.common import Page
from app.schemas.defect import (
    DefectBatchRequest,
    DefectBatchResponse,
    DefectCreate,
    DefectRead,
    DefectUpdate,
)

router = APIRouter(prefix="/projects", tags=["projects"])


# -------------------------------------------------------------------- defects
@router.post(
    "/{project_id}/images/{image_id}/defects",
    response_model=DefectRead,
    status_code=status.HTTP_201_CREATED,
    summary="Draw a defect mask on a frame",
    description=(
        "Stores a mask an inspector drew over one frame, for a defect the model "
        "missed entirely. The payload is the class and the polygon in "
        "normalized [0, 1] image coordinates; `confidence_score` and "
        "`is_verified` are set server-side (a hand-drawn mask is the review).\n\n"
        "Owner-scoped: an Admin may read a project but does not annotate "
        "somebody else's inspection."
    ),
    responses={
        404: {"description": "Project or frame not found, or not owned by the caller"},
        422: {"description": "A ring with fewer than 3 points, or a point outside [0, 1]"},
    },
)
def create_frame_defect(
    _project: OwnedProjectDep,
    project_id: uuid.UUID,
    image_id: uuid.UUID,
    payload: DefectCreate,
    defect_service: DefectServiceDep,
) -> DefectRead:
    # `get`, not `get_visible`: drawing a mask is a mutation of the review record.
    defect = defect_service.create(project_id, image_id, payload)
    queue_defect_mapping(project_id)
    return defect_service.present(defect)


@router.get(
    "/{project_id}/defects",
    response_model=Page[DefectRead],
    summary="List a project's defects",
    description=(
        "Every detected instance in the project, each with its class, its mask "
        "polygon in normalized [0, 1] image coordinates, the verification flag "
        "and a short-lived signed URL for the frame it was found on.\n\n"
        "The workspace draws the polygon over the frame, so the two have to "
        "arrive together: one request per card would make the review screen "
        "N+1 requests. Signed URLs are shared between defects that sit on the "
        "same frame.\n\n"
        "Use `image_id` to load just the frame being reviewed; without it the "
        "listing pages through every detection in the project."
    ),
    responses={404: {"description": "Project not found or not visible to the caller"}},
)
def list_project_defects(
    _project: VisibleProjectDep,
    project_id: uuid.UUID,
    defect_service: DefectServiceDep,
    pagination: PaginationDep,
    image_id: Annotated[
        uuid.UUID | None,
        Query(description="Only return defects found on this frame."),
    ] = None,
) -> Page[DefectRead]:
    defects, total = defect_service.list_by_project(
        project_id,
        offset=pagination.offset,
        limit=pagination.limit,
        image_id=image_id,
    )
    return Page[DefectRead](
        items=defect_service.present_many(defects),
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.patch(
    "/{project_id}/defects/{defect_id}",
    response_model=DefectRead,
    summary="Confirm, clear or re-shape a defect",
    description=(
        "The human-in-the-loop step, in two parts. `is_verified=true` records "
        "that an inspector confirmed the detection and `false` returns it to "
        "the review queue; `mask_polygon` replaces the stored geometry, which "
        "is how the eraser persists a mask it rubbed part of. A mask emptied "
        "completely is deleted rather than sent here, since an empty polygon "
        "is not a shape the app can draw. Omitting both fields is a 422.\n\n"
        "Owner-scoped like every other mutation - an Admin may read a project "
        "but does not sign off somebody else's inspection."
    ),
    responses={
        404: {"description": "Project or defect not found, or not owned by the caller"},
    },
)
def update_defect(
    _project: OwnedProjectDep,
    project_id: uuid.UUID,
    defect_id: uuid.UUID,
    payload: DefectUpdate,
    defect_service: DefectServiceDep,
) -> DefectRead:
    # `get`, not `get_visible`: editing is a mutation of the review record.
    defect = defect_service.update(project_id, defect_id, payload)
    # A note does not move a mask, so a comment-only edit re-maps nothing.
    if payload.model_fields_set - {"comment"}:
        queue_defect_mapping(project_id)
    return defect_service.present(defect)


@router.post(
    "/{project_id}/defects/batch",
    response_model=DefectBatchResponse,
    summary="Apply several defect edits as one action",
    description=(
        "Updates, deletes, restores and hand-drawn creates that together make "
        "up one user action - confirming an object made of several detections, "
        "erasing across it, undoing a delete. Applied in one transaction: either "
        "every operation succeeds or none does. At most one 3D re-mapping is "
        "queued, and none when only comments changed.\n\n"
        "`restore` re-creates a deleted row with its original confidence, "
        "class, review flag and comment, which is what undo of a delete needs."
    ),
    responses={
        404: {"description": "Project, frame or defect not found, or not owned by the caller"},
    },
)
def apply_defect_batch(
    _project: OwnedProjectDep,
    project_id: uuid.UUID,
    payload: DefectBatchRequest,
    defect_service: DefectServiceDep,
) -> DefectBatchResponse:
    defects, deleted, affects_geometry = defect_service.apply_batch(project_id, payload)
    if affects_geometry:
        queue_defect_mapping(project_id)
    return DefectBatchResponse(defects=defect_service.present_many(defects), deleted=deleted)


@router.delete(
    "/{project_id}/defects/{defect_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a defect",
    description=(
        "Removes one detection - what the annotation tools' delete mode calls. "
        "Used for a mask that does not belong (a false positive, or a hand-drawn "
        "shape that was a mistake). A 3D localization of the same defect is "
        "removed with it by the foreign key's cascade.\n\n"
        "Owner-scoped like the other mutations."
    ),
    responses={
        404: {"description": "Project or defect not found, or not owned by the caller"},
    },
)
def delete_defect(
    _project: OwnedProjectDep,
    project_id: uuid.UUID,
    defect_id: uuid.UUID,
    defect_service: DefectServiceDep,
) -> None:
    defect_service.delete(project_id, defect_id)
    queue_defect_mapping(project_id)


