"""Shared plumbing for the ``/projects`` sub-routers.

The project lookups, upload validation and task dispatch live here so every
sub-resource module (projects, images, defects, 3D model) follows the same
ownership rule and validation.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Annotated, BinaryIO

from fastapi import Depends, HTTPException, UploadFile, status

from app.api.deps import CurrentUser, ProjectServiceDep
from app.core.config import settings
from app.core.storage import ALLOWED_IMAGE_SUFFIXES, CONTENT_TYPE_SUFFIX
from app.db.models import Project
from app.services.image import IncomingImage
from app.tasks.celery_app import MAP_DEFECTS_3D_TASK, PROCESS_IMAGES_TASK, celery_app

logger = logging.getLogger(__name__)


def owned_project(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    service: ProjectServiceDep,
) -> Project:
    """Load a project the caller owns, for mutations (Admins are refused)."""
    return service.get(project_id, current_user=current_user)


def visible_project(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    service: ProjectServiceDep,
) -> Project:
    """Load a project the caller may read (Admins may read any project)."""
    return service.get_visible(project_id, current_user=current_user)


OwnedProjectDep = Annotated[Project, Depends(owned_project)]
VisibleProjectDep = Annotated[Project, Depends(visible_project)]

#: Canonical extension -> content type. The content type declared to S3 always
#: comes from this table, never from the client's ``Content-Type`` header: a
#: spoofed upload must not end up stored (and later served) as ``text/html``.
SUFFIX_CONTENT_TYPE: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".tiff": "image/tiff",
    ".webp": "image/webp",
}

#: Alias extensions folded onto their canonical form.
CANONICAL_SUFFIX: dict[str, str] = {
    ".jpg": ".jpg",
    ".jpeg": ".jpg",
    ".png": ".png",
    ".tif": ".tiff",
    ".tiff": ".tiff",
    ".webp": ".webp",
}


def _stream_size(fileobj: BinaryIO) -> int:
    """Size of a seekable upload stream, leaving the read position at 0."""
    fileobj.seek(0, os.SEEK_END)
    size = fileobj.tell()
    fileobj.seek(0)
    return size


#: What Pillow calls the formats the upload whitelist allows.
_READABLE_FORMATS = frozenset({"JPEG", "PNG", "TIFF", "WEBP", "MPO"})


def _is_readable_image(fileobj: BinaryIO) -> bool:
    """Do the *bytes* form an image of an allowed format?

    The content type and the extension are both chosen by the client, so on
    their own they let anything in: a text file sent as ``image/jpeg`` used to
    be stored, analysed, and reported as a frame with no defects - a false
    "clean" result. Pillow reads the header and checks the file structure
    (``verify`` does not decode the pixels, so this stays cheap even for a
    25 MB frame). MPO is what Pillow calls a JPEG with an embedded preview, as
    some DJI cameras write. Rewound afterwards: the caller streams the file on.
    """
    from PIL import Image

    try:
        fileobj.seek(0)
        with Image.open(fileobj) as image:
            image_format = image.format
            image.verify()
        return image_format in _READABLE_FORMATS
    except Exception:  # noqa: BLE001 - any decoder complaint means "not an image"
        return False
    finally:
        fileobj.seek(0)


def validated_uploads(
    files: Sequence[UploadFile], *, max_bytes: int | None = None
) -> list[IncomingImage]:
    """Turn multipart parts into validated :class:`IncomingImage` descriptors.

    These limits live in the transport layer rather than in the service: they
    are properties of the HTTP payload, and the service must stay callable from
    a Celery task, where there is no request at all.
    """
    if not files:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one image file is required.",
        )

    if len(files) > settings.UPLOAD_MAX_FILES_PER_REQUEST:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"At most {settings.UPLOAD_MAX_FILES_PER_REQUEST} files per request, "
                f"received {len(files)}."
            ),
        )

    uploads: list[IncomingImage] = []
    for part in files:
        declared_type = (part.content_type or "").split(";")[0].strip().lower()
        # Strip any directory component: a crafted filename must never reach the
        # object key or the database.
        filename = PurePosixPath(part.filename or "").name

        suffix = CONTENT_TYPE_SUFFIX.get(declared_type)
        if suffix is None:
            # Clients sometimes send a generic type for a perfectly good image,
            # so fall back to a whitelisted *extension* in that case only.
            candidate = PurePosixPath(filename).suffix.lower()
            generic_type = declared_type in {"", "application/octet-stream"}
            if generic_type and candidate in ALLOWED_IMAGE_SUFFIXES:
                suffix = CANONICAL_SUFFIX[candidate]
            else:
                raise HTTPException(
                    status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                    detail=(
                        f"Unsupported file type '{declared_type or 'unknown'}' for "
                        f"'{filename or 'unnamed'}'. Allowed: JPEG, PNG, TIFF, WebP."
                    ),
                )

        size = _stream_size(part.file)
        if size == 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"'{filename or 'unnamed'}' is empty.",
            )
        # A caller with a smaller budget (the profile photo) passes its own.
        limit = max_bytes if max_bytes is not None else settings.UPLOAD_MAX_FILE_BYTES
        if size > limit:
            limit_mib = limit / (1024 * 1024)
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=(
                    f"'{filename or 'unnamed'}' is {size} bytes, over the "
                    f"{limit_mib:g} MiB per-file limit."
                ),
            )

        if not _is_readable_image(part.file):
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail=(
                    f"'{filename or 'unnamed'}' is not a readable image: its contents "
                    "are not JPEG, PNG, TIFF or WebP, whatever its name or declared "
                    "type says."
                ),
            )

        uploads.append(
            IncomingImage(
                filename=filename or f"upload{suffix}",
                suffix=suffix,
                content_type=SUFFIX_CONTENT_TYPE[suffix],
                size=size,
                fileobj=part.file,
            )
        )
    return uploads


def _dispatch(
    task_name: str,
    project_id: uuid.UUID,
    *,
    unavailable_detail: str,
    kwargs: dict[str, object] | None = None,
) -> str:
    """Hand a project's work to the broker, returning the task id.

    Raises 503 when the broker cannot be reached. That is the difference between
    this and the storage path: storing frames is durable and idempotent, so a
    broker outage must not fail it, while these endpoints' *entire* contract is
    "the work has been queued". Reporting success with no task would leave the
    client waiting forever on something nothing is going to pick up.
    """
    try:
        # Dispatched by name, not by importing the task: importing it would drag
        # torch and ultralytics into the API process, which does not install them.
        async_result = celery_app.send_task(task_name, args=[str(project_id)], kwargs=kwargs)
        return str(async_result.id)
    except Exception as exc:  # noqa: BLE001 - any broker/connection error is handled the same way
        logger.exception("Could not queue %s for project %s", task_name, project_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=unavailable_detail,
        ) from exc


def _dispatch_processing(project_id: uuid.UUID, *, build_model3d: bool = True) -> str:
    """Queue the analysis of a project's pending frames.

    The caller keeps the frames: they are ``pending`` and a later call to this
    endpoint queues them, so a 503 costs one retry, never a re-upload.
    ``build_model3d=False`` analyses without the 3D step (the failed-frame retry).
    """
    return _dispatch(
        PROCESS_IMAGES_TASK,
        project_id,
        kwargs=None if build_model3d else {"build_model3d": False},
        unavailable_detail=(
            "The analysis queue is not reachable, so processing was not started. "
            "The uploaded frames are stored and still pending - retry once the "
            "broker is back."
        ),
    )


#: How long edits are collected into one 3D re-mapping. The task is queued with
#: this delay, and further edits inside the window queue nothing: the task reads
#: the database when it runs, so it already includes them.
MAPPING_DEBOUNCE_SECONDS = 5


def _claim_mapping_slot(project_id: uuid.UUID) -> bool:
    """True if no re-mapping of this project is already waiting to run.

    A Redis key with a TTL equal to the task's delay: set-if-absent succeeds for
    the first edit of a window and fails for the rest. If Redis cannot be
    reached the answer is True - an extra re-mapping is harmless, a missed one
    leaves the 3D overlay stale.
    """
    try:
        import redis

        client = redis.Redis.from_url(settings.celery_broker_url, socket_timeout=1)
        return bool(
            client.set(
                f"facade:map3d:pending:{project_id}", "1", nx=True, ex=MAPPING_DEBOUNCE_SECONDS
            )
        )
    except Exception:  # noqa: BLE001 - the guard is an optimisation only
        logger.warning("Could not reach Redis for the 3D mapping guard", exc_info=True)
        return True


def queue_defect_mapping(project_id: uuid.UUID) -> None:
    """Ask the worker to refresh a project's 3D defect patches, best-effort.

    A mask edit must never fail because the broker is down: the 2D review is
    the durable record, and the 3D overlay is derived data that the next edit
    or model build queues again. The worker task itself no-ops when the project
    has no mesh.

    One re-mapping per burst of edits: the endpoints call this once per user
    action (a batch), and `_claim_mapping_slot` folds actions that follow each
    other within a few seconds into the same delayed task. Previously confirming
    one object of seven detections queued seven full re-mappings.
    """
    if not _claim_mapping_slot(project_id):
        return
    try:
        celery_app.send_task(
            MAP_DEFECTS_3D_TASK, args=[str(project_id)], countdown=MAPPING_DEBOUNCE_SECONDS
        )
    except Exception:  # noqa: BLE001 - derived overlay, never a reason to reject the edit
        logger.warning(
            "Could not queue 3D defect mapping for project %s", project_id, exc_info=True
        )
