"""The inspection report as a print-ready document.

Two halves, deliberately kept apart:

* :func:`render_report_html` turns the report payload into one self-contained
  HTML document - inline CSS, photos embedded as ``data:`` URIs - so it renders
  with no network access at all. That is what makes it printable from a container
  that cannot reach the browser-facing storage endpoint.
* :func:`html_to_pdf` prints that document with Playwright's Chromium, which is
  the only thing in the stack that knows how to lay out A4 pages, page breaks and
  a page-number footer.

The document follows the report page on the site:

* **The project comes first**: name, the line that says what the document is,
  when it was generated, the cover photo, who inspected it, the day of the flight
  and the drone, then the summary figures. The defect list follows on the same
  page instead of after a forced page break.
* **Then one card per defect**, laid out like the card on the screen: a header
  strip with the number, the class badge, "drawn by hand" or the model's
  confidence, and how many photos found it; then the photo with the mask drawn on
  it on the left, and the position and the note in the right-hand column.

A printed page cannot run WebGL, so the right-hand column shows a *still* of the
same building: the picture the report page drew (sent with the download), or,
without one, the still the worker drew when the masks were projected
(`app/services/mesh_view.py`). Every page carries the project's name in its
header and the page number in its footer.

Playwright is imported lazily. The package ships in the API image (see the
Dockerfile), but a developer machine that only wants the JSON endpoints does not
need a 150 MB browser to boot the app - and the endpoint says so plainly instead
of failing on an import at startup.
"""

from __future__ import annotations

import base64
import io
import logging
from collections.abc import Mapping
from datetime import date, datetime
from html import escape
from zoneinfo import ZoneInfo

from app.core.exceptions import ReportRenderError
from app.db.models import DefectClass
from app.schemas.report import ProjectReportRead, ReportDefectRead

logger = logging.getLogger(__name__)

#: Class colours, matching the review screen (`utils/defects.ts`). A crack has to
#: look like a crack in the PDF too, or the reader has to re-learn the palette.
CLASS_COLOURS: dict[str, str] = {
    DefectClass.CRACK.value: "#d97706",
    DefectClass.SPALLING.value: "#7c3aed",
}

#: Pill colours of the class badge, as the report page draws it: a tinted
#: background, a matching ring and the text colour of the class.
CLASS_BADGES: dict[str, tuple[str, str, str]] = {
    DefectClass.CRACK.value: ("#fffbeb", "#fde68a", "#b45309"),
    DefectClass.SPALLING.value: ("#f5f3ff", "#ddd6fe", "#6d28d9"),
}

#: Longest photo edge kept in the document. The originals are multi-megabyte UAV
#: frames; downscaling keeps a 40-defect report at a size that opens in a browser
#: tab instead of exhausting the renderer.
PHOTO_MAX_PX = 1_400


def _labels(lang: str) -> dict[str, object]:
    """Labels of the document, in the two languages the app speaks."""
    if lang == "en":
        return {
            "document": "Facade inspection report",
            "project": "Project",
            "location": "Location",
            "description": "Description",
            "inspector": "Inspector",
            "flight_date": "Flight date",
            "uav": "UAV",
            "not_specified": "not specified",
            "created": "Created",
            "generated": "Report generated",
            "summary": "Summary",
            "defects": "Defects",
            "hand_drawn": "Marked by hand",
            "confidence": "Model confidence",
            "comment": "Comment",
            "no_comment": "No comment was left for this defect.",
            "no_defects": "No confirmed damage has been mapped onto the 3D model yet.",
            "photo": "Damage photo",
            "position": "Position on the building",
            "classes": {"crack": "Crack", "spalling": "Spalling"},
            "none": "—",
        }
    return {
        "document": "Звіт про інспекцію фасаду",
        "project": "Проєкт",
        "location": "Розташування",
        "description": "Опис",
        "inspector": "Інспектор",
        "flight_date": "Дата обльоту",
        "uav": "БПЛА",
        "not_specified": "не вказано",
        "created": "Створено",
        "generated": "Звіт сформовано",
        "summary": "Підсумок",
        "defects": "Перелік пошкоджень",
        "hand_drawn": "Розмічено вручну",
        "confidence": "Впевненість моделі",
        "comment": "Коментар",
        "no_comment": "Коментар до цього пошкодження не заповнено.",
        "no_defects": "На 3D-модель ще не спроєктовано жодного підтвердженого пошкодження.",
        "photo": "Фото пошкодження",
        "position": "Розташування на будівлі",
        "classes": {"crack": "Тріщина", "spalling": "Відшарування"},
        "none": "—",
    }


#: Counted nouns, as (one, few, many) - the same forms as the site's
#: `inspector.report.summary` keys. English uses the first two.
_COUNTED: dict[str, dict[str, tuple[str, str, str]]] = {
    "uk": {
        "defects": ("дефект", "дефекти", "дефектів"),
        "crack": ("тріщина", "тріщини", "тріщин"),
        "spalling": ("відшарування", "відшарування", "відшарувань"),
        "frames": ("кадр", "кадри", "кадрів"),
        "photos": ("фото", "фото", "фото"),
    },
    "en": {
        "defects": ("defect", "defects", "defects"),
        "crack": ("crack", "cracks", "cracks"),
        "spalling": ("spalling", "spalling", "spalling"),
        "frames": ("frame", "frames", "frames"),
        "photos": ("photo", "photos", "photos"),
    },
}


def _counted(count: int, noun: str, lang: str) -> str:
    """"2 дефекти" / "5 дефектів" / "2 defects": the number with the right form.

    Ukrainian picks by the last two digits (11-14 take the "many" form), as the
    site's plural rule does.
    """
    one, few, many = _COUNTED["en" if lang == "en" else "uk"][noun]
    if lang == "en":
        return f"{count} {one if count == 1 else few}"
    tens, units = count % 100, count % 10
    if units == 1 and tens != 11:
        form = one
    elif 2 <= units <= 4 and not 12 <= tens <= 14:
        form = few
    else:
        form = many
    return f"{count} {form}"


def _date(value: datetime, lang: str, tz: str) -> str:
    """Date and time in the reader's zone, as each language writes it."""
    local = value.astimezone(ZoneInfo(tz))
    if lang == "en":
        return local.strftime("%d %b %Y, %H:%M")
    return local.strftime("%d.%m.%Y, %H:%M")


def _day(value: date, lang: str) -> str:
    """A calendar day with no time: the flight date carries no zone to convert."""
    if lang == "en":
        return value.strftime("%d %b %Y")
    return value.strftime("%d.%m.%Y")


# --------------------------------------------------------------------- images
def _encode_jpeg(raw: bytes, max_px: int) -> bytes | None:
    """Decode, downscale and re-encode as JPEG.

    Pillow is already a dependency (the worker's previews), and it is the only
    thing here that can read the TIFF frames the pipeline accepts - Chromium
    cannot render TIFF at all. Returns ``None`` for bytes it cannot decode, so a
    corrupt frame is a missing photo in the report rather than a failed document.
    """
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw)) as image:
            image = ImageOps.exif_transpose(image)
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            image.thumbnail((max_px, max_px))
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=84, optimize=True)
            return buffer.getvalue()
    except Exception:  # noqa: BLE001 - any undecodable object is a missing photo
        logger.warning("Could not decode a frame for the report", exc_info=True)
        return None


def photo_data_uri(raw: bytes) -> str | None:
    """The whole frame, print-sized, as a data URI."""
    jpeg = _encode_jpeg(raw, PHOTO_MAX_PX)
    return None if jpeg is None else f"data:image/jpeg;base64,{base64.b64encode(jpeg).decode('ascii')}"


# ----------------------------------------------------------------------- html
def _mask_svg(defect: ReportDefectRead) -> str:
    """The mask drawn over a photo, in normalized [0, 1] coordinates.

    The SVG fills its image box exactly (`preserveAspectRatio="none"`), so the
    polygon lands on the same damage the reviewer saw in the app - the report is
    a record of that review, not a second, independently drawn annotation.
    """
    rings = defect.mask_polygon or []
    if not rings:
        return ""
    colour = CLASS_COLOURS.get(defect.defect_class.value, "#d97706")
    polygons = []
    for ring in rings:
        try:
            points = " ".join(f"{float(p['x']):.5f},{float(p['y']):.5f}" for p in ring)
        except (KeyError, TypeError, ValueError):
            continue
        if points:
            polygons.append(
                f'<polygon points="{points}" fill="{colour}" fill-opacity="0.28" '
                f'stroke="{colour}" stroke-width="1.2" vector-effect="non-scaling-stroke" />'
            )
    if not polygons:
        return ""
    return (
        '<svg class="mask" viewBox="0 0 1 1" preserveAspectRatio="none" '
        'xmlns="http://www.w3.org/2000/svg">' + "".join(polygons) + "</svg>"
    )


CSS = """
@page { size: A4; margin: 15mm 13mm 18mm; }
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: "DejaVu Sans", Arial, Helvetica, sans-serif;
  font-size: 9.5pt;
  line-height: 1.45;
  color: #0f172a;
}
h1 { font-size: 20pt; margin: 0 0 2mm; letter-spacing: -0.02em; }
.subtitle { color: #475569; font-size: 10pt; margin: 0; }
.generated { color: #94a3b8; font-size: 8.5pt; margin: 1mm 0 0; }
h2 { font-size: 11pt; margin: 6mm 0 2.5mm; padding-bottom: 1mm; border-bottom: 1px solid #e2e8f0; break-after: avoid; }

/* The project, then the defect list on the same page: no forced break, so the
   first page is not left half empty when the cover is short. */
/* The cover sits beside the project's details rather than above them: stacked,
   the two pushed the first defect card off page one and left it half empty. */
.project { display: flex; gap: 5mm; align-items: flex-start; }
.project .meta { flex: 1; }
.cover { width: 70mm; height: 46mm; object-fit: cover; border-radius: 2mm; flex: none; }
table { width: 100%; border-collapse: collapse; }
.meta td { padding: 1.2mm 0; vertical-align: top; }
.meta td.key { width: 38mm; color: #64748b; }
.stats { display: flex; gap: 3mm; margin-top: 3mm; }
.stat { flex: 1 1 auto; border: 1px solid #e2e8f0; border-radius: 2mm; padding: 2.5mm 3mm; white-space: nowrap; }
/* One label per figure, number included ("2 ДЕФЕКТИ"), as on the report page. */
.stat .value { font-size: 10.5pt; font-weight: 700; letter-spacing: 0.01em; text-transform: uppercase; }

/* From page two: one card per defect, arranged like the report page. */
.entry {
  border: 1px solid #e2e8f0;
  border-radius: 3mm;
  margin-bottom: 4mm;
  overflow: hidden;
  break-inside: avoid;
}
.entry-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 2.5mm;
  padding: 2.5mm 3.5mm;
  border-bottom: 1px solid #f1f5f9;
}
.entry-index { font-size: 9pt; font-weight: 600; color: #94a3b8; }
.badge {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  padding: 0.5mm 2.2mm;
  font-size: 8pt;
  font-weight: 600;
  border: 1px solid;
}
.entry-meta { font-size: 8.5pt; color: #64748b; }
.entry-grid { display: flex; gap: 3.5mm; padding: 3.5mm; }
.entry-main { flex: 1.55; min-width: 0; }
.entry-side { flex: 1; min-width: 45mm; display: flex; flex-direction: column; gap: 3.5mm; }
.figure-label {
  font-size: 7pt;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: #94a3b8;
  margin: 0 0 1.5mm;
}
.photo { position: relative; border-radius: 2mm; overflow: hidden; background: #0f172a; }
.photo img { display: block; width: 100%; max-height: 88mm; object-fit: contain; }
.mask { position: absolute; inset: 0; width: 100%; height: 100%; }
.view { border-radius: 2mm; overflow: hidden; background: #0a1018; }
.view img { display: block; width: 100%; }
.comment {
  border: 1px solid #e2e8f0;
  border-radius: 2mm;
  padding: 2.5mm;
  font-size: 8.5pt;
  white-space: pre-wrap;
  min-height: 18mm;
}
.comment.empty { color: #94a3b8; font-style: italic; }
.muted { color: #94a3b8; }
.empty-state { padding: 6mm; border: 1px dashed #cbd5e1; border-radius: 2mm; color: #64748b; text-align: center; }
"""


def _entry_html(
    index: int,
    defect: ReportDefectRead,
    photos: Mapping[str, str],
    views: Mapping[str, str],
    labels: Mapping[str, object],
    lang: str,
) -> str:
    """One defect card, in the order the report page shows it."""
    classes = labels["classes"]
    assert isinstance(classes, Mapping)
    class_name = escape(str(classes.get(defect.defect_class.value, defect.defect_class.value)))
    background, ring, text = CLASS_BADGES.get(
        defect.defect_class.value, ("#f8fafc", "#e2e8f0", "#334155")
    )

    comment = defect.comment.strip() if defect.comment else ""
    comment_html = (
        f'<div class="comment">{escape(comment)}</div>'
        if comment
        else f'<div class="comment empty">{escape(str(labels["no_comment"]))}</div>'
    )

    key = str(defect.defect_id)
    uri = photos.get(key)
    if uri is None:
        photo_html = '<div class="empty-state">—</div>'
    else:
        photo_html = (
            '<div class="photo">'
            f'<img src="{uri}" alt="{escape(defect.image_file_path)}" />'
            f"{_mask_svg(defect)}"
            "</div>"
        )

    # Hand-drawn masks carry no model confidence: saying so is the honest label.
    origin = (
        escape(str(labels["hand_drawn"]))
        if defect.hand_drawn or defect.confidence_score is None
        else f'{escape(str(labels["confidence"]))} {defect.confidence_score * 100:.0f}%'
    )

    view = views.get(str(defect.group_id))
    # The building itself, from the side the damage faces: the picture the report
    # page drew, or the worker's still. Without either the column holds the note.
    location_html = (
        f'<div><p class="figure-label">{escape(str(labels["position"]))}</p>'
        f'<div class="view"><img src="{view}" alt="" /></div></div>'
        if view
        else ""
    )

    return f"""
    <section class="entry">
      <header class="entry-head">
        <span class="entry-index">{index:02d}</span>
        <span class="badge" style="background:{background};border-color:{ring};color:{text}">
          {class_name}
        </span>
        <span class="entry-meta">
          {origin} · {escape(_counted(defect.source_count, "photos", lang))}
        </span>
      </header>
      <div class="entry-grid">
        <div class="entry-main">
          <p class="figure-label">{escape(str(labels["photo"]))}</p>
          {photo_html}
        </div>
        <div class="entry-side">
          {location_html}
          <div>
            <p class="figure-label">{escape(str(labels["comment"]))}</p>
            {comment_html}
          </div>
        </div>
      </div>
    </section>
    """


def render_report_html(
    report: ProjectReportRead,
    *,
    photos: Mapping[str, str],
    views: Mapping[str, str],
    cover: str | None,
    lang: str = "uk",
    tz: str = "Europe/Kyiv",
) -> str:
    """One self-contained HTML document for the PDF.

    Built with an f-string rather than a template engine: the document is one
    page of fixed structure, and every value that comes from the database is
    escaped here. The photos are data URIs, so Chromium needs no network - which
    is what lets the API run in a container with no route to the storage
    endpoint a browser would use.
    """
    labels = _labels(lang)
    project = report.project
    none = escape(str(labels["none"]))
    cover_html = (
        f'<img class="cover" src="{cover}" alt="{escape(project.name)}" />' if cover else ""
    )

    def row(label: str, value: str) -> str:
        return f'<tr><td class="key">{escape(str(labels[label]))}</td><td>{value}</td></tr>'

    # The flight day comes from the frames' EXIF; a sortie without one falls
    # back to the day the project was created.
    flight = (
        _day(report.flight_date, lang)
        if report.flight_date is not None
        else _date(project.created_at, lang, tz).split(",")[0]
    )
    meta_rows = [
        row("inspector", escape(report.inspector_name) if report.inspector_name else none),
        row("flight_date", flight),
        row(
            "uav",
            escape(report.uav_type)
            if report.uav_type
            else f'<span class="muted">{escape(str(labels["not_specified"]))}</span>',
        ),
        row("location", escape(project.location) if project.location else none),
        row("created", _date(project.created_at, lang, tz)),
    ]
    if project.description:
        meta_rows.append(row("description", escape(project.description)))

    stats = [
        _counted(report.total_defects, "defects", lang),
        _counted(report.crack_defects, "crack", lang),
        _counted(report.spalling_defects, "spalling", lang),
        _counted(project.stats.total_images, "frames", lang),
    ]
    stats_html = "".join(
        f'<div class="stat"><div class="value">{escape(value)}</div></div>' for value in stats
    )

    if report.defects:
        entries_html = "".join(
            _entry_html(index, defect, photos, views, labels, lang)
            for index, defect in enumerate(report.defects, start=1)
        )
    else:
        entries_html = f'<div class="empty-state">{escape(str(labels["no_defects"]))}</div>'

    return f"""<!DOCTYPE html>
<html lang="{escape(lang)}">
<head>
  <meta charset="utf-8" />
  <title>{escape(str(labels["document"]))} — {escape(project.name)}</title>
  <style>{CSS}</style>
</head>
<body>
  <h1>{escape(project.name)}</h1>
  <p class="subtitle">{escape(str(labels["document"]))}</p>
  <p class="generated">{escape(str(labels["generated"]))} — {_date(report.generated_at, lang, tz)}</p>

  <h2>{escape(str(labels["project"]))}</h2>
  <div class="project">
    <table class="meta">{"".join(meta_rows)}</table>
    {cover_html}
  </div>

  <h2>{escape(str(labels["summary"]))}</h2>
  <div class="stats">{stats_html}</div>

  <h2>{escape(str(labels["defects"]))}</h2>
  {entries_html}
</body>
</html>
"""


async def html_to_pdf(html: str, *, title: str = "") -> bytes:
    """Print an HTML document to A4 PDF with Chromium.

    The browser is launched per request: a report is generated on demand, and
    keeping a Chromium instance alive in the API process would hold hundreds of
    megabytes for an endpoint that is pressed once per inspection. A missing
    package or a missing browser binary is reported as an unavailable renderer,
    not as an internal error - both are deployment problems with a known fix.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:  # pragma: no cover - depends on the deployment
        raise ReportRenderError(
            "The PDF renderer is not installed in this environment. Install the "
            "`playwright` package and its Chromium browser to generate reports."
        ) from exc

    # The project's name on every page, so a loose printed page says what it is
    # from. Chromium renders these templates in their own context, which is why
    # the font and colour are set inline.
    header = (
        '<div style="width:100%;font:8px \'DejaVu Sans\',Arial,sans-serif;color:#94a3b8;'
        'padding:0 13mm;display:flex;justify-content:space-between;">'
        f"<span>{escape(title)}</span><span></span></div>"
    )
    footer = (
        '<div style="width:100%;font:9px \'DejaVu Sans\',Arial,sans-serif;color:#94a3b8;'
        'padding:0 13mm;text-align:right;">'
        '<span class="pageNumber"></span> / <span class="totalPages"></span></div>'
    )

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--no-sandbox"])
            try:
                page = await browser.new_page()
                await page.set_content(html, wait_until="load")
                # Give the embedded images a moment to decode before printing: a
                # large data URI is not needed by the layout, but Chromium paints
                # it asynchronously and can print the box empty.
                await page.evaluate(
                    "() => Promise.all(Array.from(document.images).map((i) => i.decode().catch(() => {})))"
                )
                return await page.pdf(
                    format="A4",
                    print_background=True,
                    display_header_footer=True,
                    header_template=header,
                    footer_template=footer,
                    margin={
                        "top": "15mm",
                        "bottom": "18mm",
                        "left": "13mm",
                        "right": "13mm",
                    },
                )
            finally:
                # Inside the driver's context, so the browser is closed while the
                # connection that owns it is still alive.
                await browser.close()
    except ReportRenderError:
        raise
    except Exception as exc:  # noqa: BLE001 - browser/launch failures are one class here
        logger.exception("Could not print the inspection report")
        raise ReportRenderError(
            "The PDF could not be generated: the report renderer failed to start. "
            "Check that Chromium is installed for Playwright in this environment "
            f"({type(exc).__name__}: {exc})"
        ) from exc


__all__ = [
    "render_report_html",
    "html_to_pdf",
    "photo_data_uri",
    "PHOTO_MAX_PX",
]
