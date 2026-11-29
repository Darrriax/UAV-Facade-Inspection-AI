"""The worker's view of a 3D reconstruction in flight.

A build touches the project row at three points - it is flagged as running when
it starts, it reports how far NodeODM has got while it works, and it is closed
out with a model or the reason there is none. Those three writes used to be
spread over the analysis task, the rebuild task and a private helper, each
opening its own session. This class is the single place they happen, so the
build's state machine is read here and nowhere else.

Every write runs on a short session of its own, and none of them raises: a
missing progress line or a failed close-out is logged, never a reason to fail a
reconstruction that is otherwise doing fine. A failed close-out is logged and
not retried, so a database that is down at that moment leaves the flag standing
until the next build or a manual rebuild clears it.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager

from sqlalchemy.orm import Session

from app.core.storage import StorageBackend
from app.services.project import ProjectService

#: Opens one short-lived session per write, e.g. ``app.db.database.SessionLocal``.
SessionFactory = Callable[[], AbstractContextManager[Session]]

logger = logging.getLogger(__name__)

#: How often an unchanged percentage is still written, as a sign of life.
_HEARTBEAT_SECONDS = 60


class Model3DBuild:
    """Writes one reconstruction's state onto its project.

    ``progress`` is callable, so a build is passed to the photogrammetry step as
    the thing that reports percentages, and the step needs no knowledge of the
    project row.
    """

    def __init__(
        self,
        project_id: uuid.UUID,
        session_factory: SessionFactory,
        storage: StorageBackend,
    ) -> None:
        self._project_id = project_id
        self._session_factory = session_factory
        self._storage = storage
        self._last = -1
        self._last_write = 0.0

    def begin(self) -> None:
        """Flag the build as in flight, clearing any previous verdict."""
        try:
            with self._session_factory() as session:
                ProjectService(session, self._storage).begin_model3d(self._project_id)
        except Exception:  # noqa: BLE001 - reporting must not fail the task
            logger.exception("Could not flag the 3D build for project %s", self._project_id)

    def __call__(self, percent: int) -> None:
        """Record a percentage, and keep the build's heartbeat fresh.

        NodeODM holds the same value for minutes at a time, and its status
        callback fires every few seconds, so an unchanged value is written at
        most once per ``_HEARTBEAT_SECONDS`` - often enough for the API to tell
        a slow build from a dead one (``MODEL3D_STALE_AFTER_SECONDS``), rarely
        enough not to matter to the database.
        """
        percent = max(0, min(100, percent))
        now = time.monotonic()
        if percent == self._last and now - self._last_write < _HEARTBEAT_SECONDS:
            return
        self._last = percent
        self._last_write = now
        try:
            with self._session_factory() as session:
                ProjectService(session, self._storage).note_model3d_progress(self._project_id, percent)
        except Exception:  # noqa: BLE001 - reporting must not fail the task
            logger.exception("Could not record 3D progress for project %s", self._project_id)

    def finish(self, *, error: str | None) -> None:
        """Clear the in-flight flag, recording ``error`` if the build failed.

        The flag has to come down whatever happened - a model, a refusal, an
        exception - otherwise the 3D page keeps reporting a build that is not
        running. The progress percentage is cleared with it.
        """
        try:
            with self._session_factory() as session:
                ProjectService(session, self._storage).finish_model3d(self._project_id, error=error)
        except Exception:  # noqa: BLE001 - reporting must not fail the task
            logger.exception(
                "Could not close out the 3D build state for project %s", self._project_id
            )
