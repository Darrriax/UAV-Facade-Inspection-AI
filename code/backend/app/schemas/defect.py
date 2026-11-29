"""Defect request/response contracts.

A defect is never read on its own: reviewing one means looking at the frame it
was found on, so the response carries the frame's metadata **and** a fresh
presigned URL for its bytes alongside the polygon. Fetching that separately
would mean one extra request per card on the workspace screen.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.db.models import DefectClass

#: A mask is a handful of polygons; these caps are abuse guards, not product
#: limits. They bound the JSONB payload a single request can write.
MAX_MASK_RINGS = 50
MAX_RING_VERTICES = 2_000

#: Longest note an inspector may leave about one piece of damage. A comment is a
#: few sentences, not a document; the bound keeps a report page and the PDF it
#: prints from being flooded by a pasted log.
MAX_COMMENT_LENGTH = 2_000


class DefectRead(BaseModel):
    """One detected instance, plus everything the review card needs.

    ``mask_polygon`` is in normalized [0, 1] image coordinates, which is what
    lets the client draw it over the frame at any display size without knowing
    the model's input resolution. It is a **list of rings** - one per connected
    part of the mask - because a detection whose mask covers two separate
    patches must not be drawn as one ring, which would close the gap between
    them with an edge that is not in the mask. Rows written before that
    distinction existed hold a single ring and are wrapped on the way out, so a
    stored result keeps rendering instead of failing validation.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    image_id: uuid.UUID
    defect_class: DefectClass
    #: What the model originally predicted; differs from `defect_class` once an
    #: inspector re-classified the damage. Null for hand-drawn masks.
    predicted_class: DefectClass | None = None
    confidence_score: float
    mask_polygon: list[list[dict[str, float]]] | None
    is_verified: bool
    #: Which object on this frame the detection belongs to: rows sharing it are
    #: one piece of damage. Assigned when the frame's detections were written
    #: (``app.services.mask_objects``), so the client groups the review list by
    #: this field instead of re-deriving the geometry, and a count of distinct
    #: values is the count of defects on the frame.
    object_index: int = 0
    #: The inspector's note about this damage, or null while nobody has written
    #: one. Shared by every detection row of the same object, so it reads the
    #: same on the 2D reviewer, the 3D page and in the report.
    comment: str | None = None
    #: How many photos the physical defect this mask belongs to is on, on the
    #: project's current 3D model; null when the mask is not on the model. The 2D
    #: reviewer says the note is shared when this is above one.
    group_photo_count: int | None = None
    #: Every mask of the same physical defect (the 3D group), set only where a
    #: caller edits the defect's note as a whole - the 3D page's best photo. Null
    #: elsewhere.
    group_defect_ids: list[uuid.UUID] | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("mask_polygon", mode="before")
    @classmethod
    def _as_ring_list(cls, value: object) -> object:
        """Accept the legacy single-ring shape: ``[point, ...]`` -> ``[[...]]``."""
        if not isinstance(value, (list, tuple)) or not value:
            return value
        first = value[0]
        if isinstance(first, dict):
            return [list(value)]
        return value

    # --- the frame this defect was found on ------------------------------
    #: Original client filename, shown as the card's caption.
    image_file_path: str = ""
    #: Short-lived GET URL for the frame. ``None`` when the row has no object
    #: key, which the UI renders as "no preview" rather than a broken image.
    image_url: str | None = None
    #: Lifetime of ``image_url`` in seconds, so a long-open screen knows when to
    #: ask again instead of showing a stale URL.
    image_url_expires_in: int = 0
    #: Signed URL of the frame's 1920 px review preview, where the endpoint
    #: provides it (the 3D page's best photo): about 0.7 MB instead of the
    #: ~11 MB original, which stays in ``image_url`` for full-screen viewing.
    preview_url: str | None = None


class DefectUpdate(BaseModel):
    """Payload of the review edit: the fields a reviewer may change.

    All are optional, but an edit that changes nothing is rejected rather than
    silently accepted as a no-op - a request that means to change something and
    does not is a client bug, and a 422 says so.

    ``mask_polygon`` is what the eraser sends: the geometry that is left after
    the inspector rubbed part of a mask out. It has to be *replaced* rather than
    patched in place for the same reason a mask is a list of rings at all - half
    of a polygon is not a polygon.

    ``comment`` is the inspector's note. Sending it explicitly as ``null`` (or as
    an empty string) clears it, which is why the "did the caller send this?" test
    looks at the payload's field set rather than at ``None``.
    """

    model_config = ConfigDict(extra="forbid")

    is_verified: bool | None = Field(
        default=None,
        description="True once a human has confirmed the detection.",
    )
    #: The corrected class. Like the comment it describes the damage, so it is
    #: written to every detection of the same object; `predicted_class` keeps
    #: the model's original answer.
    defect_class: DefectClass | None = Field(
        default=None,
        description="Re-classify the damage (crack <-> spalling) for the whole object.",
    )
    #: Free-form note about this damage; `null` or `""` clears it.
    comment: str | None = Field(
        default=None,
        max_length=MAX_COMMENT_LENGTH,
        description=(
            "Inspector's note about this damage. Stored on every detection of "
            "the same object, so the 2D reviewer, the 3D page and the report "
            "show one comment per piece of damage."
        ),
    )
    #: The remaining rings after an erase; at least one, because an empty mask
    #: means the detection should be deleted, not stored as nothing.
    mask_polygon: list[list[MaskPoint]] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_MASK_RINGS,
    )

    @field_validator("comment")
    @classmethod
    def _comment_is_note(cls, value: str | None) -> str | None:
        """Trim the note, and treat whitespace-only as "no comment".

        Clearing a comment is a real action, so an empty string is normalised to
        ``None`` rather than stored as a blank row the UI would have to special-
        case.
        """
        if value is None:
            return None
        trimmed = value.strip()
        if len(trimmed) > MAX_COMMENT_LENGTH:
            raise ValueError(
                f"A comment may be at most {MAX_COMMENT_LENGTH} characters long."
            )
        return trimmed or None

    @model_validator(mode="after")
    def _changes_something(self) -> DefectUpdate:
        # `model_fields_set` rather than a None test: `comment: null` is how a
        # client clears a note, and that is a change.
        if not self.model_fields_set & {"is_verified", "mask_polygon", "comment", "defect_class"}:
            raise ValueError(
                "Send is_verified, mask_polygon, comment, defect_class, or a combination."
            )
        return self

    @field_validator("mask_polygon")
    @classmethod
    def _rings_are_polygons(
        cls, value: list[list[MaskPoint]] | None
    ) -> list[list[MaskPoint]] | None:
        if value is None:
            return None
        for ring in value:
            if len(ring) < 3:
                raise ValueError("Every mask ring needs at least 3 points.")
            if len(ring) > MAX_RING_VERTICES:
                raise ValueError(
                    f"A mask ring may hold at most {MAX_RING_VERTICES} points."
                )
        return value


class MaskPoint(BaseModel):
    """One vertex of a hand-drawn mask, in normalized [0, 1] frame coordinates.

    Normalized rather than pixel coordinates for the same reason the model's
    masks are: the client draws over the photo at whatever size it is displayed.
    """

    model_config = ConfigDict(extra="forbid")

    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)


class DefectCreate(BaseModel):
    """A mask drawn by a human over one frame.

    The client sends the geometry and the class - nothing else. ``confidence_score``
    is fixed server-side at ``1.0`` (a human drew this, so there is no model
    probability to report) and ``is_verified`` is recorded as ``true``: unlike a
    detection that awaits review, a hand-drawn mask *is* the review.
    """

    model_config = ConfigDict(extra="forbid")

    defect_class: DefectClass
    #: One closed ring per drawn polygon; three vertices are the minimum that
    #: encloses an area, so a degenerate two-point "ring" is rejected here
    #: rather than stored as a mask nothing can render.
    mask_polygon: list[list[MaskPoint]] = Field(min_length=1, max_length=MAX_MASK_RINGS)

    @field_validator("mask_polygon")
    @classmethod
    def _rings_are_polygons(
        cls, value: list[list[MaskPoint]]
    ) -> list[list[MaskPoint]]:
        for ring in value:
            if len(ring) < 3:
                raise ValueError("Every mask ring needs at least 3 points.")
            if len(ring) > MAX_RING_VERTICES:
                raise ValueError(
                    f"A mask ring may hold at most {MAX_RING_VERTICES} points."
                )
        return value


# ------------------------------------------------------------------- batches
class DefectBatchUpdate(DefectUpdate):
    """``update`` operation of a batch: one row, the same fields as PATCH."""

    op: Literal["update"]
    id: uuid.UUID


class DefectBatchDelete(BaseModel):
    """``delete`` operation of a batch: remove one row."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["delete"]
    id: uuid.UUID


class DefectBatchRestore(BaseModel):
    """``restore`` operation: put back a row that an undone delete removed.

    Unlike a drawn mask this carries everything the row had - the model's
    confidence and predicted class, the review flag, the note - because undo has
    to bring back the *same* finding, not a new hand-drawn one. Rows restored in
    one batch that shared an ``object_index`` stay one object; the index is
    re-assigned if a new object took it in the meantime.
    """

    model_config = ConfigDict(extra="forbid")

    op: Literal["restore"]
    image_id: uuid.UUID
    defect_class: DefectClass
    predicted_class: DefectClass | None = None
    confidence_score: float = Field(ge=0.0, le=1.0)
    mask_polygon: list[list[MaskPoint]] = Field(min_length=1, max_length=MAX_MASK_RINGS)
    raw_mask_polygon: list[list[MaskPoint]] | None = None
    is_verified: bool
    object_index: int = Field(ge=0)
    comment: str | None = Field(default=None, max_length=MAX_COMMENT_LENGTH)
    #: True when the row goes back into an object that still exists on the frame
    #: (undoing an erase, which deleted some of an object's fragments and kept
    #: one): it then takes `object_index` as-is. False for undoing a whole-object
    #: delete, where the index is reassigned if a new object took it meanwhile.
    join_object: bool = False


class DefectBatchCreate(DefectCreate):
    """``create`` operation: a hand-drawn mask, exactly as POST would store it."""

    op: Literal["create"]
    image_id: uuid.UUID


DefectBatchOperation = Annotated[
    DefectBatchUpdate | DefectBatchDelete | DefectBatchRestore | DefectBatchCreate,
    Field(discriminator="op"),
]


class DefectBatchRequest(BaseModel):
    """Several edits that make up **one** user action, applied atomically.

    Why it exists: one object on screen is often several detection rows (the
    model reports a crack in fragments), so confirming, deleting or erasing it
    used to be one request per row - and every request queued its own 3D
    re-mapping. A batch is one transaction and at most one re-mapping, and it is
    what lets undo/redo treat an action as a unit.
    """

    model_config = ConfigDict(extra="forbid")

    operations: list[DefectBatchOperation] = Field(min_length=1, max_length=500)


class DefectBatchResponse(BaseModel):
    """The rows a batch updated or created, and the ids it deleted."""

    defects: list[DefectRead]
    deleted: list[uuid.UUID]
