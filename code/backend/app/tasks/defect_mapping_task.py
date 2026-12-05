"""Worker task: project verified defect masks onto the reconstructed mesh.

The task is intentionally small: all geometry lives in
``app.services.defect_mapping``, and this module only owns the Celery lifecycle.
It runs in the worker because that image is the one with ``trimesh``, Draco
decoding and ``rtree``; the API image stays free of the mesh stack.
"""

from __future__ import annotations

import uuid

from celery.utils.log import get_task_logger
from sqlalchemy.exc import IntegrityError

from app.core.storage import get_image_storage, get_model_storage
from app.db.database import SessionLocal
from app.services.defect_mapping import DefectMappingError, DefectMappingService
from app.tasks.celery_app import MAP_DEFECTS_3D_TASK, celery_app
from app.tasks.mapping_queue import release_mapping_slot

logger = get_task_logger(__name__)


#: Attempts at a re-mapping that lost a race with a concurrent write.
MAX_MAPPING_RETRIES = 3


# `reject_on_worker_lost=False` overrides the app-wide redelivery for this task
# only. A re-mapping whose process is killed (the kernel's OOM killer, in
# practice) is acknowledged and logged as failed instead of being put back on
# the queue: put back, it ran out of memory again on every attempt, forever, and
# the analysis queued behind it never started (2026-11-30). The overlay is
# derived data; the next mask edit or model build queues it again.
@celery_app.task(
    bind=True,
    name=MAP_DEFECTS_3D_TASK,
    max_retries=MAX_MAPPING_RETRIES,
    reject_on_worker_lost=False,
)
def map_defects_3d_task(self, project_id: str) -> dict[str, object]:
    """Rebuild a project's 3D defect groups from its verified masks.

    A missing mesh is not an error: the task can be queued from a mask edit
    before any reconstruction exists, and the next model build maps the masks
    itself. A mesh that cannot be decoded is reported and leaves the previous
    overlay untouched (see ``DefectMappingService.rebuild``).
    """
    # Edits from this moment on are not in the database read below, so they
    # must be able to queue a run of their own.
    release_mapping_slot(project_id)
    try:
        parsed_project_id = uuid.UUID(project_id)
    except ValueError:
        logger.error("map_defects_3d_task received a malformed project id: %r", project_id)
        return {"project_id": project_id, "status": "invalid_project_id"}

    try:
        with SessionLocal() as session:
            stats = DefectMappingService(
                session, get_image_storage(), get_model_storage()
            ).rebuild(parsed_project_id)
    except IntegrityError as exc:
        # A defect (or the model) changed between the read and the write in a
        # way `_replace_groups` could not absorb. The next attempt starts from a
        # fresh read; after a few tries the edit's own re-mapping takes over.
        logger.warning("Project %s: 3D mapping hit a concurrent change; retrying", project_id)
        raise self.retry(exc=exc, countdown=5) from exc
    except DefectMappingError as exc:
        # A missing GLB georeference or a Draco failure: keep the last good
        # overlay rather than erasing it, and say why in the log.
        logger.warning("Project %s: 3D defect mapping skipped: %s", project_id, exc)
        return {"project_id": project_id, "status": "unavailable", "reason": str(exc)}

    return {
        "project_id": project_id,
        "status": "completed",
        "model_3d_id": str(stats.model_3d_id) if stats.model_3d_id else None,
        "total_defects": stats.total_defects,
        "mapped_defects": stats.mapped_defects,
        "groups": stats.groups,
        "skipped_defects": stats.skipped_defects,
    }
