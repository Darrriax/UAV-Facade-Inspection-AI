"""3D-model response contracts."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.db.models import DefectClass


class Model3DRead(BaseModel):
    """A reconstructed mesh, ready to render.

    ``s3_path`` is the stored object key and ``url`` is a short-lived signed URL
    for the same object: the viewer needs the bytes, and a browser cannot
    authenticate against the S3 endpoint on its own. The key is still returned
    because it is the stable identity of the asset, while the URL expires.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    s3_path: str
    created_at: datetime
    updated_at: datetime

    #: Presigned GET URL of the ``.glb`` (or the OBJ fallback asset).
    url: str = ""
    #: Lifetime of ``url`` in seconds.
    url_expires_in: int = 0


class DefectGroup3DRead(BaseModel):
    """One physical defect projected onto the mesh.

    ``vertices`` and ``faces`` form a small, self-contained triangle patch in
    the same local coordinate system as the signed ``.glb``. The browser can
    therefore draw the overlay as one indexed geometry without post-processing
    the whole building mesh. ``source_defect_ids`` is the provenance: several
    2D masks from different frames can produce the same group.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    defect_class: DefectClass
    source_count: int
    source_defect_ids: list[uuid.UUID]
    center_x: float
    center_y: float
    center_z: float
    #: ``[x, y, z]`` triples in the mesh's local frame.
    vertices: list[list[float]]
    #: ``[i, j, k]`` triples indexing into ``vertices``.
    faces: list[list[int]]
    #: The inspector's note about this damage (from its source defects), for
    #: the 3D page's defect list; null while nobody has written one.
    comment: str | None = None


class DefectGroups3DRead(BaseModel):
    """The patches for one model, grouped by physical defect.

    An empty ``groups`` list is a normal answer: either nothing has been
    verified yet, or the frames did not carry usable camera metadata. It is not
    an error, so the 3D page keeps rendering the bare mesh.
    """

    model_3d_id: uuid.UUID
    groups: list[DefectGroup3DRead]
    #: Number of source 2D defect rows represented by ``groups``.
    mapped_defects: int
