"""Queueing of the 3D defect re-mapping, shared by the API and the worker.

Not a task module (it is not in ``TASK_MODULES``): it only sends
``MAP_DEFECTS_3D_TASK`` by name, so the API can import it without the mesh stack.

At most one re-mapping per project waits in the queue. On 2026-11-30 the old
guard - a Redis key that lived only for the few seconds of the debounce delay -
let every later burst of mask edits queue another copy while the first one was
still waiting behind a long analysis. Twenty-one, then twenty-eight copies piled
up for one project, each ran out of memory in turn, and the analysis of the
next project waited behind all of them. The key now stays until the queued task
*starts* (``release_mapping_slot``), so edits made while one copy waits add
nothing: that copy reads the database when it runs and already includes them.
"""

from __future__ import annotations

import logging
import uuid

from app.core.config import settings
from app.tasks.celery_app import MAP_DEFECTS_3D_TASK, celery_app

logger = logging.getLogger(__name__)

#: How long edits are collected into one 3D re-mapping. The task is queued with
#: this delay, so the first edits of a burst land in the same run.
MAPPING_DEBOUNCE_SECONDS = 5

#: Safety expiry of the "a re-mapping is queued" key. Normally the task deletes
#: the key when it starts; this bound only matters if the queued message is lost
#: (revoked, purged, broker flushed), so a lost copy blocks new re-mappings for
#: at most this long instead of forever.
MAPPING_SLOT_TTL_SECONDS = 15 * 60


def _slot_key(project_id: uuid.UUID | str) -> str:
    return f"facade:map3d:pending:{project_id}"


def _redis():
    import redis

    return redis.Redis.from_url(settings.celery_broker_url, socket_timeout=1)


def _claim_mapping_slot(project_id: uuid.UUID) -> bool:
    """True if no re-mapping of this project is already waiting to run.

    If Redis cannot be reached the answer is True - an extra re-mapping is
    harmless, a missed one leaves the 3D overlay stale.
    """
    try:
        return bool(
            _redis().set(_slot_key(project_id), "1", nx=True, ex=MAPPING_SLOT_TTL_SECONDS)
        )
    except Exception:  # noqa: BLE001 - the guard is an optimisation only
        logger.warning("Could not reach Redis for the 3D mapping guard", exc_info=True)
        return True


def release_mapping_slot(project_id: uuid.UUID | str) -> None:
    """Called by the task as it starts: edits from now on need a new run."""
    try:
        _redis().delete(_slot_key(project_id))
    except Exception:  # noqa: BLE001 - worst case the TTL frees the slot
        logger.warning("Could not release the 3D mapping guard", exc_info=True)


def queue_defect_mapping(project_id: uuid.UUID) -> None:
    """Ask the worker to refresh a project's 3D defect patches, best-effort.

    A mask edit must never fail because the broker is down: the 2D review is
    the durable record, and the 3D overlay is derived data that the next edit
    or model build queues again. The worker task itself no-ops when the project
    has no mesh.
    """
    if not _claim_mapping_slot(project_id):
        return
    try:
        celery_app.send_task(
            MAP_DEFECTS_3D_TASK, args=[str(project_id)], countdown=MAPPING_DEBOUNCE_SECONDS
        )
    except Exception:  # noqa: BLE001 - derived overlay, never a reason to reject the edit
        logger.warning(
            "Could not queue 3D defect mapping for project %s", project_id, exc_info=True
        )
        release_mapping_slot(project_id)
