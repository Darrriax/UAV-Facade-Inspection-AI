"""A still of the reconstructed building, seen from the damage's side.

The report page shows every defect on the live 3D model - the mesh, the side the
damage is on, and a point on it. A printed page cannot run WebGL, so the PDF used
to fall back to a schematic plan. This module draws the same picture without a
GPU: it projects the mesh itself into an image, flat-shades it and marks the
damage. What lands in the document is therefore the building, from the correct
side, exactly like the screen.

**Software renderer, on purpose.** Playwright's Chromium cannot be trusted with a
3 MB Draco mesh and a shader pipeline inside a report request, and `trimesh`'s
`save_image` needs an OpenGL context a headless worker does not have. A painter's
algorithm over numpy arrays is thirty lines of arithmetic, has no moving parts,
and its output is deterministic - which is what a document somebody files should
be.

**Drawn once, at mapping time.** The worker already holds the parsed mesh when it
projects the masks, so each group's view is rendered there and stored next to the
model. The API then only reads a PNG when a report is printed - it has neither
trimesh nor numpy, and giving it either to draw a picture would be the wrong
trade.

The camera matches the report page's `DefectLocationView`: it sits along the
direction from the building's centre to the defect, with Z up (ODM's georeferenced
frame uses Z for altitude). The PDF uses the full-building distance rather than
the page's close-up, because a printed picture has no neighbouring viewer to zoom.
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass
from io import BytesIO
from typing import Any

logger = logging.getLogger(__name__)

#: Output size. Printed at roughly 90 mm wide, this is about 225 dpi.
WIDTH = 800
HEIGHT = 600
#: Rendered this many times larger and downscaled, which is the cheapest possible
#: antialiasing: triangle edges in a 30 k-face mesh are very visible without it.
SUPERSAMPLE = 2
#: Vertical field of view, matching the interactive camera.
FOV_DEGREES = 45.0
#: Distance from the aim point, in model radii. A whole-building shot sits at
#: 2.6 radii, but a reconstruction carries the surrounding site too, so that
#: framing leaves the facade a sliver in the middle. The report page's viewer
#: sits three times closer for the same reason, and the still has to match it.
DISTANCE_RATIO = 2.6 / 3
#: Marker size as a share of the image width: a dot, not a ball.
MARKER_RADIUS = 0.012

#: Marker colours by defect class, as RGB, matching the review screens' palette.
VIEW_COLOURS: dict[str, tuple[int, int, int]] = {
    "crack": (217, 119, 6),
    "spalling": (124, 58, 237),
}


def defect_view_key(project_id: uuid.UUID | str, group_id: uuid.UUID | str) -> str:
    """Object key of one group's still, next to the model it was drawn from."""
    return f"projects/{project_id}/3d/views/{group_id}.png"


@dataclass(frozen=True)
class Triangles:
    """A whole scene flattened into one vertex/face pair."""

    vertices: Any
    faces: Any

    def extent(self) -> tuple[Any, float]:
        """Bounding-box centre and the radius that contains the model."""
        import numpy as np

        low = self.vertices.min(axis=0)
        high = self.vertices.max(axis=0)
        centre = (low + high) / 2.0
        radius = float(np.linalg.norm(high - low) / 2.0)
        return centre, max(radius, 1e-6)


def triangles_of(model: Any) -> Triangles:
    """Flatten a ``trimesh`` mesh or scene into one indexed mesh.

    Coordinates are copied unchanged: the still has to be the same building in
    the same frame as the model the browser loads.
    """
    import numpy as np
    import trimesh

    if isinstance(model, trimesh.Trimesh):
        meshes = [model] if len(model.faces) else []
    else:
        meshes = [
            geometry
            for geometry in getattr(model, "geometry", {}).values()
            if getattr(geometry, "faces", None) is not None and len(geometry.faces)
        ]
    if not meshes:
        raise ValueError("the model has no triangles")
    vertices = np.vstack([np.asarray(mesh.vertices, dtype=np.float64) for mesh in meshes])
    offsets = np.cumsum([0] + [len(mesh.vertices) for mesh in meshes[:-1]])
    faces = np.vstack(
        [
            np.asarray(mesh.faces, dtype=np.int64) + int(offset)
            for mesh, offset in zip(meshes, offsets)
        ]
    )
    return Triangles(vertices=vertices, faces=faces)


def render_view(
    triangles: Triangles,
    *,
    defect: tuple[float, float, float],
    colour: tuple[int, int, int],
) -> bytes:
    """Draw the model with a marker on ``defect``, and return it as PNG bytes."""
    import numpy as np
    from PIL import Image

    width, height = WIDTH * SUPERSAMPLE, HEIGHT * SUPERSAMPLE
    vertices, faces = triangles.vertices, triangles.faces
    defect_point = np.asarray(defect, dtype=np.float64)
    centre, radius = triangles.extent()

    # Camera: outside the building, on the damage's side, Z up (see the module
    # docstring). Aiming a quarter of the way towards the defect keeps the marker
    # inside the frame when the damage is near the silhouette.
    direction = defect_point - centre
    length = float(np.linalg.norm(direction))
    direction = direction / length if length > 1e-9 else np.array([0.55, 0.75, 0.4])
    aim = centre + (defect_point - centre) * 0.25
    eye = aim + direction * (radius * DISTANCE_RATIO)

    forward = aim - eye
    forward /= np.linalg.norm(forward)
    right = np.cross(forward, np.array([0.0, 0.0, 1.0]))
    right /= np.linalg.norm(right)
    up = np.cross(right, forward)

    corners = vertices[faces]
    depth = (corners - eye) @ forward
    visible_depth = (depth > radius * 1e-3).all(axis=1)
    corners, depth = corners[visible_depth], depth[visible_depth]

    normal = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
    lengths = np.linalg.norm(normal, axis=1)
    lengths[lengths == 0] = 1.0
    normal /= lengths[:, None]
    # Back-face culling: a wall is opaque, so its inside is never the answer.
    facing = ((eye - corners[:, 0]) * normal).sum(axis=1) > 0
    corners, depth, normal = corners[facing], depth[facing], normal[facing]

    focal = 1.0 / math.tan(math.radians(FOV_DEGREES) / 2.0)
    camera_space = corners - eye
    screen_x = (camera_space @ right) / (camera_space @ forward) * focal * (height / 2) + width / 2
    screen_y = -((camera_space @ up) / (camera_space @ forward)) * focal * (height / 2) + height / 2

    light = np.array([0.35, 0.45, 0.82])
    light /= np.linalg.norm(light)
    shade = 0.32 + 0.68 * np.abs(normal @ light)
    base = np.array([0.62, 0.66, 0.72])

    image = np.empty((height, width, 3), dtype=np.uint8)
    image[:] = (10, 16, 24)

    # Painter's algorithm: far triangles first, so the near ones paint over them.
    # Sorting by centroid depth is exact enough for a building seen from outside.
    for index in np.argsort(-depth.mean(axis=1)):
        xs, ys = screen_x[index], screen_y[index]
        x0 = int(max(np.floor(xs.min()), 0))
        x1 = int(min(np.ceil(xs.max()), width - 1))
        y0 = int(max(np.floor(ys.min()), 0))
        y1 = int(min(np.ceil(ys.max()), height - 1))
        if x1 <= x0 or y1 <= y0:
            continue

        grid_x, grid_y = np.meshgrid(
            np.arange(x0, x1 + 1) + 0.5, np.arange(y0, y1 + 1) + 0.5
        )
        x_a, x_b, x_c = xs
        y_a, y_b, y_c = ys
        denominator = (y_b - y_c) * (x_a - x_c) + (x_c - x_b) * (y_a - y_c)
        if abs(denominator) < 1e-9:
            continue
        weight_a = ((y_b - y_c) * (grid_x - x_c) + (x_c - x_b) * (grid_y - y_c)) / denominator
        weight_b = ((y_c - y_a) * (grid_x - x_c) + (x_a - x_c) * (grid_y - y_c)) / denominator
        inside = (weight_a >= 0) & (weight_b >= 0) & (1 - weight_a - weight_b >= 0)
        if not inside.any():
            continue
        image[y0 : y1 + 1, x0 : x1 + 1][inside] = (base * shade[index] * 255).astype(np.uint8)

    # The marker goes on last, so it is never hidden by a triangle in front of it.
    defect_camera = defect_point - eye
    marker_x = (defect_camera @ right) / (defect_camera @ forward) * focal * (height / 2) + width / 2
    marker_y = -(defect_camera @ up) / (defect_camera @ forward) * focal * (height / 2) + height / 2
    grid_y, grid_x = np.mgrid[0:height, 0:width]
    distance = np.hypot(grid_x - marker_x, grid_y - marker_y)
    dot_radius = MARKER_RADIUS * width
    image[distance <= dot_radius * 1.6] = (255, 255, 255)
    image[distance <= dot_radius] = np.asarray(colour, dtype=np.uint8)

    picture = Image.fromarray(image).resize((WIDTH, HEIGHT), Image.LANCZOS)
    buffer = BytesIO()
    picture.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


__all__ = [
    "Triangles",
    "VIEW_COLOURS",
    "defect_view_key",
    "render_view",
    "triangles_of",
]
