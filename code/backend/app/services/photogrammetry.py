"""Photogrammetry via NodeODM (OpenDroneMap).

Turns a set of overlapping frames into a textured 3D mesh. NodeODM is the
memory-hungry part of the pipeline, so the request asks for the cheapest
reconstruction profile that still yields a textured model, and the whole step is
treated as *optional*: a failure here must not undo the defect analysis, which
is the thesis's primary output.

pyodm handles the multipart upload, the option encoding and the API-version
handshake, which is why it is used instead of hand-rolled HTTP calls.

Asset format: ODM emits a textured ``.obj`` with an ``.mtl`` and one or more
texture images. Those are converted to a single self-contained ``.glb`` before
upload (that is the ``Model3D`` contract), and the OBJ trio is uploaded only if
the conversion cannot run - an hour of reconstruction must not be lost to a
non-essential converter step.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.exceptions import StorageError
from app.core.storage import StorageBackend

logger = logging.getLogger(__name__)

#: Sidecar files a textured OBJ needs to be renderable. Only used on the
#: fallback path: the .obj alone would produce a mesh with no material and no
#: texture image, so the trio has to stay together.
MESH_SIDECAR_SUFFIXES: tuple[str, ...] = (".obj", ".mtl", ".png", ".jpg", ".jpeg")

#: ODM's full-3D texturing output. The 2.5D alternative lives in
#: ``odm_texturing_25d`` and is a *planar* mesh - not what the Model3D table is
#: for - so it is only ever used as a last resort, and with a warning.
MESH_3D_STAGE = "odm_texturing"
MESH_25D_STAGE = "odm_texturing_25d"

#: The two files from NodeODM's ``all.zip`` that make 3D masks exact, stored
#: next to the model as ``{stored name: path inside the output}``.
#: ``odm_report/shots.geojson`` holds every shot after bundle adjustment (centre
#: in absolute UTM, rotation in the mesh's frame) under its uploaded file name;
#: ``cameras.json`` holds the solved intrinsics. OpenSfM's own
#: ``opensfm/reconstruction.json`` carries the same poses, but NodeODM's default
#: ``all.zip`` has no ``opensfm`` folder: looking for it there is why every model
#: built by the worker before 2026-12-01 has no stored poses. The task now asks
#: for it explicitly (``NODEODM_OUTPUTS``), see ``OPENSFM_FILES``.
RECONSTRUCTION_FILES: dict[str, str] = {
    "cameras.json": "cameras.json",
    "shots.geojson": "odm_report/shots.geojson",
}

#: OpenSfM's own solved cameras, stored next to the model as well. ODM writes
#: ``shots.geojson`` only when it can put the shots on a map: for a sortie
#: without GPS (UAV2K) with ``skip-orthophoto`` it writes none, and these two
#: files are the only record of where each photo was taken. They are in the
#: mesh's own frame either way: for a georeferenced run ``export_geocoords``
#: rewrote ``reconstruction.json`` with the UTM offset (the GLB's
#: ``CESIUM_RTC``) subtracted, and without GPS both stay in OpenSfM's local
#: frame. Shot keys are the uploaded file names.
OPENSFM_FILES: dict[str, str] = {
    "camera_models.json": "opensfm/camera_models.json",
    "reconstruction.json": "opensfm/reconstruction.json",
}

#: What NodeODM puts into ``all.zip``. Its default list (``libs/Task.js``,
#: NodeODM for ODM 3.6) leaves out the ``opensfm`` folder, and a task's
#: ``outputs`` replaces that list rather than extending it, so the default is
#: repeated here with the two OpenSfM files added.
NODEODM_OUTPUTS: tuple[str, ...] = (
    "odm_orthophoto/odm_orthophoto.tif",
    "odm_orthophoto/odm_orthophoto.tfw",
    "odm_orthophoto/odm_orthophoto.png",
    "odm_orthophoto/odm_orthophoto.wld",
    "odm_orthophoto/odm_orthophoto.mbtiles",
    "odm_orthophoto/odm_orthophoto.kmz",
    "odm_orthophoto/odm_orthophoto_extent.dxf",
    "odm_orthophoto/cutline.gpkg",
    "odm_georeferencing",
    "odm_texturing",
    "odm_dem/dsm.tif",
    "odm_dem/dtm.tif",
    "dsm_tiles",
    "dtm_tiles",
    "odm_dem/dsm.euclideand.tif",
    "odm_dem/dtm.euclideand.tif",
    "orthophoto_tiles",
    "potree_pointcloud",
    "entwine_pointcloud",
    "3d_tiles",
    "images.json",
    "cameras.json",
    "task_output.txt",
    "log.json",
    "odm_report",
    *OPENSFM_FILES.values(),
)


class PhotogrammetryError(Exception):
    """NodeODM was unreachable, rejected the task, or produced no mesh."""


class ProcessingStopped(Exception):
    """The user stopped the project while a reconstruction was running.

    Separate from :class:`PhotogrammetryError` because it is not a failure: the
    reconstruction is cancelled on purpose, and no output is expected.
    """


class PhotogrammetryService:
    """Client + asset handling for one NodeODM instance."""

    def __init__(
        self,
        storage: StorageBackend,
        *,
        node: Any | None = None,
    ) -> None:
        self.storage = storage
        # Injectable so the client logic can be tested without a live server.
        self._node = node
        # Why the last ``reconstruct`` returned no mesh, so the worker can show
        # the user the real cause instead of a guess.
        self.last_error: str | None = None

    # ------------------------------------------------------------------ client
    def _connect(self) -> Any:
        if self._node is not None:
            return self._node
        try:
            from pyodm import Node
        except ImportError as exc:  # pragma: no cover - only if ML deps are absent
            raise PhotogrammetryError("pyodm is not installed in this image") from exc

        node = Node(
            settings.NODEODM_HOST,
            settings.NODEODM_PORT,
            timeout=settings.NODEODM_REQUEST_TIMEOUT_SECONDS,
        )
        self._node = node
        return node

    def is_available(self) -> bool:
        """Cheap reachability probe, so a missing service is a log line not a stack trace."""
        try:
            self._connect().info()
            return True
        except Exception as exc:  # noqa: BLE001 - any transport error means "not available"
            logger.warning(
                "NodeODM at %s:%s is not reachable (%s)",
                settings.NODEODM_HOST,
                settings.NODEODM_PORT,
                exc,
            )
            return False

    @staticmethod
    def reconstruction_options() -> dict[str, Any]:
        """The fast/low-memory option set sent to NodeODM.

        pyodm encodes this as ``[{"name": k, "value": v}, ...]``; every key must
        be a real ODM option, because NodeODM forwards them to the ODM command
        line, where an unknown name is a hard failure rather than a warning.

        NodeODM is the memory bottleneck: default settings run a full dense
        reconstruction that will exhaust a workstation's RAM, so feature and
        point-cloud quality are pinned to the lowest tiers and the output mesh
        is capped. ``skip-orthophoto``/``skip-report`` drop the two products this
        pipeline does not consume (the orthophoto and ODM's own PDF report),
        which is where most of the saved time comes from.

        Note what is *not* here: ``fast-orthophoto``, whose name suggests exactly
        these savings. ODM implements it by setting ``skip_3dmodel``, which would
        mean no textured mesh at all - the one product this method exists to
        obtain.
        """
        return {
            "feature-quality": settings.NODEODM_FEATURE_QUALITY,
            "pc-quality": settings.NODEODM_PC_QUALITY,
            "mesh-size": settings.NODEODM_MESH_SIZE,
            "skip-orthophoto": settings.NODEODM_SKIP_ORTHOPHOTO,
            "skip-report": settings.NODEODM_SKIP_REPORT,
        }

    # ------------------------------------------------------------------ public
    def reconstruct(
        self,
        project_id: Any,
        image_paths: Sequence[Path],
        workdir: Path,
        *,
        should_stop: Callable[[], bool] | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> str | None:
        """Run a reconstruction and upload the resulting model.

        Returns the S3 key of the uploaded asset, or ``None`` when the step was
        skipped or failed.

        **This method never raises.** Every failure mode - NodeODM disabled,
        unreachable, too few frames, rejected task, timeout, an output with no
        textured mesh, a failed conversion, a storage error - is logged and
        reported as ``None``. The caller runs the 3D step after the defect
        analysis has been committed, and a failed optional step must not turn a
        successful analysis run into a failed task.

        ``should_stop`` is polled while waiting on NodeODM: when it returns true
        the reconstruction is cancelled and ``None`` is returned. Without it a
        stop pressed during this phase would hold the worker (and the machine)
        for the rest of an hour-long reconstruction.

        ``on_progress`` is called with NodeODM's own completion percentage
        (0-100) whenever it changes, and is the only way the API can show how far
        a run has got: the percentage exists inside ODM's process, and this is
        the one place that asks for it. Exceptions it raises are not caught here
        - it is the caller's own reporting code, and swallowing its bugs would
        hide the *reason* a progress bar never moved.
        """
        if not settings.NODEODM_ENABLED:
            logger.info("NodeODM disabled (NODEODM_ENABLED=false); skipping 3D reconstruction")
            return None

        if len(image_paths) < settings.NODEODM_MIN_IMAGES:
            logger.info(
                "Skipping 3D reconstruction for project %s: %d image(s), %d required",
                project_id,
                len(image_paths),
                settings.NODEODM_MIN_IMAGES,
            )
            return None

        if not self.is_available():
            return None

        self.last_error = None
        node = self._connect()
        options = self.reconstruction_options()
        logger.info(
            "Submitting %d image(s) for project %s to NodeODM with options %s",
            len(image_paths),
            project_id,
            options,
        )

        try:
            image_paths = _fit_frames(image_paths, workdir, settings.NODEODM_MAX_IMAGE_SIDE)
            task = node.create_task(
                [str(path) for path in image_paths],
                options=options,
                outputs=list(NODEODM_OUTPUTS),
            )
        except Exception as exc:  # noqa: BLE001 - transport/validation failure
            logger.error("NodeODM rejected the task for project %s: %s", project_id, exc)
            self.last_error = f"NodeODM rejected the task: {exc}"
            return None

        logger.info("NodeODM task %s created for project %s", task.uuid, project_id)

        try:
            self._wait_for_completion(task, project_id, should_stop, on_progress)
            output_dir = self._download(task, workdir)
        except ProcessingStopped:
            # Cancelled on purpose: there is no output to fetch, and this is not a
            # failure of the pipeline - the frames keep their results and only the
            # optional mesh is missing.
            self._remove_task(task)
            return None
        except PhotogrammetryError as exc:
            logger.error("3D reconstruction failed for project %s: %s", project_id, exc)
            self.last_error = f"3D reconstruction failed: {exc}"
            self._remove_task(task)
            return None
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unexpected NodeODM failure for project %s: %s", project_id, exc)
            self.last_error = f"NodeODM failed: {exc}"
            self._remove_task(task)
            return None

        self._remove_task(task)

        try:
            key = self._upload_mesh(project_id, output_dir)
        except StorageError as exc:
            logger.error("Could not store the 3D model for project %s: %s", project_id, exc)
            self.last_error = f"The model could not be stored: {exc}"
            return None
        except PhotogrammetryError as exc:
            # ODM finished but produced nothing usable (a dataset that solved no
            # camera poses, for instance). That is a failed *optional* step.
            logger.error("3D reconstruction for project %s produced no mesh: %s", project_id, exc)
            self.last_error = f"NodeODM produced no mesh: {exc}"
            return None
        except Exception as exc:  # noqa: BLE001 - "never raises" is this method's contract
            logger.exception("Unexpected failure while storing the 3D model for %s", project_id)
            self.last_error = f"Storing the 3D model failed: {exc}"
            return None

        # The mesh alone cannot say where a photo pixel lands on it: that needs
        # the poses the reconstruction solved. They are stored next to the model
        # so 3D masks use them instead of the per-frame EXIF estimate.
        self._upload_reconstruction(project_id, output_dir)
        return key

    # ------------------------------------------------------------------ stages
    def _wait_for_completion(
        self,
        task: Any,
        project_id: Any,
        should_stop: Callable[[], bool] | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> None:
        """Block until NodeODM finishes, enforcing an overall deadline.

        pyodm's own ``max_retries``/``retry_timeout`` govern transient network
        errors, not total runtime, so the deadline is enforced from the status
        callback - otherwise a stuck task would pin a Celery worker forever. The
        same callback is where a user's stop is noticed: it is the only code that
        runs while the reconstruction is in progress. It is also the only place
        that sees ODM's percentage, hence ``on_progress``.
        """
        started = time.monotonic()
        deadline = started + settings.NODEODM_TASK_TIMEOUT_SECONDS
        last_progress = -1

        def on_status(info: Any) -> None:
            nonlocal last_progress
            progress = getattr(info, "progress", None)
            if progress is not None and int(progress) != last_progress:
                last_progress = int(progress)
                logger.info(
                    "Project %s: NodeODM progress %s%% (status %s)",
                    project_id,
                    last_progress,
                    getattr(info, "status", "?"),
                )
            # Called on *every* poll, not only on a change: ODM holds one
            # percentage for many minutes, and the call doubles as the build's
            # heartbeat (``MODEL3D_STALE_AFTER_SECONDS``). The receiver throttles
            # its own database writes.
            if progress is not None and on_progress is not None:
                on_progress(int(progress))
            if should_stop is not None and should_stop():
                logger.info("Project %s: stop requested; cancelling the reconstruction", project_id)
                self._cancel(task, project_id)
                raise ProcessingStopped("stopped by the user")
            if time.monotonic() > deadline:
                # Cancel before giving up: removing the task does not stop ODM,
                # which would keep the CPU and the RAM busy long after the worker
                # has moved on.
                self._cancel(task, project_id)
                raise PhotogrammetryError(
                    f"timed out after {settings.NODEODM_TASK_TIMEOUT_SECONDS}s "
                    "(NODEODM_TASK_TIMEOUT_SECONDS); the NodeODM task was cancelled"
                )

        task.wait_for_completion(status_callback=on_status)

    @staticmethod
    def _cancel(task: Any, project_id: Any) -> None:
        """Tell NodeODM to abandon a reconstruction. Never raises.

        ``cancel`` rather than only ``remove``: cancelling stops the ODM process
        (which is what frees the CPU and the gigabytes of RAM), while removing
        only deletes the task afterwards.
        """
        try:
            cancelled = task.cancel()
            logger.info(
                "NodeODM task %s for project %s: cancel %s",
                getattr(task, "uuid", "?"),
                project_id,
                "accepted" if cancelled else "refused (already finished?)",
            )
        except Exception:  # noqa: BLE001 - cleanup only, never worth raising
            logger.warning(
                "Could not cancel the NodeODM task for project %s", project_id, exc_info=True
            )

    def _download(self, task: Any, workdir: Path) -> Path:
        # `download_assets` fetches all.zip and extracts it into the destination.
        output_dir = workdir / "odm_output"
        output_dir.mkdir(parents=True, exist_ok=True)
        task.download_assets(str(output_dir))
        logger.info("NodeODM assets downloaded to %s", output_dir)
        return output_dir

    def _upload_mesh(self, project_id: Any, output_dir: Path) -> str:
        """Upload the reconstructed model and return its object key.

        The preferred asset is a single self-contained ``.glb``, because that is
        what the ``Model3D`` contract and the Three.js viewer expect: one object
        that renders on its own. NodeODM asks ODM for one directly (it runs ODM
        with ``--gltf``), so usually nothing has to be converted; when it is
        absent the OBJ is converted here, and when *that* is impossible the
        textured OBJ with its sidecars is stored instead. Each step down is
        logged, and none of them loses a finished reconstruction.
        """
        asset = self._find_mesh_asset(output_dir)
        if asset is None:
            raise PhotogrammetryError(
                f"no textured mesh ({settings.NODEODM_MESH_FILENAME}) in the NodeODM output"
            )

        prefix = f"projects/{project_id}/3d"

        # Cut the site off before anything is stored. ODM reconstructs every
        # surface it saw, so the building arrives embedded in its road and lawn.
        trimmed = self._trim_asset(asset) if settings.MESH_TRIM_ENABLED else None
        if trimmed is not None:
            key = f"{prefix}/{trimmed.name}"
            self._upload_file(trimmed, key, "model/gltf-binary")
            if settings.MESH_TRIM_KEEP_ORIGINAL and asset.suffix.lower() == ".glb":
                # A single file, so the copy stays usable as-is. An OBJ copy would
                # be an .mtl and a texture away from opening, so it is not kept.
                self._keep_original(asset, f"{prefix}/{asset.stem}.original{asset.suffix.lower()}")
            logger.info("Uploaded trimmed 3D model for project %s: %s", project_id, key)
            return key

        # ODM's own GLB: no conversion needed, so ``NODEODM_EXPORT_GLB`` does not
        # apply - it only governs converting an OBJ ourselves.
        if asset.suffix.lower() == ".glb":
            key = f"{prefix}/{asset.name}"
            self._upload_file(asset, key, "model/gltf-binary")
            logger.info("Uploaded 3D model for project %s: %s", project_id, key)
            return key

        glb = self._to_glb(asset) if settings.NODEODM_EXPORT_GLB else None
        if glb is not None:
            key = f"{prefix}/{glb.name}"
            self._upload_file(glb, key, "model/gltf-binary")
            logger.info("Uploaded 3D model for project %s: %s", project_id, key)
            return key

        uploaded: list[str] = []
        for path in self._mesh_files(asset):
            key = f"{prefix}/{path.name}"
            self._upload_file(path, key, self._content_type(path.suffix))
            uploaded.append(key)

        mesh_key = f"{prefix}/{asset.name}"
        logger.info("Uploaded 3D model for project %s: %s", project_id, mesh_key)
        logger.debug("3D model sidecars uploaded: %s", uploaded)
        return mesh_key

    def _upload_reconstruction(self, project_id: Any, output_dir: Path) -> None:
        """Keep ODM's solved cameras next to the model. Never raises.

        ``shots.geojson`` holds every shot after bundle adjustment, in the same
        frame as the exported mesh: its centres are absolute UTM, and the GLB's
        ``CESIUM_RTC`` centre is the UTM offset subtracted from the vertices.
        ``cameras.json`` holds the intrinsics. Projecting a mask with those poses
        reproduces the geometry the mesh was built from, while the EXIF gimbal
        yaw is a compass reading: on the Old building sortie of 2026-11-30 it was
        11-20 degrees off the solved heading, which moved every 3D mark metres
        along the facade.

        OpenSfM's ``reconstruction.json`` and ``camera_models.json`` (see
        ``OPENSFM_FILES``) are stored too. ODM writes ``shots.geojson`` only for
        a georeferenced run, so for a sortie without GPS they are the only
        solved poses, in the same local frame as that run's mesh.

        A missing file only costs that accuracy, never the model, so it is
        logged and skipped. Each pair is stored or skipped on its own.
        """
        prefix = f"projects/{project_id}/3d"
        for files in (RECONSTRUCTION_FILES, OPENSFM_FILES):
            missing = [
                relative for relative in files.values() if not (output_dir / relative).is_file()
            ]
            if missing:
                logger.warning(
                    "NodeODM output for project %s has no %s; not storing %s",
                    project_id,
                    ", ".join(missing),
                    " / ".join(files),
                )
                continue
            # Intrinsics first: shots without them are unusable, and the mapping
            # treats that half of a pair as an error rather than a silent fallback.
            for name, relative in files.items():
                path = output_dir / relative
                try:
                    self._upload_file(path, f"{prefix}/{name}", "application/json")
                except Exception:  # noqa: BLE001 - the model is already stored
                    logger.warning(
                        "Could not store %s for project %s", relative, project_id, exc_info=True
                    )
                    break
                logger.info("Stored %s for project %s", relative, project_id)

    def _upload_file(self, path: Path, key: str, content_type: str) -> None:
        with path.open("rb") as handle:
            self.storage.upload_stream(handle, key, content_type)

    @staticmethod
    def _trim_asset(asset: Path) -> Path | None:
        """Cut the reconstruction down to the building, or ``None``.

        Returning ``None`` is the contract, exactly as in :meth:`_to_glb`: this
        runs after a reconstruction that may have taken tens of minutes, and a
        site whose thresholds do not suit the cut must still end up with the mesh
        ODM produced. The thresholds live in the environment
        (``MESH_TRIM_*``), so a deployment can loosen them without a code change.
        """
        try:
            from app.services.mesh_trim import MeshTrimError, TrimOptions, trim_file

            target = asset.with_name(f"{Path(settings.NODEODM_MESH_FILENAME).stem}.trimmed.glb")
            stats = trim_file(asset, target, TrimOptions.from_settings())
        except Exception as exc:  # noqa: BLE001 - any failure means "keep the model"
            logger.warning(
                "Could not trim %s (%s); storing it as ODM produced it",
                asset.name,
                exc,
            )
            return None
        logger.info("Trimmed %s: %s", asset.name, stats.describe())
        return target

    def _keep_original(self, asset: Path, key: str) -> None:
        """Store ODM's untouched mesh next to the trimmed one. Never raises."""
        try:
            self._upload_file(asset, key, "model/gltf-binary")
        except Exception:  # noqa: BLE001 - the trimmed model is the one that matters
            logger.warning("Could not store the untrimmed copy of %s", asset.name, exc_info=True)
            return
        logger.info("Kept the untrimmed reconstruction at %s", key)

    @staticmethod
    def _to_glb(mesh: Path) -> Path | None:
        """Convert the textured OBJ into a self-contained GLB, or ``None``.

        Returning ``None`` rather than raising is the contract: this runs after a
        reconstruction that may have taken tens of minutes, so a converter that
        cannot handle a particular mesh must not cost the caller that result.
        The caller falls back to uploading the OBJ and its sidecars.

        ``trimesh`` is imported inside the function for the same reason
        ``ultralytics`` is in ``InferenceService``: the API image does not install
        the ML stack, and this module has to stay importable there.
        """
        try:
            import trimesh

            # force="scene" keeps the material/texture binding from the .mtl -
            # that binding is what makes the exported GLB self-contained.
            scene = trimesh.load(mesh, file_type="obj", force="scene")
            payload = scene.export(file_type="glb") if scene is not None else None
        except Exception as exc:  # noqa: BLE001 - any converter failure means "no GLB"
            logger.warning(
                "Could not convert %s to GLB (%s); uploading the OBJ and its "
                "sidecars instead",
                mesh.name,
                exc,
            )
            return None

        if not payload:
            logger.warning(
                "GLB conversion of %s produced no data; uploading the OBJ instead",
                mesh.name,
            )
            return None

        target = mesh.with_suffix(".glb")
        target.write_bytes(payload)
        logger.info("Converted %s into %s (%d bytes)", mesh.name, target.name, len(payload))
        return target

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _find_mesh_asset(output_dir: Path) -> Path | None:
        """Locate the most usable mesh in the extracted ODM output.

        The order matters and is explicit, because ODM writes *two* textured
        meshes when the orthophoto stage runs: the real 3D one in
        ``odm_texturing/`` and a 2.5D (planar) one in ``odm_texturing_25d/``.
        A plain recursive glob would pick between them by filesystem order.

        1. the full-3D ``.glb`` (self-contained, no conversion needed)
        2. the full-3D ``.obj`` (+ its .mtl and texture)
        3. anything else, including the 2.5D mesh - loudly, as a last resort
        """
        stem = Path(settings.NODEODM_MESH_FILENAME).stem
        for candidate in (
            output_dir / MESH_3D_STAGE / f"{stem}.glb",
            output_dir / MESH_3D_STAGE / settings.NODEODM_MESH_FILENAME,
        ):
            if candidate.is_file():
                return candidate

        # Sorted, so the choice is reproducible across runs.
        for pattern in ("*.glb", "*.obj"):
            found = sorted(output_dir.rglob(pattern))
            if found:
                if MESH_25D_STAGE in str(found[0]):
                    logger.warning(
                        "Only ODM's 2.5D mesh (%s) is available - it is a planar "
                        "model, not a full 3D reconstruction",
                        found[0],
                    )
                return found[0]
        return None

    @staticmethod
    def _mesh_files(mesh: Path) -> list[Path]:
        stem = mesh.stem
        files = [
            sibling
            for sibling in mesh.parent.iterdir()
            if sibling.is_file()
            and sibling.suffix.lower() in MESH_SIDECAR_SUFFIXES
            and sibling.stem.startswith(stem.split(".")[0])
        ]
        # Always include the mesh itself, even if the stem heuristic missed it.
        if mesh not in files:
            files.append(mesh)
        return sorted(set(files))

    @staticmethod
    def _content_type(suffix: str) -> str:
        return {
            ".glb": "model/gltf-binary",
            ".obj": "model/obj",
            ".mtl": "model/mtl",
            ".png": "image/png",
        }.get(suffix.lower(), "image/jpeg")

    @staticmethod
    def _remove_task(task: Any) -> None:
        """Free the NodeODM disk/queue slot; failure here is not worth raising."""
        try:
            task.remove()
        except Exception:  # noqa: BLE001 - cleanup only
            logger.warning("Could not remove NodeODM task %s", getattr(task, "uuid", "?"))


__all__ = ["ProcessingStopped", "PhotogrammetryError", "PhotogrammetryService"]


# ------------------------------------------------------------ frame downscale
#: EXIF tags that hold pixel counts and so must follow a resize: OpenSfM reads
#: the image size from ExifImageWidth/Length before the pixels, and ODM derives
#: the sensor width from FocalPlaneX/YResolution (pixels per unit).
_EXIF_IFD = 0x8769
_PIXEL_X_DIMENSION = 0xA002
_PIXEL_Y_DIMENSION = 0xA003
_FOCAL_PLANE_X_RESOLUTION = 0xA20E
_FOCAL_PLANE_Y_RESOLUTION = 0xA20F


def _fit_frames(image_paths: Sequence[Path], workdir: Path, max_side: int) -> list[Path]:
    """Downscaled copies of the frames larger than ``max_side`` (see config).

    A copy keeps its original file name, because OpenSfM names each solved
    shot after its file and the 2D->3D mapping finds a frame's camera by that
    name. EXIF (with the pixel-count tags rescaled) and DJI's XMP (GPS
    altitude, gimbal angles) are carried over, since ODM reads both. A frame
    that cannot be resized is sent as it is.
    """
    if max_side <= 0:
        return list(image_paths)

    from PIL import Image

    out_dir = workdir / "odm_input"
    fitted: list[Path] = []
    resized = 0
    for path in image_paths:
        try:
            with Image.open(path) as image:
                width, height = image.size
                if max(width, height) <= max_side:
                    fitted.append(path)
                    continue
                scale = max_side / max(width, height)
                size = (max(1, round(width * scale)), max(1, round(height * scale)))

                exif = image.getexif()
                ifd = exif.get_ifd(_EXIF_IFD)
                if _PIXEL_X_DIMENSION in ifd:
                    ifd[_PIXEL_X_DIMENSION] = size[0]
                if _PIXEL_Y_DIMENSION in ifd:
                    ifd[_PIXEL_Y_DIMENSION] = size[1]
                for tag in (_FOCAL_PLANE_X_RESOLUTION, _FOCAL_PLANE_Y_RESOLUTION):
                    if tag in ifd:
                        ifd[tag] = float(ifd[tag]) * scale

                extra: dict[str, Any] = {}
                if image.info.get("xmp"):
                    extra["xmp"] = image.info["xmp"]
                if image.info.get("icc_profile"):
                    extra["icc_profile"] = image.info["icc_profile"]

                out_dir.mkdir(exist_ok=True)
                target = out_dir / path.name
                image.convert("RGB").resize(size, Image.Resampling.LANCZOS).save(
                    target, "JPEG", quality=95, exif=exif.tobytes(), **extra
                )
            fitted.append(target)
            resized += 1
        except Exception:  # noqa: BLE001 - an original frame is still a valid input
            logger.warning(
                "Could not downscale %s for NodeODM; sending it as is", path.name, exc_info=True
            )
            fitted.append(path)

    if resized:
        logger.info("Downscaled %d frame(s) to a %d px longest side for NodeODM", resized, max_side)
    return fitted
