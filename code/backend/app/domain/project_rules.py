"""Project business rules, free of the database, the web schemas and the ORM.

These are pure functions over plain numbers, so they can be tested without a
session, a request or a model. Services call them and keep the I/O.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.exceptions import ValidationError


@dataclass(frozen=True)
class FrameCounts:
    """Frame counters for one project, as plain numbers."""

    total: int
    pending: int
    processing: int
    completed: int


def derive_status_name(counts: FrameCounts, *, stopped: bool = False) -> str:
    """Collapse frame counters into the dashboard badge name.

    The rule is ordered, so the badge can never disagree with the counters:

    * no frames at all      -> ``draft``
    * stopped, work left    -> ``paused`` (a stop wins over whatever the worker
                               was doing; frames can briefly still read as
                               ``processing`` after the click)
    * anything in flight    -> ``processing``
    * frames not yet queued -> ``uploading``
    * nothing completed     -> ``failed`` (every attempted frame failed)
    * otherwise             -> ``completed``, even with some frames failed
    """
    if counts.total == 0:
        return "draft"
    if stopped and (counts.processing > 0 or counts.pending > 0):
        return "paused"
    if counts.processing > 0:
        return "processing"
    if counts.pending > 0:
        return "uploading"
    if counts.completed == 0:
        return "failed"
    return "completed"


def require_some_output(detect_defects: bool, needs_3d_model: bool) -> None:
    """Reject a project configuration that would produce nothing.

    Detection and the reconstruction are the pipeline's two outputs. With both
    off, a run would download every frame and throw the result away.
    """
    if not detect_defects and not needs_3d_model:
        raise ValidationError(
            "Enable defect detection, the 3D model, or both - with neither, "
            "processing this project would produce no result."
        )
