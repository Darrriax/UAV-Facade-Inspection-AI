"""Image-analysis pipeline: YOLOv9-c segmentation, then optional photogrammetry.

Transaction shape
-----------------
The task holds **no database transaction while it does work**. A reconstruction
can run for tens of minutes, and keeping a transaction (and its pooled
connection) open across that would starve the API. Instead the run is split into
short phases, each with its own session:

1. claim      - lock the pending frames, flip them to ``processing``, commit
2. download   - object storage only, no session
3. inference  - CPU/GPU only, no session
4. persist    - one small transaction *per frame*, so frame 70 failing cannot
                roll back the 69 that succeeded
5. 3D model   - not run here: once the analysis is done, ``build_model3d_task``
                is queued and runs as its own task, after this one has finished

Ordering on the failure side is deliberate too: analysis results are the
thesis's primary output, so the optional 3D step is queued only after the
detections are safely committed, and its failure never marks the frames failed.

Rebuilding the 3D model
-----------------------
A *second* task, ``build_model3d_task`` (in ``app.tasks.model3d_build_task``),
reconstructs a model from frames the project already holds. It exists because the 3D phase below
is reachable only from a run that claimed frames: an interrupted reconstruction
leaves every frame ``completed``, so the analysis task returns before it ever
reaches NodeODM and the project could never get its model. The rebuild task
claims nothing and changes no frame status - it downloads, reconstructs, and
reports the outcome on the project's own build flag, along with how far the run
has got while it works (that task feeds the 3D page's progress bar; the analysis
pipeline has no such bar to feed).

Detection off
-------------
A project can be set up to skip detection altogether (``projects.detect_defects``),
which is what a project that exists only for its 3D reconstruction does. The run
then never constructs the detector - no weights are loaded and no mask is ever
produced - and every claimed frame is marked ``completed`` on its own, because the
progress screen and the project badge read frame *statuses*: a frame nothing was
going to look at has to read as done, not as awaiting work. The frames are still
downloaded, the reconstruction being built from those same files, and the 3D step
then runs exactly as it does with detection on.

Inference chunks
----------------
Detection runs in a child process per chunk of ``INFERENCE_CHUNK_SIZE`` frames,
not per frame. The child loads and fuses the checkpoint once; frames inside the
chunk are still detected independently, and a per-frame failure comes back as a
result instead of sinking the chunk. The stop flag is checked at chunk
boundaries, so a frame already in flight finishes and the next chunk is never
started.

Stopping
--------
``projects.processing_stopped_at`` is the stop signal, and this module is the
only thing that reads it as one. It is checked *cooperatively* - before the
claim, between downloads, before every chunk, before the 3D step and on every
NodeODM status poll - because the alternative (revoking or killing the task)
would discard a frame mid-inference and leave the batch half-stateful. On a stop,
the frames the run never reached go back to ``pending``, which is what makes
``POST /projects/{id}/start-processing`` a true resume: it clears the flag and
queues a task that claims exactly those frames.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path

from celery.utils.log import get_task_logger

from app.core.config import settings
from app.core.storage import get_image_storage
from app.db.database import SessionLocal
from app.db.models import InspectionImage
from app.repositories.project import ProjectRepository
from app.services.camera_pitch import (
    SKIPPED_BY_PITCH,
    outside_facade_tolerance,
    read_gimbal_pitch,
)
from app.services.image import ImageService as _ImageService
from app.services.inference import (
    DetectedDefect,
    FrameInferenceResult,
    detect_many_in_subprocess,
)
from app.tasks.celery_app import BUILD_MODEL3D_TASK, PROCESS_IMAGES_TASK, celery_app
from app.tasks.model3d_build_task import _download, _stop_requested

logger = get_task_logger(__name__)


def _image_service(session) -> _ImageService:
    """Build the image service with its storage; the one place this module wires it."""
    return _ImageService(session, get_image_storage())


#: How often the download phase asks whether a stop was requested.
#:
#: Downloading is I/O, not CPU: a checkpoint every N files bounds how long a stop
#: waits behind a large batch without turning the loop into a query per frame.
STOP_CHECK_INTERVAL = 25

#: Frames per inference child. One child loads and fuses the checkpoint once, so
#: grouping frames amortises interpreter/model startup; keeping the group small
#: bounds the YOLO mask memory the child holds until it exits.
INFERENCE_CHUNK_SIZE = 4


@celery_app.task(bind=True, name=PROCESS_IMAGES_TASK)
def process_images_task(
    self, project_id: str, build_model3d: bool = True
) -> dict[str, object]:
    """Analyse every pending frame of a project and optionally build a 3D model.

    ``project_id`` travels as a string on purpose: Celery's JSON serializer
    cannot encode ``uuid.UUID``, so passing one would fail at publish time
    rather than in the worker.

    ``build_model3d=False`` is the retry of failed frames
    (``POST /projects/{id}/retry-failed``): it re-analyses a handful of frames of
    a project that usually has its model already, and the build would rebuild
    that whole model - hours of NodeODM - from the same frames it was made of.
    The frames were already handed to NodeODM when they failed detection (a
    reconstruction reads every stored frame), so skipping it loses nothing.
    """
    logger.info("Processing started for project %s", project_id)

    try:
        parsed_project_id = uuid.UUID(project_id)
    except ValueError:
        # Not retryable: a malformed id will never become valid.
        logger.error("process_images_task received a malformed project id: %r", project_id)
        return {"project_id": project_id, "status": "invalid_project_id"}

    # ---------------------------------------------------------------- phase 1
    #: Frames a previous, dead run was still holding when this one started.
    requeued = 0
    with SessionLocal() as session:
        project = ProjectRepository(session).get(parsed_project_id)
        if project is None:
            logger.error("Project %s no longer exists; nothing to process", project_id)
            return {"project_id": project_id, "status": "project_not_found"}

        needs_3d_model = project.needs_3d_model
        detect_defects = project.detect_defects
        # Before the claim, which matters for a task that was queued and then
        # stopped while it waited: nothing is claimed, so nothing has to be
        # released, and the frames stay `pending` for the resume.
        if project.processing_stopped_at is not None:
            logger.info("Project %s: a stop was requested before this run started", project_id)
            return {
                "project_id": project_id,
                "status": "stopped",
                "processed": 0,
                "released_frames": 0,
                "status_breakdown": _status_breakdown(parsed_project_id),
            }

        images = _image_service(session)
        claimed = images.claim_pending(parsed_project_id)
        if not claimed:
            # Nothing is pending - but that does not mean nothing is left. A run
            # that was killed (the OOM killer is a real visitor here: a batch
            # holds the detector's memory and every frame it downloads) leaves
            # the frames it claimed sitting in `processing` with nobody working
            # on them, and the project then cannot be finished from the UI at
            # all. Age is the only evidence there is; see the repository method.
            requeued = images.requeue_stale(
                parsed_project_id,
                older_than_seconds=settings.PROCESSING_STALE_AFTER_SECONDS,
            )
            if requeued:
                logger.warning(
                    "Project %s: %d frame(s) were left in 'processing' by a previous "
                    "run; they are back in the queue",
                    project_id,
                    requeued,
                )
                claimed = images.claim_pending(parsed_project_id)
        # Detach to plain values: the session closes before the heavy work.
        work_items = [(image.id, image.s3_path, image.file_path) for image in claimed]

    if not work_items:
        logger.info("Project %s has no pending images", project_id)
        return {
            "project_id": project_id,
            "status": "nothing_to_do",
            "processed": 0,
            "requeued_frames": requeued,
            "status_breakdown": _status_breakdown(parsed_project_id),
        }

    counts = {"completed": 0, "failed": 0, "defects": 0}
    synthetic_mode = False
    model_key: str | None = None

    workdir = Path(tempfile.mkdtemp(prefix=f"facade-{project_id}-"))
    logger.info(
        "Project %s: working in %s with %d claimed image(s)",
        project_id,
        workdir,
        len(work_items),
    )
    try:
        # ------------------------------------------------------------ phase 2
        downloaded: dict[uuid.UUID, Path] = {}
        stopped = False
        for index, (image_id, s3_path, filename) in enumerate(work_items):
            if index % STOP_CHECK_INTERVAL == 0 and _stop_requested(parsed_project_id):
                stopped = True
                break
            if not s3_path:
                counts["failed"] += 1
                _mark_failed(image_id, "no object key stored for this image")
                continue
            try:
                downloaded[image_id] = _download(s3_path, workdir)
            except Exception as exc:  # noqa: BLE001 - one bad object must not sink the batch
                logger.exception("Project %s: could not download %s", project_id, s3_path)
                counts["failed"] += 1
                _mark_failed(image_id, f"download failed: {exc}")

        if stopped:
            # Nothing has been analysed yet, so every claimed frame goes back.
            counts["released"] = _release_claimed([image_id for image_id, _, _ in work_items])
            logger.info(
                "Project %s: stopped while downloading; %d frame(s) back to pending",
                project_id,
                counts["released"],
            )
            return _result(
                project_id,
                counts,
                needs_3d_model,
                model_key,
                synthetic_mode,
                detect_defects=detect_defects,
                status="stopped",
            )

        if not downloaded:
            logger.error("Project %s: no frames could be downloaded", project_id)
            return _result(
                project_id,
                counts,
                needs_3d_model,
                model_key,
                synthetic_mode,
                detect_defects=detect_defects,
            )

        # ------------------------------------------------------------ phase 3
        # The parent does not load the checkpoint. Each chunk's child loads it
        # once and fuses it; loading a second copy here only pinned memory and
        # delayed the first frame without helping any inference. Synthetic mode
        # is reported back by the child in its per-frame results.
        if not detect_defects:
            logger.info(
                "Project %s: defect detection is off; %d frame(s) will be marked "
                "analysed without running the detector",
                project_id,
                len(downloaded),
            )

        #: Frames this run has taken responsibility for - completed *or* failed.
        #: Everything else in `downloaded` is untouched and has to go back to
        #: `pending` if the run stops; a frame that failed keeps that status,
        #: because re-running it is a decision for the user, not for a stop.
        handled: set[uuid.UUID] = set()
        pitch_skipped = 0

        downloaded_items = list(downloaded.items())
        for start in range(0, len(downloaded_items), INFERENCE_CHUNK_SIZE):
            # A chunk is the unit that cannot be interrupted once its child has
            # started. Checking here lets a stop wait at most one chunk while the
            # frames currently being inferred still finish.
            if _stop_requested(parsed_project_id):
                stopped = True
                break

            chunk = downloaded_items[start : start + INFERENCE_CHUNK_SIZE]
            to_detect: list[tuple[uuid.UUID, Path]] = []
            for image_id, path in chunk:
                if not _frame_is_readable(path):
                    # Checked before anything else: the detector did not raise on
                    # a file that is not an image - it returned no detections, and
                    # such a frame used to be reported as analysed and clean.
                    logger.error("Project %s: %s is not a readable image", project_id, path.name)
                    counts["failed"] += 1
                    _mark_failed(image_id, "the file is not a readable image")
                    handled.add(image_id)
                    continue

                if not detect_defects:
                    # Detection is off: nothing to infer and nothing to store, but
                    # the frame still has to leave `processing` - and leave it as
                    # *analysed*, which is what the progress screen and the
                    # project badge read. No rows are written, so the frame
                    # carries no mask.
                    if _mark_completed(image_id):
                        counts["completed"] += 1
                    else:
                        counts["failed"] += 1
                    handled.add(image_id)
                    continue

                pitch = read_gimbal_pitch(path)
                skipped = outside_facade_tolerance(pitch, settings.FACADE_PITCH_TOLERANCE_DEG)
                # Recorded either way, so a frame re-analysed after a retry does
                # not keep a stale "skipped" mark.
                _record_pitch(image_id, pitch, SKIPPED_BY_PITCH if skipped else None)
                if skipped:
                    # Tilted beyond the facade tolerance (a 3D pass, or nadir):
                    # the frame never reaches the detector, but it stays in
                    # `downloaded`, so NodeODM still gets it for the 3D model.
                    # Its status is `completed` as before; the reason column is
                    # what tells it apart from an analysed, clean frame.
                    pitch_skipped += 1
                    logger.info(
                        "Project %s: %s pitch %.1f is beyond +-%.0f; skipped detection",
                        project_id,
                        path.name,
                        pitch,
                        settings.FACADE_PITCH_TOLERANCE_DEG,
                    )
                    if _mark_completed(image_id):
                        counts["completed"] += 1
                    else:
                        counts["failed"] += 1
                    handled.add(image_id)
                    continue

                to_detect.append((image_id, path))

            if not to_detect:
                continue

            try:
                results = detect_many_in_subprocess(
                    [(path, str(image_id)) for image_id, path in to_detect]
                )
            except Exception as exc:  # noqa: BLE001 - one bad chunk must not sink the batch
                logger.exception(
                    "Project %s: inference chunk failed for %d frame(s)",
                    project_id,
                    len(to_detect),
                )
                if len(to_detect) == 1:
                    image_id, _ = to_detect[0]
                    counts["failed"] += 1
                    _mark_failed(image_id, f"inference failed: {exc}")
                    handled.add(image_id)
                    continue
                # The child died for the whole chunk (an OOM kill takes every
                # frame in it down), so one heavy frame used to fail up to three
                # good neighbours. Each frame gets one run of its own instead,
                # and only a frame that fails alone is marked failed.
                results = []
                for image_id, path in to_detect:
                    try:
                        results.extend(detect_many_in_subprocess([(path, str(image_id))]))
                    except Exception as single_exc:  # noqa: BLE001
                        results.append(FrameInferenceResult(error=str(single_exc)))

            if len(results) != len(to_detect):
                logger.error(
                    "Project %s: inference returned %d result(s) for %d frame(s)",
                    project_id,
                    len(results),
                    len(to_detect),
                )

            for (image_id, path), result in zip(to_detect, results):
                handled.add(image_id)
                if result.synthetic and not synthetic_mode:
                    synthetic_mode = True
                    logger.warning(
                        "Project %s: running in SYNTHETIC mode (%s). Detections are "
                        "fabricated and must not be used for accuracy evaluation.",
                        project_id,
                        result.unavailable_reason,
                    )
                if result.error is not None:
                    logger.error(
                        "Project %s: inference failed for %s: %s",
                        project_id,
                        path.name,
                        result.error,
                    )
                    counts["failed"] += 1
                    _mark_failed(image_id, f"inference failed: {result.error}")
                    continue

                stored = _persist_detections(image_id, result.detections or [])
                if stored is None:
                    counts["failed"] += 1
                    continue
                if result.synthetic:
                    _mark_synthetic(image_id)
                counts["completed"] += 1
                counts["defects"] += stored

            # Defensive: a child that returned fewer results than frames must not
            # leave the missing frames in `processing` forever.
            for image_id, path in to_detect[len(results) :]:
                logger.error(
                    "Project %s: inference returned no result for %s", project_id, path.name
                )
                counts["failed"] += 1
                _mark_failed(image_id, "inference returned no result for this frame")
                handled.add(image_id)

        logger.info("Project %s: tilted frames skipped %d", project_id, pitch_skipped)
        logger.info(
            "Project %s: %d frame(s) completed, %d failed, %d defect(s) stored",
            project_id,
            counts["completed"],
            counts["failed"],
            counts["defects"],
        )

        if stopped:
            counts["released"] = _release_claimed(
                [image_id for image_id in downloaded if image_id not in handled]
            )
            logger.info(
                "Project %s: stopped after %d frame(s); %d frame(s) back to pending",
                project_id,
                len(handled),
                counts["released"],
            )
            return _result(
                project_id,
                counts,
                needs_3d_model,
                model_key,
                synthetic_mode,
                detect_defects=detect_defects,
                status="stopped",
            )

        # ------------------------------------------------------------ phase 4
        # The 3D reconstruction is not run here: it is queued as its own task once
        # the analysis is finished, so the two never compete for the worker slot.
        if not needs_3d_model:
            logger.info("Project %s: needs_3d_model is false; skipping photogrammetry", project_id)
        elif not build_model3d:
            logger.info(
                "Project %s: retry of failed frames; the 3D model is not rebuilt", project_id
            )
        elif len(downloaded) < settings.NODEODM_MIN_IMAGES:
            logger.info(
                "Project %s: %d image(s) is below the %d-image minimum for "
                "photogrammetry; skipping the 3D model",
                project_id,
                len(downloaded),
                settings.NODEODM_MIN_IMAGES,
            )
        elif _stop_requested(parsed_project_id):
            logger.info("Project %s: stopped before the 3D step; skipping photogrammetry", project_id)
        else:
            celery_app.send_task(BUILD_MODEL3D_TASK, args=[str(parsed_project_id)])
            logger.info("Project %s: analysis done; 3D reconstruction queued", project_id)
    finally:
        # Frames and ODM output can be gigabytes; never leave them behind.
        shutil.rmtree(workdir, ignore_errors=True)

    return _result(
        project_id,
        counts,
        needs_3d_model,
        model_key,
        synthetic_mode,
        detect_defects=detect_defects,
    )


def _release_claimed(image_ids: Sequence[uuid.UUID]) -> int:
    """Hand frames this run never reached back to the queue. Never raises."""
    if not image_ids:
        return 0
    try:
        with SessionLocal() as session:
            return _image_service(session).release_claimed(list(image_ids))
    except Exception:  # noqa: BLE001 - a failed release must not hide the stop
        logger.exception("Could not release %d claimed frame(s)", len(image_ids))
        return 0


def _persist_detections(
    image_id: uuid.UUID,
    detections: list[DetectedDefect],
) -> int | None:
    """Store one frame's detections in its own transaction.

    Returns the number of defects written, or ``None`` if persistence failed -
    the frame is then marked ``failed`` in a separate transaction so the failure
    is visible in the UI instead of leaving it stuck in ``processing``.
    """
    with SessionLocal() as session:
        image = session.get(InspectionImage, image_id)
        if image is None:
            logger.warning("Image %s disappeared before its results could be stored", image_id)
            return None
        try:
            return len(_image_service(session).store_defects(image, detections))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Could not store detections for image %s", image_id)
            session.rollback()
            _mark_failed(image_id, f"persistence failed: {exc}")
            return None


def _frame_is_readable(path: Path) -> bool:
    """Can Pillow open this file as an image? Checks the structure, not the pixels.

    The API checks uploads the same way since the upload check was added; this
    catches frames stored before it, and a file damaged in storage.
    """
    from PIL import Image

    try:
        with Image.open(path) as image:
            image.verify()
        return True
    except Exception:  # noqa: BLE001 - any decoder complaint means "not an image"
        return False


def _record_pitch(image_id: uuid.UUID, pitch: float | None, reason: str | None) -> None:
    """Store a frame's gimbal pitch and why detection was skipped. Never raises.

    A small write of its own, like `_mark_synthetic`: losing it costs the
    "skipped by angle" mark, never the frame's processing.
    """
    with SessionLocal() as session:
        image = session.get(InspectionImage, image_id)
        if image is None:
            return
        try:
            image.camera_pitch_deg = pitch
            image.detection_skipped_reason = reason
            session.commit()
        except Exception:  # noqa: BLE001 - the mark is not worth the frame
            logger.exception("Could not record the pitch of image %s", image_id)


def _mark_synthetic(image_id: uuid.UUID) -> None:
    """Flag a frame whose defects were fabricated by the fallback. Never raises.

    A separate small write after the detections are stored, so that a failure
    here costs the warning banner, never the frame's results.
    """
    with SessionLocal() as session:
        image = session.get(InspectionImage, image_id)
        if image is None:
            return
        try:
            image.is_synthetic = True
            session.commit()
        except Exception:  # noqa: BLE001 - the banner is not worth the frame
            logger.exception("Could not flag image %s as synthetic", image_id)


def _mark_completed(image_id: uuid.UUID) -> bool:
    """Mark one frame analysed without storing anything. Never raises.

    Returns ``False`` when the frame could not be marked (it is gone, or the
    write failed), which the caller reports as a failed frame - the same
    treatment every other per-frame failure gets, so a frame can never be left
    in ``processing`` by this path.
    """
    with SessionLocal() as session:
        image = session.get(InspectionImage, image_id)
        if image is None:
            logger.warning("Image %s disappeared before it could be marked analysed", image_id)
            return False
        try:
            _image_service(session).mark_completed(image)
            return True
        except Exception:  # noqa: BLE001 - one frame must not sink the batch
            logger.exception("Could not mark image %s as analysed", image_id)
            session.rollback()
            _mark_failed(image_id, "could not be marked as analysed")
            return False


def _mark_failed(image_id: uuid.UUID, reason: str) -> None:
    with SessionLocal() as session:
        image = session.get(InspectionImage, image_id)
        if image is None:
            return
        _image_service(session).mark_failed(image, reason)


def _status_breakdown(project_id: uuid.UUID) -> dict[str, int]:
    with SessionLocal() as session:
        return _image_service(session).status_breakdown(project_id)


def _result(
    project_id: str,
    counts: dict[str, int],
    needs_3d_model: bool,
    model_key: str | None,
    synthetic_mode: bool,
    *,
    detect_defects: bool = True,
    status: str = "completed",
) -> dict[str, object]:
    """Shape the task result.

    ``status`` is ``stopped`` when the run was interrupted by the user, which is
    the one outcome a caller must not read as "the batch is done": the frames are
    still there and ``released_frames`` of them are queued for a resume.

    ``inference_mode`` is ``skipped`` for a project that never runs the detector -
    the third answer next to ``model`` and ``synthetic``, and the one a reader
    needs in order to explain a run that stored no defect at all.
    """
    parsed_project_id = uuid.UUID(project_id)
    with SessionLocal() as session:
        images = _image_service(session)
        breakdown = images.status_breakdown(parsed_project_id)
        defect_classes = images.defect_breakdown(parsed_project_id)

    return {
        "project_id": project_id,
        "status": status,
        "processed": counts["completed"],
        "failed": counts["failed"],
        "defects": counts["defects"],
        # Frames the run claimed but never reached: they are `pending` again, so a
        # resume picks them up.
        "released_frames": counts.get("released", 0),
        "defect_classes": defect_classes,
        "status_breakdown": breakdown,
        "needs_3d_model": needs_3d_model,
        "model_3d_key": model_key,
        # Surfaced so a caller can tell a real run from the missing-weights
        # fallback - or from a project that never asked for detection - without
        # digging through logs.
        "inference_mode": (
            "skipped" if not detect_defects else ("synthetic" if synthetic_mode else "model")
        ),
    }
