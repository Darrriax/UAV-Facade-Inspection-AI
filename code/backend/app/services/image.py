"""Inspection-image business logic.

Shared by the upload endpoint and by the Celery task, which is the whole point
of keeping services framework-agnostic: the task reuses the exact same status
transitions the API exposes.
"""

from __future__ import annotations

import io
import logging
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.storage import (
    StorageBackend,
    image_object_key,
    preview_object_key,
    thumbnail_object_key,
)
from app.db.models import Defect, ImageStatus, InspectionImage, Project
from app.repositories.defect import DefectRepository
from app.repositories.image import InspectionImageRepository
from app.schemas.image import ReviewFrameRead
from app.services.inference import DetectedDefect
from app.services.mask_objects import group_object_indices

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class IncomingImage:
    """One validated file from a multipart request.

    Produced by the API layer (which owns transport-level limits such as size
    and content type) and consumed here, so the service never has to know about
    ``UploadFile``.
    """

    #: Sanitised original filename, kept for traceability.
    filename: str
    #: Validated extension, derived server-side - never trusted verbatim.
    suffix: str
    #: Content type we will declare to S3 (from our own whitelist).
    content_type: str
    size: int
    fileobj: BinaryIO


class ImageService:
    def __init__(self, session: Session, storage: StorageBackend) -> None:
        self.session = session
        self.storage = storage
        self.images = InspectionImageRepository(session)
        self.defects = DefectRepository(session)

    # ----------------------------------------------------------------- write
    def store_uploads(
        self,
        project: Project,
        uploads: Sequence[IncomingImage],
    ) -> tuple[list[InspectionImage], list[str]]:
        """Store a batch of frames and register them as ``pending``.

        Returns the rows created and the names of the files skipped as
        duplicates.

        All-or-nothing: the objects are written first and the database rows only
        afterwards, so a failure part-way through leaves no half-populated
        project. Objects already written are removed again on the way out.

        A file with the same name and size as a frame the project already holds
        (or as an earlier file of this same batch) is skipped, not stored again -
        unless that frame *failed*: re-uploading is how a failed frame is retried.
        That is what a retried chunk looks like: the browser aborts a chunk the
        server had already finished, keeps its files selected, and sends them a
        second time - which used to duplicate those frames.

        Note that a large batch is bounded by the request limits, not by this
        method; for truly unbounded bulk ingestion the client should upload
        straight to S3 with a presigned PUT and register the keys here.
        """
        seen = self.images.name_size_pairs(project.id, [upload.filename for upload in uploads])
        fresh: list[IncomingImage] = []
        skipped: list[str] = []
        for upload in uploads:
            identity = (upload.filename, upload.size)
            if identity in seen:
                skipped.append(upload.filename)
                continue
            seen.add(identity)
            fresh.append(upload)

        prepared: list[tuple[uuid.UUID, str, IncomingImage]] = []
        for upload in fresh:
            # Pre-generated so the object key and the primary key agree, which
            # makes an orphaned object easy to trace back to its row.
            image_id = uuid.uuid4()
            prepared.append(
                (image_id, image_object_key(project.id, image_id, upload.suffix), upload)
            )

        stored_keys: list[str] = []
        try:
            for image_id, key, upload in prepared:
                # Previews first: boto3's ``upload_fileobj`` closes the stream it
                # uploads, so resizing after it failed with "I/O operation on
                # closed file" and every frame lost its preview and thumbnail.
                try:
                    stored_keys.extend(
                        self._store_previews(project.id, image_id, upload.fileobj)
                    )
                except Exception:
                    # Derivatives are an optimisation; an upload must not fail
                    # because a resize did. The frame endpoint falls back to the
                    # original URL.
                    logger.warning(
                        "Could not create previews for image %s", image_id, exc_info=True
                    )
                upload.fileobj.seek(0)
                self.storage.upload_stream(upload.fileobj, key, upload.content_type)
                stored_keys.append(key)
        except Exception:
            self._rollback_objects(stored_keys)
            raise

        images = [
            self.images.create(
                {
                    "id": image_id,
                    "project_id": project.id,
                    "file_path": upload.filename,
                    "file_size": upload.size,
                    "s3_path": key,
                    "status": ImageStatus.PENDING,
                }
            )
            for image_id, key, upload in prepared
        ]
        self.session.commit()
        return images, skipped

    def delete(self, image: InspectionImage) -> None:
        """Remove a frame and its derivatives from storage, then the database."""
        if image.s3_path:
            self.storage.delete(image.s3_path)
        for key in (
            preview_object_key(image.project_id, image.id),
            thumbnail_object_key(image.project_id, image.id),
        ):
            try:
                self.storage.delete(key)
            except Exception:  # noqa: BLE001 - cleanup only
                logger.warning("Could not delete derivative %s", key, exc_info=True)
        self.images.delete(image)
        self.session.commit()

    # --------------------------------------------------------------- analysis
    def claim_pending(
        self,
        project_id: uuid.UUID,
        *,
        limit: int | None = None,
    ) -> list[InspectionImage]:
        """Reserve a project's pending frames for this worker and mark them processing.

        Commits immediately: the caller is about to spend minutes on CPU-bound
        inference, and holding a transaction (and its pooled connection) open for
        that long would starve the API.
        """
        images = list(self.images.get_pending_for_update(project_id, limit=limit))
        if not images:
            return []

        for image in images:
            image.status = ImageStatus.PROCESSING
        self.session.commit()
        logger.info("Claimed %d pending image(s) for project %s", len(images), project_id)
        return images

    def release_claimed(self, image_ids: Sequence[uuid.UUID]) -> int:
        """Undo a claim for frames a stopped run never reached.

        ``claim_pending`` flips every pending frame to ``processing`` up front, so
        a stop has to put the untouched ones back - otherwise they would sit in
        ``processing`` forever and the resumed run would find nothing to claim.

        Only rows that are still ``processing`` move, so a frame that finished
        (or failed) in the meantime keeps its result.
        """
        released = self.images.release_processing(list(image_ids))
        self.session.commit()
        return released

    def requeue_failed(self, project_id: uuid.UUID) -> int:
        """Send a project's failed frames back to the queue; returns how many.

        A failed frame holds no defects (detections and the ``completed`` status
        are written in one transaction), so analysing it again cannot duplicate
        masks, and the confirmed defects of every other frame are not touched.
        """
        requeued = self.images.requeue_failed(project_id)
        self.session.commit()
        if requeued:
            logger.info("Project %s: %d failed frame(s) queued again", project_id, requeued)
        return requeued

    def requeue_stale(self, project_id: uuid.UUID, *, older_than_seconds: int) -> int:
        """Reclaim the frames a run that died is still holding.

        Wrapper around the repository statement, kept here so the caller (the
        Celery task) never talks to a repository directly - the same shape as
        :meth:`release_claimed`. The count is returned so a caller can report
        that a previous run had to be cleaned up after, which is a different
        event from "the project was simply finished".
        """
        requeued = self.images.requeue_stale_processing(
            project_id, older_than_seconds=older_than_seconds
        )
        self.session.commit()
        return requeued

    def get_in_project(self, image_id: uuid.UUID, project_id: uuid.UUID) -> InspectionImage | None:
        return self.images.get_in_project(image_id, project_id)

    def download(self, image: InspectionImage, directory: Path) -> Path:
        """Fetch a frame from object storage into ``directory``.

        Named after the object key rather than the original filename, so two
        frames that happened to share a client-side name cannot collide on disk.
        """
        if not image.s3_path:
            raise ValueError(f"Image {image.id} has no stored object key")
        return self.storage.download_to(image.s3_path, directory / Path(image.s3_path).name)

    def store_defects(
        self,
        image: InspectionImage,
        detections: Sequence[DetectedDefect],
    ) -> list[Defect]:
        """Persist detections for one frame and mark it completed.

        The rows are grouped before they are written: at a low confidence
        threshold the model reports one crack as several overlapping fragments,
        and ``defects.object_index`` is what records which of them are the same
        damage (see :mod:`app.services.mask_objects`). Deciding it here, next to
        the inference that produced the masks, is what lets every screen count
        the same objects without any of them running geometry.

        One transaction per frame: if frame 70 of 100 explodes, the first 69
        detections survive rather than being rolled back with it.
        """
        rows = [detection.as_row(image.id) for detection in detections]
        for row, object_index in zip(
            rows,
            group_object_indices([(d.defect_class.value, d.rings) for d in detections]),
            strict=True,
        ):
            row["object_index"] = object_index

        defects = self.defects.bulk_create(rows)
        image.status = ImageStatus.COMPLETED
        self.session.commit()
        return defects

    def mark_completed(self, image: InspectionImage) -> None:
        """Mark a frame analysed while storing no detection at all.

        The one path that produces a `completed` frame with zero `Defect` rows,
        and it is deliberate rather than a gap: a project can be set up to skip
        defect detection entirely (`Project.detect_defects`), and its frames
        still have to reach a terminal status - otherwise the progress screen
        waits forever on frames nothing is going to look at, and the project
        never leaves `processing`.

        Nothing is written to ``defects``, so such a frame has no masks and
        counts as zero objects, which is exactly what the workspace has to show
        for it. Distinct from :meth:`store_defects` with an empty list only in
        intent - this one asserts that no detector ran.
        """
        image.status = ImageStatus.COMPLETED
        self.session.commit()

    def mark_failed(self, image: InspectionImage, reason: str) -> None:
        """Flag a frame as failed.

        Committed separately so a later failure cannot roll this back, and
        logged with the reason because ``InspectionImage`` has no error column.
        """
        image.status = ImageStatus.FAILED
        self.session.commit()
        logger.error("Image %s (%s) failed: %s", image.id, image.file_path, reason)

    # ------------------------------------------------------------------ read
    def stored_frames(self, project_id: uuid.UUID) -> Sequence[InspectionImage]:
        """Every frame of a project that can be downloaded, oldest first.

        A reconstruction reads this instead of a page of frames: NodeODM solves
        the camera network from the whole set, so handing it a page would not be
        a smaller model but a worse one. The order is upload order, which is the
        order the sortie was flown.
        """
        return self.images.get_many_stored_by_project(project_id)

    def list_by_project(
        self,
        project_id: uuid.UUID,
        *,
        offset: int,
        limit: int,
    ) -> tuple[Sequence[InspectionImage], int]:
        return (
            self.images.get_many_by_project(project_id, offset=offset, limit=limit),
            self.images.count_by_project(project_id),
        )

    def present_frames(self, images: Sequence[InspectionImage]) -> list[ReviewFrameRead]:
        """Attach freshly signed original, preview and thumbnail URLs to frames.

        The original is kept for fallback and for callers that need full
        resolution. The review workspace uses the two derivatives, so switching
        a frame downloads hundreds of kilobytes instead of a ~10 MB original.

        A signing failure is logged and that URL is left null rather than
        failing the whole page: one unreadable object must not blank out the
        reviewer.
        """
        readings: list[ReviewFrameRead] = []
        # One grouped query for the page, so the carousel can filter frames by
        # "has damage" / "has damage to review" without loading the detections.
        review_counts = self.defects.object_review_counts([image.id for image in images])
        for image in images:
            image_url: str | None = None
            thumbnail_url: str | None = None
            preview_url: str | None = None
            if image.s3_path:
                try:
                    image_url = self.storage.presigned_url(image.s3_path)
                    thumbnail_url = self.storage.presigned_url(
                        thumbnail_object_key(image.project_id, image.id)
                    )
                    preview_url = self.storage.presigned_url(
                        preview_object_key(image.project_id, image.id)
                    )
                except Exception:  # noqa: BLE001 - one frame, not the whole response
                    logger.error("Could not sign a URL for image %s", image.id, exc_info=True)
            readings.append(
                ReviewFrameRead.model_validate(image).model_copy(
                    update={
                        "image_url": image_url,
                        "thumbnail_url": thumbnail_url,
                        "preview_url": preview_url,
                        "image_url_expires_in": (
                            settings.S3_PRESIGNED_URL_TTL_SECONDS if image_url else 0
                        ),
                        "object_count": review_counts.get(image.id, (0, 0))[0],
                        "unverified_count": review_counts.get(image.id, (0, 0))[1],
                    }
                )
            )
        return readings

    def status_breakdown(self, project_id: uuid.UUID) -> dict[str, int]:
        return self.images.status_breakdown(project_id)

    def synthetic_count(self, project_id: uuid.UUID) -> int:
        """Frames whose defects were fabricated by the synthetic fallback."""
        return self.images.synthetic_counts_for_projects([project_id]).get(project_id, 0)

    def defect_breakdown(self, project_id: uuid.UUID) -> dict[str, int]:
        return self.defects.class_breakdown(project_id)

    # ---------------------------------------------------------------- private
    def generate_previews(
        self, image: InspectionImage, *, skip_existing: bool = False
    ) -> bool:
        """Create the derivatives for an existing frame from object storage.

        Used by the one-off backfill command for frames uploaded before the
        preview pipeline existed. New uploads go through ``_store_previews``
        directly, without a round trip through a temporary file.

        ``skip_existing`` makes an interrupted backfill resumable: an image is
        skipped only when both deterministic objects are already present.
        Returns whether any work was done.
        """
        if not image.s3_path:
            return False

        preview_key = preview_object_key(image.project_id, image.id)
        thumbnail_key = thumbnail_object_key(image.project_id, image.id)
        if skip_existing and self._previews_exist(preview_key, thumbnail_key):
            return False

        with tempfile.TemporaryDirectory(prefix=f"previews-{image.id}-") as directory:
            source = self.storage.download_to(
                image.s3_path, Path(directory) / "source"
            )
            with source.open("rb") as fileobj:
                self._store_previews(image.project_id, image.id, fileobj)
        return True

    def _previews_exist(self, preview_key: str, thumbnail_key: str) -> bool:
        """Check both derivatives without making them required on fake backends."""
        exists = getattr(self.storage, "object_exists", None)
        if exists is None:
            return False
        try:
            return bool(exists(preview_key) and exists(thumbnail_key))
        except Exception:  # noqa: BLE001 - a failed HEAD is just "not cached"
            return False

    def _store_previews(
        self,
        project_id: uuid.UUID,
        image_id: uuid.UUID,
        fileobj: BinaryIO,
    ) -> list[str]:
        """Write the canvas preview and carousel thumbnail; return their keys.

        Pillow is imported lazily so a deployment that has not rebuilt the API
        image can still ingest originals; the upload path logs the resize
        failure and the UI falls back to the original URL until it is rebuilt.
        """
        from PIL import Image, ImageOps

        fileobj.seek(0)
        keys: list[str] = []
        with Image.open(fileobj) as source:
            image = ImageOps.exif_transpose(source)
            if image.mode != "RGB":
                image = image.convert("RGB")
            for max_side, key, quality in (
                (
                    1920,
                    preview_object_key(project_id, image_id),
                    82,
                ),
                (
                    320,
                    thumbnail_object_key(project_id, image_id),
                    78,
                ),
            ):
                derivative = image.copy()
                derivative.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                buffer = io.BytesIO()
                derivative.save(
                    buffer,
                    format="JPEG",
                    quality=quality,
                    optimize=True,
                    progressive=True,
                )
                buffer.seek(0)
                self.storage.upload_stream(buffer, key, "image/jpeg")
                keys.append(key)
        return keys

    def _rollback_objects(self, keys: Sequence[str]) -> None:
        """Best-effort cleanup of objects written before a failure.

        Logged rather than raised: the caller is already handling the original
        error, and a leftover object is cheaper than hiding the real cause.
        """
        for key in keys:
            try:
                self.storage.delete(key)
            except Exception:  # noqa: BLE001 - cleanup must not mask the cause
                logger.error(
                    "Could not roll back stored object '%s' after a failed upload batch",
                    key,
                    exc_info=True,
                )
