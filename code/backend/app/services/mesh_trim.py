"""Cut a reconstruction down to the building it is supposed to show.

ODM reconstructs every surface its frames see, so a facade inspection comes back
with the building embedded in its site: the road, the lawn, the next building, a
row of trees. Geometrically that is one mesh, and the viewer draws all of it - a
3D page where the damage is a few pixels next to a lot of tarmac.

This module removes the site and keeps the building, using only the mesh:

* **The terrain** is a plane fitted through the lowest vertices. A site is
  mostly flat and the ground is the largest surface in the model, so the
  bottom of the height distribution is the ground; fitting a plane rather than
  taking one height keeps a slope working. Heights from here on are measured
  from that plane.
* **The building** is the largest dense cluster of what stands on the ground.
  Points more than ``wall_height`` above the terrain are walls and roofs (and
  trees), so they are rasterised onto a 1 m grid, the grid is closed to bridge
  the seams ODM's texture atlas leaves between faces, and each connected cluster
  becomes a candidate. The building is the biggest one; anything smaller than
  ``min_region_share`` of it is a tree, a fence or a lamp post.
* **What is dropped** is every face whose centre is closer to the terrain than
  ``ground_clearance_m`` (road, lawn) or outside the retained cluster plus a
  margin - and, optionally, above the roof.

**Coordinates are never transformed.** Trimming only removes faces, so every
position stored against this mesh - defect groups, the opensfm camera frame, the
report's coordinates - still refers to the same point in space. That is the one
property this module must not break: an offset of any size would move every 3D
mask on the building, and a scale would move them non-uniformly.

**Parts stay apart.** ODM writes the mesh as several geometries, and merging them
with ``trimesh.util.concatenate`` rebuilds a combined texture atlas - gigabytes
of resident memory for a 3 MB model, which is exactly what a worker container
does not have. The trimmed result is therefore a scene of parts, which the GLB
export writes as one node each.

Limits, stated plainly: this is a geometric filter, not semantic segmentation.
It keeps the biggest structure and discards the rest, so a site with two wings
that the closing cannot bridge keeps only one, and vegetation standing inside the
retained footprint survives.

``trimesh`` is imported inside the functions, for the same reason the OBJ→GLB
conversion does it: this module is reachable from the API process through the
photogrammetry service, and the API image does not install the ML stack.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Two XY corners of the kept plan, in the mesh's own frame: ``(x0, y0, x1, y1)``.
Footprint = tuple[float, float, float, float]

#: Grid resolution used to find the building, in metres. One metre separates a
#: facade from a tree without turning a 200 m site into a huge array.
CELL_M = 1.0
#: Cells of closing before clustering: ODM's mesh is a mosaic of texture patches,
#: so a wall is full of 1-2 m holes that would split it into hundreds of clusters.
CLOSE_CELLS = 2


class MeshTrimError(RuntimeError):
    """The mesh cannot be trimmed safely; the caller keeps what it had."""


@dataclass(frozen=True)
class TrimOptions:
    """Thresholds of the geometric cut.

    Defaults are tuned for a single building on a mostly flat site, reconstructed
    from a few hundred UAV frames at ``--mesh-size 50000``. Sensor scale is
    metres, because ODM's georeferenced mesh is in metres.
    """

    #: Share of the lowest vertices the terrain plane is fitted through.
    terrain_percentile: float = 20.0
    #: Faces this close to the terrain are the ground itself.
    ground_clearance_m: float = 0.3
    #: Height above the terrain that only walls and roofs reach - what the
    #: clusters are built from. Two metres clears kerbs, cars and low walls.
    wall_height_m: float = 2.0
    #: Room kept around the building's cluster, in metres.
    footprint_margin_m: float = 2.0
    #: Clusters smaller than this share of the biggest one are the site, not the
    #: building. ``0`` keeps every cluster (useful when a site is a complex).
    min_region_share: float = 0.25
    #: Optional roof cut, measured from the terrain. ``None`` keeps everything
    #: above the building - poles, cranes, the mast of a neighbouring roof.
    roof_height_m: float | None = None
    #: Refuse a cut that keeps less than this share of the faces. A result this
    #: small means the thresholds are wrong for this site, not that the building
    #: is small - and losing a finished reconstruction is far worse than keeping
    #: a site in it.
    min_keep_ratio: float = 0.1

    @classmethod
    def from_settings(cls) -> TrimOptions:
        """Read the deployment's thresholds from the environment."""
        from app.core.config import settings

        return cls(
            terrain_percentile=settings.MESH_TRIM_TERRAIN_PERCENTILE,
            ground_clearance_m=settings.MESH_TRIM_GROUND_CLEARANCE_M,
            wall_height_m=settings.MESH_TRIM_WALL_HEIGHT_M,
            footprint_margin_m=settings.MESH_TRIM_FOOTPRINT_MARGIN_M,
            min_region_share=settings.MESH_TRIM_MIN_REGION_SHARE,
            roof_height_m=settings.MESH_TRIM_ROOF_HEIGHT_M,
            min_keep_ratio=settings.MESH_TRIM_MIN_KEEP_RATIO,
        )


@dataclass(frozen=True)
class TrimStats:
    """What one cut did, so the log answers "why does the model look like this"."""

    faces_before: int
    faces_after: int
    terrain_z: float
    footprint: Footprint
    regions_kept: int
    regions_dropped: int
    dropped_below_ground: int
    dropped_outside_footprint: int
    dropped_above_roof: int

    @property
    def keep_ratio(self) -> float:
        if self.faces_before <= 0:
            return 0.0
        return self.faces_after / self.faces_before

    def describe(self) -> str:
        x0, y0, x1, y1 = self.footprint
        return (
            f"{self.faces_after}/{self.faces_before} faces kept "
            f"({self.keep_ratio:.0%}); terrain z={self.terrain_z:.2f} m; "
            f"footprint {x1 - x0:.1f}x{y1 - y0:.1f} m; "
            f"{self.regions_kept} region(s) kept, {self.regions_dropped} dropped; "
            f"dropped {self.dropped_below_ground} faces below the terrain, "
            f"{self.dropped_outside_footprint} outside the footprint, "
            f"{self.dropped_above_roof} above the roof"
        )


def _meshes_of(scene: Any) -> list[Any]:
    """The triangle meshes inside a loaded ``trimesh`` scene or mesh."""
    import trimesh

    if isinstance(scene, trimesh.Trimesh):
        return [scene] if len(scene.faces) else []
    geometries = getattr(scene, "geometry", {}) or {}
    return [
        mesh
        for mesh in geometries.values()
        if isinstance(mesh, trimesh.Trimesh) and len(mesh.faces)
    ]


def _terrain_plane(points: Any, percentile: float) -> tuple[float, float, float]:
    """Fit ``z = a*x + b*y + c`` through the lowest part of the model.

    A flat site gives ``a`` and ``b`` near zero; a sloped one tilts the plane, so
    the cut follows the ground instead of slicing across it. The lowest vertices
    are the road and the lawn, which is what the terrain is.
    """
    import numpy as np

    z = points[:, 2]
    low = points[z <= np.percentile(z, percentile)]
    if len(low) < 3:
        # Too few points to fit: a horizontal plane under the model is still a
        # better answer than refusing to cut.
        return 0.0, 0.0, float(np.percentile(z, percentile))

    design = np.column_stack([low[:, 0], low[:, 1], np.ones(len(low))])
    solution, *_ = np.linalg.lstsq(design, low[:, 2], rcond=None)
    a, b, c = (float(value) for value in solution)
    return a, b, c


def _heights_above(points: Any, plane: tuple[float, float, float]) -> Any:
    """Height of every point above the fitted terrain plane."""
    a, b, c = plane
    return points[:, 2] - (a * points[:, 0] + b * points[:, 1] + c)


def _close(mask: Any, radius: int) -> Any:
    """Grow a grid mask by ``radius`` cells in all eight directions.

    The closing is what makes a facade one cluster: ODM's mesh is a mosaic of
    texture patches with narrow gaps along the seams, and without it every wall
    tile would be its own region.
    """
    out = mask.copy()
    for _ in range(radius):
        grown = out.copy()
        grown[1:, :] |= out[:-1, :]
        grown[:-1, :] |= out[1:, :]
        grown[:, 1:] |= out[:, :-1]
        grown[:, :-1] |= out[:, 1:]
        # Diagonals too, so a cluster stays connected through a corner.
        grown[1:, 1:] |= out[:-1, :-1]
        grown[1:, :-1] |= out[:-1, 1:]
        grown[:-1, 1:] |= out[1:, :-1]
        grown[:-1, :-1] |= out[1:, 1:]
        out = grown
    return out


def _regions(mask: Any) -> tuple[Any, dict[int, int]]:
    """Label connected cells of a grid mask (8-connectivity) and count each one."""
    import numpy as np

    labels = np.full(mask.shape, -1, dtype=np.int32)
    sizes: dict[int, int] = {}
    height, width = mask.shape
    label = 0
    for row in range(height):
        for column in range(width):
            if not mask[row, column] or labels[row, column] >= 0:
                continue
            stack = [(row, column)]
            labels[row, column] = label
            count = 0
            while stack:
                current_row, current_column = stack.pop()
                count += 1
                for row_step in (-1, 0, 1):
                    for column_step in (-1, 0, 1):
                        next_row = current_row + row_step
                        next_column = current_column + column_step
                        if (
                            0 <= next_row < height
                            and 0 <= next_column < width
                            and mask[next_row, next_column]
                            and labels[next_row, next_column] < 0
                        ):
                            labels[next_row, next_column] = label
                            stack.append((next_row, next_column))
            sizes[label] = count
            label += 1
    return labels, sizes


def _building_cells(points: Any, heights: Any, options: TrimOptions) -> tuple[Any, Any, int, int]:
    """Rasterise what stands on the ground and keep the building's cluster.

    Returns the kept cell mask, the grid origin as ``(x0, y0)``, and how many
    clusters were kept and dropped. Raises :class:`MeshTrimError` when nothing
    stands above the terrain at all.
    """
    import numpy as np

    standing = heights > options.wall_height_m
    if standing.sum() < 3:
        # A model with nothing two metres tall is not a building we can find; the
        # caller's fallback (the whole mesh above ground) is the honest answer.
        raise MeshTrimError("nothing in the model stands above the terrain")

    x0 = float(points[:, 0].min())
    y0 = float(points[:, 1].min())
    width = int((points[:, 0].max() - x0) / CELL_M) + 2
    depth = int((points[:, 1].max() - y0) / CELL_M) + 2

    occupied = np.zeros((depth, width), dtype=bool)
    columns = ((points[standing, 0] - x0) / CELL_M).astype(int)
    rows = ((points[standing, 1] - y0) / CELL_M).astype(int)
    occupied[rows, columns] = True

    labels, sizes = _regions(_close(occupied, CLOSE_CELLS))
    if not sizes:
        raise MeshTrimError("the model has no cluster of standing geometry")

    largest = max(sizes.values())
    threshold = largest * options.min_region_share
    kept_labels = [label for label, size in sizes.items() if size >= threshold]
    kept = np.isin(labels, kept_labels)

    margin = max(int(math.ceil(options.footprint_margin_m / CELL_M)), 0)
    if margin:
        kept = _close(kept, margin)

    return kept, (x0, y0), len(kept_labels), len(sizes) - len(kept_labels)


def trim_scene(scene: Any, options: TrimOptions | None = None) -> tuple[Any, TrimStats]:
    """Return the building-only mesh (or scene of parts) and what the cut removed.

    Raises :class:`MeshTrimError` when nothing sensible is left - a mesh without
    triangles, a gate that keeps too little - so the caller can fall back to the
    model as it came from ODM instead of storing a husk.
    """
    import numpy as np
    import trimesh

    options = options or TrimOptions.from_settings()
    meshes = _meshes_of(scene)
    if not meshes:
        raise MeshTrimError("the mesh has no triangles")

    points = np.vstack([np.asarray(mesh.vertices, dtype=float) for mesh in meshes])
    if len(points) < 3:
        raise MeshTrimError("the mesh has too few vertices")

    plane = _terrain_plane(points, options.terrain_percentile)
    heights = _heights_above(points, plane)
    kept_cells, (cell_x0, cell_y0), regions_kept, regions_dropped = _building_cells(
        points, heights, options
    )

    faces_before = sum(len(mesh.faces) for mesh in meshes)
    dropped_below = dropped_outside = dropped_above = 0
    kept: list[Any] = []
    kept_faces = 0

    for mesh in meshes:
        # Face centroids, not vertices: a wall triangle that reaches the ground
        # has its centre well above it and survives, which is what keeps the
        # facade standing on the footprint instead of being cut at the kerb.
        centres = np.asarray(mesh.triangles_center, dtype=float)
        centre_heights = _heights_above(centres, plane)
        columns = ((centres[:, 0] - cell_x0) / CELL_M).astype(int)
        rows = ((centres[:, 1] - cell_y0) / CELL_M).astype(int)
        inside = (
            (columns >= 0)
            & (columns < kept_cells.shape[1])
            & (rows >= 0)
            & (rows < kept_cells.shape[0])
        )
        in_footprint = np.zeros(len(centres), dtype=bool)
        in_footprint[inside] = kept_cells[rows[inside], columns[inside]]

        below = centre_heights < options.ground_clearance_m
        above = (
            centre_heights > options.roof_height_m
            if options.roof_height_m is not None
            else np.zeros(len(centres), dtype=bool)
        )
        outside = ~in_footprint
        drop = below | outside | above

        dropped_below += int(below.sum())
        dropped_outside += int(outside.sum())
        dropped_above += int(above.sum())
        keep = ~drop
        if not keep.any():
            continue

        # In place: the scene belongs to this function, and a `copy()` would
        # duplicate each part's texture.
        mesh.update_faces(keep)
        # `update_faces` drops triangles but leaves their vertices behind, and an
        # unreferenced vertex still counts for the model's bounding box. A viewer
        # frames the scene by that box, so leaving them would keep the camera
        # zoomed out to the whole site even though only the building is drawn.
        mesh.remove_unreferenced_vertices()
        if not len(mesh.faces):
            continue
        kept.append(mesh)
        kept_faces += len(mesh.faces)

    if not kept:
        raise MeshTrimError("the cut removed every face of the model")

    # The kept cells' extent, not the grid's: the grid spans the whole site, and a
    # log line saying "116x114 m" would describe the model that was thrown away.
    kept_rows, kept_columns = np.nonzero(kept_cells)
    if not len(kept_rows) or not len(kept_columns):
        raise MeshTrimError("the cut kept no footprint cells")
    x0 = cell_x0 + float(kept_columns.min()) * CELL_M
    x1 = cell_x0 + (float(kept_columns.max()) + 1) * CELL_M
    y0 = cell_y0 + float(kept_rows.min()) * CELL_M
    y1 = cell_y0 + (float(kept_rows.max()) + 1) * CELL_M
    terrain_z = plane[0] * (x0 + x1) / 2 + plane[1] * (y0 + y1) / 2 + plane[2]

    stats = TrimStats(
        faces_before=faces_before,
        faces_after=kept_faces,
        terrain_z=terrain_z,
        footprint=(x0, y0, x1, y1),
        regions_kept=regions_kept,
        regions_dropped=regions_dropped,
        dropped_below_ground=dropped_below,
        dropped_outside_footprint=dropped_outside,
        dropped_above_roof=dropped_above,
    )

    if stats.keep_ratio < options.min_keep_ratio:
        raise MeshTrimError(
            f"the cut would keep only {stats.keep_ratio:.0%} of the faces "
            f"(minimum {options.min_keep_ratio:.0%}); {stats.describe()}"
        )

    if len(kept) == 1:
        result: Any = kept[0]
    else:
        result = trimesh.Scene()
        for index, part in enumerate(kept):
            result.add_geometry(part, node_name=f"part_{index}")
    return result, stats


def trim_file(
    source: Path,
    destination: Path,
    options: TrimOptions | None = None,
) -> TrimStats:
    """Trim the mesh in ``source`` and write the result as a GLB.

    The file type is inferred from the source suffix, so this accepts the OBJ
    fallback as well as ODM's GLB. The export is always GLB: the trimmed mesh is
    what the viewer loads, and a self-contained single file is the contract the
    ``Model3D`` row expects.
    """
    import trimesh

    scene = trimesh.load(source, force="scene")
    trimmed, stats = trim_scene(scene, options)

    payload = trimmed.export(file_type="glb")
    if not payload:
        raise MeshTrimError(f"exporting the trimmed {source.name} produced no data")

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    logger.info("Trimmed %s -> %s: %s", source.name, destination.name, stats.describe())
    return stats


__all__ = ["MeshTrimError", "TrimOptions", "TrimStats", "trim_file", "trim_scene"]
