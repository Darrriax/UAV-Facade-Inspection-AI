"""Gimbal pitch read from a drone photo's XMP metadata, and the facade gate.

DJI (and most other drones) store the camera angle in the XMP packet of each
JPEG as ``GimbalPitchDegree``: -90 is straight down (nadir), 0 is horizontal,
positive is up. A facade is vertical, so the photos the damage detector is meant
for are the level ones; tilted and nadir frames are for the 3D reconstruction.
The pipeline therefore runs the detector only on frames within
``FACADE_PITCH_TOLERANCE_DEG`` of horizontal.

Only the leading part of the file is read: the XMP packet sits in the first
APP1 segment, well before the image data.
"""

from __future__ import annotations

import re
from pathlib import Path

#: Enough to cover the APP1/XMP segment of a DJI JPEG without reading the image.
HEADER_BYTES = 256 * 1024

#: ``inspection_images.detection_skipped_reason`` for a frame the gate kept from
#: the detector.
SKIPPED_BY_PITCH = "camera_pitch"

_PITCH_PATTERN = re.compile(
    rb"GimbalPitchDegree\s*=\s*[\"']\s*([-+]?\d+(?:\.\d+)?)"
    rb"|<[^>]*GimbalPitchDegree[^>]*>\s*([-+]?\d+(?:\.\d+)?)\s*<",
)


def pitch_from_header(header: bytes) -> float | None:
    """Gimbal pitch in degrees from a file's leading bytes, or None without the tag."""
    match = _PITCH_PATTERN.search(header)
    if match is None:
        return None
    raw = match.group(1) or match.group(2)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def read_gimbal_pitch(image_path: Path) -> float | None:
    """Gimbal pitch in degrees, or None when the photo carries no such tag."""
    try:
        with image_path.open("rb") as handle:
            header = handle.read(HEADER_BYTES)
    except OSError:
        return None
    return pitch_from_header(header)


def outside_facade_tolerance(pitch: float | None, tolerance: float) -> bool:
    """True when the camera is tilted more than ``tolerance`` degrees from level.

    The bounds are inclusive: -10 and +10 pass a 10 degree tolerance. A frame
    without pitch metadata is never kept out - a camera that writes no XMP would
    otherwise lose all detection - which also means such a frame reaches the
    detector whatever its real angle.
    """
    return pitch is not None and abs(pitch) > tolerance
