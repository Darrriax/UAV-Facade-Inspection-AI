"""Project verified 2D defect masks onto a reconstructed building mesh.

Why this exists
---------------
The detector (and a human drawing a mask) reports one physical crack once per
overlapping frame. The 2D workspace already folds overlapping fragments on the
same frame into an ``object_index``; this service does the next step across
frames: it puts every mask on the surface, then merges same-class patches whose
points are close enough to be the same piece of damage.

Each frame's mask is projected **from its own camera** and kept where that
photo drew it. A group is then the union of its frames' decals, so the area a
photo marks is covered on the mesh - a long crack seen in several photos adds
their segments together instead of collapsing to whichever frame was picked as
a template.

Inputs come from these places:

* the defect rows (normalized polygon rings),
* the GLB's mesh triangles,
* the camera poses ODM solved, stored next to the model (``shots.geojson`` or
  OpenSfM's ``reconstruction.json``), found by the frame's file name,
* as a fallback, the original JPEG's EXIF/XMP (GPS position and DJI gimbal
  yaw/pitch/roll) together with the GLB's ``CESIUM_RTC`` centre.

The projection is deliberately done in the **worker**, not in the API. Draco
decoding, ``trimesh``, ``rtree`` and the triangle-level visibility pass are
worker-sized dependencies; the API only reads the resulting small triangle
patches. This also keeps the heavy work out of a request that has to answer the
3D page quickly.

Coordinate system
-----------------
ODM's georeferenced GLB keeps its vertices in a projected UTM frame, with a
``CESIUM_RTC`` translation. The browser renders those local coordinates as-is.
A solved pose from ``reconstruction.json`` is already in that frame; a pose
from EXIF is made by converting the photo's GPS to UTM and subtracting the GLB
centre. Z is altitude, matching the viewer's Z-up convention.

A sortie without GPS (UAV2K) gives a GLB with no ``CESIUM_RTC``: its mesh and
``reconstruction.json`` share OpenSfM's local frame, so the solved poses still
fit it, but the frame is not metric. The metre thresholds below then count in
reconstruction units, whose scale is arbitrary.

A frame with no solved pose and no usable EXIF (GPS, gimbal orientation, 35
mm-equivalent focal length) is skipped rather than guessed at: a wrong
projection is worse than an absent overlay, and the visible mesh remains useful.
"""

from __future__ import annotations

import json
import logging
import math
import re
import struct
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import numpy as np
from PIL import ExifTags, Image
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from app.core.exceptions import StorageError
from app.core.storage import StorageBackend
from app.db.models import Defect, DefectGroup3D, DefectMap3D, InspectionImage, Model3D
from app.repositories.defect_mapping import DefectGroup3DRepository
from app.repositories.model3d import Model3DRepository

logger = logging.getLogger(__name__)

#: Only the XMP/EXIF header is needed. DJI writes its XMP packet in the first
#: APP1 segment, long before the JPEG scan data.
_HEADER_BYTES = 256 * 1024

#: Pairwise distance at which two same-class patches are considered one
#: physical defect. The masks are hand-drawn and camera poses are approximate;
#: a long crack is covered by several photos, each seeing a different segment,
#: and neighbouring segments join here. This is a grouping tolerance, not a
#: measurement: same-class damage further apart than this stays a second defect.
_GROUP_DISTANCE_METERS = 0.3

#: Cap on the number of points per patch used for pairwise grouping. The
#: distance only needs the closest region; a representative sample is enough.
_GROUP_SAMPLE_LIMIT = 400

#: How much longer a decal edge may be on the surface than the same pixel
#: distance would be on a wall facing the camera, before the edge counts as a
#: bridge between two surfaces and its triangle is dropped.
#:
#: A mask that touches a silhouette has neighbouring pixels on the roof and on
#: the ground behind it; the triangle between them bridges the gap and turns a
#: thin crack into a wide band. Measured as a ratio, the test needs no unit:
#: a sortie without GPS is reconstructed at an arbitrary scale, and the former
#: absolute 1.5 m edge limit cut 98.5 % of the UAV2K masks' area away. A surface
#: seen at incidence angle a stretches an edge by up to 1/cos(a), so 8 still
#: keeps a wall seen 83 degrees off its normal; a silhouette jump is a depth
#: change of metres over a few pixels, a stretch in the hundreds or more.
#: Measured on 2026-12-02 over every candidate edge (UAV2K / Old building /
#: OldBuilding 30.11): 99 % stretch at most 1.8 / 5.9 / 5.2, while 0.3 / 0.9 /
#: 0.6 % exceed 8 and reach 29 / 334 / 599 at the 99.9th percentile. The old
#: absolute limits let 519 and 1400 such edges (stretch up to 647) through on
#: the two Old building projects.
_MAX_PATCH_STRETCH = 8.0

#: The mask interior is sampled on a pixel grid so the decal follows the
#: surface instead of spanning it with flat chords. The step adapts to the
#: mask: about 32 samples across, never finer than 8 px nor coarser than 16 px,
#: unless the mask is so large that this would exceed the point cap below.
_MASK_GRID_MIN_STEP_PX = 8.0
_MASK_GRID_MAX_STEP_PX = 16.0
_MASK_GRID_SAMPLES_ACROSS = 32.0
#: Upper bound on interior samples per ring: every sample is one ray, and the
#: worker casts them without Embree (see `_RAY_PAIR_BUDGET`).
_MASK_GRID_MAX_POINTS = 1500

#: Lift each decal vertex towards its source camera. A decal is a flat triangle
#: between three surface hits; a rough roof can rise above that plane between
#: them and hide the patch. Five centimetres is invisible at building scale but
#: keeps the annotation in front of the textured surface.
_DECAL_LIFT_METERS = 0.05

#: Focal length is normalized to a 36 mm full-frame width. A 24 mm-equivalent
#: DJI lens therefore gets the same horizontal field of view as a 24 mm lens on
#: a full-frame camera, independent of the sensor's physical width.
_FULL_FRAME_WIDTH_MM = 36.0

_XMP_VALUE = re.compile(r"""(?:drone-dji:)?{name}\s*=\s*["']([^"']+)""", re.IGNORECASE)


class DefectMappingError(RuntimeError):
    """The mesh or its georeference cannot be read, so no mapping is possible."""


@dataclass(frozen=True)
class MappingStats:
    """What one mapping pass wrote, for the worker log and the CLI."""

    model_3d_id: uuid.UUID | None
    total_defects: int
    mapped_defects: int
    groups: int
    skipped_defects: int


@dataclass(frozen=True)
class CameraMetadata:
    """Camera information present in one original frame."""

    latitude: float
    longitude: float
    altitude: float
    yaw: float
    pitch: float
    roll: float
    focal_35mm: float
    width: int
    height: int


@dataclass(frozen=True)
class CameraPose:
    """A camera in the mesh's local coordinate frame."""

    origin: np.ndarray
    forward: np.ndarray
    right: np.ndarray
    down: np.ndarray
    fx: float
    fy: float
    cx: float
    cy: float


#: How close a frame's EXIF position must be to a solved shot to *be* that shot.
#: Both values come from the same EXIF tag, so they agree to about a decimetre,
#: while frames along a facade are metres apart.
_SOLVED_MATCH_METERS = 1.0


@dataclass(frozen=True)
class SolvedCamera:
    """One bundle-adjusted shot: where it was taken and how it saw the scene.

    ``name`` is the shot's key in ``reconstruction.json``, the file name the
    frame was uploaded to ODM under. ``position`` is the shot's EXIF GPS
    position, ``None`` for a frame without GPS.
    """

    name: str
    position: np.ndarray | None
    pose: CameraPose


@dataclass
class MappedDefect:
    """One 2D defect projected onto the surface as a shaped decal.

    ``vertices`` and ``faces`` are a local triangle patch traced from the mask
    polygon itself, not a set of whole mesh triangles. That distinction is what
    keeps a thin crack thin: a roof mesh triangle can be metres wide, and
    painting every triangle the crack touches turns the crack into a roof-sized
    yellow slab.
    """

    defect: Defect
    pose: CameraPose
    rings: list[np.ndarray]
    points: np.ndarray
    vertices: np.ndarray
    faces: np.ndarray
    #: Trustworthiness of this frame's projection in [0, 1]: the cosine of the
    #: surface angle times the share of mask rays that reached the mesh.
    weight: float


@dataclass
class PreparedGroup:
    """A group ready to be written as one ``defect_groups_3d`` row."""

    defect_class: Any
    members: list[MappedDefect]
    vertices: list[list[float]]
    faces: list[list[int]]
    center: np.ndarray


class DefectMappingService:
    """Build and replace the 3D defect patches for a project's model."""

    def __init__(
        self,
        session: Session,
        image_storage: StorageBackend,
        model_storage: StorageBackend,
    ) -> None:
        self.session = session
        self.image_storage = image_storage
        self.model_storage = model_storage
        self.models = Model3DRepository(session)
        self.groups = DefectGroup3DRepository(session)

    # ------------------------------------------------------------------ public
    def rebuild(self, project_id: uuid.UUID) -> MappingStats:
        """Recompute every verified defect patch for the project's mesh.

        A successful pass replaces the previous groups atomically. A pass that
        cannot load the mesh raises before touching anything, so a transient
        storage or Draco failure leaves the last good overlay in place.
        """
        model = self.models.get_for_project(project_id)
        if model is None:
            return MappingStats(None, 0, 0, 0, 0)

        defects = self._verified_defects(project_id)
        if not defects:
            self._replace_groups(model, [])
            return MappingStats(model.id, 0, 0, 0, 0)

        with TemporaryDirectory(prefix=f"defect-map-{project_id}-") as directory:
            workdir = Path(directory)
            mesh_path = self._download_model(model, workdir)
            mesh = _load_mesh(mesh_path)
            center = _read_glb_rtc_center(mesh_path)

            # shots.geojson holds absolute UTM centres and is only usable
            # against the GLB's centre; ODM writes it for georeferenced runs.
            by_name = (
                _report_cameras(self.model_storage, model, workdir, center)
                if center is not None
                else {}
            )
            solved = (
                [] if by_name else _reconstruction_cameras(self.model_storage, model, workdir)
            )
            if not by_name and not solved and center is None:
                raise DefectMappingError(
                    "The GLB has no CESIUM_RTC centre and the model has no stored "
                    "reconstruction; its vertices cannot be related to the photos."
                )
            solved_by_name: dict[str, CameraPose] = {}
            for camera in solved:
                solved_by_name.setdefault(camera.name, camera.pose)
                solved_by_name.setdefault(Path(camera.name).stem, camera.pose)
            camera_cache: dict[uuid.UUID, CameraPose | None] = {}
            mapped: list[MappedDefect] = []
            for defect in defects:
                image = defect.image
                if image is None or not image.s3_path:
                    continue
                # The build uploads each frame under its storage key's file name,
                # and ODM keeps that name for the solved shot.
                frame_name = Path(image.s3_path).name
                named_pose = solved_by_name.get(frame_name) or solved_by_name.get(
                    Path(frame_name).stem
                )
                if by_name:
                    pose = by_name.get(frame_name)
                    if pose is None:
                        logger.warning(
                            "Skipping defect %s: frame %s has no solved camera in the "
                            "reconstruction",
                            defect.id,
                            Path(image.file_path).name,
                        )
                        continue
                elif named_pose is not None:
                    # Found by name in reconstruction.json: no EXIF needed.
                    pose = named_pose
                elif center is None:
                    logger.warning(
                        "Skipping defect %s: frame %s has no solved camera in the "
                        "reconstruction, and the model is not georeferenced",
                        defect.id,
                        Path(image.file_path).name,
                    )
                    continue
                else:
                    if image.id not in camera_cache:
                        camera_cache[image.id] = self._camera_for_image(image, center, workdir)
                    exif_pose = camera_cache[image.id]
                    if exif_pose is None:
                        logger.warning(
                            "Skipping defect %s: frame %s has no usable EXIF camera metadata",
                            defect.id,
                            Path(image.file_path).name,
                        )
                        continue
                    if solved:
                        camera = _closest_solved(solved, exif_pose.origin)
                        if camera is None:
                            logger.warning(
                                "Skipping defect %s: no solved camera was taken from the "
                                "position of frame %s",
                                defect.id,
                                Path(image.file_path).name,
                            )
                            continue
                        pose = camera.pose
                    else:
                        pose = exif_pose

                rings = _mask_rings_pixels(defect.mask_polygon, pose)
                if not rings:
                    continue
                vertices, faces = _project_mask_patch(mesh, pose, rings)
                if len(vertices) == 0 or len(faces) == 0:
                    logger.info("Skipping defect %s: its mask did not hit the mesh", defect.id)
                    continue
                mapped.append(
                    MappedDefect(
                        defect=defect,
                        pose=pose,
                        rings=rings,
                        points=np.asarray(vertices, dtype=float),
                        vertices=np.asarray(vertices, dtype=float),
                        faces=np.asarray(faces, dtype=int),
                        weight=_surface_weight(mesh, pose, rings),
                    )
                )

        groups = _prepare_groups(mapped)
        self._replace_groups(model, groups)
        # Draw each group's still for the PDF while the mesh is already parsed.
        # Best-effort: a report falls back to the schematic plan without it.
        self._store_views(project_id, model, mesh)

        mapped_count = sum(len(group.members) for group in groups)
        skipped = len(defects) - mapped_count
        logger.info(
            "Project %s: mapped %d/%d verified defect(s) into %d 3D group(s), %d skipped",
            project_id,
            mapped_count,
            len(defects),
            len(groups),
            skipped,
        )
        return MappingStats(model.id, len(defects), mapped_count, len(groups), skipped)

    # ----------------------------------------------------------------- private
    def _verified_defects(self, project_id: uuid.UUID) -> list[Defect]:
        """Every confirmed mask in the project, with its frame preloaded.

        Unverified detections are deliberately excluded: the 3D page is a view
        of the inspection result a reviewer signed off, not a second firehose of
        raw model fragments. The 2D workspace remains the place where those are
        reviewed.
        """
        statement = (
            select(Defect)
            .join(InspectionImage, Defect.image_id == InspectionImage.id)
            .where(
                InspectionImage.project_id == project_id,
                Defect.is_verified.is_(True),
                Defect.mask_polygon.is_not(None),
            )
            .options(selectinload(Defect.image))
            .order_by(Defect.created_at.asc(), Defect.id)
        )
        return list(self.session.execute(statement).scalars().all())

    def _store_views(self, project_id: uuid.UUID, model: Model3D, mesh: Any) -> int:
        """Render one still of the building per group, next to the model.

        Runs in the worker, which is the only image with the mesh, trimesh and
        numpy in one place. Every failure is logged and skipped: a missing still
        costs the PDF a picture, never the localization.
        """
        try:
            from app.services import mesh_view

            triangles = mesh_view.triangles_of(mesh)
        except Exception:  # noqa: BLE001 - drawing is optional
            logger.warning("Could not prepare the mesh for 3D views", exc_info=True)
            return 0

        written = 0
        for group in self.groups.list_for_model(model.id):
            key = mesh_view.defect_view_key(project_id, group.id)
            try:
                payload = mesh_view.render_view(
                    triangles,
                    defect=(group.center_x, group.center_y, group.center_z),
                    colour=mesh_view.VIEW_COLOURS.get(group.defect_class.value, (217, 119, 6)),
                )
                self.model_storage.upload_stream(BytesIO(payload), key, "image/png")
                written += 1
            except Exception:  # noqa: BLE001 - one picture, not the batch
                logger.warning("Could not draw the 3D view for group %s", group.id, exc_info=True)
        logger.info("Project %s: stored %d 3D view(s) for the report", project_id, written)
        return written

    def render_views(self, project_id: uuid.UUID) -> int:
        """Redraw the stored 3D views without remapping any defect.

        The mapping pass draws them as it goes; this exists for localizations
        produced before the drawing did, and for a mesh that changed underneath
        groups that did not.
        """
        model = self.models.get_for_project(project_id)
        if model is None:
            return 0
        with TemporaryDirectory(prefix=f"defect-views-{project_id}-") as directory:
            mesh_path = self._download_model(model, Path(directory))
            mesh = _load_mesh(mesh_path)
        return self._store_views(project_id, model, mesh)

    def _download_model(self, model: Model3D, workdir: Path) -> Path:
        return self.model_storage.download_to(
            model.s3_path, workdir / Path(model.s3_path).name
        )

    def _camera_for_image(
        self,
        image: InspectionImage,
        center: np.ndarray,
        workdir: Path,
    ) -> CameraPose | None:
        """Turn one frame's camera metadata into a world-space pose.

        The metadata comes from ``inspection_images.camera_metadata`` when it was
        read before; otherwise it is read now (see `frame_camera_metadata`) and
        stored on the row, which the final commit of the re-mapping persists. A
        frame without complete metadata is a skipped frame, not a failed run.
        """
        metadata = frame_camera_metadata(self.image_storage, image, workdir)
        if metadata is None:
            return None
        return _camera_pose(metadata, center)

    def _replace_groups(self, model: Model3D, groups: Sequence[PreparedGroup]) -> None:
        """Replace all localizations for one model in one transaction.

        A re-mapping reads the verified defects minutes before it writes (the
        geometry work happens in between), and a reviewer may delete one of them
        meanwhile. Writing a map row for a deleted defect used to fail the whole
        run on the foreign key. So the source defects are read again here, under
        a ``FOR SHARE`` lock that makes a concurrent delete wait for this short
        write instead of slipping in, and members that are gone are dropped (a
        group left with none is dropped too). The delete's own re-mapping, queued
        right after it, then brings the geometry up to date.
        """
        member_ids = {member.defect.id for group in groups for member in group.members}
        existing: set[uuid.UUID] = set()
        if member_ids:
            existing = set(
                self.session.execute(
                    select(Defect.id).where(Defect.id.in_(member_ids)).with_for_update(read=True)
                ).scalars()
            )
        vanished = member_ids - existing
        if vanished:
            logger.info(
                "Model %s: %d source defect(s) were deleted during the re-mapping; skipped",
                model.id,
                len(vanished),
            )
        groups = [
            PreparedGroup(
                defect_class=group.defect_class,
                members=[member for member in group.members if member.defect.id in existing],
                vertices=group.vertices,
                faces=group.faces,
                center=group.center,
            )
            for group in groups
        ]
        groups = [group for group in groups if group.members]

        # The links go with their groups (ON DELETE CASCADE).
        self.session.execute(
            delete(DefectGroup3D).where(DefectGroup3D.model_3d_id == model.id)
        )
        self.session.flush()

        for prepared in groups:
            group = DefectGroup3D(
                model_3d_id=model.id,
                defect_class=prepared.defect_class,
                center_x=float(prepared.center[0]),
                center_y=float(prepared.center[1]),
                center_z=float(prepared.center[2]),
                vertices=prepared.vertices,
                faces=prepared.faces,
            )
            self.session.add(group)
            self.session.flush()
            # One link per source mask: the group's provenance and its count.
            # A mask is in at most one group, but guard the key anyway.
            for defect_id in dict.fromkeys(member.defect.id for member in prepared.members):
                self.session.add(DefectMap3D(defect_id=defect_id, group_id=group.id))
        self.session.commit()


# ------------------------------------------------------------------ metadata
#: Marker stored for a frame whose header was read and holds no usable metadata.
_NO_METADATA: dict[str, Any] = {"missing": True}


def frame_camera_metadata(
    storage: StorageBackend, image: InspectionImage, workdir: Path
) -> CameraMetadata | None:
    """A frame's camera metadata: from the database if read before, else from the file.

    Reading the file fetches only the header (an HTTP Range request for the
    first `_HEADER_BYTES`), where DJI writes its XMP and EXIF; the full frame is
    downloaded only if the header alone cannot be parsed. The answer is stored
    on ``image.camera_metadata`` - including "no metadata", so such a frame is
    not read again - and persisted by the caller's commit. A download error is
    *not* stored: it may be transient.
    """
    cached = image.camera_metadata
    if cached is not None:
        if cached.get("missing"):
            return None
        try:
            return CameraMetadata(**cached)
        except TypeError:
            logger.warning("Stored camera metadata of image %s is malformed; re-reading", image.id)

    if not image.s3_path:
        return None
    path = workdir / f"frame-{image.id}{Path(image.s3_path).suffix}"
    try:
        read_head = getattr(storage, "read_head", None)
        if read_head is not None:
            path.write_bytes(read_head(image.s3_path, _HEADER_BYTES))
            metadata = _read_camera_metadata(path)
        else:
            metadata = None
        if metadata is None:
            storage.download_to(image.s3_path, path)
            metadata = _read_camera_metadata(path)
    except Exception:  # noqa: BLE001 - one unreadable frame must not sink the batch
        logger.warning("Could not read camera metadata from image %s", image.id, exc_info=True)
        return None
    image.camera_metadata = asdict(metadata) if metadata is not None else dict(_NO_METADATA)
    return metadata


def _read_camera_metadata(path: Path) -> CameraMetadata | None:
    """Read GPS, gimbal orientation and intrinsic information from one frame.

    DJI stores the useful values in XMP; standard EXIF supplies the resolution
    and the 35 mm-equivalent focal length. A frame missing any of the three
    required pieces (position, orientation, focal length) returns ``None``.
    """
    try:
        with path.open("rb") as handle:
            header = handle.read(_HEADER_BYTES)
    except OSError:
        return None

    start = header.find(b"<x:xmpmeta")
    end = header.find(b"</x:xmpmeta>")
    xmp = ""
    if start >= 0 and end > start:
        xmp = header[start : end + len(b"</x:xmpmeta>")].decode("utf-8", "replace")

    try:
        with Image.open(path) as image:
            width, height = image.size
            exif = image.getexif()
            exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
            gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
    except Exception:  # noqa: BLE001 - not an image / unreadable EXIF
        return None

    latitude = _float_or_none(_xmp_value(xmp, "GpsLatitude"))
    longitude = _float_or_none(_xmp_value(xmp, "GpsLongitude"))
    altitude = _float_or_none(_xmp_value(xmp, "AbsoluteAltitude"))
    yaw = _float_or_none(_xmp_value(xmp, "GimbalYawDegree"))
    pitch = _float_or_none(_xmp_value(xmp, "GimbalPitchDegree"))
    roll = _float_or_none(_xmp_value(xmp, "GimbalRollDegree")) or 0.0

    if latitude is None or longitude is None:
        latitude, longitude = _gps_from_exif(gps_ifd)
    if altitude is None:
        altitude = _altitude_from_exif(gps_ifd)

    # Old or non-DJI frames have no gimbal tag. There is no safe fallback: the
    # drone body's yaw is not the camera's yaw, and some of these photos are
    # oblique. Skipping is the honest result.
    if yaw is None or pitch is None or latitude is None or longitude is None:
        logger.info("Frame %s has no complete GPS/gimbal metadata", path.name)
        return None

    image_width = _int_or_none(exif_ifd.get(0xA002)) or width
    image_height = _int_or_none(exif_ifd.get(0xA003)) or height
    focal_35mm = _float_or_none(exif_ifd.get(0xA405))
    if focal_35mm is None or focal_35mm <= 0:
        logger.info("Frame %s has no 35 mm-equivalent focal length", path.name)
        return None

    return CameraMetadata(
        latitude=latitude,
        longitude=longitude,
        altitude=altitude,
        yaw=yaw,
        pitch=pitch,
        roll=roll,
        focal_35mm=focal_35mm,
        width=max(1, image_width),
        height=max(1, image_height),
    )


def _xmp_value(xmp: str, name: str) -> str | None:
    pattern = re.compile(_XMP_VALUE.pattern.format(name=re.escape(name)), re.IGNORECASE)
    match = pattern.search(xmp)
    return match.group(1).strip() if match else None


def _float_or_none(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_or_none(value: object) -> int | None:
    number = _float_or_none(value)
    return int(number) if number is not None else None


def _gps_from_exif(gps: dict[int, Any]) -> tuple[float | None, float | None]:
    """Read a WGS-84 coordinate from the GPS EXIF IFD."""
    latitude = _dms_to_decimal(gps.get(2))
    longitude = _dms_to_decimal(gps.get(4))
    if latitude is None or longitude is None:
        return None, None
    if str(gps.get(1, "N")).upper() == "S":
        latitude = -latitude
    if str(gps.get(3, "E")).upper() == "W":
        longitude = -longitude
    return latitude, longitude


def _altitude_from_exif(gps: dict[int, Any]) -> float | None:
    altitude = _float_or_none(gps.get(6))
    if altitude is None:
        return None
    # GPSAltitudeRef 1 means "below sea level".
    reference = gps.get(5)
    if reference in (b"\x01", 1):
        altitude = -altitude
    return altitude


def _dms_to_decimal(value: object) -> float | None:
    if not isinstance(value, (tuple, list)) or len(value) < 3:
        return None
    try:
        degrees, minutes, seconds = (float(part) for part in value[:3])
    except (TypeError, ValueError):
        return None
    return degrees + minutes / 60.0 + seconds / 3600.0


# --------------------------------------------------------------- georeference
def _read_glb_rtc_center(path: Path) -> np.ndarray | None:
    """Read the ``CESIUM_RTC`` translation from a GLB, when it is georeferenced.

    ODM's georeferenced GLB writes a projected UTM centre here. A small centre
    (or no extension at all) means the mesh is in a local, arbitrary frame; we
    cannot relate that to GPS and return ``None``.
    """
    try:
        with path.open("rb") as handle:
            header = handle.read(12)
            if len(header) < 12:
                return None
            magic, version, length = struct.unpack("<III", header)
            if magic != 0x46546C67 or version != 2:
                return None
            offset = 12
            document: dict[str, Any] | None = None
            while offset + 8 <= min(length, path.stat().st_size):
                chunk_length, chunk_type = struct.unpack("<II", handle.read(8))
                offset += 8
                data = handle.read(chunk_length)
                offset += chunk_length
                if chunk_type == 0x4E4F534A:
                    document = json.loads(data.decode("utf-8"))
                    break
    except (OSError, ValueError, struct.error, json.JSONDecodeError):
        return None

    if document is None:
        return None
    extensions = document.get("extensions") or {}
    center = (extensions.get("CESIUM_RTC") or {}).get("center")
    if not isinstance(center, (list, tuple)) or len(center) < 2:
        return None
    try:
        values = [float(component) for component in center[:3]]
    except (TypeError, ValueError):
        return None
    while len(values) < 3:
        values.append(0.0)
    point = np.asarray(values, dtype=float)
    # UTM eastings/northings are six- or seven-digit metres. A tiny triple is a
    # local viewer origin, not a geographic anchor.
    if abs(point[0]) < 100_000 or abs(point[1]) < 100_000:
        return None
    return point


def _utm_forward(latitude: float, longitude: float) -> tuple[float, float]:
    """WGS-84 latitude/longitude to UTM easting/northing.

    A small standard implementation instead of a pyproj dependency: the worker
    only needs one projection and the formula is self-contained. The zone is
    derived from the longitude, which is appropriate here because every frame
    of an inspection is within a few hundred metres of the same building.
    """
    a = 6_378_137.0
    f = 1.0 / 298.257_223_563
    e2 = f * (2.0 - f)
    ep2 = e2 / (1.0 - e2)
    k0 = 0.9996

    zone = int(math.floor((longitude + 180.0) / 6.0)) + 1
    central_meridian = math.radians(-183.0 + 6.0 * zone)
    lat = math.radians(latitude)
    lon = math.radians(longitude)

    n = a / math.sqrt(1.0 - e2 * math.sin(lat) ** 2)
    t = math.tan(lat) ** 2
    c = ep2 * math.cos(lat) ** 2
    a_term = math.cos(lat) * (lon - central_meridian)

    e4 = e2 * e2
    e6 = e4 * e2
    m = a * (
        (1.0 - e2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0) * lat
        - (3.0 * e2 / 8.0 + 3.0 * e4 / 32.0 + 45.0 * e6 / 1024.0) * math.sin(2.0 * lat)
        + (15.0 * e4 / 256.0 + 45.0 * e6 / 1024.0) * math.sin(4.0 * lat)
        - (35.0 * e6 / 3072.0) * math.sin(6.0 * lat)
    )

    easting = k0 * n * (
        a_term
        + (1.0 - t + c) * a_term**3 / 6.0
        + (5.0 - 18.0 * t + t * t + 72.0 * c - 58.0 * ep2) * a_term**5 / 120.0
    ) + 500_000.0
    northing = k0 * (
        m
        + n
        * math.tan(lat)
        * (
            a_term**2 / 2.0
            + (5.0 - t + 9.0 * c + 4.0 * c * c) * a_term**4 / 24.0
            + (61.0 - 58.0 * t + t * t + 600.0 * c - 330.0 * ep2)
            * a_term**6
            / 720.0
        )
    )
    if latitude < 0:
        northing += 10_000_000.0
    return easting, northing


def _camera_pose(metadata: CameraMetadata, center: np.ndarray) -> CameraPose | None:
    """Turn a frame's GPS + gimbal angles into a camera in model coordinates."""
    easting, northing = _utm_forward(metadata.latitude, metadata.longitude)
    origin = np.asarray(
        [easting - center[0], northing - center[1], metadata.altitude - center[2]],
        dtype=float,
    )

    yaw = math.radians(metadata.yaw)
    pitch = math.radians(metadata.pitch)
    roll = math.radians(metadata.roll)
    forward = np.asarray(
        [
            math.sin(yaw) * math.cos(pitch),
            math.cos(yaw) * math.cos(pitch),
            math.sin(pitch),
        ],
        dtype=float,
    )
    right0 = np.asarray([math.cos(yaw), -math.sin(yaw), 0.0], dtype=float)
    down0 = np.cross(forward, right0)
    down0 /= np.linalg.norm(down0)
    right = right0 * math.cos(roll) + down0 * math.sin(roll)
    down = -right0 * math.sin(roll) + down0 * math.cos(roll)

    focal_px = metadata.focal_35mm / _FULL_FRAME_WIDTH_MM * metadata.width
    if not np.isfinite(focal_px) or focal_px <= 0:
        return None
    return CameraPose(
        origin=origin,
        forward=forward,
        right=right,
        down=down,
        fx=focal_px,
        fy=focal_px,
        cx=metadata.width / 2.0,
        cy=metadata.height / 2.0,
    )


def _report_cameras(
    storage: StorageBackend,
    model: Model3D,
    workdir: Path,
    center: np.ndarray,
) -> dict[str, CameraPose]:
    """Solved poses from ODM's ``shots.geojson``, keyed by frame file name.

    This is what the worker stores since 2026-12-01 (see
    ``photogrammetry.RECONSTRUCTION_FILES``). Each feature carries the shot's
    bundle-adjusted centre in absolute UTM and its world-to-camera rotation in
    the mesh's frame, so the centre minus the GLB's ``CESIUM_RTC`` centre is the
    camera in mesh coordinates. Frames are matched by file name, not position:
    the solved centre differs from the EXIF one by decimetres, about as much as
    two neighbouring frames of a hovering sortie.

    ``{}`` means the model has no such file (built earlier); a file that exists
    but does not parse fails the rebuild, as in `_reconstruction_cameras`.
    """
    prefix = str(Path(model.s3_path).parent)
    try:
        shots_path = storage.download_to(f"{prefix}/shots.geojson", workdir / "shots.geojson")
    except StorageError:
        return {}
    try:
        cameras_path = storage.download_to(f"{prefix}/cameras.json", workdir / "cameras.json")
    except StorageError as exc:
        raise DefectMappingError(
            f"Model {model.id} stores shots.geojson but no cameras.json"
        ) from exc

    try:
        features = json.loads(shots_path.read_text(encoding="utf-8")).get("features")
        cameras = json.loads(cameras_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError) as exc:
        raise DefectMappingError(
            f"The stored camera files for model {model.id} are not valid: {exc}"
        ) from exc
    if not isinstance(features, list) or not features:
        raise DefectMappingError(f"Model {model.id}: shots.geojson contains no shots")
    if not isinstance(cameras, dict) or not cameras:
        raise DefectMappingError(f"Model {model.id}: cameras.json is empty or not an object")

    _warn_about_distortion(model, cameras)

    poses: dict[str, CameraPose] = {}
    unusable: list[str] = []
    for feature in features:
        properties = feature.get("properties") if isinstance(feature, dict) else None
        if not isinstance(properties, dict):
            unusable.append("feature without properties")
            continue
        name = str(properties.get("filename"))
        try:
            rotation = np.asarray(properties["rotation"], dtype=float)
            position = np.asarray(properties["translation"], dtype=float).reshape(3)
            # ODM names a shot's camera with a "v2 " prefix that cameras.json lacks.
            camera = str(properties["camera"])
            if camera not in cameras:
                camera = camera.removeprefix("v2 ")
            # `_shot_pose` takes OpenSfM's ``x_cam = R x_world + t``; here the
            # centre C is given, and t = -R C.
            matrix = _rotation_from_axis_angle(rotation.reshape(3))
            shot = {
                "camera": camera,
                "rotation": rotation.tolist(),
                "translation": (-(matrix @ (position - center))).tolist(),
            }
            poses[name] = _shot_pose(shot, cameras)
        except KeyError as exc:
            unusable.append(f"{name}: missing {exc}")
        except (TypeError, ValueError) as exc:
            unusable.append(f"{name}: {exc}")

    if unusable:
        logger.warning(
            "Model %s: %d of %d solved shot(s) are unusable (%s%s)",
            model.id,
            len(unusable),
            len(features),
            "; ".join(unusable[:5]),
            "; ..." if len(unusable) > 5 else "",
        )
    if not poses:
        raise DefectMappingError(
            f"Model {model.id}: none of the {len(features)} solved shots could be turned "
            f"into a camera pose ({'; '.join(unusable[:3])})"
        )
    logger.info("Model %s: loaded %d solved camera pose(s)", model.id, len(poses))
    return poses


def _reconstruction_cameras(
    storage: StorageBackend,
    model: Model3D,
    workdir: Path,
) -> list[SolvedCamera]:
    """The solved camera poses stored next to a model, or ``[]`` when it has none.

    ODM's ``reconstruction.json`` holds every shot after bundle adjustment, in
    the same frame as the exported mesh (``export_geocoords`` subtracts the UTM
    offsets that the GLB's ``CESIUM_RTC`` centre repeats), and
    ``camera_models.json`` holds the intrinsics. Projecting a mask through these
    poses reproduces the surface the photo actually shows; EXIF GPS and gimbal
    angles are a per-frame estimate and land a metre away. Each pose keeps the
    shot's key, which is the file name the frame was uploaded under, and its
    EXIF GPS position when it has one: the caller matches a frame by name and
    falls back to the position.

    A model with no stored files is not an error: it predates this path, and the
    caller falls back to EXIF. Files that exist but do not parse *are* an error.
    Falling back there would silently draw every mask in the wrong place, which
    is worse than failing the rebuild and keeping the last good overlay.
    """
    prefix = str(Path(model.s3_path).parent)
    try:
        shots_path = storage.download_to(
            f"{prefix}/reconstruction.json", workdir / "reconstruction.json"
        )
    except StorageError:
        logger.info(
            "Model %s has no stored reconstruction; masks fall back to EXIF poses", model.id
        )
        return []

    try:
        cameras_path = storage.download_to(
            f"{prefix}/camera_models.json", workdir / "camera_models.json"
        )
    except StorageError as exc:
        raise DefectMappingError(
            f"Model {model.id} stores reconstruction.json but no camera_models.json"
        ) from exc

    try:
        reconstructions = json.loads(shots_path.read_text(encoding="utf-8"))
        camera_models = json.loads(cameras_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DefectMappingError(
            f"The stored camera files for model {model.id} are not valid JSON: {exc}"
        ) from exc

    if not isinstance(reconstructions, list):
        raise DefectMappingError(
            f"Model {model.id}: reconstruction.json must hold a list of reconstructions, "
            f"found {type(reconstructions).__name__}"
        )
    if not reconstructions:
        raise DefectMappingError(f"Model {model.id}: reconstruction.json is empty")
    # OpenSfM splits a sortie it cannot connect into several reconstructions,
    # each in its own frame; without GPS nothing ties them together (UAV2K:
    # 6). ODM densifies and meshes only the first, the largest
    # (``undistort.run_dataset(..., 0, ...)`` in ODM's ``opendm/osfm.py``), so
    # only its shots are in the mesh's frame. Frames of the other parts are
    # left to the per-frame fallback.
    if len(reconstructions) > 1:
        dropped = sum(
            len(part.get("shots") or {}) for part in reconstructions[1:] if isinstance(part, dict)
        )
        logger.warning(
            "Model %s: reconstruction.json holds %d reconstructions; using the first, "
            "which the mesh was built from, and ignoring %d shot(s) of the others",
            model.id,
            len(reconstructions),
            dropped,
        )
    shots = reconstructions[0].get("shots") if isinstance(reconstructions[0], dict) else None
    if not isinstance(shots, dict) or not shots:
        raise DefectMappingError(f"Model {model.id}: reconstruction.json contains no shots")
    if not isinstance(camera_models, dict) or not camera_models:
        raise DefectMappingError(
            f"Model {model.id}: camera_models.json is empty or not an object"
        )

    _warn_about_distortion(model, camera_models)

    solved: list[SolvedCamera] = []
    unusable: list[str] = []
    for identifier, shot in shots.items():
        try:
            pose = _shot_pose(shot, camera_models)
            gps = shot.get("gps_position")
            position = None if gps is None else np.asarray(gps, dtype=float).reshape(3)
        except KeyError as exc:
            unusable.append(f"{identifier}: missing {exc}")
            continue
        except (TypeError, ValueError) as exc:
            unusable.append(f"{identifier}: {exc}")
            continue
        solved.append(SolvedCamera(name=str(identifier), position=position, pose=pose))

    if unusable:
        logger.warning(
            "Model %s: %d of %d reconstructed shot(s) are unusable (%s%s)",
            model.id,
            len(unusable),
            len(shots),
            "; ".join(unusable[:5]),
            "; ..." if len(unusable) > 5 else "",
        )
    if not solved:
        raise DefectMappingError(
            f"Model {model.id}: none of the {len(shots)} reconstructed shots could be "
            f"turned into a camera pose ({'; '.join(unusable[:3])})"
        )
    logger.info("Model %s: loaded %d solved camera pose(s)", model.id, len(solved))
    return solved


def _warn_about_distortion(model: Model3D, cameras: dict[str, Any]) -> None:
    """Say loudly that distortion in the stored cameras is not being applied."""
    distorted: dict[str, str] = {}
    for identifier, camera in cameras.items():
        if not isinstance(camera, dict):
            continue
        try:
            values = {
                name: float(camera.get(name, 0.0) or 0.0)
                for name in ("k1", "k2", "k3", "p1", "p2")
            }
        except (TypeError, ValueError):
            continue
        if any(abs(value) > 1e-6 for value in values.values()):
            distorted[str(identifier)] = ", ".join(
                f"{name}={value:g}" for name, value in values.items()
            )
    if distorted:
        logger.warning(
            "Model %s: the stored cameras carry lens distortion that the pinhole "
            "projection ignores, so masks near the frame edges may be off (%s)",
            model.id,
            "; ".join(f"{identifier}: {values}" for identifier, values in distorted.items()),
        )


def _shot_pose(shot: Any, cameras: dict[str, Any]) -> CameraPose:
    """One OpenSfM shot as a world-space pinhole in the model's own frame.

    Raises ``ValueError`` naming the bad field rather than returning ``None``:
    the caller aggregates those reasons, so a file in an unexpected format fails
    the rebuild loudly instead of drawing masks in the wrong place.
    """
    if not isinstance(shot, dict):
        raise ValueError(f"shot is {type(shot).__name__}, not an object")
    camera = cameras.get(str(shot.get("camera")))
    if not isinstance(camera, dict):
        raise ValueError(f"camera {shot.get('camera')!r} is not in camera_models.json")
    rotation = np.asarray(shot.get("rotation"), dtype=float)
    translation = np.asarray(shot.get("translation"), dtype=float)
    if rotation.shape != (3,):
        raise ValueError(
            f"rotation must be an axis-angle vector of 3 values, found {rotation.size}"
        )
    if translation.shape != (3,):
        raise ValueError(f"translation must hold 3 values, found {translation.size}")
    try:
        width = int(camera["width"])
        height = int(camera["height"])
        focal_x = float(camera["focal_x"])
        focal_y = float(camera["focal_y"])
        centre_x = float(camera.get("c_x", 0.0))
        centre_y = float(camera.get("c_y", 0.0))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"camera {shot.get('camera')!r} is incomplete: {exc}") from exc
    if width <= 0 or height <= 0 or focal_x <= 0 or focal_y <= 0:
        raise ValueError(f"camera {shot.get('camera')!r} has a non-positive size or focal")

    matrix = _rotation_from_axis_angle(rotation)
    # ``camera_models.json`` stores the focal and principal point as fractions
    # of the image size; both focals are relative to the width, so square pixels
    # stay square on a 4:3 frame. OpenSfM's world-to-camera transform is
    # ``x_cam = R x_world + t`` and its camera looks along +Z with +X right and
    # +Y down, which is the basis ``CameraPose`` expects; its centre is -R^T t.
    return CameraPose(
        origin=-(matrix.T @ translation),
        forward=matrix.T @ np.asarray([0.0, 0.0, 1.0]),
        right=matrix.T @ np.asarray([1.0, 0.0, 0.0]),
        down=matrix.T @ np.asarray([0.0, 1.0, 0.0]),
        fx=focal_x * width,
        fy=focal_y * width,
        cx=width / 2.0 + centre_x * width,
        cy=height / 2.0 + centre_y * height,
    )


def _rotation_from_axis_angle(vector: np.ndarray) -> np.ndarray:
    """OpenSfM writes a shot's rotation as an axis-angle vector; rotate with it."""
    angle = float(np.linalg.norm(vector))
    if angle < 1e-12:
        return np.eye(3)
    axis = vector / angle
    skew = np.asarray(
        [
            [0.0, -axis[2], axis[1]],
            [axis[2], 0.0, -axis[0]],
            [-axis[1], axis[0], 0.0],
        ]
    )
    return np.eye(3) + np.sin(angle) * skew + (1.0 - np.cos(angle)) * (skew @ skew)


def _closest_solved(
    solved: Sequence[SolvedCamera], position: np.ndarray
) -> SolvedCamera | None:
    """The shot taken from ``position``, within a metre, or ``None``.

    The fallback for a frame whose file name is not among the shots: the
    position both sides read from the same EXIF tag identifies it instead.
    """
    solved = [camera for camera in solved if camera.position is not None]
    if not solved:
        return None
    positions = np.asarray([camera.position for camera in solved])
    distances = np.linalg.norm(positions - position, axis=1)
    index = int(np.argmin(distances))
    if float(distances[index]) > _SOLVED_MATCH_METERS:
        return None
    return solved[index]


# ------------------------------------------------------------------- geometry
def _load_mesh(path: Path) -> Any:
    """Load and flatten the GLB into one triangle mesh.

    ODM emits one glTF primitive per material, so the scene has several
    geometries. Ray casting and triangle ids need one indexed mesh; the texture
    bindings are irrelevant for geometry and are dropped by concatenation.
    """
    try:
        import trimesh
    except ImportError as exc:  # pragma: no cover - only in a worker image without ML deps
        raise DefectMappingError("trimesh is not installed in this worker image") from exc

    try:
        scene = trimesh.load(path, force="scene")
        geometries = list(scene.geometry.values())
        if not geometries:
            raise DefectMappingError("the GLB contains no mesh geometries")
        mesh = trimesh.util.concatenate(geometries)
    except DefectMappingError:
        raise
    except Exception as exc:  # noqa: BLE001 - converter/decoder errors are all mapping failures
        raise DefectMappingError(f"the GLB could not be decoded: {exc}") from exc
    if len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise DefectMappingError("the GLB contains an empty mesh")
    return mesh


def _mask_rings_pixels(mask: object, pose: CameraPose) -> list[np.ndarray]:
    """Normalized mask rings as pixel arrays for this camera's frame.

    A legacy flat ring is accepted as one ring, matching the API's own
    normalisation. Rings shorter than three points are ignored, since they
    enclose no area.
    """
    if not isinstance(mask, (list, tuple)) or not mask:
        return []
    first = mask[0]
    raw_rings: Sequence[Any] = [mask] if isinstance(first, dict) else list(mask)
    rings: list[np.ndarray] = []
    for raw in raw_rings:
        if not isinstance(raw, (list, tuple)):
            continue
        points: list[tuple[float, float]] = []
        for point in raw:
            if not isinstance(point, dict):
                continue
            try:
                points.append(
                    (
                        float(point["x"]) * pose.cx * 2.0,
                        float(point["y"]) * pose.cy * 2.0,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        if len(points) >= 3:
            rings.append(np.asarray(points, dtype=float))
    return rings


def _rays_from_pixels(pixels: np.ndarray, pose: CameraPose) -> np.ndarray:
    """Unit camera rays through pixel coordinates."""
    if len(pixels) == 0:
        return np.empty((0, 3), dtype=float)
    u = (pixels[:, 0] - pose.cx) / pose.fx
    v = (pixels[:, 1] - pose.cy) / pose.fy
    directions = pose.forward + u[:, None] * pose.right + v[:, None] * pose.down
    norms = np.linalg.norm(directions, axis=1)
    return directions / np.maximum(norms[:, None], 1e-12)


def _project_mask_patch(
    mesh: Any,
    pose: CameraPose,
    rings: Sequence[np.ndarray],
) -> tuple[np.ndarray, np.ndarray]:
    """Project the mask polygons onto the surface as a decal.

    The triangles come from the mask, not from the mesh: each ring is
    triangulated in image space (its outline plus a grid of interior samples,
    see `_mask_mesh_2d`), every vertex is ray-cast to the first visible
    surface, and the triangles are lifted to 3D. A thin crack therefore
    remains a thin strip even when the reconstruction uses metre-wide
    triangles, and a large spall follows the relief of the wall rather than
    spanning it with flat chords that sink into a rough mesh.

    Triangles with a vertex that missed the mesh, or an edge stretched like a
    bridge across a silhouette (`_filter_stretched_triangles`), are dropped;
    the rest of the mask is kept.
    """
    all_vertices: list[np.ndarray] = []
    all_faces: list[np.ndarray] = []
    offset = 0
    for ring in rings:
        ring = _clean_ring(ring)
        if len(ring) < 3:
            continue
        pixels, faces = _mask_mesh_2d(ring)
        if len(faces) == 0:
            continue
        hits = _raycast_pixels(mesh, pose, pixels)
        patch = _filter_stretched_triangles(pose, pixels, hits, faces)
        if patch is None:
            continue
        local, local_faces = patch
        all_vertices.append(local)
        all_faces.append(local_faces + offset)
        offset += len(local)

    if not all_vertices:
        return np.empty((0, 3), dtype=float), np.empty((0, 3), dtype=int)
    return np.vstack(all_vertices), np.vstack(all_faces).astype(int)


def _mask_mesh_2d(ring: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Triangulate one mask ring in pixels: its outline plus interior samples.

    The outline is densified to the grid step, so a long straight mask edge
    is also followed across the relief, and interior samples closer than half
    a step to the outline are left out, so no sliver triangles form against
    it. The points are Delaunay-triangulated and a triangle is kept when its
    centroid lies inside the ring (even-odd, so a self-intersecting ring
    behaves like its filled drawing). A thin crack gets no interior samples
    and is triangulated from its outline alone, as before.

    Falls back to ear clipping of the outline if Qhull rejects the points.
    """
    area = abs(_signed_area(ring))
    if area < 1e-9:
        return np.empty((0, 2)), np.empty((0, 3), dtype=int)
    step = float(
        np.clip(
            math.sqrt(area) / _MASK_GRID_SAMPLES_ACROSS,
            _MASK_GRID_MIN_STEP_PX,
            _MASK_GRID_MAX_STEP_PX,
        )
    )
    step = max(step, math.sqrt(area / _MASK_GRID_MAX_POINTS))

    outline = _densify_ring(ring, step)
    low = ring.min(axis=0) + step / 2.0
    high = ring.max(axis=0)
    xs = np.arange(low[0], high[0], step)
    ys = np.arange(low[1], high[1], step)
    if len(xs) and len(ys):
        grid = np.stack(np.meshgrid(xs, ys), axis=-1).reshape(-1, 2)
        grid = grid[_points_in_ring(grid, ring)]
        if len(grid):
            grid = grid[_distance_to_ring(grid, ring) >= step / 2.0]
    else:
        grid = np.empty((0, 2))
    pixels = np.vstack([outline, grid]) if len(grid) else outline

    try:
        from scipy.spatial import Delaunay, QhullError

        triangles = Delaunay(pixels).simplices
    except (ImportError, QhullError, ValueError):
        faces = np.asarray(_triangulate_ring(ring), dtype=int).reshape(-1, 3)
        return ring, faces
    centroids = pixels[triangles].mean(axis=1)
    faces = triangles[_points_in_ring(centroids, ring)]
    return pixels, np.asarray(faces, dtype=int).reshape(-1, 3)


def _densify_ring(ring: np.ndarray, step: float) -> np.ndarray:
    """The ring with points inserted so no outline segment is longer than ``step``."""
    following = np.roll(ring, -1, axis=0)
    lengths = np.linalg.norm(following - ring, axis=1)
    pieces: list[np.ndarray] = []
    for start, end, length in zip(ring, following, lengths):
        count = max(1, int(math.ceil(length / step)))
        fractions = np.arange(count, dtype=float)[:, None] / count
        pieces.append(start + (end - start) * fractions)
    return np.vstack(pieces)


#: Points per chunk for the point-versus-outline tests below, so a large mask
#: never builds a points x segments matrix of hundreds of megabytes.
_RING_TEST_CHUNK = 512


def _points_in_ring(points: np.ndarray, ring: np.ndarray) -> np.ndarray:
    """Even-odd point-in-polygon test for many points against one ring."""
    first = ring
    second = np.roll(ring, -1, axis=0)
    inside = np.zeros(len(points), dtype=bool)
    for start in range(0, len(points), _RING_TEST_CHUNK):
        chunk = points[start : start + _RING_TEST_CHUNK]
        x = chunk[:, 0:1]
        y = chunk[:, 1:2]
        straddles = (first[:, 1] > y) != (second[:, 1] > y)
        dy = second[:, 1] - first[:, 1]
        with np.errstate(divide="ignore", invalid="ignore"):
            crossing_x = first[:, 0] + (y - first[:, 1]) * (second[:, 0] - first[:, 0]) / dy
        crossings = straddles & (x < crossing_x)
        inside[start : start + len(chunk)] = crossings.sum(axis=1) % 2 == 1
    return inside


def _distance_to_ring(points: np.ndarray, ring: np.ndarray) -> np.ndarray:
    """Distance in pixels from each point to the nearest outline segment."""
    first = ring
    segment = np.roll(ring, -1, axis=0) - ring
    lengths = np.maximum((segment**2).sum(axis=1), 1e-12)
    distances = np.empty(len(points))
    for start in range(0, len(points), _RING_TEST_CHUNK):
        chunk = points[start : start + _RING_TEST_CHUNK]
        relative = chunk[:, None, :] - first[None, :, :]
        along = np.clip((relative * segment).sum(axis=2) / lengths, 0.0, 1.0)
        nearest = relative - along[..., None] * segment
        distances[start : start + len(chunk)] = np.sqrt((nearest**2).sum(axis=2)).min(axis=1)
    return distances


def _filter_stretched_triangles(
    pose: CameraPose,
    pixels: np.ndarray,
    hits: np.ndarray,
    faces: np.ndarray,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Drop silhouette bridges, then pack only the vertices the patch uses.

    An edge's stretch is its length on the surface divided by the length the
    same two rays would span at their mean depth on a wall facing the camera.
    On one surface it is about 1/cos of the incidence angle; across a
    silhouette, where one ray hits the roof and its neighbour the ground
    behind, it is the depth jump over a few pixels' width, orders of magnitude
    more. The test is a ratio, so it holds at any reconstruction scale, and it
    replaces the former absolute edge and Z-span limits: those were in metres,
    and the Z one also assumed Z is up, which is false for a reconstruction
    without GPS. Triangles with a vertex that missed the mesh are dropped too.
    """
    valid = np.isfinite(hits).all(axis=1)
    faces = faces[valid[faces].all(axis=1)]
    if len(faces) == 0:
        return None

    directions = _rays_from_pixels(pixels, pose)
    depth = np.linalg.norm(hits - pose.origin, axis=1)
    starts = faces.reshape(-1)
    ends = np.roll(faces, -1, axis=1).reshape(-1)
    cosine = np.clip(np.einsum("ij,ij->i", directions[starts], directions[ends]), -1.0, 1.0)
    expected = (depth[starts] + depth[ends]) * np.sin(np.arccos(cosine) / 2.0)
    actual = np.linalg.norm(hits[starts] - hits[ends], axis=1)
    stretch = actual / np.maximum(expected, 1e-12)
    keep = (stretch <= _MAX_PATCH_STRETCH).reshape(-1, 3).all(axis=1)
    kept = faces[keep]
    if len(kept) == 0:
        return None

    used, local_faces = np.unique(kept, return_inverse=True)
    return hits[used], local_faces.reshape(-1, 3).astype(int)


def _clean_ring(ring: np.ndarray) -> np.ndarray:
    """Remove a repeated closing point and consecutive duplicates."""
    points = np.asarray(ring, dtype=float)
    if len(points) > 1 and np.allclose(points[0], points[-1]):
        points = points[:-1]
    if len(points) <= 1:
        return points
    keep = np.ones(len(points), dtype=bool)
    keep[1:] = np.linalg.norm(np.diff(points, axis=0), axis=1) > 1e-6
    return points[keep]


#: Upper bound on ray x triangle pairs handed to trimesh in one call.
#:
#: The worker has no Embree, so trimesh's pure-Python intersector first lists,
#: for every ray, each triangle whose box meets the ray's box - and keeps the
#: whole list for all rays in memory at once, as Python ints and then several
#: float arrays per pair. A ray that grazes the facade has a box spanning most
#: of the mesh, so one mask ring of ~1600 points against a few hundred thousand
#: triangles asks for hundreds of millions of pairs: on 2026-11-30 that is how a
#: re-mapping took the 7.75 GB Docker VM and was killed. Casting the same rays in
#: slices gives identical hits (each ray is independent) with bounded memory.
_RAY_PAIR_BUDGET = 2_000_000


def _first_hits(
    mesh: Any, origin: np.ndarray, directions: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``mesh.ray.intersects_location(..., multiple_hits=False)`` in slices.

    Returns ``(locations, ray_indices, triangle_indices)`` with ray indices into
    the full ``directions`` array, like the single call it replaces.
    """
    step = max(1, _RAY_PAIR_BUDGET // max(1, len(mesh.faces)))
    locations: list[np.ndarray] = []
    ray_indices: list[np.ndarray] = []
    triangle_indices: list[np.ndarray] = []
    for start in range(0, len(directions), step):
        chunk = directions[start : start + step]
        hit_locations, hit_rays, hit_triangles = mesh.ray.intersects_location(
            np.tile(origin, (len(chunk), 1)), chunk, multiple_hits=False
        )
        locations.append(np.asarray(hit_locations, dtype=float).reshape(-1, 3))
        ray_indices.append(np.asarray(hit_rays, dtype=int) + start)
        triangle_indices.append(np.asarray(hit_triangles, dtype=int))
    if not locations:
        return np.empty((0, 3)), np.empty(0, dtype=int), np.empty(0, dtype=int)
    return np.vstack(locations), np.concatenate(ray_indices), np.concatenate(triangle_indices)


def _raycast_pixels(mesh: Any, pose: CameraPose, pixels: np.ndarray) -> np.ndarray:
    """First surface hit for each pixel, with NaN rows for missed rays."""
    directions = _rays_from_pixels(pixels, pose)
    if len(directions) == 0:
        return np.empty((0, 3), dtype=float)
    locations, ray_indices, _ = _first_hits(mesh, pose.origin, directions)
    hits = np.full((len(pixels), 3), np.nan, dtype=float)
    if len(locations):
        # A ray can miss; `ray_indices` says which rows actually hit. Lift the
        # hit towards the camera so the decal never loses the depth fight with
        # the textured mesh it is lying on.
        hit_indices = np.asarray(ray_indices, dtype=int)
        hits[hit_indices] = (
            np.asarray(locations, dtype=float)
            - directions[hit_indices] * _DECAL_LIFT_METERS
        )
    return hits


def _triangulate_ring(ring: np.ndarray) -> list[tuple[int, int, int]]:
    """Ear-clipping triangulation of a simple 2D polygon.

    Only the fallback of `_mask_mesh_2d` now, for a point set Qhull rejects.
    Ear clipping preserves the outline exactly, but its interior triangles are
    long chords, which is why the grid triangulation replaced it.
    """
    if len(ring) < 3:
        return []
    points = np.asarray(ring, dtype=float)
    area = _signed_area(points)
    if abs(area) < 1e-9:
        return []
    # Ear clipping needs a counter-clockwise polygon, but the returned indices
    # must keep pointing at the caller's original ring. Keep the permutation
    # alongside the reversed points instead of reversing the ring itself.
    order = np.arange(len(points))
    if area < 0:
        points = points[::-1]
        order = order[::-1]

    indices = list(range(len(points)))
    triangles: list[tuple[int, int, int]] = []
    guard = 0
    while len(indices) > 3:
        ear_found = False
        for position in range(len(indices)):
            previous = indices[position - 1]
            current = indices[position]
            following = indices[(position + 1) % len(indices)]
            if _is_ear(points, indices, previous, current, following):
                triangles.append(
                    (int(order[previous]), int(order[current]), int(order[following]))
                )
                del indices[position]
                ear_found = True
                break
        if not ear_found:
            # Self-intersection or a degenerate spike: no patch is better than
            # a corrupt triangulation.
            return []
        guard += 1
        if guard > len(points) * 2:
            return []
    if len(indices) == 3:
        triangles.append(
            (int(order[indices[0]]), int(order[indices[1]]), int(order[indices[2]]))
        )
    return triangles


def _is_ear(
    points: np.ndarray,
    indices: Sequence[int],
    previous: int,
    current: int,
    following: int,
) -> bool:
    """Whether the triangle at ``current`` is convex and contains no other point."""
    first = points[previous]
    second = points[current]
    third = points[following]
    if _cross(second - first, third - second) <= 1e-9:
        return False
    current_ids = np.asarray(indices, dtype=int)
    others = points[current_ids]
    # All three edge tests must agree; a point exactly on an edge also blocks
    # the ear, which keeps degenerate slivers out of the decal.
    in_ab = _cross(second - first, others - first) >= -1e-9
    in_bc = _cross(third - second, others - second) >= -1e-9
    in_ca = _cross(first - third, others - third) >= -1e-9
    inside = in_ab & in_bc & in_ca
    # Ignore the three triangle vertices themselves.
    inside[np.isin(current_ids, [previous, current, following])] = False
    return not bool(inside.any())


def _signed_area(ring: np.ndarray) -> float:
    x = ring[:, 0]
    y = ring[:, 1]
    return float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))) / 2.0


def _cross(left: np.ndarray, right: np.ndarray) -> np.ndarray:
    """2D cross product; supports vectorized ``right``."""
    return left[0] * right[..., 1] - left[1] * right[..., 0]


# ---------------------------------------------------------- frame consistency
def _surface_weight(mesh: Any, pose: CameraPose, rings: Sequence[np.ndarray]) -> float:
    """How much one frame's projection of a mask deserves to be trusted.

    Two independent penalties, multiplied:

    * Incidence. A mask ray that meets the surface at a shallow angle lands
      wherever the rough surface happens to be, so the decal slides along the
      wall. The measured incidence of the roof crack is 61-74 degrees, which is
      exactly this case. Cosine of the angle is the weight.
    * Coverage. A mask drawn partly past the building silhouette loses rays.
      Frame 0393 sends only 6 crack rays into the mesh; letting such a frame
      define the patch is how a small fragment replaces a whole crack.
    """
    pixels = _ring_pixels(rings)
    if len(pixels) == 0:
        return 0.0
    directions = _rays_from_pixels(pixels, pose)
    locations, ray_indices, triangle_indices = _first_hits(mesh, pose.origin, directions)
    if len(locations) == 0:
        return 0.0
    normals = mesh.face_normals[np.asarray(triangle_indices, dtype=int)]
    cosine = np.abs(
        np.einsum("ij,ij->i", normals, directions[np.asarray(ray_indices, dtype=int)])
    )
    coverage = len(locations) / len(directions)
    return float(np.clip(np.median(cosine) * coverage, 0.0, 1.0))


def _single_member(member: MappedDefect) -> tuple[np.ndarray, np.ndarray]:
    """The one decal written for a defect: its best frame's own patch.

    A defect is one place on the building, so it gets one mask. Projecting every
    frame that saw it and writing all of those decals produced a copy per photo
    - four spalls around one wall fixture, several parallel crack lines - which
    reads as extra damage that is not there. The frame with the best surface
    angle times covered area (see `_prepare_groups`) is the one whose mask is
    most trustworthy and most complete, and its own decal is the area the
    inspector marked on that photo, so that decal is the mask. The
    other frames still decide the defect's class and its group membership; they
    no longer add geometry.
    """
    return (
        np.asarray(member.vertices, dtype=float),
        np.asarray(member.faces, dtype=int),
    )


def _patch_area(vertices: np.ndarray, faces: np.ndarray) -> float:
    """Surface area of a decal patch in square metres."""
    if len(vertices) == 0 or len(faces) == 0:
        return 0.0
    corners = np.asarray(vertices, dtype=float)[np.asarray(faces, dtype=int)]
    normals = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
    return float(0.5 * np.linalg.norm(normals, axis=1).sum())


def _ring_pixels(rings: Sequence[np.ndarray]) -> np.ndarray:
    """All mask vertices of one defect as one (n, 2) pixel array."""
    cleaned = [_clean_ring(ring) for ring in rings if len(ring) >= 3]
    present = [ring.reshape(-1, 2) for ring in cleaned if len(ring)]
    if not present:
        return np.empty((0, 2), dtype=float)
    return np.vstack(present)


# -------------------------------------------------------------------- grouping
def _prepare_groups(mapped: Sequence[MappedDefect]) -> list[PreparedGroup]:
    """Group same-class patches of one physical defect and write one decal.

    Grouping is still nearest-neighbour with a tolerance, so the frames of one
    long crack join through their overlapping ends. The group's geometry is a
    single decal - its best-view frame's mask, see :func:`_single_member` -
    never one copy per photo.
    """
    parent = list(range(len(mapped)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for left in range(len(mapped)):
        for right in range(left + 1, len(mapped)):
            first, second = mapped[left], mapped[right]
            if first.defect.defect_class != second.defect.defect_class:
                continue
            distance = _min_point_distance(first.points, second.points)
            if distance is not None and distance <= _GROUP_DISTANCE_METERS:
                union(left, right)

    grouped: dict[int, list[MappedDefect]] = {}
    for index, member in enumerate(mapped):
        grouped.setdefault(find(index), []).append(member)

    prepared: list[PreparedGroup] = []
    for members in grouped.values():
        # Weight alone is a near tie between frames that all face the wall, so
        # it used to pick whichever member was a hair more frontal - on the Old
        # building column that was a 0.02 m^2 fragment from frame 0070 instead
        # of the 0066 mask covering the whole column. Scaling by the decal's own
        # surface area keeps the most frontal frame among comparable masks but
        # never trades the full defect for a speck of it.
        anchor = max(
            members,
            key=lambda member: (
                member.weight * _patch_area(member.vertices, member.faces),
                len(member.vertices),
            ),
        )
        group_vertices, group_faces = _single_member(anchor)
        if len(group_vertices) == 0 or len(group_faces) == 0:
            continue
        prepared.append(
            PreparedGroup(
                defect_class=members[0].defect.defect_class,
                members=sorted(members, key=lambda member: str(member.defect.id)),
                vertices=_round_vertices(group_vertices),
                faces=group_faces.tolist(),
                center=_rounded(group_vertices.mean(axis=0)),
            )
        )
    prepared.sort(key=lambda group: (group.defect_class.value, -len(group.members)))
    return prepared


def _min_point_distance(left: np.ndarray, right: np.ndarray) -> float | None:
    """Closest distance between two representative point sets, or ``None``."""
    if len(left) == 0 or len(right) == 0:
        return None
    first = left[:: max(1, len(left) // _GROUP_SAMPLE_LIMIT)]
    second = right[:: max(1, len(right) // _GROUP_SAMPLE_LIMIT)]
    difference = first[:, None, :] - second[None, :, :]
    return float(np.sqrt(np.einsum("ijk,ijk->ij", difference, difference)).min())


def _round_vertices(vertices: np.ndarray) -> list[list[float]]:
    # Four decimal places is 0.1 mm at this scale: far below the reconstruction
    # error and enough to keep the JSONB payload small.
    return [[float(round(component, 4)) for component in point] for point in vertices]


def _rounded(point: np.ndarray) -> np.ndarray:
    return np.asarray([round(float(component), 4) for component in point], dtype=float)


__all__ = [
    "CameraMetadata",
    "CameraPose",
    "DefectMappingError",
    "DefectMappingService",
    "MappingStats",
]
