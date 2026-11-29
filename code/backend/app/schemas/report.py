"""Report response contracts.

The inspection report is a *document* view of what the 3D mapping produced: one
entry per physical defect, the photo that shows it best, the type, the note an
inspector left, and where on the building it sits. The same payload backs the
report page in the browser and the HTML the PDF is printed from, so the two
cannot disagree about what the report says.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.models import DefectClass
from app.schemas.project import ProjectRead

#: A still is about 100 KB as JPEG; 3 MB leaves room for a PNG without letting a
#: request carry arbitrary payloads into the document.
MAX_VIEW_URI_CHARS = 3_000_000
VIEW_URI_PATTERN = re.compile(r"^data:image/(jpeg|png);base64,[A-Za-z0-9+/]+={0,2}$")


class ReportDefectRead(BaseModel):
    """One physical defect as the report shows it.

    ``defect_id`` is the row behind the photo - the one a comment is written to.
    It is deliberately not the group id: a comment belongs to a defect the review
    screens already know how to edit, and routing it through the group would mean
    a second write path for the same column.
    """

    defect_id: uuid.UUID
    group_id: uuid.UUID
    defect_class: DefectClass
    #: The note about this physical defect: every distinct note its photos
    #: carry, one per line; null while none was written.
    comment: str | None = None
    #: Every mask of this physical defect, which a comment edit writes to.
    source_defect_ids: list[uuid.UUID] = Field(default_factory=list)
    #: True when every source mask of this defect was drawn by the inspector:
    #: such a mask has no model prediction, so there is no confidence to print.
    hand_drawn: bool = False
    #: Highest model confidence among the source masks the model found; null when
    #: all of them were drawn by hand. Hand-drawn masks (stored as 1.0) are left
    #: out, so a group of both kinds shows what the model itself was sure of.
    confidence_score: float | None = None
    #: How many frames this physical defect was found on.
    source_count: int
    image_file_path: str = ""
    #: Signed URL of the frame; null when the row has no stored object key.
    image_url: str | None = None
    #: Signed URL of the frame's 1920 px copy, which is what the page shows - the
    #: original is several megabytes per card. Null when no copy was made.
    preview_url: str | None = None
    mask_polygon: list[list[dict[str, float]]] | None = None
    #: Centre of the patch in the same local frame as the project's ``.glb``.
    center_x: float
    center_y: float
    center_z: float
    #: Unit normal of the patch (area-weighted over its faces), in the same frame:
    #: the side the damage faces, so the still of the building looks at it.
    #: Null for a patch with no usable faces.
    normal: list[float] | None = None


class ReportPdfRequest(BaseModel):
    """What the PDF download sends.

    ``views`` are the stills of the building the report page has drawn (one per
    defect group, as JPEG or PNG data URIs): the page renders the textured mesh
    from the damage's side, and sending those pictures is what makes the PDF show
    the same view. A group without one falls back to the worker's still.
    """

    model_config = ConfigDict(extra="forbid")

    lang: Literal["uk", "en"] = "uk"
    #: IANA time zone of the reader's browser ("Europe/Kyiv"); dates are printed
    #: in it. Validated against the zone database.
    tz: str = Field(default="Europe/Kyiv", max_length=64)
    views: dict[uuid.UUID, str] = Field(default_factory=dict, max_length=500)

    @field_validator("tz")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"tz must be an IANA time zone such as 'Europe/Kyiv', got {value!r}") from exc
        return value

    @field_validator("views")
    @classmethod
    def _images_only(cls, value: dict[uuid.UUID, str]) -> dict[uuid.UUID, str]:
        for uri in value.values():
            if len(uri) > MAX_VIEW_URI_CHARS or not VIEW_URI_PATTERN.match(uri):
                raise ValueError(
                    "views must be base64 JPEG or PNG data URIs of at most "
                    f"{MAX_VIEW_URI_CHARS} characters"
                )
        return value


class ProjectReportRead(BaseModel):
    """Everything the report page and the PDF need, in one answer.

    One request rather than a call per defect: a building can hold dozens of
    damages, and the report is a single document - fetching its photos one entry
    at a time would make opening it O(n) requests.
    """

    project: ProjectRead
    #: Null while the project has no 3D model: the report is then empty and the
    #: page says it will appear once the model is built.
    model_3d_id: uuid.UUID | None = None
    #: Signed URL of the reconstruction, so the report page can show the building
    #: with a point on each defect. The PDF cannot run WebGL: it prints a still of
    #: the same mesh, drawn by the worker and stored per group.
    model_url: str = ""
    model_url_expires_in: int = 0
    generated_at: datetime
    #: Who did the inspection: the project owner's name, or null when the
    #: profile has none.
    inspector_name: str | None = None
    #: The drone, from the owner's profile; null when not filled in.
    uav_type: str | None = None
    #: Day of the flight, read from a frame's EXIF; null when no frame says.
    flight_date: date | None = None
    defects: list[ReportDefectRead] = Field(default_factory=list)
    #: Totals over ``defects``, counted by class.
    total_defects: int = 0
    crack_defects: int = 0
    spalling_defects: int = 0
