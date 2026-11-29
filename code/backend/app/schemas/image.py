"""Inspection-image request/response contracts."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, field_validator

from app.db.models import ImageStatus


class InspectionImageRead(BaseModel):
    """A stored UAV frame.

    ``s3_path`` is the object key rather than a URL: presigned URLs expire, so
    the client asks for a fresh one when it needs to display the bytes.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    file_path: str
    s3_path: str | None
    status: ImageStatus
    #: Gimbal pitch from the file's XMP; null without the tag.
    camera_pitch_deg: float | None = None
    #: ``"camera_pitch"`` when the detector skipped this frame (tilted camera);
    #: null when it was analysed.
    detection_skipped_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class ReviewFrameRead(BaseModel):
    """One frame as the review workspace reads it: metadata plus a signed URL.

    Deliberately separate from :class:`InspectionImageRead`, which stays
    URL-free because the progress screen polls it: signing a URL costs an HMAC
    per row, and a poll tick must not pay that for frames nobody is looking at.
    This endpoint is read once per review session instead.

    It exists so the carousel can hold **every** uploaded frame, including the
    ones with no detections at all: a reviewer has to be able to page through
    the whole sortie, and a photo the model found nothing on is a result too.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    file_path: str
    status: ImageStatus
    #: Short-lived GET URL for the original frame. ``None`` when the row has no
    #: object key, which the UI renders as "no preview" rather than a broken
    #: image.
    image_url: str | None = None
    #: Small derivative for the carousel; falls back to ``image_url`` client-side
    #: when a legacy frame has not been backfilled yet.
    thumbnail_url: str | None = None
    #: Medium derivative for the review canvas, so switching frames does not
    #: download and decode a multi-megabyte original. Also has a client-side
    #: fallback to ``image_url``.
    preview_url: str | None = None
    #: Lifetime of the signed URLs in seconds from the moment they were signed.
    image_url_expires_in: int = 0
    #: Defects (objects, not detection rows) on this frame.
    object_count: int = 0
    #: Of those, the ones not yet confirmed by a reviewer.
    unverified_count: int = 0
    #: Gimbal pitch from the file's XMP; null without the tag.
    camera_pitch_deg: float | None = None
    #: ``"camera_pitch"`` when the detector skipped this frame (tilted camera);
    #: null when it was analysed. Masks can still be drawn on it by hand.
    detection_skipped_reason: str | None = None
    #: Outline of the building facade the segmenter found, as a ring of
    #: normalised [0, 1] points. ``None`` when the frame was not segmented yet.
    #: An empty list means it was segmented and no facade was found.
    facade_polygon: list[list[dict[str, float]]] | None = None

    @field_validator("facade_polygon", mode="before")
    @classmethod
    def _wrap_legacy_ring(cls, value: object) -> object:
        # Frames stored before holes were kept hold one flat ring of points.
        if isinstance(value, list) and value and isinstance(value[0], dict):
            return [value]
        return value


class BulkImageUploadResponse(BaseModel):
    """Result of storing one upload chunk.

    Storage and analysis are separate steps: a full sortie arrives as many
    chunked requests, and starting analysis per chunk would queue work for
    frames the following chunks have not delivered yet. So this response says
    what *this* request stored - the client accumulates the total - and nothing
    about tasks. The frames stay ``pending`` until the client calls
    ``POST /projects/{id}/start-processing``.

    ``uploaded`` counts the chunk; ``images`` are the rows it created.
    ``skipped_duplicates`` counts files not stored because the project already
    holds a frame with the same name and size (a retried chunk).
    """

    uploaded: int
    skipped_duplicates: int = 0
    images: list[InspectionImageRead]


class RetryFailedResponse(BaseModel):
    """Outcome of re-queueing a project's failed frames.

    ``retried_images`` is how many ``failed`` frames went back to ``pending``;
    ``task_id`` is null when there was nothing to analyse (no failed and no
    pending frames), which is an answer, not an error.
    """

    task_id: str | None
    retried_images: int


class ProcessingStartResponse(BaseModel):
    """Acknowledgement that a project's pending frames were queued for analysis.

    ``task_id`` is the Celery task id - useful for correlating a run with the
    worker's logs. ``pending_images`` is how many frames the worker will find
    (0 when an earlier run already claimed them, which makes a repeated call a
    no-op rather than an error).
    """

    task_id: str
    pending_images: int


class ImageStatsRead(BaseModel):
    """Status breakdown of one project's frames, for the progress screen.

    A dedicated aggregate rather than a page of rows: the wizard polls this
    every few seconds, and adding up thousands of frames client-side would mean
    paging the whole collection on every tick. Every status is present even at
    zero, so the UI can render a stable set of counters.
    """

    total: int
    pending: int
    processing: int
    completed: int
    failed: int
    #: Frames whose defects were fabricated by the synthetic fallback (no model
    #: weights). Anything above zero makes the progress screen show a red "demo
    #: mode" banner. Not a status: such a frame is also counted as completed.
    synthetic: int = 0
