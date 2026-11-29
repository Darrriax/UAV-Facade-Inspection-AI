"""``/projects/{id}/...`` cover photo, uploads, processing stats and frame listings."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, File, Query, UploadFile, status

from app.api.deps import CurrentUser, ImageServiceDep, PaginationDep, ProjectServiceDep
from app.api.v1._project_common import (
    OwnedProjectDep,
    VisibleProjectDep,
    _dispatch_processing,
    validated_uploads,
)
from app.core.config import settings
from app.core.exceptions import ConflictError
from app.db.models import ImageStatus
from app.schemas.common import Page, PresignedUrlRead
from app.schemas.image import (
    BulkImageUploadResponse,
    ImageStatsRead,
    InspectionImageRead,
    ProcessingStartResponse,
    RetryFailedResponse,
    ReviewFrameRead,
)
from app.schemas.project import ProjectRead

router = APIRouter(prefix="/projects", tags=["projects"])


# --------------------------------------------------------------------- images
@router.post(
    "/{project_id}/main-photo",
    response_model=ProjectRead,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a project's cover photo",
    description=(
        "The image shown on the project card. A separate call rather than a "
        "part of `POST /projects`, because the object key is pinned to the "
        "project's own prefix (`projects/<id>/cover<ext>`) and that prefix only "
        "exists once the project row does. Re-uploading replaces the previous "
        "cover.\n\n"
        "This endpoint returns the object *key*; render the bytes with "
        "`GET /projects/{id}/main-photo`, which signs a short-lived URL."
    ),
    responses={
        404: {"description": "Project not found or not owned by the caller"},
        413: {"description": "The image is too large"},
        415: {"description": "Unsupported image type"},
    },
)
def upload_project_main_photo(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    project_service: ProjectServiceDep,
    file: Annotated[
        UploadFile,
        File(description="Cover photo (JPEG, PNG, TIFF or WebP)."),
    ],
) -> ProjectRead:
    # A single file goes through the same validation as a UAV batch, so the size
    # limit and the accepted types cannot drift between the two upload paths.
    upload = validated_uploads([file])[0]
    return project_service.present(
        project_service.set_main_photo(project_id, upload, current_user=current_user)
    )


@router.delete(
    "/{project_id}/main-photo",
    response_model=ProjectRead,
    summary="Delete a project's cover photo",
    description=(
        "Removes the cover object and clears `main_photo_s3_path`. Only the "
        "project's owner may call this; an Admin's read-only access does not "
        "extend to deleting a cover. Idempotent when there is no cover."
    ),
    responses={
        404: {"description": "Project not found or not owned by the caller"},
    },
)
def delete_project_main_photo(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    project_service: ProjectServiceDep,
) -> ProjectRead:
    return project_service.present(
        project_service.delete_main_photo(project_id, current_user=current_user)
    )


@router.get(
    "/{project_id}/main-photo",
    response_model=PresignedUrlRead,
    summary="Signed URL for a project's cover photo",
    description=(
        "Returns a short-lived URL for the bytes behind "
        "`main_photo_s3_path`. The image never travels through the API: the "
        "browser fetches it straight from the S3 endpoint. Callers should "
        "re-request the URL once `expires_in` has passed rather than caching it."
    ),
    responses={
        404: {
            "description": (
                "Project not found, not visible to the caller, or has no cover photo"
            )
        },
    },
)
def get_project_main_photo(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    project_service: ProjectServiceDep,
    fallback: Annotated[
        bool,
        Query(
            description=(
                "When the project has no cover photo, sign its first frame "
                "instead (the dashboard card uses this). 404 only when there is "
                "neither a cover nor a stored frame."
            ),
        ),
    ] = False,
) -> PresignedUrlRead:
    return project_service.main_photo_url(
        project_id, current_user=current_user, fallback_to_frame=fallback
    )


@router.post(
    "/{project_id}/images",
    response_model=BulkImageUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a chunk of UAV images to a project",
    description=(
        "Stores drone frames in object storage and registers them as `pending`. "
        "The caller must own the project.\n\n"
        "**Nothing is queued here.** Analysis starts when the client calls "
        "`POST /projects/{id}/start-processing`, which is deliberately a "
        "separate step: a full sortie arrives as many chunked requests, and "
        "dispatching per chunk would queue work for frames the following chunks "
        "have not delivered yet. Up to "
        f"{settings.UPLOAD_MAX_FILES_PER_REQUEST} files per request; a request "
        "is one transaction, so a failure stores nothing from that chunk.\n\n"
        "A file whose name and size match a frame the project already holds is "
        "skipped and counted in `skipped_duplicates`, so retrying a chunk never "
        "duplicates frames. Every file must really be an image (its bytes are "
        "checked, not only its declared type), otherwise 415."
    ),
    responses={
        404: {"description": "Project not found or not owned by the caller"},
        413: {"description": "Too many files, or a file is too large"},
        415: {"description": "Unsupported image type"},
    },
)
def upload_project_images(
    project: OwnedProjectDep,
    image_service: ImageServiceDep,
    files: Annotated[
        list[UploadFile],
        File(description="UAV frames (JPEG, PNG, TIFF or WebP), repeated per file."),
    ],
) -> BulkImageUploadResponse:
    # Ownership is enforced by `OwnedProjectDep`; another inspector's project is invisible (404).
    uploads = validated_uploads(files)

    images, skipped = image_service.store_uploads(project, uploads)
    return BulkImageUploadResponse(
        uploaded=len(images), skipped_duplicates=len(skipped), images=images
    )


@router.post(
    "/{project_id}/start-processing",
    response_model=ProcessingStartResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue a project's pending frames for analysis",
    description=(
        "Starts YOLO detection (and the 3D model, when the project asks for "
        "one) over every `pending` frame. The caller must own the project.\n\n"
        "Called once after the last upload chunk. Calling it again is harmless: "
        "the task claims whatever is still pending and returns early when "
        "nothing is. A 503 means the broker was unreachable and **nothing was "
        "queued** - the frames are still stored and pending, so retry this call "
        "rather than re-uploading."
    ),
    responses={
        404: {"description": "Project not found or not owned by the caller"},
        503: {"description": "The Celery broker is unreachable; nothing was queued"},
    },
)
def start_project_processing(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    project_service: ProjectServiceDep,
    image_service: ImageServiceDep,
) -> ProcessingStartResponse:
    # `resume_processing` fetches owner-scoped, not `get_visible`: queueing work
    # is a mutation of the project's pipeline, and an Admin (who may read any
    # project) does not own campaigns.
    #
    # It also clears a stop flag *before* the task is queued, which is what makes
    # this endpoint double as "resume": a worker that saw the flag would exit
    # without claiming a single frame (see `app.tasks.image_processing`).
    project_service.resume_processing(project_id, current_user=current_user)

    # Informational: what the worker will pick up when it gets there. A race with
    # a worker that claims the frames first only changes this number, never the
    # task's correctness.
    pending = image_service.status_breakdown(project_id).get(ImageStatus.PENDING.value, 0)
    task_id = _dispatch_processing(project_id)

    return ProcessingStartResponse(task_id=task_id, pending_images=pending)


@router.post(
    "/{project_id}/retry-failed",
    response_model=RetryFailedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Analyse a project's failed frames again",
    description=(
        "Moves every `failed` frame back to `pending` and queues the analysis "
        "for them. The caller must own the project.\n\n"
        "The 3D model is **not** rebuilt: the frames were already part of the "
        "reconstruction (it reads every stored frame), and rebuilding a finished "
        "model from the same frames would take hours for nothing. New detections "
        "on these frames arrive unconfirmed, so the 3D overlay changes only once "
        "the inspector confirms them, through the usual re-mapping.\n\n"
        "409 while frames of the project are being analysed - that run cannot "
        "pick up frames it has not claimed, and this call would only queue a "
        "second one behind it. With no failed frames (and none pending) nothing "
        "is queued and `task_id` is null."
    ),
    responses={
        404: {"description": "Project not found or not owned by the caller"},
        409: {"description": "The project's frames are being analysed right now"},
        503: {"description": "The Celery broker is unreachable; nothing was queued"},
    },
)
def retry_failed_frames(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    project_service: ProjectServiceDep,
    image_service: ImageServiceDep,
) -> RetryFailedResponse:
    # Owner-scoped and clears a stop flag, exactly as starting does: a stopped
    # project's task would otherwise exit without claiming the re-queued frames.
    project_service.resume_processing(project_id, current_user=current_user)

    breakdown = image_service.status_breakdown(project_id)
    if breakdown.get(ImageStatus.PROCESSING.value, 0):
        raise ConflictError(
            "Frames of this project are being analysed right now. Retry the failed "
            "frames once that run has finished."
        )

    retried = image_service.requeue_failed(project_id)
    # Pending frames left by an earlier retry whose dispatch failed (503) are
    # queued too, so pressing again recovers instead of reporting "nothing".
    if retried == 0 and not breakdown.get(ImageStatus.PENDING.value, 0):
        return RetryFailedResponse(task_id=None, retried_images=0)

    task_id = _dispatch_processing(project_id, build_model3d=False)
    return RetryFailedResponse(task_id=task_id, retried_images=retried)


@router.post(
    "/{project_id}/stop-processing",
    response_model=ProjectRead,
    summary="Stop a project's analysis",
    description=(
        "Asks the worker to stop between frames, and keeps a queued task from "
        "claiming anything. Frames already analysed keep their results, the "
        "frames that were claimed but never reached go back to `pending`, and "
        "the 3D step is skipped - or an in-flight reconstruction is cancelled.\n\n"
        "Nothing is deleted, so `POST /projects/{id}/start-processing` resumes "
        "from exactly where this left off. Idempotent."
    ),
    responses={404: {"description": "Project not found or not owned by the caller"}},
)
def stop_project_processing(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    project_service: ProjectServiceDep,
) -> ProjectRead:
    return project_service.present(
        project_service.stop_processing(project_id, current_user=current_user)
    )


@router.get(
    "/{project_id}/images/stats",
    response_model=ImageStatsRead,
    summary="Status breakdown of a project's images",
    description=(
        "Counts per pipeline status, in one query. The wizard's progress screen "
        "polls this every few seconds, so it must not have to page through every "
        "frame row to add them up."
    ),
    responses={404: {"description": "Project not found or not visible to the caller"}},
)
def get_project_image_stats(
    _project: VisibleProjectDep,
    project_id: uuid.UUID,
    image_service: ImageServiceDep,
) -> ImageStatsRead:
    # Only statuses that occur are returned, so every field is filled in here -
    # the UI renders a stable set of counters regardless of how far the batch got.
    breakdown = image_service.status_breakdown(project_id)
    return ImageStatsRead(
        total=sum(breakdown.values()),
        pending=breakdown.get(ImageStatus.PENDING.value, 0),
        processing=breakdown.get(ImageStatus.PROCESSING.value, 0),
        completed=breakdown.get(ImageStatus.COMPLETED.value, 0),
        failed=breakdown.get(ImageStatus.FAILED.value, 0),
        synthetic=image_service.synthetic_count(project_id),
    )


@router.get(
    "/{project_id}/frames",
    response_model=Page[ReviewFrameRead],
    summary="List a project's frames with review URLs",
    description=(
        "Every uploaded frame, in upload order, each with a short-lived signed "
        "URL - including the frames the model found nothing on. The review "
        "workspace pages through the whole sortie, and a photo without a "
        "detection is a result too, so it cannot be left out of the carousel.\n\n"
        "Separate from `GET /projects/{id}/images`, which stays URL-free on "
        "purpose: the progress screen polls that listing every few seconds, and "
        "signing a URL per row on every tick would be wasted work. Read this "
        "one once per review session."
    ),
    responses={404: {"description": "Project not found or not visible to the caller"}},
)
def list_project_frames(
    _project: VisibleProjectDep,
    project_id: uuid.UUID,
    image_service: ImageServiceDep,
    pagination: PaginationDep,
) -> Page[ReviewFrameRead]:
    images, total = image_service.list_by_project(
        project_id,
        offset=pagination.offset,
        limit=pagination.limit,
    )
    return Page[ReviewFrameRead](
        items=image_service.present_frames(images),
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get(
    "/{project_id}/images",
    response_model=Page[InspectionImageRead],
    summary="List a project's images",
    responses={404: {"description": "Project not found or not visible to the caller"}},
)
def list_project_images(
    _project: VisibleProjectDep,
    project_id: uuid.UUID,
    image_service: ImageServiceDep,
    pagination: PaginationDep,
) -> Page[InspectionImageRead]:
    """Lets the UI follow a batch through pending -> processing -> completed."""
    images, total = image_service.list_by_project(
        project_id,
        offset=pagination.offset,
        limit=pagination.limit,
    )
    return Page[InspectionImageRead](
        items=images,
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


