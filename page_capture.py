"""Turn a camera photo of a paper form into a flat, scan-like page.

Pure Pillow, so it behaves the same on macOS and Windows and in tests:

1. Find the page outline, or use one the camera helper already detected.
2. Correct perspective onto a US-letter page (other shapes keep their proportions).
3. Even out lighting so paper reads white and ink stays dark, the way the scan
   readers in ``pipeline`` and ``raster_marks`` expect.
4. Report problems a person can fix by retaking the photo.

The result is combined into an image-only PDF, so captured pages enter the same
tested import path as scanned PDFs. Nothing here writes to disk or logs content.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import io
import math
from typing import Sequence

from PIL import Image, ImageFilter, ImageMath, ImageOps, ImageStat

from limits import MAX_PAGES

CAPTURE_DPI = 280            # stored page resolution, about what an 8-megapixel document camera sees
REDUCED_DPI = 200            # used instead when a patient has too many pages to store at full detail
LETTER = (8.5, 11.0)
LETTER_TOLERANCE = .15       # measured aspect within 15% of letter snaps to letter
MAX_CAPTURE_PAGES = MAX_PAGES - 2   # room for a bundle cover page
MAX_PDF_BYTES = 12 * 1024 * 1024    # pipeline.MAX_BYTES
DETECT_SIDE = 360            # working size for the fallback outline finder
MIN_PAGE_SHARE = .12         # the page must cover at least this share of the photo
MAX_PAGE_SHARE = .97         # and some surface must show around it
MIN_CONTRAST = 25            # paper and surface must differ by this much (log grey levels)
EDGE_MARGIN = .012           # outline this close to the photo edge may be cut off
MIN_DPI = 120                # below this, small handwriting is unreliable
GLARE_LEVEL, GLARE_SHARE = 250, .03
DIM_LEVEL = 90
SHADOW_RATIO = .45
SHARPNESS_WIDTH = 1000
MIN_SHARPNESS = 120.0        # Laplacian variance at 1000 px wide; text pages blurred by ~0.02 in fall below


class PageNotFound(ValueError):
    """No page outline could be found in the photo."""


Quad = list[tuple[float, float]]


@dataclass
class CapturedPage:
    image: Image.Image               # flattened grayscale page
    quad: Quad                       # outline in the photo, normalized, TL TR BR BL
    detected_by: str                 # "camera" (helper) or "outline" (fallback finder)
    size_inches: tuple[float, float]
    effective_dpi: float
    metrics: dict[str, float] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)


def order_quad(points: Sequence[Sequence[float]]) -> Quad:
    """Order four corner points as top-left, top-right, bottom-right, bottom-left."""
    if len(points) != 4:
        raise ValueError("A page outline needs four corners.")
    pts = [(float(x), float(y)) for x, y in points]
    if not all(math.isfinite(v) for p in pts for v in p):
        raise ValueError("A page outline has invalid corners.")
    cx = sum(p[0] for p in pts) / 4
    cy = sum(p[1] for p in pts) / 4
    # Sort by angle around the centre (clockwise in image coordinates), then start at top-left.
    pts.sort(key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
    start = min(range(4), key=lambda i: pts[i][0] + pts[i][1])
    ordered = pts[start:] + pts[:start]
    if len({(round(x, 6), round(y, 6)) for x, y in ordered}) != 4:
        raise ValueError("A page outline has repeated corners.")
    return ordered


def _area(quad: Quad) -> float:
    return abs(sum(quad[i][0] * quad[(i + 1) % 4][1] - quad[(i + 1) % 4][0] * quad[i][1] for i in range(4))) / 2


def _convex(quad: Quad) -> bool:
    signs = set()
    for i in range(4):
        (x1, y1), (x2, y2), (x3, y3) = quad[i], quad[(i + 1) % 4], quad[(i + 2) % 4]
        cross = (x2 - x1) * (y3 - y2) - (y2 - y1) * (x3 - x2)
        if abs(cross) > 1e-12:
            signs.add(cross > 0)
    return len(signs) == 1


def _otsu(histogram: list[int]) -> tuple[int, float]:
    """Best two-class threshold and the gap between the two class means (0 if one class)."""
    total = sum(histogram)
    weighted = sum(i * count for i, count in enumerate(histogram))
    background = background_sum = 0
    best, threshold, gap = -1.0, 128, 0.0
    for level, count in enumerate(histogram):
        background += count
        if background == 0:
            continue
        foreground = total - background
        if foreground == 0:
            break
        background_sum += level * count
        mean_b = background_sum / background
        mean_f = (weighted - background_sum) / foreground
        between = background * foreground * (mean_b - mean_f) ** 2
        if between > best:
            best, threshold, gap = between, level, mean_f - mean_b
    return threshold, gap


_LOG_LEVELS = [round(255 * math.log1p(v) / math.log1p(255)) for v in range(256)]


def detect_page(photo: Image.Image) -> Quad | None:
    """Find a light page on a darker surface. Returns a normalized outline or None.

    This is the fallback when the camera helper's own detector found nothing,
    and the only detector off macOS. It needs contrast: use a dark mat.
    """
    gray = photo.convert("L")
    scale = DETECT_SIDE / max(gray.size)
    width, height = max(8, round(gray.width * scale)), max(8, round(gray.height * scale))
    small = gray.resize((width, height), Image.Resampling.BOX).filter(ImageFilter.MedianFilter(3))
    # Light falling off across the desk scales page and desk alike; on a log scale that
    # becomes an even shift, so one threshold still separates paper from the darker surface.
    small = small.point(_LOG_LEVELS)
    threshold, gap = _otsu(small.histogram())
    if gap < MIN_CONTRAST:
        return None   # one even surface: no page edge to find
    pixels = small.tobytes()
    bright = bytearray(1 if value > threshold else 0 for value in pixels)
    seen = bytearray(width * height)
    best: list[int] = []
    for start in range(width * height):
        if not bright[start] or seen[start]:
            continue
        component = []
        queue = deque([start])
        seen[start] = 1
        while queue:
            index = queue.popleft()
            component.append(index)
            x, y = index % width, index // width
            for neighbour, ok in ((index - 1, x > 0), (index + 1, x < width - 1),
                                  (index - width, y > 0), (index + width, y < height - 1)):
                if ok and bright[neighbour] and not seen[neighbour]:
                    seen[neighbour] = 1
                    queue.append(neighbour)
        if len(component) > len(best):
            best = component
    if len(best) < MIN_PAGE_SHARE * width * height:
        return None
    coords = [(i % width, i // width) for i in best]
    corners = [min(coords, key=lambda p: p[0] + p[1]), max(coords, key=lambda p: p[0] - p[1]),
               max(coords, key=lambda p: p[0] + p[1]), min(coords, key=lambda p: p[0] - p[1])]
    quad = [((x + .5) / width, (y + .5) / height) for x, y in corners]
    try:
        quad = order_quad(quad)
    except ValueError:
        return None
    # A page fills its outline; a blob of desk clutter does not.
    if _area(quad) > MAX_PAGE_SHARE:
        return None   # the whole view is bright: the camera is too close to see the page edges
    if not _convex(quad) or _area(quad) * width * height < .75 * len(best) or len(best) < .7 * _area(quad) * width * height:
        return None
    return quad


def _solve(matrix: list[list[float]], values: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting for the 8x8 perspective system."""
    n = len(values)
    rows = [row[:] + [value] for row, value in zip(matrix, values)]
    for column in range(n):
        pivot = max(range(column, n), key=lambda r: abs(rows[r][column]))
        if abs(rows[pivot][column]) < 1e-12:
            raise ValueError("The page outline is degenerate.")
        rows[column], rows[pivot] = rows[pivot], rows[column]
        for r in range(n):
            if r != column:
                factor = rows[r][column] / rows[column][column]
                if factor:
                    rows[r] = [a - factor * b for a, b in zip(rows[r], rows[column])]
    return [rows[i][n] / rows[i][i] for i in range(n)]


def perspective_coefficients(size: tuple[int, int], source: Quad) -> list[float]:
    """Pillow PERSPECTIVE coefficients that map an output page of ``size`` onto ``source`` (pixels)."""
    width, height = size
    targets = [(0, 0), (width, 0), (width, height), (0, height)]
    matrix, values = [], []
    for (x, y), (u, v) in zip(targets, source):
        matrix.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        values.append(u)
        matrix.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        values.append(v)
    return _solve(matrix, values)


def _distance(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def page_size(quad_px: Quad) -> tuple[float, float]:
    """Page size in inches from the outline's proportions, snapping to US letter."""
    tl, tr, br, bl = quad_px
    width = max(_distance(tl, tr), _distance(bl, br))
    height = max(_distance(tl, bl), _distance(tr, br))
    if width <= 0 or height <= 0:
        raise ValueError("The page outline is degenerate.")
    aspect = height / width
    portrait, landscape = LETTER[1] / LETTER[0], LETTER[0] / LETTER[1]
    if abs(aspect - portrait) / portrait <= LETTER_TOLERANCE:
        return LETTER
    if abs(aspect - landscape) / landscape <= LETTER_TOLERANCE:
        return LETTER[1], LETTER[0]
    return (LETTER[1] / aspect, LETTER[1]) if aspect >= 1 else (LETTER[1], LETTER[1] * aspect)


def flatten_lighting(gray: Image.Image) -> tuple[Image.Image, Image.Image]:
    """Divide out the paper's lighting. Returns (flattened page, estimated paper brightness)."""
    width, height = gray.size
    small = gray.resize((max(1, width // 16), max(1, height // 16)), Image.Resampling.BOX)
    # The brightest nearby value is paper, not ink; blur it into a smooth lighting map.
    paper = small.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(3))
    lighting = paper.resize((width, height), Image.Resampling.BILINEAR)
    flat = ImageMath.lambda_eval(
        lambda a: a["convert"](a["float"](a["g"]) * 255 / a["max"](a["b"], 1), "L"), g=gray, b=lighting)
    histogram = flat.histogram()
    total, running, low = sum(histogram), 0, 0
    for level, count in enumerate(histogram):
        running += count
        if running >= total * .005:
            low = level
            break
    if 40 < low < 200:
        # Washed-out ink (for example, pencil under bright light): stretch it back towards black.
        flat = flat.point([max(0, min(255, round((v - low) * 255 / (255 - low)))) for v in range(256)])
    return flat, paper


def _percentile(image: Image.Image, share: float) -> int:
    histogram = image.histogram()
    total, running = sum(histogram), 0
    for level, count in enumerate(histogram):
        running += count
        if running >= total * share:
            return level
    return 255


def assess(warped: Image.Image, flat: Image.Image, paper: Image.Image, quad: Quad, effective_dpi: float) -> tuple[dict, list[str]]:
    """Quality numbers and plain-language problems for one captured page."""
    histogram = warped.histogram()
    glare = sum(histogram[GLARE_LEVEL:]) / max(1, sum(histogram))
    brightness = ImageStat.Stat(paper).median[0]
    shadow = _percentile(paper, .05) / max(1, _percentile(paper, .95))
    sample = flat.resize((SHARPNESS_WIDTH, max(1, round(flat.height * SHARPNESS_WIDTH / flat.width))), Image.Resampling.BOX)
    edges = sample.filter(ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128))
    sharpness = ImageStat.Stat(edges).var[0]
    near_edge = any(x < EDGE_MARGIN or y < EDGE_MARGIN or x > 1 - EDGE_MARGIN or y > 1 - EDGE_MARGIN for x, y in quad)
    metrics = {"glare": round(glare, 4), "brightness": round(brightness, 1), "shadow": round(shadow, 3),
               "sharpness": round(sharpness, 1), "effectiveDpi": round(effective_dpi, 1)}
    issues = []
    if near_edge:
        issues.append("Part of the page may be outside the photo.")
    if effective_dpi < MIN_DPI:
        issues.append("The page is small in the photo. Move the camera closer.")
    if sharpness < MIN_SHARPNESS:
        issues.append("The page looks blurred. Hold still and retake.")
    if glare > GLARE_SHARE:
        issues.append("Bright glare on the page. Tilt the light or the page and retake.")
    if brightness < DIM_LEVEL:
        issues.append("The page is dim. Add light and retake.")
    elif shadow < SHADOW_RATIO:
        issues.append("A strong shadow crosses the page. Move the light or your hand and retake.")
    return metrics, issues


def prepare_page(photo: Image.Image, quad: Sequence[Sequence[float]] | None = None, *,
                 dpi: int = CAPTURE_DPI, rotate: int = 0) -> CapturedPage:
    """Correct, flatten and assess one photo. ``quad`` is a normalized outline from the camera.

    ``rotate`` turns the finished page clockwise by 0, 90, 180 or 270 degrees.
    """
    if rotate not in (0, 90, 180, 270):
        raise ValueError("Rotate pages by 0, 90, 180 or 270 degrees.")
    photo = ImageOps.exif_transpose(photo)
    detected_by = "camera"
    outline = None
    if quad is not None:
        try:
            outline = order_quad(quad)
            if _area(outline) < MIN_PAGE_SHARE or not _convex(outline):
                outline = None
        except ValueError:
            outline = None
    if outline is None:
        detected_by = "outline"
        outline = detect_page(photo)
    if outline is None:
        raise PageNotFound("No page found in the photo. Place the whole form on a dark surface under the camera.")
    gray = photo.convert("L")
    source = [(x * gray.width, y * gray.height) for x, y in outline]
    inches = page_size(source)
    tl, tr, br, bl = source
    effective_dpi = min(max(_distance(tl, tr), _distance(bl, br)) / inches[0],
                        max(_distance(tl, bl), _distance(tr, br)) / inches[1])
    # Shrink very large photos first so the warp does not alias fine strokes.
    reduce = effective_dpi / (dpi * 1.25)
    if reduce > 1.05:
        gray = gray.resize((max(1, round(gray.width / reduce)), max(1, round(gray.height / reduce))), Image.Resampling.BOX)
        source = [(x / reduce, y / reduce) for x, y in source]
    size = (max(1, round(inches[0] * dpi)), max(1, round(inches[1] * dpi)))
    warped = gray.transform(size, Image.Transform.PERSPECTIVE, perspective_coefficients(size, source),
                            resample=Image.Resampling.BICUBIC, fillcolor=255)
    flat, paper = flatten_lighting(warped)
    metrics, issues = assess(warped, flat, paper, outline, effective_dpi)
    if rotate:
        flat = flat.rotate(-rotate, expand=True)
        inches = inches if rotate == 180 else (inches[1], inches[0])
    return CapturedPage(flat, outline, detected_by, inches, effective_dpi, metrics, issues)


def pages_to_pdf(pages: Sequence[Image.Image], dpi: int = CAPTURE_DPI) -> bytes:
    """Combine prepared pages into one image-only PDF the PACE import accepts."""
    if not 1 <= len(pages) <= MAX_CAPTURE_PAGES:
        raise ValueError(f"Capture between 1 and {MAX_CAPTURE_PAGES} pages per batch.")
    images = [page.convert("L") for page in pages]
    for quality in (85, 75, 65):
        output = io.BytesIO()
        images[0].save(output, "PDF", save_all=True, append_images=images[1:], resolution=float(dpi), quality=quality)
        data = output.getvalue()
        if len(data) <= MAX_PDF_BYTES:
            return data
    if dpi > REDUCED_DPI:
        share = REDUCED_DPI / dpi
        return pages_to_pdf([image.resize((max(1, round(image.width * share)), max(1, round(image.height * share))),
                                          Image.Resampling.LANCZOS) for image in images], REDUCED_DPI)
    raise ValueError("These pages are too large for one batch. Finish this batch and capture the rest in another.")
