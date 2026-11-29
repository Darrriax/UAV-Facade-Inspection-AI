"""Smoke check of the normalized 3D defect links against the live database.

Run inside the api or worker container:

    docker compose exec -T worker python scripts/check_db_normalization.py

Everything happens in one outer transaction that is rolled back at the end, so
nothing is left in the database. Services that call ``session.commit()`` only
release a savepoint (``join_transaction_mode="create_savepoint"``).
It checks that group rows and their links are written, that the derived
``source_count`` / ``source_defect_ids`` are read back correctly by every
reader (3D page, report, 2D photo counts), that a detection row has no
``raw_mask_polygon`` key, that a group whose source defects were all deleted
is no longer listed, and that a project keeps one 3D model: a rebuild replaces
the row and its groups, and deleting the project removes it.
"""

from __future__ import annotations

import sys
import uuid
from types import SimpleNamespace

sys.path.insert(0, "/app")

import numpy as np  # noqa: E402
from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.database import engine  # noqa: E402
from app.db.models import (  # noqa: E402
    Defect,
    DefectClass,
    ImageStatus,
    InspectionImage,
    Model3D,
    Project,
    User,
)
from app.repositories.defect_mapping import DefectGroup3DRepository  # noqa: E402
from app.services.defect import DefectService  # noqa: E402
from app.services.defect_mapping import DefectMappingService, PreparedGroup  # noqa: E402
from app.services.inference import DetectedDefect  # noqa: E402
from app.services.model3d import Model3DService  # noqa: E402


class FakeStorage:
    def __init__(self):
        self.deleted = []

    def presigned_url(self, key, *args, **kwargs):
        return "https://x/" + str(key)

    def delete(self, key):
        self.deleted.append(key)


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def run(session: Session) -> None:
    storage = FakeStorage()
    tag = uuid.uuid4().hex[:8]
    user = User(email=f"check-{tag}@example.invalid", password_hash="x")
    session.add(user)
    session.flush()
    project = Project(name=f"check-{tag}", user_id=user.id)
    session.add(project)
    session.flush()
    image = InspectionImage(
        project_id=project.id,
        file_path=f"check/{tag}.jpg",
        status=ImageStatus.COMPLETED,
    )
    session.add(image)
    session.flush()

    ring = [[{"x": 0.1, "y": 0.1}, {"x": 0.5, "y": 0.1}, {"x": 0.5, "y": 0.5}]]
    defects = [
        Defect(
            image_id=image.id,
            defect_class=DefectClass.CRACK,
            predicted_class=DefectClass.CRACK,
            confidence_score=0.9,
            mask_polygon=ring,
            is_verified=True,
            object_index=index,
        )
        for index in range(3)
    ]
    session.add_all(defects)
    model = Model3D(project_id=project.id, s3_path=f"check/{tag}.glb")
    session.add(model)
    session.flush()

    def group(members):
        return PreparedGroup(
            defect_class=DefectClass.CRACK,
            members=[SimpleNamespace(defect=d) for d in members],
            vertices=[[0, 0, 0], [1, 0, 0], [0, 1, 0]],
            faces=[[0, 1, 2]],
            center=np.array([1.0, 2.0, 3.0]),
        )

    mapping = DefectMappingService(session, storage, storage)
    prepared = [group(defects[:1]), group(defects[1:])]
    mapping._replace_groups(model, prepared)
    mapping._replace_groups(model, prepared)  # a re-run replaces, never duplicates

    repo = DefectGroup3DRepository(session)
    counts = [g.source_count for g in repo.list_for_model(model.id)]
    _check(counts == [2, 1], f"source_count {counts} != [2, 1]")

    defect_service = DefectService(session, storage)
    model_service = Model3DService(session, storage, defect_service)
    mapped = model_service.present_mapping(model).mapped_defects
    _check(mapped == 3, f"mapped_defects {mapped} != 3")
    entries = model_service.report_entries(model)
    _check(len(entries) == 2, f"report_entries {len(entries)} != 2")
    photo_counts = {d.group_photo_count for d in defect_service.present_many(defects)}
    _check(photo_counts == {1, 2}, f"group_photo_count {photo_counts} != {{1, 2}}")

    row = DetectedDefect(
        defect_class=DefectClass.CRACK,
        confidence=0.9,
        rings=[[{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}]],
    ).as_row(image.id)
    _check("raw_mask_polygon" not in row, "as_row still writes raw_mask_polygon")
    session.add(Defect(**row, object_index=10))
    session.flush()

    for defect in defects[1:]:
        session.delete(defect)
    session.flush()
    session.expire_all()
    left = repo.list_for_model(model.id)
    _check(len(left) == 1, f"{len(left)} group(s) listed after deleting a group's sources, expected 1")
    by_project = repo.count_by_project([project.id])
    _check(by_project == {project.id: {"crack": 1}}, f"count_by_project {by_project}")

    # --- one model per project: a rebuild replaces the row in place ---------
    second = Project(name=f"check-{tag}-rebuild", user_id=user.id)
    session.add(second)
    session.flush()
    frame = InspectionImage(
        project_id=second.id, file_path=f"check/{tag}-2.jpg", status=ImageStatus.COMPLETED
    )
    session.add(frame)
    session.flush()
    source = Defect(
        image_id=frame.id,
        defect_class=DefectClass.SPALLING,
        predicted_class=DefectClass.SPALLING,
        confidence_score=0.8,
        mask_polygon=ring,
        is_verified=True,
        object_index=0,
    )
    session.add(source)
    session.flush()

    first_key = f"projects/{second.id}/3d/first.glb"
    new_key = f"projects/{second.id}/3d/second.glb"
    built = model_service.register(second.id, first_key)
    mapping._replace_groups(built, [group([source])])
    old_group_ids = [g.id for g in repo.list_for_model(built.id)]
    _check(len(old_group_ids) == 1, f"{len(old_group_ids)} group(s) after the first build")

    rebuilt = model_service.register(second.id, new_key)
    session.expire_all()
    rows = session.execute(
        select(func.count()).select_from(Model3D).where(Model3D.project_id == second.id)
    ).scalar_one()
    _check(rows == 1, f"{rows} models_3d row(s) after a rebuild, expected 1")
    _check(rebuilt.id == built.id, "the rebuild created a new row instead of updating")
    _check(rebuilt.s3_path == new_key, f"s3_path {rebuilt.s3_path!r} != {new_key!r}")
    _check(not repo.list_for_model(rebuilt.id), "the previous build's groups survived")
    _check(model_service.get_for_project(second.id).id == built.id, "get_for_project")
    view_key = f"projects/{second.id}/3d/views/{old_group_ids[0]}.png"
    _check(storage.deleted == [view_key], f"deleted {storage.deleted}, expected [{view_key}]")

    session.delete(session.get(Project, second.id))
    session.flush()
    left_models = session.execute(
        select(func.count()).select_from(Model3D).where(Model3D.project_id == second.id)
    ).scalar_one()
    _check(left_models == 0, "deleting the project left its model behind")


def main() -> int:
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        run(session)
    except Exception as exc:  # noqa: BLE001 - report any failure, then roll back
        print(f"CHECK FAILED: {type(exc).__name__}: {exc}")
        return 1
    finally:
        session.close()
        outer.rollback()
        connection.close()
    print("CHECK OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
