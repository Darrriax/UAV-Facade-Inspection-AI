"""Small display copies of single uploaded photos (avatars and project covers).

Why this exists: both photos are stored exactly as uploaded, and a phone or
drone photo is typically 4000+ px wide and several megabytes. The header shows
the avatar at 32 px and the dashboard shows a cover at card width, so every page
view downloaded megabytes to draw a thumbnail. A downscaled JPEG is stored next
to the original at upload time and is what the browser gets; the original stays
for anything that needs full resolution (the PDF report embeds the cover).

The key of the small copy is *derived* from the original's key
(``users/<id>/avatar.png`` -> ``users/<id>/avatar.small.jpg``), the same idea as
the frame previews in :mod:`app.core.storage`: no database column, so no
migration, and existing rows work as soon as the backfill command has run.
Because the derived key ignores the original's extension, a re-upload with a
different extension overwrites the same small object instead of orphaning one.

The resize runs synchronously in the API on upload rather than in a Celery
task: it is one photo, the API image already ships Pillow for the frame
previews, and the result is needed by the very next request (the screen that
uploaded the photo shows it immediately). A task would add a window in which
the photo is "uploaded but not yet viewable" for no real gain.
"""

from __future__ import annotations

import io
import logging
from typing import BinaryIO

from app.core.storage import StorageBackend

logger = logging.getLogger(__name__)

#: Longest side of an avatar's small copy. Shown at 32 px in the header and at
#: most ~128 px on the profile page; 256 keeps it sharp on a 2x screen.
AVATAR_MAX_SIDE = 256
#: Longest side of a cover's small copy. A dashboard card is at most ~420 px
#: wide; 1280 stays sharp on high-density screens and in the edit dialog.
COVER_MAX_SIDE = 1280
_JPEG_QUALITY = 82


def small_variant_key(original_key: str) -> str:
    """Key of the small copy that belongs to ``original_key``."""
    base, _, _ = original_key.rpartition(".")
    return f"{base or original_key}.small.jpg"


def make_small_jpeg(fileobj: BinaryIO, max_side: int) -> io.BytesIO:
    """Downscale an image to a JPEG whose longest side is at most ``max_side``.

    EXIF orientation is applied first, so a portrait phone photo does not come
    out lying on its side (the browser rotates the original by its EXIF tag,
    but a re-encoded copy without the tag would not be). Pillow is imported
    lazily, matching :meth:`ImageService._store_previews`.
    """
    from PIL import Image, ImageOps

    fileobj.seek(0)
    with Image.open(fileobj) as source:
        image = ImageOps.exif_transpose(source)
        if image.mode != "RGB":
            image = image.convert("RGB")
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=_JPEG_QUALITY, optimize=True, progressive=True)
    buffer.seek(0)
    return buffer


def store_small_variant(
    storage: StorageBackend, source: bytes | BinaryIO, original_key: str, max_side: int
) -> str | None:
    """Write the small copy of an uploaded photo; return its key, or None.

    ``source`` is the photo's bytes, or an open file the caller still owns. An
    upload's own stream is no good here: boto3's ``upload_fileobj`` closes it
    once the original is stored, and reading (or even rewinding) it afterwards
    raised "I/O operation on closed file" - which escaped as a 500 and failed
    every avatar and cover upload. The upload paths therefore read the bytes
    once and hand them to both writes.

    Best-effort: a photo Pillow cannot decode (an unusual TIFF, say) is still a
    valid upload, and the signing code falls back to the original when the
    small copy is missing. Failing the whole upload over an optimisation would
    be the wrong trade.
    """
    key = small_variant_key(original_key)
    fileobj = io.BytesIO(source) if isinstance(source, bytes) else source
    try:
        storage.upload_stream(make_small_jpeg(fileobj, max_side), key, "image/jpeg")
    except Exception:  # noqa: BLE001 - the original is stored; this is an extra
        logger.warning("Could not create the small copy of '%s'", original_key, exc_info=True)
        return None
    return key


def display_key(storage: StorageBackend, original_key: str) -> str:
    """The key to hand to the browser: the small copy if it exists, else the original.

    One HEAD request. Photos uploaded before small copies existed have none
    until ``app.cli generate-small-photos`` is run, and a backend without
    ``object_exists`` (a test fake) simply serves the original.
    """
    exists = getattr(storage, "object_exists", None)
    small = small_variant_key(original_key)
    try:
        if exists is not None and exists(small):
            return small
    except Exception:  # noqa: BLE001 - a failed HEAD just means "serve the original"
        logger.warning("Could not check '%s'", small, exc_info=True)
    return original_key
