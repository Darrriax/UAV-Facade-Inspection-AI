"""``/projects/{id}/report``: the inspection document and its PDF.

The report is the project's *hand-over* view: one row per physical defect, the
frame that shows it best, its type, the note an inspector left and where on the
building it sits. Everything it needs already exists - the report groups come
from the same 3D mapping the reconstruction page draws - so these endpoints read
and print, and never write.
"""

from __future__ import annotations

from functools import partial
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from app.api.deps import ReportServiceDep
from app.api.v1._project_common import VisibleProjectDep
from app.schemas.report import ProjectReportRead, ReportPdfRequest
from app.services.report_pdf import html_to_pdf

router = APIRouter(prefix="/projects", tags=["projects"])

@router.get(
    "/{project_id}/report",
    response_model=ProjectReportRead,
    summary="Get a project's inspection report",
    description=(
        "The report page's payload: the project, its totals, and one entry per "
        "physical defect on the active 3D model. Each entry carries the frame "
        "that shows the damage best - the same photo a click on the 3D mask "
        "opens, chosen because its mask covers the largest share of the picture "
        "- with a signed URL, the mask polygon, the patch's centre in the "
        "model's local frame and the inspector's comment.\n\n"
        "`defect_id` is the row a comment is written to, through "
        "`PATCH /projects/{id}/defects/{defect_id}`; the review screens and the "
        "report therefore edit one value, not two copies of it.\n\n"
        "A project with no 3D model yet answers with `model_3d_id` null and no "
        "defects - the page then says the report will appear once the model is "
        "built. An empty `defects` list is also a normal answer for a model whose "
        "mapping produced no groups."
    ),
    responses={
        404: {"description": "Project not visible to the caller"},
    },
)
def get_project_report(
    project: VisibleProjectDep,
    report_service: ReportServiceDep,
) -> ProjectReportRead:
    return report_service.build(project)


@router.post(
    "/{project_id}/report.pdf",
    summary="Download a project's inspection report as PDF",
    description=(
        "Prints the same document the report page shows: project details, the "
        "totals, and every defect with its type, its photo (mask drawn over it), "
        "its position on the building and its comment.\n\n"
        "The PDF is rendered by headless Chromium through Playwright (`GET "
        "/report` requires no browser at all). Photos are embedded in the "
        "document, so the file is self-contained and opens without a link to "
        "object storage ever expiring.\n\n"
        "A POST because the body carries the stills of the building the report "
        "page drew (`views`, one JPEG/PNG data URI per defect group): the PDF "
        "prints those, so it shows the same textured view from the side the "
        "damage faces. A group without one gets the worker's still. `lang` "
        "selects the language, `tz` (an IANA zone) the zone dates are printed in."
    ),
    response_class=Response,
    responses={
        200: {"content": {"application/pdf": {}}, "description": "The report PDF"},
        404: {"description": "Project not visible to the caller, or no 3D model exists"},
        422: {"description": "Unknown time zone, or a view that is not a JPEG/PNG data URI"},
        503: {"description": "The PDF renderer (headless Chromium) is unavailable"},
    },
)
async def download_project_report(
    project: VisibleProjectDep,
    report_service: ReportServiceDep,
    request: ReportPdfRequest,
) -> Response:
    # Building the document reads several objects (and the project rollup), so it
    # runs off the event loop; only Chromium itself is awaited.
    document = await run_in_threadpool(
        partial(
            report_service.pdf_document,
            project,
            lang=request.lang,
            tz=request.tz,
            page_views=request.views,
        )
    )
    pdf = await html_to_pdf(document.html, title=project.name)

    # ASCII name for the many clients that mangle non-ASCII ones, plus the
    # RFC 5987 form so a browser can still save the project's own name.
    disposition = (
        f'attachment; filename="{document.filename}"; '
        f"filename*=UTF-8''{quote(document.filename)}"
    )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": disposition},
    )
