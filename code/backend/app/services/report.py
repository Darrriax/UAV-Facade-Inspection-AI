"""Inspection report business logic: the JSON document and the PDF from it.

The report is derived data - it reads the project, its active mesh and the
cross-frame defect groups the mapping worker produced, and writes nothing. Two
callers share it: the report page in the browser (JSON) and the PDF download
(the same payload printed). Building both from one method is what keeps the
document the inspector reviewed and the document they hand in identical.
"""

from __future__ import annotations

import logging
import re
import uuid
from base64 import b64encode
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from io import BytesIO

from sqlalchemy import select

from app.core.config import settings
from app.core.exceptions import NotFoundError
from app.core.storage import StorageBackend
from app.db.models import DefectClass, InspectionImage, Project
from app.schemas.report import ProjectReportRead
from app.services.mesh_view import defect_view_key
from app.services.model3d import Model3DService, ReportEntry
from app.services.project import ProjectService
from app.services.report_pdf import photo_data_uri, render_report_html

logger = logging.getLogger(__name__)

#: The two languages the report can be printed in. Kept explicit: the PDF is a
#: document somebody files, so its language is a property of the request rather
#: than something inferred from a header.
REPORT_LANGUAGES: tuple[str, ...] = ("uk", "en")
DEFAULT_REPORT_LANGUAGE = "uk"
#: Dates are printed in the reader's zone; this is the fallback.
DEFAULT_REPORT_TIME_ZONE = "Europe/Kyiv"

#: Enough of a JPEG to hold its EXIF block (DJI writes it first, ~40 KB).
EXIF_HEADER_BYTES = 128 * 1024
EXIF_IFD = 0x8769
DATETIME_ORIGINAL = 36867
DATETIME = 306


@dataclass(frozen=True)
class ReportDocument:
    """The printable document, ready for the renderer."""

    html: str
    filename: str


class ReportService:
    def __init__(
        self,
        storage: StorageBackend,
        model_storage: StorageBackend,
        project_service: ProjectService,
        model3d_service: Model3DService,
    ) -> None:
        # The images bucket: report photos are inspection frames, not meshes.
        self.storage = storage
        # The models bucket, only to sign the mesh URL the page shows under
        # "where on the building".
        self.model_storage = model_storage
        self.projects = project_service
        self.models = model3d_service

    # ------------------------------------------------------------------ read
    def build(self, project: Project) -> ProjectReportRead:
        """The report payload: one entry per physical defect on the active mesh.

        A project without a model gets an empty report (``model_3d_id`` null)
        rather than a 404: the report's content is "what was found where on the
        building", which needs the reconstruction, but the project itself exists
        and the page should say what it is waiting for instead of an error.
        """
        return self.compose(project)[0]

    def compose(self, project: Project) -> tuple[ProjectReportRead, list[ReportEntry]]:
        model = self.models.latest_for_project(project.id)
        owner = project.owner
        inspector_name = (
            " ".join(part for part in (owner.first_name, owner.last_name) if part) or None
            if owner is not None
            else None
        )
        if model is None:
            report = ProjectReportRead(
                project=self.projects.present(project),
                generated_at=datetime.now(UTC),
                inspector_name=inspector_name,
                uav_type=owner.uav_type if owner is not None else None,
                flight_date=self._flight_date(project),
            )
            return report, []

        entries = self.models.report_entries(model)
        defects = [entry.read for entry in entries]
        report = ProjectReportRead(
            project=self.projects.present(project),
            inspector_name=inspector_name,
            uav_type=owner.uav_type if owner is not None else None,
            flight_date=self._flight_date(project),
            model_3d_id=model.id,
            # The page draws the actual building with a point on each defect, so
            # it needs the mesh itself - signed here rather than fetched through
            # a second request.
            model_url=self.model_storage.presigned_url(model.s3_path),
            model_url_expires_in=settings.S3_PRESIGNED_URL_TTL_SECONDS,
            generated_at=datetime.now(UTC),
            defects=defects,
            total_defects=len(defects),
            crack_defects=sum(1 for item in defects if item.defect_class is DefectClass.CRACK),
            spalling_defects=sum(
                1 for item in defects if item.defect_class is DefectClass.SPALLING
            ),
        )
        return report, entries

    # ------------------------------------------------------------------- pdf
    def pdf_document(
        self,
        project: Project,
        *,
        lang: str = DEFAULT_REPORT_LANGUAGE,
        tz: str = DEFAULT_REPORT_TIME_ZONE,
        page_views: Mapping[uuid.UUID, str] | None = None,
    ) -> ReportDocument:
        """Assemble the self-contained HTML the renderer prints.

        Blocking on purpose (three object reads plus the project rollup): the
        route runs it in a worker thread and only the Chromium call is awaited,
        so one slow report does not stall the event loop for every other request.
        """
        report, entries = self.compose(project)
        if report.model_3d_id is None:
            raise NotFoundError(
                "This project has no 3D model yet, so there is no damage report to print."
            )
        # One read per photo: a page with forty defects would otherwise fetch the
        # same frame again for each damage found in it.
        raw_by_key: dict[str, bytes | None] = {}
        photos: dict[str, str] = {}
        for entry in entries:
            # The 1920 px copy is plenty for a 120 mm wide print and a tenth of
            # the original's size; the original stays the fallback.
            raw = self._read(entry.preview_key, raw_by_key) or self._read(
                entry.image_key, raw_by_key
            )
            if raw is None:
                continue
            photo = photo_data_uri(raw)
            if photo is not None:
                photos[str(entry.read.defect_id)] = photo

        # The still of the building per defect: the one the report page drew (the
        # textured mesh, from the side the damage faces), so the PDF shows the
        # same picture. Without one, the worker's still drawn at mapping time.
        views: dict[str, str] = {
            str(group_id): uri
            for group_id, uri in (page_views or {}).items()
            if any(entry.read.group_id == group_id for entry in entries)
        }
        for entry in entries:
            group_id = str(entry.read.group_id)
            if group_id in views:
                continue
            raw = self._read(
                defect_view_key(project.id, group_id), raw_by_key, self.model_storage
            )
            if raw is not None:
                views[group_id] = f"data:image/png;base64,{b64encode(raw).decode('ascii')}"

        cover_raw = self._read(project.main_photo_s3_path, raw_by_key)
        cover = photo_data_uri(cover_raw) if cover_raw else None
        html = render_report_html(
            report, photos=photos, views=views, cover=cover, lang=lang, tz=tz
        )
        return ReportDocument(html=html, filename=_filename(project, lang))

    def _flight_date(self, project: Project) -> date | None:
        """Day the sortie was flown, from one frame's EXIF; ``None`` if it says nothing.

        Only the header is fetched (a ranged read), and from a single frame: a
        sortie is one day, and the report should not download the flight to print
        a date. ``DateTimeOriginal`` is the camera's local clock with no zone, so
        only the day is kept.
        """
        key = self.projects.session.execute(
            select(InspectionImage.s3_path)
            .where(InspectionImage.project_id == project.id)
            .order_by(InspectionImage.file_path)
            .limit(1)
        ).scalar_one_or_none()
        if not key:
            return None
        try:
            from PIL import Image

            head = self.storage.read_head(key, EXIF_HEADER_BYTES)
            with Image.open(BytesIO(head)) as image:
                exif = image.getexif()
                stamp = exif.get_ifd(EXIF_IFD).get(DATETIME_ORIGINAL) or exif.get(DATETIME)
            return datetime.strptime(str(stamp).strip(), "%Y:%m:%d %H:%M:%S").date() if stamp else None
        except Exception:  # noqa: BLE001 - a missing date must not cost the report
            logger.warning("Could not read the flight date of project %s", project.id, exc_info=True)
            return None

    def _read(
        self,
        key: str | None,
        cache: dict[str, bytes | None],
        storage: StorageBackend | None = None,
    ) -> bytes | None:
        """Read one object, at most once per document.

        A frame that cannot be read is a missing photo in the report, never a
        failed report: the damage is still described, and one unreadable object
        must not cost the inspector their document.
        """
        if not key:
            return None
        if key in cache:
            return cache[key]
        try:
            raw: bytes | None = (storage or self.storage).read_bytes(key)
        except Exception:  # noqa: BLE001 - one photo, not the whole document
            logger.warning("Could not read %s for the report", key, exc_info=True)
            raw = None
        cache[key] = raw
        return raw


def _filename(project: Project, lang: str) -> str:
    """ASCII download name: a Cyrillic filename is mangled by plenty of clients."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", project.name).strip("-").lower()[:60]
    stem = "zvit" if lang == "uk" else "report"
    return f"{stem}-{slug}.pdf" if slug else "inspection-report.pdf"


__all__ = [
    "ReportService",
    "ReportDocument",
    "REPORT_LANGUAGES",
    "DEFAULT_REPORT_LANGUAGE",
    "DEFAULT_REPORT_TIME_ZONE",
]
