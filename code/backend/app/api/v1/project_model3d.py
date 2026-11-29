"""``/projects/{id}/model3d``: the active 3D model and its build trigger."""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, HTTPException, status

from app.api.deps import CurrentUser, Model3DServiceDep, ProjectServiceDep
from app.api.v1._project_common import OwnedProjectDep, VisibleProjectDep, _dispatch
from app.core.exceptions import NotFoundError
from app.schemas.defect import DefectRead
from app.schemas.model3d import DefectGroups3DRead, Model3DRead
from app.schemas.project import ProjectRead
from app.tasks.celery_app import BUILD_MODEL3D_TASK

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["projects"])


# -------------------------------------------------------------------- 3D model
@router.get(
    "/{project_id}/model3d",
    response_model=Model3DRead,
    summary="Get a project's active 3D model",
    description=(
        "Metadata for the newest reconstruction plus a short-lived signed URL "
        "for the `.glb` in object storage, so the browser can load the mesh "
        "without any storage credential.\n\n"
        "404 means *no model is available yet* - either the project never asked "
        "for one (`needs_3d_model` is false) or the reconstruction has not "
        "finished. The detail message says which; the workspace falls back to "
        "the 2D viewer either way.\n\n"
        "While a build is running the useful number is not here but on the "
        "project: `GET /projects/{id}` carries `model3d_progress`, the worker's "
        "last report of how far NodeODM has got, which is what the page draws "
        "its progress bar from."
    ),
    responses={
        404: {
            "description": (
                "Project not visible to the caller, no model produced yet, or "
                "3D reconstruction was not requested"
            )
        },
    },
)
def get_project_model3d(
    project: VisibleProjectDep,
    model3d_service: Model3DServiceDep,
) -> Model3DRead:
    model = model3d_service.latest_for_project(project.id)
    if model is None:
        # Four distinct reasons to have no model, and the detail says which: a
        # client that only reads this endpoint has no other way to tell "wait for
        # it" from "start one" from "this project never wanted one".
        if not project.needs_3d_model:
            raise NotFoundError("This project does not request a 3D reconstruction.")
        if project.model3d_requested_at is not None:
            raise NotFoundError("The 3D reconstruction is still running for this project.")
        if project.model3d_error:
            raise NotFoundError(project.model3d_error)
        raise NotFoundError(
            "No 3D model has been built for this project yet. Queue one with "
            "`POST /projects/{id}/model3d`."
        )
    return model3d_service.present(model)


@router.get(
    "/{project_id}/model3d/defects",
    response_model=DefectGroups3DRead,
    summary="Get the 3D patches of a project's verified defects",
    description=(
        "Every verified defect mask projected onto the active mesh, grouped by "
        "the physical damage it belongs to. One physical crack marked on six "
        "frames is one group with six source defects; its `vertices` and "
        "`faces` form a small triangle patch in the same local frame as the "
        "signed `.glb`.\n\n"
        "An empty `groups` list is not an error: the project may have no "
        "verified masks, or the source frames may lack the GPS/gimbal metadata "
        "needed to project them. `GET /projects/{id}/model3d` still returns the "
        "mesh.\n\n"
        "Like the mesh endpoint, this only reads; the worker rebuilds the "
        "mapping after a new model or a mask edit."
    ),
    responses={
        404: {"description": "Project not visible, or no 3D model exists yet"},
    },
)
def get_project_model3d_defects(
    project: VisibleProjectDep,
    model3d_service: Model3DServiceDep,
) -> DefectGroups3DRead:
    model = model3d_service.latest_for_project(project.id)
    if model is None:
        raise NotFoundError(
            "No 3D model has been built for this project yet, so its defect "
            "masks cannot be shown on the mesh."
        )
    return model3d_service.present_mapping(model)


@router.get(
    "/{project_id}/model3d/defects/{group_id}/best-photo",
    response_model=DefectRead,
    summary="Get the frame that shows one 3D defect best",
    description=(
        "The photo a click on a 3D mask opens: among the masks the group was "
        "built from, the one covering the largest share of its frame - the same "
        "damage seen closest, which is the copy a person can actually inspect.\n\n"
        "The response is an ordinary defect row, with its mask polygon in "
        "normalized image coordinates and a short-lived signed URL for the "
        "frame, so the 3D page draws it with the same overlay the 2D reviewer "
        "uses.\n\n"
        "404 means the patch is no longer on the project's active model (a "
        "rebuild replaced it) or its source frames were deleted."
    ),
    responses={
        404: {"description": "Project not visible, no 3D model, or the patch is gone"},
    },
)
def get_project_model3d_defect_photo(
    project: VisibleProjectDep,
    group_id: uuid.UUID,
    model3d_service: Model3DServiceDep,
) -> DefectRead:
    model = model3d_service.latest_for_project(project.id)
    if model is None:
        raise NotFoundError(
            "No 3D model has been built for this project yet, so its defect "
            "masks cannot be opened."
        )
    return model3d_service.best_source_photo(model, group_id)


@router.post(
    "/{project_id}/model3d",
    response_model=ProjectRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Build (or rebuild) a project's 3D model",
    description=(
        "Queues a NodeODM reconstruction of the project's stored frames. The "
        "caller must own the project, and the project must request a 3D model "
        "(`needs_3d_model`).\n\n"
        "This is the way back from a reconstruction that never finished: the "
        "main pipeline builds the model at the end of an analysis run, so once "
        "a project's frames are all `completed` there is nothing left to start "
        "- a worker restarted mid-reconstruction used to leave such a project "
        "permanently without its model. Frames are read, never modified: no "
        "status changes, and the defect results are untouched.\n\n"
        "A run takes tens of minutes, so the response is the project with "
        "`model3d_requested_at` set and `model3d_progress` null - poll "
        "`GET /projects/{id}/model3d` until it answers 200, and read "
        "`model3d_progress` off the project meanwhile to show how far it has "
        "got. Calling it again while a build is in flight is harmless and "
        "queues nothing."
    ),
    responses={
        404: {"description": "Project not found or not owned by the caller"},
        422: {
            "description": (
                "The project does not request a 3D model, or has fewer than "
                "NODEODM_MIN_IMAGES frames"
            )
        },
        503: {"description": "The Celery broker is unreachable; nothing was queued"},
    },
)
def build_project_model3d(
    _project: OwnedProjectDep,
    project_id: uuid.UUID,
    current_user: CurrentUser,
    project_service: ProjectServiceDep,
) -> ProjectRead:
    # `get`, not `get_visible`: queueing a reconstruction is a mutation of the
    # project's pipeline, and an Admin does not own inspection campaigns - the
    # same rule every other mutation here follows.
    project, queued = project_service.request_model3d(
        project_id, current_user=current_user
    )
    if not queued:
        # Already in flight. Adoption rather than conflict: the caller's intent
        # ("this project should have a model") is already being served, and a 409
        # would only make the client special-case a state it does not care about.
        return project_service.present(project)

    try:
        task_id = _dispatch(
            BUILD_MODEL3D_TASK,
            project_id,
            unavailable_detail=(
                "The analysis queue is not reachable, so the reconstruction was "
                "not queued. The frames are stored and unchanged - retry once "
                "the broker is back."
            ),
        )
    except HTTPException:
        # The flag was set before the dispatch so the task could not finish
        # before it existed; an unreachable broker therefore has to take it down
        # again, or the 3D page would report a build that is not running.
        project_service.finish_model3d(
            project_id,
            error="The reconstruction could not be queued: the analysis queue is unreachable.",
        )
        raise

    logger.info("Queued 3D reconstruction %s for project %s", task_id, project_id)
    return project_service.present(project)


