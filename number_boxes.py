"""Read short handwritten numbers standing alone in a table box on a scanned page.

Text recognition often skips a single digit that has nothing around it. Each number is cut out of
a full-detail picture of the page, cleaned, and set between known printed digits, where recognition sees it. It is read twice in
different surroundings; when the two readings disagree, the box stays blank.
Pure Pillow; no network.
"""
from __future__ import annotations

import re

from PIL import Image, ImageDraw, ImageFont, ImageOps

import raster_marks

DAYS = (("severe", "Severe"), ("moderate", "Moderate"), ("mild", "Mild"), ("none", "No"), ("total", "Total"))
DAYS_TOTAL = 28
# The answer row, measured from the top of the printed column label, as shares of the page.
ROW_TOP, ROW_BOTTOM, HALF_WIDTH = .021, .047, .068
MIN_CONTRAST = 45      # grey levels between paper and pen; show-through from the back is fainter
# Two different settings for each number: text before, text after, digit height, share of full ink drawn black.
COPIES = (("100", "001", 44, 1.0), ("No. 5", "", 44, .7))
GAP = 6
LINE_HEIGHT = 130


def day_columns(words) -> dict[str, tuple[float, float]]:
    """Center and top of each printed column label, e.g. {"severe": (x, y)}; empty when not this table."""
    severe = next((word for word in words if word["text"] == "Severe"), None)
    if severe is None:
        return {}
    columns = {}
    for key, label in DAYS:
        word = next((w for w in words if w["text"] == label and abs(w["y"] - severe["y"]) < .015), None)
        if word:
            columns[key] = (word["x"] + word["width"] / 2, word["y"])
    return columns if len(columns) >= 3 else {}


def _number(page: Image.Image, center: float, top: float):
    """The pen strokes in one box as (clean picture, pixel box on the page), or None when it is empty."""
    left, right = int((center - HALF_WIDTH) * page.width), int((center + HALF_WIDTH) * page.width)
    upper, lower = int((top + ROW_TOP) * page.height), int((top + ROW_BOTTOM) * page.height)
    left, upper, right, lower = max(0, left), max(0, upper), min(page.width, right), min(page.height, lower)
    if right - left < 20 or lower - upper < 20:
        return None
    cell = page.crop((left, upper, right, lower))
    grey = cell.tobytes()
    paper = sorted(grey)[len(grey) // 2]
    mask = bytes(1 if value < paper - MIN_CONTRAST * .6 else 0 for value in grey)
    width, height = cell.size
    # Printed table lines run across the box or touch its edge; a number does neither.
    strokes = []
    for x1, y1, x2, y2, pixels in raster_marks._components(mask, width, height, height):
        if x1 <= 0 or y1 <= 0 or x2 >= width or y2 >= height or x2 - x1 > width * .5 or y2 - y1 < height * .12:
            continue
        strokes.append((x1, y1, x2, y2, paper - min(grey[position] for position in pixels)))
    darkest = max((stroke[4] for stroke in strokes), default=0)
    if darkest < MIN_CONTRAST:
        return None
    strokes = [stroke for stroke in strokes if stroke[4] >= darkest * .5]
    box = (min(s[0] for s in strokes), min(s[1] for s in strokes), max(s[2] for s in strokes), max(s[3] for s in strokes))
    if box[2] - box[0] > width * .5:
        return None      # more than one number, or writing that is not a number
    pad = 1
    cut = cell.crop((max(0, box[0] - pad), max(0, box[1] - pad), min(width, box[2] + pad), min(height, box[3] + pad)))
    # Ink strength: 0 is paper, 255 the darkest pen stroke in this box.
    cut = cut.point(lambda value: max(0, min(255, round((paper - value) * 255 / darkest))))
    return cut, (left + box[0], upper + box[1], left + box[2], upper + box[3])


def _sheet(cuts, before: str, after: str, digit_height: int, full: float) -> Image.Image:
    """One line of print per number, with the number set between known characters: "100" 9 "001"."""
    font = ImageFont.load_default(size=60)
    sheet = Image.new("L", (900, LINE_HEIGHT * len(cuts) + 60), 255)
    draw = ImageDraw.Draw(sheet)
    faint = 25   # weaker than this is paper texture
    for index, cut in enumerate(cuts):
        base = 30 + LINE_HEIGHT * index + 90
        draw.text((60, base), before, font=font, fill=20, anchor="ls")
        x = 60 + round(draw.textlength(before, font=font)) + GAP
        size = (max(1, round(cut.width * digit_height / cut.height)), digit_height)
        ink = cut.resize(size, Image.Resampling.BICUBIC)
        ink = ink.point(lambda value: max(0, min(255, round((value - faint) * 255 / (255 * full - faint)))))
        sheet.paste(ImageOps.invert(ink), (x, base - digit_height))
        draw.text((x + size[0] + GAP, base), after, font=font, fill=20, anchor="ls")
    return sheet


def _parse(lines, count: int, before: str, after: str) -> list[str]:
    height = LINE_HEIGHT * count + 60
    numbers = [""] * count
    pattern = re.escape(before.replace(" ", "")) + r"(\d{1,2})" + re.escape(after) + r"\.?"
    for line in lines:
        row = int(((line["y"] + line["height"] / 2) * height - 30) // LINE_HEIGHT)
        match = re.fullmatch(pattern, re.sub(r"\s", "", line["text"]))
        if match and 0 <= row < count and int(match[1]) <= DAYS_TOTAL:
            numbers[row] = str(int(match[1]))
    return numbers


def read_days(page: Image.Image, columns, read_lines) -> dict[str, dict]:
    """{"severe": {"text": "9", "x": …}} for each box with a number. ``read_lines(image)`` runs OCR.

    ``text`` is empty when there is writing in the box that could not be read.
    """
    page = page.convert("L")
    found = [(key, cut) for key, (x, y) in columns.items() if key != "total" and (cut := _number(page, x, y))]
    if not found:
        return {}
    cuts = [cut[0] for _key, cut in found]
    first, second = (_parse(read_lines(_sheet(cuts, *copy)), len(cuts), *copy[:2]) for copy in COPIES)
    return {key: {"text": a or b if not (a and b) or a == b else "", "x": box[0] / page.width, "y": box[1] / page.height,
                  "width": (box[2] - box[0]) / page.width, "height": (box[3] - box[1]) / page.height}
            for (key, (_cut, box)), a, b in zip(found, first, second)}
