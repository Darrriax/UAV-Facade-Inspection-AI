"""3D model reconstruction: the standalone rebuild task and its photogrammetry step.

``build_model3d_task`` reconstructs a project's model from the frames it already
holds. ``_build_model`` runs NodeODM and registers the mesh; the analysis pipeline
calls it as its final phase too, so it lives here rather than in
``image_processing`` (which imports it from this module).

Frames are read, never consumed: the rebuild changes no frame status and holds no
database transaction while NodeODM works.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from pathlib import Path

from celery.utils.log import get_task_logger
from sqlalchemy import select

from app.core.config import settings
from app.core.storage import get_image_storage, get_model_storage
from app.db.database import SessionLocal
from app.db.models import Project
from app.repositories.project import ProjectRepository
from app.services.defect import DefectService
from app.services.image import ImageService
from app.services.model3d import Model3DService
from app.services.model3d_build import Model3DBuild
from app.services.photogrammetry import PhotogrammetryService
from app.tasks.celery_app import BUILD_MODEL3D_TASK, celery_app

logger = get_task_logger(__name__)

#: How often the download phase asks whether a stop was requested.
#:
#: Downloading is I/O, not CPU: a checkpoint every N files bounds how long a stop
#: waits behind a large batch without turning the loop into a query per frame.
STOP_CHECK_INTERVAL = 25


# --------------------------------------------------- standalone reconstruction
# No redelivery after a killed process (`reject_on_worker_lost=False`): a
# redelivered build reruns the whole NodeODM reconstruction - tens of minutes -
# and, when the kill was the OOM killer, dies the same way again. The project's
# flag is closed out by the stale-heartbeat check instead
# (`MODEL3D_STALE_AFTER_SECONDS`), and the 3D page offers a new build.
@celery_app.task(bind=True, name=BUILD_MODEL3D_TASK, reject_on_worker_lost=False)
def build_model3d_task(self, project_id: str) -> dict[str, object]:
    """Celery entry point: run the build, and never leave its flag standing.

    Every *expected* outcome closes the build out itself (see
    :func:`_build_model3d`). This wrapper is for the unexpected one - a bug, a
    database hiccup, an out-of-memory error inside a library: without it the
    exception escaped with ``model3d_requested_at`` still set, and the 3D page
    reported "building" for a build that no longer existed. The error is
    recorded on the project and then re-raised, so Celery still logs the task
    as failed.
    """
    try:
        return _build_model3d(project_id)
    except Exception as exc:
        logger.exception("Project %s: the 3D reconstruction crashed", project_id)
        try:
            Model3DBuild(uuid.UUID(project_id), SessionLocal, get_image_storage()).finish(
                error=f"The 3D reconstruction stopped on an unexpected error: {exc}"
            )
        except ValueError:
            pass  # A malformed id never had a flag to clear.
        raise


def _build_model3d(project_id: str) -> dict[str, object]:
    """Reconstruct a project's 3D model from the frames it already holds.

    The 3D phase of ``process_images_task`` runs at the end of an analysis run,
    which means it only ever happens for frames that run *claimed*. A project
    whose reconstruction was interrupted - the worker was restarted, the machine
    went to sleep, or the first run skipped the step - has all its frames
    ``completed`` and therefore nothing to claim, so starting processing again
    returns "nothing to do" before it reaches NodeODM. This task is the way back
    from that state, and it is what the 3D page's "build the model" action
    queues.

    Frames are read, never consumed: no status changes, no claim, no transaction
    held while NodeODM works. The only write is the project's build flag, closed
    out at the end with either a model or the reason there is none.
    """
    logger.info("3D reconstruction requested for project %s", project_id)

    try:
        parsed_project_id = uuid.UUID(project_id)
    except ValueError:
        logger.error("build_model3d_task received a malformed project id: %r", project_id)
        return {"project_id": project_id, "status": "invalid_project_id"}

    # ---------------------------------------------------------------- phase 1
    with SessionLocal() as session:
        project = ProjectRepository(session).get(parsed_project_id)
        if project is None:
            logger.error("Project %s no longer exists; nothing to reconstruct", project_id)
            return {"project_id": project_id, "status": "project_not_found"}

        needs_3d_model = project.needs_3d_model
        # Detached to plain values before the heavy work, like the analysis task:
        # the session is closed while the frames are being downloaded.
        frames = [
            (image.id, image.s3_path)
            for image in ImageService(session, get_image_storage()).stored_frames(parsed_project_id)
        ]

    if not needs_3d_model:
        logger.info("Project %s does not request a 3D model; nothing to build", project_id)
        Model3DBuild(parsed_project_id, SessionLocal, get_image_storage()).finish(error=None)
        return {"project_id": project_id, "status": "not_requested", "images": 0}

    if len(frames) < settings.NODEODM_MIN_IMAGES:
        reason = (
            f"Only {len(frames)} frame(s) are stored, and a reconstruction needs at "
            f"least {settings.NODEODM_MIN_IMAGES}."
        )
        logger.info("Project %s: %s", project_id, reason)
        Model3DBuild(parsed_project_id, SessionLocal, get_image_storage()).finish(error=reason)
        return {"project_id": project_id, "status": "too_few_images", "images": len(frames)}

    if not settings.NODEODM_ENABLED:
        logger.info("NodeODM is disabled (NODEODM_ENABLED=false); not building a model")
        Model3DBuild(parsed_project_id, SessionLocal, get_image_storage()).finish(error=None)
        return {"project_id": project_id, "status": "disabled", "images": len(frames)}

    # ---------------------------------------------------------------- phase 2
    build = Model3DBuild(parsed_project_id, SessionLocal, get_image_storage())
    # Flagged in flight so the 3D page shows the stage, not "not built yet".
    build.begin()
    model_key: str | None = None
    build_error: str | None = None
    stopped = False
    failed_downloads = 0
    image_paths: list[Path] = []
    workdir = Path(tempfile.mkdtemp(prefix=f"facade-3d-{project_id}-"))
    logger.info(
        "Project %s: reconstructing from %d stored frame(s) in %s",
        project_id,
        len(frames),
        workdir,
    )
    try:
        for index, (_, s3_path) in enumerate(frames):
            if index % STOP_CHECK_INTERVAL == 0 and _stop_requested(parsed_project_id):
                stopped = True
                break
            # 1-5%: the frames coming back out of object storage. NodeODM has
            # nothing to report yet (it has not been handed a single file), so
            # this stretch of the bar exists only here - and for a few hundred
            # frames it is minutes of a user staring at the page.
            build(1 + int(4 * index / len(frames)))
            if not s3_path:
                continue
            try:
                image_paths.append(_download(s3_path, workdir))
            except Exception:  # noqa: BLE001 - one unreadable object must not sink the run
                logger.exception("Project %s: could not download %s", project_id, s3_path)
                failed_downloads += 1
        build(5)

        # Below the minimum there is nothing to hand to NodeODM: the same check
        # the API made before queueing this, applied to what actually came back
        # out of object storage.
        if not stopped and len(image_paths) >= settings.NODEODM_MIN_IMAGES:
            model_key, build_error = _build_model(
                parsed_project_id, image_paths, workdir, build
            )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if stopped or _stop_requested(parsed_project_id):
        logger.info("Project %s: the 3D reconstruction was stopped", project_id)
        build.finish(error=None)
        return {
            "project_id": project_id,
            "status": "stopped",
            "images": len(frames),
            "model_3d_key": None,
        }

    error: str | None = None
    if model_key is None:
        # Two different failures with two different next steps, so they get two
        # different messages: frames that could not be *read* are a storage
        # problem, while frames NodeODM could not *solve* are a dataset problem.
        if failed_downloads > 0 and len(image_paths) < settings.NODEODM_MIN_IMAGES:
            error = (
                "The frames could not be downloaded from storage, so there was nothing "
                "to reconstruct. Check `docker compose logs worker` and the storage "
                "service."
            )
        elif build_error is not None:
            # The real reason, as NodeODM or the reconstruction reported it (a
            # timeout, a refused task, a dataset ODM could not solve).
            error = f"The 3D reconstruction did not finish: {build_error}"
        else:
            error = (
                "The reconstruction produced no model. Check `docker compose logs "
                "worker` for the NodeODM stage that failed."
            )
        logger.warning(
            "Project %s: no model was produced (%d frame(s), %d unreadable)",
            project_id,
            len(frames),
            failed_downloads,
        )
    build.finish(error=error)

    return {
        "project_id": project_id,
        "status": "completed" if model_key else "failed",
        "images": len(frames),
        "downloaded": len(image_paths),
        "failed_downloads": failed_downloads,
        "model_3d_key": model_key,
    }


# ------------------------------------------------------------------ 3D model
def _build_model(
    project_id: uuid.UUID,
    image_paths: list[Path],
    workdir: Path,
    build: Model3DBuild | None = None,
) -> tuple[str | None, str | None]:
    """Run photogrammetry and register the mesh. Never raises.

    Returns ``(model_key, error)``: the key when a mesh was stored, otherwise the
    reason NodeODM gave for not producing one.

    ``should_stop`` is polled by the service while it waits on NodeODM, so a stop
    pressed during a reconstruction cancels the ODM task instead of holding the
    worker (and the machine) for the rest of an hour-long run.

    ``build`` is the lifecycle this call reports into, taken as an argument
    because the caller owns the phases around this one. The analysis pipeline's
    model reports through the frames it is processing, not through the 3D page's
    bar, so it passes nothing.
    """

    def on_odm_progress(odm_percent: int) -> None:
        # ODM's 0-100 squeezed into 6-95: the frames came out of storage before
        # this (1-5%), and the textured model still has to be fetched from
        # NodeODM and put into object storage afterwards (95-100%). Passing the
        # number through unchanged would print 100% minutes before there is
        # anything to render, which is the one thing a progress bar must not do.
        if build is not None:
            build(6 + int(89 * odm_percent / 100))

    service = PhotogrammetryService(get_model_storage())
    key = service.reconstruct(
        project_id,
        image_paths,
        workdir,
        should_stop=lambda: _stop_requested(project_id),
        on_progress=on_odm_progress,
    )
    if key is None:
        # Where the bar stopped is left alone: the closeout clears the percentage,
        # and the page shows the worker's reason instead of a stuck bar.
        logger.warning("Project %s: no 3D model was produced", project_id)
        return None, service.last_error

    with SessionLocal() as session:
        Model3DService(
            session,
            get_model_storage(),
            # Registration does not read a frame, but the service is
            # constructed as one object; the reader is what signs a frame URL
            # when the 3D page opens a patch's photo.
            DefectService(session, get_image_storage()),
        ).register(project_id, key)
    # The mesh exists, so the verified masks can be projected onto it - as a
    # task of its own, queued rather than run here. It used to run inline, and
    # on 2026-11-30 it ran out of memory right after a mesh was stored: the
    # kernel killed the whole build, so the project kept "building, 95%" for a
    # model that was already stored, and the build was redelivered to rerun
    # NodeODM from scratch. Queued, a mapping failure costs only the overlay,
    # and the model's success never depends on it.
    from app.tasks.mapping_queue import queue_defect_mapping

    queue_defect_mapping(project_id)
    if build is not None:
        # 100 means "in storage", which is exactly when this page's next poll
        # finds a model rather than a percentage.
        build(100)
    logger.info("Project %s: registered 3D model %s", project_id, key)
    return key, None


# ------------------------------------------------------------------- helpers
def _stop_requested(project_id: uuid.UUID) -> bool:
    """Has the user asked this project's analysis to stop?

    Read fresh on every check - caching it would defeat the purpose, since the
    change is made by another process while this one is mid-batch. A single
    primary-key lookup on a short-lived session, so a stop cannot leave a
    transaction open behind it either.
    """
    with SessionLocal() as session:
        stopped_at = session.execute(
            select(Project.processing_stopped_at).where(Project.id == project_id)
        ).scalar_one_or_none()
    return stopped_at is not None


def _download(s3_path: str, workdir: Path) -> Path:
    """Fetch one frame from object storage.

    Deliberately session-free: this is I/O against S3, and opening a database
    connection just to reach the storage helper would hold it for the whole
    transfer.
    """
    return get_image_storage().download_to(s3_path, workdir / Path(s3_path).name)
