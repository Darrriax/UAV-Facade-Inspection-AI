"""Administrative CLI.

Bootstrapping the first Admin cannot go through the API: ``/users`` requires
being an Admin already, and the Admin it would need does not exist yet.
This module is that out-of-band path.

    docker compose run --rm api python -m app.cli create-user \\
        --email admin@example.com --password 'change-me' --role admin

    docker compose run --rm api python -m app.cli init-storage

Useful against a real deployment (e.g. Garage) where the compose bucket-init
container does not run.

``create-user --if-exists skip`` is what the compose ``bootstrap`` service calls:
since that container runs on every ``docker compose up``, creating the seed
accounts has to be a no-op on the second boot rather than an error.
"""

from __future__ import annotations

import argparse
import getpass
import sys
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select

from app.core.config import settings
from app.core.exceptions import ConflictError, DomainError
from app.core.storage import ensure_storage_cors, get_image_storage, get_model_storage
from app.db.database import SessionLocal
from app.core.image_variants import (
    AVATAR_MAX_SIDE,
    COVER_MAX_SIDE,
    small_variant_key,
    store_small_variant,
)
from app.db.models import InspectionImage, Project, User, UserRole
from app.schemas.user import UserCreate
from app.services.image import ImageService
from app.services.user import UserService


def _cmd_create_user(args: argparse.Namespace) -> int:
    password = args.password or getpass.getpass("Password: ")
    try:
        payload = UserCreate(email=args.email, password=password, role=UserRole(args.role))
    except (PydanticValidationError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    with SessionLocal() as session:
        try:
            user = UserService(session).create(payload)
        except ConflictError as exc:
            # The account is already there. Only `skip` turns that into success:
            # an interactive caller asking for a specific user still wants to
            # hear that the email is taken.
            if args.if_exists == "skip":
                print(f"already exists: {exc}")
                return 0
            print(f"error: {exc}", file=sys.stderr)
            return 1
        except DomainError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

        print(f"created {user.role.value} <{user.email}> id={user.id}")
    return 0


def _cmd_init_storage(_: argparse.Namespace) -> int:
    """Create the buckets if they are missing and grant browser read access.

    Both steps are idempotent. The CORS rules are what let the browser fetch a
    presigned ``.glb`` itself; they are reapplied here so a deployment pointed at
    an existing bucket converges without restarting the API.
    """
    for name, storage in (
        (settings.S3_BUCKET_IMAGES, get_image_storage()),
        (settings.S3_BUCKET_MODELS, get_model_storage()),
    ):
        try:
            storage.ensure_bucket()
        except DomainError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"bucket ready: {name}")

    try:
        changed = ensure_storage_cors()
    except DomainError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    origins = ", ".join(settings.S3_CORS_ALLOWED_ORIGINS) or "(none)"
    for bucket, did_write in changed.items():
        state = "rules applied" if did_write else "rules already current"
        print(f"cors: {bucket} - {state} (origins: {origins})")
    return 0


def _cmd_generate_previews(args: argparse.Namespace) -> int:
    """Create review derivatives for frames uploaded before previews existed.

    Idempotent: the deterministic keys are overwritten, so an interrupted run
    can simply be started again. Runs sequentially to keep memory bounded; each
    frame is downloaded to a temporary file, resized, and discarded.
    """
    statement = select(InspectionImage).order_by(
        InspectionImage.created_at, InspectionImage.id
    )
    if args.project_id is not None:
        statement = statement.where(InspectionImage.project_id == args.project_id)

    with SessionLocal() as session:
        images = list(session.execute(statement).scalars().all())
        service = ImageService(session, get_image_storage())
        total = len(images)
        failures = 0
        print(f"generating previews for {total} image(s)", flush=True)
        for index, image in enumerate(images, 1):
            try:
                service.generate_previews(image, skip_existing=args.skip_existing)
            except Exception as exc:  # noqa: BLE001 - report and continue the batch
                failures += 1
                print(f"error {image.id}: {exc}", file=sys.stderr, flush=True)
            if index % 10 == 0 or index == total:
                print(f"[{index}/{total}]", flush=True)
    print(f"done: {total - failures} ok, {failures} failed", flush=True)
    return 0 if failures == 0 else 1


def _cmd_generate_small_photos(args: argparse.Namespace) -> int:
    """Create the small display copies of avatars and covers uploaded before them.

    New uploads get their copy at upload time (see ``app.core.image_variants``);
    this backfills the rest. Idempotent like ``generate-previews``: the derived
    keys are simply overwritten, and ``--skip-existing`` makes a rerun cheap.
    Sequential, one photo in memory at a time.
    """
    with SessionLocal() as session:
        jobs: list[tuple[str, int]] = [
            (key, AVATAR_MAX_SIDE)
            for key in session.execute(
                select(User.profile_photo_s3_path).where(User.profile_photo_s3_path.is_not(None))
            ).scalars()
        ] + [
            (key, COVER_MAX_SIDE)
            for key in session.execute(
                select(Project.main_photo_s3_path).where(Project.main_photo_s3_path.is_not(None))
            ).scalars()
        ]

    storage = get_image_storage()
    total = len(jobs)
    failures = 0
    print(f"generating small copies for {total} photo(s)", flush=True)
    for key, max_side in jobs:
        if args.skip_existing and storage.object_exists(small_variant_key(key)):
            continue
        try:
            with tempfile.TemporaryDirectory(prefix="small-photo-") as directory:
                source = storage.download_to(key, Path(directory) / "source")
                with source.open("rb") as fileobj:
                    stored = store_small_variant(storage, fileobj, key, max_side)
            if stored is None:
                raise RuntimeError("resize failed (see the log above)")
            print(f"ok {key} -> {stored}", flush=True)
        except Exception as exc:  # noqa: BLE001 - report and continue the batch
            failures += 1
            print(f"error {key}: {exc}", file=sys.stderr, flush=True)
    print(f"done: {total - failures} ok, {failures} failed", flush=True)
    return 0 if failures == 0 else 1


def _cmd_backfill_frame_sizes(args: argparse.Namespace) -> int:
    """Record ``file_size`` for frames uploaded before the column existed.

    The upload skips a file whose name *and size* match a frame the project
    already holds; a frame with no recorded size can never match, so a retried
    upload would duplicate it. The original object's size is exactly the size
    of the file that was uploaded, so it is read back from storage. Idempotent:
    only rows still NULL are touched.
    """
    storage = get_image_storage()
    with SessionLocal() as session:
        images = list(
            session.execute(
                select(InspectionImage).where(
                    InspectionImage.file_size.is_(None), InspectionImage.s3_path.is_not(None)
                )
            ).scalars()
        )
        print(f"recording sizes for {len(images)} frame(s)", flush=True)
        failures = 0
        for index, image in enumerate(images, 1):
            try:
                image.file_size = storage.object_size(image.s3_path)
            except Exception as exc:  # noqa: BLE001 - report and continue the batch
                failures += 1
                print(f"error {image.id}: {exc}", file=sys.stderr, flush=True)
            if index % 50 == 0:
                session.commit()
        session.commit()
    print(f"done: {len(images) - failures} ok, {failures} failed", flush=True)
    return 0 if failures == 0 else 1


def _cmd_backfill_camera_metadata(args: argparse.Namespace) -> int:
    """Read and store the camera metadata of frames that have none yet.

    The 3D mapping reads a frame's GPS, altitude and gimbal angles once and
    keeps them on the row (``inspection_images.camera_metadata``); this fills
    frames uploaded before that, so the next re-mapping reads no file at all.
    Only each frame's header is fetched (an HTTP Range request). Run it in the
    **worker** image, which has the mapping dependencies (numpy). Idempotent:
    only rows still NULL are touched.
    """
    from app.services.defect_mapping import frame_camera_metadata

    storage = get_image_storage()
    with SessionLocal() as session, tempfile.TemporaryDirectory(prefix="camera-meta-") as directory:
        statement = select(InspectionImage).where(
            InspectionImage.camera_metadata.is_(None), InspectionImage.s3_path.is_not(None)
        )
        if args.project_id is not None:
            statement = statement.where(InspectionImage.project_id == args.project_id)
        images = list(session.execute(statement).scalars())
        print(f"reading camera metadata of {len(images)} frame(s)", flush=True)
        found = 0
        for index, image in enumerate(images, 1):
            if frame_camera_metadata(storage, image, Path(directory)) is not None:
                found += 1
            if index % 25 == 0:
                session.commit()
                print(f"[{index}/{len(images)}]", flush=True)
        session.commit()
    print(f"done: {found} with usable metadata, {len(images) - found} without", flush=True)
    return 0


def _cmd_backfill_pitch_skip(args: argparse.Namespace) -> int:
    """Check already analysed frames against the facade pitch gate.

    Frames analysed before the gate (or under the older nadir-only one) went
    to the detector whatever their angle. This reports, per run, how many
    completed frames are within +-FACADE_PITCH_TOLERANCE_DEG, how many are
    beyond it, how many carry no pitch tag, and how many masks sit on the
    tilted ones (and of those, how many are unconfirmed model detections).

    **Dry run by default**: nothing is written. With ``--apply`` it stores each
    frame's pitch and marks the tilted ones ``detection_skipped_reason =
    'camera_pitch'``, so they read like frames the gate skipped. It never
    deletes or changes a mask - removing detections on tilted frames is a
    decision for the inspector. The pitch comes from the row, then the cached
    camera metadata, then the file's header (a ranged read).
    """
    from app.db.models import Defect, ImageStatus
    from app.services.camera_pitch import (
        HEADER_BYTES,
        SKIPPED_BY_PITCH,
        outside_facade_tolerance,
        pitch_from_header,
    )

    tolerance = settings.FACADE_PITCH_TOLERANCE_DEG
    storage = get_image_storage()
    with SessionLocal() as session:
        statement = select(InspectionImage).where(InspectionImage.status == ImageStatus.COMPLETED)
        if args.project_id is not None:
            statement = statement.where(InspectionImage.project_id == args.project_id)
        images = list(session.execute(statement).scalars())

        within = beyond = untagged = 0
        tilted_ids = []
        for image in images:
            pitch = image.camera_pitch_deg
            if pitch is None and image.camera_metadata and not image.camera_metadata.get("missing"):
                pitch = image.camera_metadata.get("pitch")
            if pitch is None and image.s3_path:
                try:
                    pitch = pitch_from_header(storage.read_head(image.s3_path, HEADER_BYTES))
                except Exception as exc:  # noqa: BLE001 - one unreadable frame is "untagged"
                    print(f"  could not read {image.file_path}: {exc}", flush=True)
            if pitch is None:
                untagged += 1
                continue
            skipped = outside_facade_tolerance(float(pitch), tolerance)
            if skipped:
                beyond += 1
                tilted_ids.append(image.id)
            else:
                within += 1
            if args.apply:
                image.camera_pitch_deg = float(pitch)
                image.detection_skipped_reason = SKIPPED_BY_PITCH if skipped else None

        masks = list(
            session.execute(select(Defect).where(Defect.image_id.in_(tilted_ids))).scalars()
        ) if tilted_ids else []
        unverified = [mask for mask in masks if not mask.is_verified]
        unverified_model = [mask for mask in unverified if mask.predicted_class is not None]
        if args.apply:
            session.commit()

    mode = "applied" if args.apply else "dry run, nothing written"
    print(f"facade pitch gate +-{tolerance:g} deg ({mode})", flush=True)
    print(f"  completed frames: {len(images)}", flush=True)
    print(f"  within the gate (analysed): {within}", flush=True)
    print(f"  beyond the gate (would be skipped): {beyond}", flush=True)
    print(f"  without a pitch tag (always analysed): {untagged}", flush=True)
    print(
        f"  masks on tilted frames: {len(masks)} "
        f"({len(masks) - len(unverified)} confirmed, {len(unverified)} unconfirmed, "
        f"of which {len(unverified_model)} unconfirmed model detections)",
        flush=True,
    )
    return 0


def _cmd_map_defects_3d(args: argparse.Namespace) -> int:
    """Rebuild the projected 3D patches from verified 2D masks.

    Run this in the **worker** image, which is the one with trimesh/DracoPy:

        docker compose exec worker python -m app.cli map-defects-3d \\
            --project-id <project-uuid>

    The normal pipeline calls the same service after a model build, and the API
    queues the task after a mask edit. The command exists for the one-off case
    where the model and the annotations predate the mapping feature, and for
    recovering an overlay without rebuilding a whole mesh.
    """
    from app.services.defect_mapping import DefectMappingError, DefectMappingService

    statement = select(Project.id).order_by(Project.created_at.asc(), Project.id)
    if args.project_id is not None:
        statement = statement.where(Project.id == args.project_id)

    with SessionLocal() as session:
        project_ids = list(session.execute(statement).scalars().all())
        service = DefectMappingService(
            session, get_image_storage(), get_model_storage()
        )
        failures = 0
        for project_id in project_ids:
            try:
                stats = service.rebuild(project_id)
            except DefectMappingError as exc:
                failures += 1
                print(f"error {project_id}: {exc}", file=sys.stderr, flush=True)
                continue
            except Exception as exc:  # noqa: BLE001 - report and continue the batch
                failures += 1
                print(f"error {project_id}: {exc}", file=sys.stderr, flush=True)
                continue
            print(
                f"{project_id}: model={stats.model_3d_id or '-'} "
                f"groups={stats.groups} mapped={stats.mapped_defects}/"
                f"{stats.total_defects} skipped={stats.skipped_defects}",
                flush=True,
            )
    return 0 if failures == 0 else 1


def _cmd_render_views(args: argparse.Namespace) -> int:
    """Draw the building still that the PDF prints for each defect.

    Run this in the **worker** image, which has trimesh, numpy and Pillow:

        docker compose exec worker python -m app.cli render-views --project-id …

    The mapping pass draws these as it localizes the defects, so this is for
    projects mapped before it did, and for a mesh that changed underneath groups
    that did not. Nothing here touches the defect rows: it only writes PNGs next
    to the model, and a report without them falls back to its schematic plan.
    """
    from app.services.defect_mapping import DefectMappingService

    statement = select(Project.id).order_by(Project.created_at.asc(), Project.id)
    if args.project_id is not None:
        statement = statement.where(Project.id == args.project_id)

    with SessionLocal() as session:
        project_ids = list(session.execute(statement).scalars().all())
        service = DefectMappingService(session, get_image_storage(), get_model_storage())
        failures = 0
        for project_id in project_ids:
            try:
                written = service.render_views(project_id)
            except Exception as exc:  # noqa: BLE001 - report and continue the batch
                failures += 1
                print(f"error {project_id}: {exc}", file=sys.stderr, flush=True)
                continue
            print(f"{project_id}: {written} 3D view(s) stored", flush=True)
    return 0 if failures == 0 else 1


def _cmd_trim_models(args: argparse.Namespace) -> int:
    """Cut already stored reconstructions down to the building.

    Run this in the **worker** image, which is the one with trimesh:

        docker compose exec worker python -m app.cli trim-models \\
            --project-id <project-uuid> --dry-run

    The normal pipeline trims a mesh before storing it, so this exists for the
    models that were reconstructed earlier - and for a deployment that wants to
    try stricter thresholds on a model it already has.

    The object is overwritten **in place** rather than registered again.
    Registering replaces the project's model and drops its projected defect
    patches until the next re-mapping, which a trim does not need: the
    coordinates do not change, so overwriting is safe - and the
    untrimmed file is copied to ``<name>.original.glb`` first, which is also how
    an already trimmed object is recognised.
    """
    import tempfile
    from pathlib import Path

    from app.repositories.model3d import Model3DRepository
    from app.services.mesh_trim import TrimOptions, trim_file

    statement = select(Project.id).order_by(Project.created_at.asc(), Project.id)
    if args.project_id is not None:
        statement = statement.where(Project.id == args.project_id)

    storage = get_model_storage()
    options = TrimOptions.from_settings()
    failures = 0
    processed = 0

    with SessionLocal() as session:
        project_ids = list(session.execute(statement).scalars().all())
        models = Model3DRepository(session)
        for project_id in project_ids:
            model = models.get_for_project(project_id)
            if model is None:
                continue
            key = model.s3_path
            if not key.lower().endswith(".glb"):
                print(f"skip {project_id}: stored as {Path(key).suffix}, not a GLB", flush=True)
                continue

            original_key = str(Path(key).with_name(f"{Path(key).stem}.original.glb"))
            if storage.object_exists(original_key) and not args.force:
                print(f"skip {project_id}: already trimmed ({original_key})", flush=True)
                continue

            processed += 1
            try:
                with tempfile.TemporaryDirectory() as workdir:
                    source = storage.download_to(key, Path(workdir) / "source.glb")
                    target = Path(workdir) / "trimmed.glb"
                    stats = trim_file(source, target, options)
                    print(f"{project_id}: {stats.describe()}", flush=True)
                    if args.dry_run:
                        continue
                    if not storage.object_exists(original_key):
                        with source.open("rb") as handle:
                            storage.upload_stream(handle, original_key, "model/gltf-binary")
                    with target.open("rb") as handle:
                        storage.upload_stream(handle, key, "model/gltf-binary")
                    print(f"{project_id}: stored {key} ({target.stat().st_size} bytes)", flush=True)
            except Exception as exc:  # noqa: BLE001 - report and continue the batch
                failures += 1
                print(f"error {project_id}: {exc}", file=sys.stderr, flush=True)

    if processed == 0:
        print("no stored models to trim", flush=True)
    print(f"done: {processed - failures} ok, {failures} failed", flush=True)
    return 0 if failures == 0 else 1


def _cmd_prune_orphan_models(args: argparse.Namespace) -> int:
    """List (and with ``--apply`` delete) 3D objects no current model uses.

    Keys under ``projects/<id>/3d/`` are per project, not per model: a rebuild
    overwrites the mesh and camera files in place. What is left behind is

    * everything under ``3d/`` of a project that has no model (or no longer
      exists), and
    * ``3d/views/<group>.png`` stills of groups that are gone - every
      re-mapping replaces the groups, and their ids with them.

    **Dry run by default**: nothing is deleted. Objects outside ``3d/`` are
    never considered.
    """
    from app.db.models import DefectGroup3D, Model3D

    storage = get_model_storage()
    with SessionLocal() as session:
        with_model = {str(value) for value in session.execute(select(Model3D.project_id)).scalars()}
        groups = {str(value) for value in session.execute(select(DefectGroup3D.id)).scalars()}

    orphans: list[tuple[str, int]] = []
    paginator = storage.client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=storage.bucket, Prefix="projects/"):
        for item in page.get("Contents", []):
            key = item["Key"]
            parts = key.split("/")
            if len(parts) < 4 or parts[2] != "3d":
                continue
            if parts[1] not in with_model:
                orphans.append((key, item["Size"]))
            elif len(parts) == 5 and parts[3] == "views" and parts[4].removesuffix(".png") not in groups:
                orphans.append((key, item["Size"]))

    failures = 0
    for key, size in orphans:
        print(f"  {key} ({size} bytes)", flush=True)
        if args.apply:
            try:
                storage.delete(key)
            except Exception as exc:  # noqa: BLE001 - report and continue
                failures += 1
                print(f"    could not delete: {exc}", flush=True)
    mode = "deleted" if args.apply else "dry run, nothing deleted"
    total = sum(size for _, size in orphans)
    print(f"orphan 3D objects: {len(orphans)}, {total} bytes ({mode})", flush=True)
    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="app.cli", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_user = subparsers.add_parser("create-user", help="Create an account")
    create_user.add_argument("--email", required=True)
    create_user.add_argument(
        "--password",
        default=None,
        help="Prompted for interactively when omitted, so it stays out of shell history.",
    )
    create_user.add_argument(
        "--role",
        choices=[role.value for role in UserRole],
        default=UserRole.INSPECTOR.value,
    )
    create_user.add_argument(
        "--if-exists",
        choices=["error", "skip"],
        default="error",
        help=(
            "What to do when the email is already registered. `skip` exits 0 and "
            "is what makes an automated bootstrap rerunnable."
        ),
    )
    create_user.set_defaults(func=_cmd_create_user)

    init_storage = subparsers.add_parser(
        "init-storage", help="Create the object-storage buckets if missing"
    )
    init_storage.set_defaults(func=_cmd_init_storage)

    generate_previews = subparsers.add_parser(
        "generate-previews",
        help="Create reviewer previews and thumbnails for existing frames",
    )
    generate_previews.add_argument(
        "--project-id",
        type=uuid.UUID,
        default=None,
        help="Limit the backfill to one project; omit to process every frame.",
    )
    generate_previews.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip frames whose preview and thumbnail are already stored.",
    )
    generate_previews.set_defaults(func=_cmd_generate_previews)

    generate_small = subparsers.add_parser(
        "generate-small-photos",
        help="Create the small display copies of existing avatars and project covers",
    )
    generate_small.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip photos whose small copy is already stored.",
    )
    generate_small.set_defaults(func=_cmd_generate_small_photos)

    backfill_sizes = subparsers.add_parser(
        "backfill-frame-sizes",
        help="Record file sizes of frames uploaded before duplicate detection",
    )
    backfill_sizes.set_defaults(func=_cmd_backfill_frame_sizes)

    backfill_camera = subparsers.add_parser(
        "backfill-camera-metadata",
        help="Store each frame's camera metadata (GPS, altitude, gimbal) for the 3D mapping",
    )
    backfill_camera.add_argument(
        "--project-id",
        type=uuid.UUID,
        default=None,
        help="Limit the backfill to one project; omit to process every frame.",
    )
    backfill_camera.set_defaults(func=_cmd_backfill_camera_metadata)

    backfill_pitch = subparsers.add_parser(
        "backfill-pitch-skip",
        help="Check analysed frames against the facade pitch gate (dry run unless --apply)",
    )
    backfill_pitch.add_argument(
        "--project-id",
        type=uuid.UUID,
        default=None,
        help="Limit the check to one project; omit to check every frame.",
    )
    backfill_pitch.add_argument(
        "--apply",
        action="store_true",
        help="Store each frame's pitch and mark tilted frames skipped. Never touches masks.",
    )
    backfill_pitch.set_defaults(func=_cmd_backfill_pitch_skip)

    map_defects = subparsers.add_parser(
        "map-defects-3d",
        help="Project verified 2D masks onto the latest 3D model",
    )
    map_defects.add_argument(
        "--project-id",
        type=uuid.UUID,
        default=None,
        help="Limit the rebuild to one project; omit to process every project.",
    )
    map_defects.set_defaults(func=_cmd_map_defects_3d)

    render_views = subparsers.add_parser(
        "render-views",
        help="Draw the 3D still of the building that the PDF prints per defect",
    )
    render_views.add_argument(
        "--project-id",
        type=uuid.UUID,
        default=None,
        help="Limit the redraw to one project; omit to process every project.",
    )
    render_views.set_defaults(func=_cmd_render_views)

    trim_models = subparsers.add_parser(
        "trim-models",
        help="Cut stored 3D models down to the building (drops ground and surroundings)",
    )
    trim_models.add_argument(
        "--project-id",
        type=uuid.UUID,
        default=None,
        help="Limit the backfill to one project; omit to process every stored model.",
    )
    trim_models.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what the cut would remove without storing anything.",
    )
    trim_models.add_argument(
        "--force",
        action="store_true",
        help="Trim again even when the model was trimmed before.",
    )
    trim_models.set_defaults(func=_cmd_trim_models)

    prune_models = subparsers.add_parser(
        "prune-orphan-models",
        help="List 3D objects in storage that no current model uses (dry run unless --apply)",
    )
    prune_models.add_argument(
        "--apply",
        action="store_true",
        help="Delete the listed objects instead of only listing them.",
    )
    prune_models.set_defaults(func=_cmd_prune_orphan_models)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
