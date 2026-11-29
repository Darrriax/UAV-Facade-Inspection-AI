"""``/projects`` CRUD and the processing lifecycle."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.api.deps import CurrentUser, ProjectServiceDep, PaginationDep
from app.schemas.common import Page
from app.schemas.project import ProjectCreate, ProjectRead, ProjectUpdate

router = APIRouter(prefix="/projects", tags=["projects"])


# --------------------------------------------------------------- project CRUD
@router.post(
    "",
    response_model=ProjectRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a project",
    description="Only users with the 'inspector' role may create projects.",
    responses={403: {"description": "Caller is not an Inspector"}},
)
def create_project(
    payload: ProjectCreate,
    current_user: CurrentUser,
    service: ProjectServiceDep,
) -> ProjectRead:
    return service.present(service.create(payload, current_user=current_user))


@router.get(
    "",
    response_model=Page[ProjectRead],
    summary="List visible projects",
    description=(
        "An Inspector's own projects; every project when the caller is an Admin. "
        "An Admin may narrow the listing to one account with ``owner_id`` - the "
        "Admin inspector screen uses it for the per-account project column. "
        "The parameter is ignored for Inspectors, who only ever see their own."
    ),
)
def list_projects(
    current_user: CurrentUser,
    service: ProjectServiceDep,
    pagination: PaginationDep,
    owner_id: Annotated[
        uuid.UUID | None,
        Query(description="Admin only: list just this account's projects."),
    ] = None,
) -> Page[ProjectRead]:
    projects, total = service.list(
        current_user=current_user,
        offset=pagination.offset,
        limit=pagination.limit,
        owner_id=owner_id,
    )
    # The service attaches the frame/defect rollup to the whole page with two
    # grouped queries, so the dashboard grid needs no per-card requests.
    return Page[ProjectRead](
        items=service.present_many(projects),
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get(
    "/{project_id}",
    response_model=ProjectRead,
    summary="Get a project",
    description=(
        "Inspectors may read their own projects; Admins may read any project "
        "(read-only - mutations stay Inspector-scoped)."
    ),
    responses={404: {"description": "Project not found or not visible to the caller"}},
)
def get_project(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    service: ProjectServiceDep,
) -> ProjectRead:
    return service.present(service.get_visible(project_id, current_user=current_user))


@router.patch(
    "/{project_id}",
    response_model=ProjectRead,
    summary="Update a project",
    responses={
        404: {"description": "Project not found or not owned by the caller"},
        422: {"description": "Invalid main_photo_s3_path"},
    },
)
def update_project(
    project_id: uuid.UUID,
    payload: ProjectUpdate,
    current_user: CurrentUser,
    service: ProjectServiceDep,
) -> ProjectRead:
    return service.present(service.update(project_id, payload, current_user=current_user))


@router.delete(
    "/{project_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a project",
    responses={404: {"description": "Project not found or not owned by the caller"}},
)
def delete_project(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    service: ProjectServiceDep,
) -> None:
    service.delete(project_id, current_user=current_user)


