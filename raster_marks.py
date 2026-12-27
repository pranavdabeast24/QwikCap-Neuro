"""Optical mark reading for scanned (OCR) pages.

Text PDFs give the form readers vector evidence: square checkbox paths, tick glyphs,
pen-circle ellipse paths and answer underlines. A scan has only pixels, so this module
recovers the same evidence from the page image and returns it in the same shape:

* ``controls``   – printed square checkboxes ({"kind": "square", x, y, width, height})
* ``selections`` – inked rings around an option label ({"kind": "ellipse", ...})
* ``rules``      – long horizontal answer lines
* ``lines``      – the OCR lines, with box-glyph noise removed, an ``X`` mark word inside
                   each ticked box, and words written on an answer line tagged with the
                   ``ocr-handwriting`` font so readers treat them as answers.

All geometry is normalized to the page (0–1), like OCR words. Pure Pillow; no network.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import math
import os
import re
from typing import Any

from PIL import Image, ImageFilter

INK_THRESHOLD = 150          # grey level below which a pixel counts as ink
SQUARE_THRESHOLD = 150       # lighter cut-offs keep antialiased hairlines (box edges, pen rings) joined
RING_THRESHOLD = 180
BOX_MIN, BOX_MAX = .011, .02  # checkbox side as a fraction of page width (letters are smaller)
TICK_INK = .07               # share of inked pixels inside a box that means "ticked"
RULE_MIN = .05               # shortest answer underline, fraction of page width
RING_ANGLES = 48
RING_COVERAGE = .85          # share of directions where the stroke follows the ellipse
OVAL_HEIGHT = (.011, .035)   # pen-circle height as a fraction of page height


def _binary(path, limit=INK_THRESHOLD) -> tuple[bytes, int, int]:
    """Ink mask: pixels darker than ``limit``."""
    with Image.open(path) as image:
        grey = image.convert("L")
        width, height = grey.size
        data = grey.point(lambda value: 1 if value < limit else 0).tobytes()
    return data, width, height


def _runs(data: bytes, width: int, height: int, shortest: int) -> list[tuple[int, int, int]]:
    """Horizontal ink runs as (row, start, end) for every run at least ``shortest`` long."""
    pattern = re.compile(rb"\x01{%d,}" % max(1, shortest))
    runs = []
    for row in range(height):
        line = data[row * width:(row + 1) * width]
        if 1 in line:
            runs.extend((row, match.start(), match.end()) for match in pattern.finditer(line))
    return runs


def _transpose(data: bytes, width: int, height: int) -> bytes:
    image = Image.frombytes("L", (width, height), data)
    return image.transpose(Image.Transpose.TRANSPOSE).tobytes()


def _ink(data: bytes, width: int, height: int, left: int, top: int, right: int, bottom: int) -> float:
    left, top = max(0, left), max(0, top)
    right, bottom = min(width, right), min(height, bottom)
    if right <= left or bottom <= top:
        return 0.0
    total = sum(data[row * width + left:row * width + right].count(1) for row in range(top, bottom))
    return total / ((right - left) * (bottom - top))


def _squares(data, width, height, transposed):
    smallest, largest = int(BOX_MIN * width), int(BOX_MAX * width) + 2
    horizontal = [run for run in _runs(data, width, height, int(smallest * .7)) if run[2] - run[1] <= largest]
    vertical = [run for run in _runs(transposed, height, width, int(smallest * .7)) if run[2] - run[1] <= largest]
    by_row: dict[int, list[tuple[int, int]]] = {}
    for row, start, end in horizontal:
        by_row.setdefault(row, []).append((start, end))
    by_column: dict[int, list[tuple[int, int]]] = {}
    for column, start, end in vertical:
        by_column.setdefault(column, []).append((start, end))

    def edge(index, start, end, slack=3):
        for near in range(index - slack, index + slack + 1):
            for low, high in index_map.get(near, []):
                if low <= start + slack and high >= end - slack:
                    return True
        return False

    found = []
    for top, left, right in horizontal:
        side = right - left
        if not smallest <= side <= largest:
            continue
        bottom = top + side
        # A box needs a matching bottom edge and both side edges.
        index_map = by_row
        if not any(edge(row, left, right) for row in range(bottom - max(2, side // 6), bottom + max(2, side // 6) + 1)):
            continue
        index_map = by_column
        if not (edge(left, top + 2, bottom - 2) and edge(right - 1, top + 2, bottom - 2)):
            continue
        found.append((left, top, right, bottom))
    boxes = []
    for box in sorted(found):
        center = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        if not any(abs(center[0] - (b[0] + b[2]) / 2) < 4 and abs(center[1] - (b[1] + b[3]) / 2) < 4 for b in boxes):
            boxes.append(box)
    return boxes


def _rules(data, width, height):
    rows: list[list[int]] = []
    for row, start, end in _runs(data, width, height, int(RULE_MIN * width)):
        for rule in rows:
            if row - rule[3] <= 2 and abs(start - rule[1]) < 6 and abs(end - rule[2]) < 6:
                rule[3] = row
                break
        else:
            rows.append([row, start, end, row])
    return [(start, top, end, bottom) for top, start, end, bottom in rows if bottom - top <= 6]


def _components(data: bytes, width: int, height: int, max_height: int):
    """Connected ink strokes (8-neighbour) as (left, top, right, bottom, pixel set), skipping tall ones."""
    from collections import deque
    seen = bytearray(len(data))
    position = data.find(1)
    while position != -1:
        if not seen[position]:
            seen[position] = 1
            queue, pixels = deque([position]), [position]
            left = right = position % width
            top = bottom = position // width
            while queue:
                current = queue.popleft()
                y, x = divmod(current, width)
                for dy in (-1, 0, 1):
                    ny = y + dy
                    if not 0 <= ny < height:
                        continue
                    for dx in (-1, 0, 1):
                        nx = x + dx
                        if 0 <= nx < width:
                            neighbour = ny * width + nx
                            if data[neighbour] and not seen[neighbour]:
                                seen[neighbour] = 1
                                queue.append(neighbour)
                                pixels.append(neighbour)
                                left, right = min(left, nx), max(right, nx)
                                top, bottom = min(top, ny), max(bottom, ny)
            if bottom - top <= max_height:
                yield left, top, right + 1, bottom + 1, pixels
        position = data.find(1, position + 1)


def _without_lines(data: bytes, width: int, height: int) -> bytes:
    """Erase long straight strokes (table grids, answer rules) so pen rings that touch them stand alone."""
    mask = bytearray(data)
    # Wide ovals have long flat tops, so only erase horizontal strokes longer than any oval edge.
    for row, start, end in _runs(data, width, height, int(.3 * width)):
        mask[row * width + start:row * width + end] = bytes(end - start)
    transposed = _transpose(data, width, height)
    for column, start, end in _runs(transposed, height, width, int(OVAL_HEIGHT[1] * height * 1.3)):
        for row in range(start, end):
            mask[row * width + column] = 0
    return bytes(mask)


def _ellipses(data, width, height):
    """Hand-drawn ovals around a printed option: wide, thin, closed and elliptical."""
    low, high = int(OVAL_HEIGHT[0] * height), int(OVAL_HEIGHT[1] * height)
    found = []
    for left, top, right, bottom, pixels in _components(data, width, height, high):
        box_w, box_h = right - left, bottom - top
        if not low <= box_h <= high or box_w < box_h * 1.35 or box_w > width * .45:
            continue
        if len(pixels) > 2 * (box_w + box_h) * max(3, box_h * .2):
            continue  # filled shape or a block of text, not a thin ring
        stroke = set(pixels)
        cx, cy, rx, ry = (left + right) / 2, (top + bottom) / 2, box_w / 2 - 1, box_h / 2 - 1
        tolerance = max(2, int(box_h * .12))
        hits = 0
        for step in range(RING_ANGLES):
            angle = 2 * math.pi * step / RING_ANGLES
            x, y = int(cx + rx * math.cos(angle)), int(cy + ry * math.sin(angle))
            if any((y + dy) * width + x + dx in stroke for dy in range(-tolerance, tolerance + 1)
                   for dx in range(-tolerance, tolerance + 1)):
                hits += 1
        if hits / RING_ANGLES >= RING_COVERAGE:
            found.append((left, top, right, bottom))
    return found


def _pixels(word, width, height):
    return (int(word["x"] * width), int(word["y"] * height),
            int((word["x"] + word["width"]) * width), int((word["y"] + word["height"]) * height))


def _region(left, top, right, bottom, width, height):
    return {"x": left / width, "y": top / height, "width": (right - left) / width, "height": (bottom - top) / height}


def _inside_box(box, word, width, height):
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    left, top, right, bottom = _pixels(word, width, height)
    return left <= x <= right and top <= y <= bottom


def _inside(word, box, width, height):
    x = (word["x"] + word["width"] / 2) * width
    y = (word["y"] + word["height"] / 2) * height
    return box[0] - 2 <= x <= box[2] + 2 and box[1] - 2 <= y <= box[3] + 2


TICK_TEXT = {"", "✓", "✔", "v", "V", "/", "J", "L", "~", "x", "X", "×", "√"}
MAX_ORPHANS = 60


def _orphans(data, width, height, words, boxes, ovals):
    """Ink about the size of a character that no OCR word, checkbox or oval explains.

    Handwritten ticks in table cells (no printed box) and lone handwritten digits are often
    skipped by OCR; they show up here so they can be read on their own.
    """
    covered = [_pixels(word, width, height) for word in words] + list(boxes) + list(ovals)
    heights = sorted(box[3] - box[1] for box in covered[:len(words)]) or [int(.012 * height)]
    text_height = heights[len(heights) // 2]
    found = []
    for left, top, right, bottom, pixels in _components(_without_lines(data, width, height), width, height, int(text_height * 2.5)):
        if bottom - top < text_height * .3 or right - left < 3 or right - left > text_height * 3 or len(pixels) < 8:
            continue
        if any(left < b[2] + 2 and right > b[0] - 2 and top < b[3] + 2 and bottom > b[1] - 2 for b in covered):
            continue
        found.append((left, top, right, bottom))
    found.sort()
    merged = []
    for blob in found:  # join pieces of one handwritten number ("14")
        if merged and blob[0] - merged[-1][2] < text_height * .6 and abs((blob[1] + blob[3]) - (merged[-1][1] + merged[-1][3])) / 2 < text_height * .6:
            last = merged[-1]
            merged[-1] = (min(last[0], blob[0]), min(last[1], blob[1]), max(last[2], blob[2]), max(last[3], blob[3]))
        else:
            merged.append(blob)
    return merged[:MAX_ORPHANS], text_height


def _tick_shaped(data, width, box, text_height) -> bool:
    """A check mark: character-sized, partly inked, lowest ink on the left, a stroke rising right."""
    left, top, right, bottom = box
    box_w, box_h = right - left, bottom - top
    if not (text_height * .3 <= box_w <= text_height * 1.4 and text_height * .3 <= box_h <= text_height * 1.3
            and .6 <= box_w / box_h <= 1.6):
        return False
    rows = [[x for x in range(left, right) if data[y * width + x]] for y in range(top, bottom)]
    filled = sum(len(row) for row in rows) / (box_w * box_h)
    if not .08 <= filled <= .5:
        return False
    lowest = next((row for row in reversed(rows) if row), [])
    highest = next((row for row in rows if row), [])
    return bool(lowest and highest) and sum(lowest) / len(lowest) < left + box_w * .6 and max(highest) > left + box_w * .55


def _into_row(cleaned, words):
    """Insert recovered words into the OCR line on the same printed row (left to right)."""
    word = words[0]
    center = word["y"] + word["height"] / 2
    row = next((line for line in cleaned if line["words"] and abs(line["y"] + line["height"] / 2 - center) <= max(line["height"], word["height"]) * .5), None)
    if row is None:
        cleaned.append({"text": " ".join(w["text"] for w in words), "words": list(words),
                        **{key: word[key] for key in ("x", "y", "width", "height")}})
        return
    row["words"] = sorted(row["words"] + list(words), key=lambda w: w["x"])
    row["text"] = " ".join(w["text"] for w in row["words"])
    left, top = min(w["x"] for w in row["words"]), min(w["y"] for w in row["words"])
    row.update(x=left, y=top, width=max(w["x"] + w["width"] for w in row["words"]) - left,
               height=max(w["y"] + w["height"] for w in row["words"]) - top)


CROP_WORKERS = max(1, min(4, (os.cpu_count() or 2) // 2))


def analyze(path, lines: list[dict[str, Any]], read_crop=None) -> dict[str, Any]:
    """``read_crop(left, top, right, bottom)`` OCRs a pixel crop and returns its text (optional)."""
    data, width, height = _binary(path)
    shapes, _, _ = _binary(path, SQUARE_THRESHOLD)
    rings, _, _ = _binary(path, RING_THRESHOLD)
    transposed = _transpose(shapes, width, height)
    words_all = [word for line in lines for word in line.get("words", [])]
    # Bold letters (the R in "Race") contain square strokes; a checkbox is never inside a word.
    boxes = [box for box in _squares(shapes, width, height, transposed)
             if not any(len(re.sub(r"\W", "", word["text"])) >= 3 and _inside_box(box, word, width, height) for word in words_all)]
    rules = _rules(data, width, height)

    controls, marks = [], []
    for box in boxes:
        controls.append({"kind": "square", **_region(*box, width, height)})
        side = box[2] - box[0]
        inset = max(2, int(side * .22))
        if _ink(data, width, height, box[0] + inset, box[1] + inset, box[2] - inset, box[3] - inset) >= TICK_INK:
            marks.append({"text": "X", "font": "ocr-mark", **_region(*box, width, height)})

    cleaned = []
    for line in lines:
        words = [dict(word) for word in line.get("words", []) if not any(_inside(word, box, width, height) for box in boxes)]
        line_start = min((word["x"] for word in words), default=0) * width
        for word in words:
            bottom = (word["y"] + word["height"]) * height
            center = (word["x"] + word["width"] / 2) * width
            tall = word["height"] * height
            # An answer line starts after a printed label on its row ("If other: ____"); table
            # and section rules start at the left edge, before any printed text.
            if any(rule[0] > line_start + 4 and rule[0] - 4 <= center <= rule[2] + 4
                   and -tall * .25 <= rule[1] - bottom <= tall * .9 for rule in rules):
                word["font"] = "ocr-handwriting"
        if words:
            cleaned.append({**line, "text": " ".join(word["text"] for word in words), "words": words,
                            "x": min(w["x"] for w in words), "y": min(w["y"] for w in words),
                            "width": max(w["x"] + w["width"] for w in words) - min(w["x"] for w in words),
                            "height": max(w["y"] + w["height"] for w in words) - min(w["y"] for w in words)})
    if read_crop is not None:
        ovals = _ellipses(_without_lines(rings, width, height), width, height)
        words_now = [word for line in cleaned for word in line["words"]]
        orphans, text_height = _orphans(data, width, height, words_now, boxes, ovals)
        pad = max(2, int(text_height * .2))
        with ThreadPoolExecutor(CROP_WORKERS) as pool:   # results stay in page order
            texts = list(pool.map(lambda blob: read_crop(blob[0] - pad, blob[1] - pad, blob[2] + pad, blob[3] + pad), orphans))
        for (left, top, right, bottom), read in zip(orphans, texts):
            text = " ".join(str(read or "").split())
            region = _region(left, top, right, bottom, width, height)
            if text in TICK_TEXT and _tick_shaped(data, width, (left, top, right, bottom), text_height):
                marks.append({"text": "X", "font": "ocr-mark", **region})
            elif text and text not in TICK_TEXT and re.fullmatch(r"[\w./+@-]{1,40}", text):
                _into_row(cleaned, [{"text": text, "font": "ocr-handwriting", **region}])
    for mark in marks:
        cleaned.append({"text": "X", "words": [mark], **{key: mark[key] for key in ("x", "y", "width", "height")}})

    selections = []
    for left, top, right, bottom in _ellipses(_without_lines(rings, width, height), width, height):
        region = _region(left, top, right, bottom, width, height)
        inside = [word for line in cleaned for word in line["words"] if _inside(word, (left, top, right, bottom), width, height)]
        if not inside and read_crop is not None:
            # OCR often drops a word that has a pen stroke drawn over it; read the oval alone.
            # Read inside the pen stroke: try a tight crop first, then a looser one.
            text = ""
            for share_x, share_y in ((.17, .25), (.1, .18)):
                inset_x, inset_y = int((right - left) * share_x), int((bottom - top) * share_y)
                text = " ".join(str(read_crop(left + inset_x, top + inset_y, right - inset_x, bottom - inset_y) or "").split())
                if re.fullmatch(r"[A-Za-z0-9][\w ,.'()/-]*", text):
                    break
                text = ""
            if text:
                tokens, cursor = text.split(), left + inset_x
                step = (right - left - 2 * inset_x) / max(1, len(text))
                words = []
                for token in tokens:
                    words.append({"text": token, "font": "ocr-circled",
                                  **_region(cursor, top + inset_y, cursor + step * len(token), bottom - inset_y, width, height)})
                    cursor += step * (len(token) + 1)
                _into_row(cleaned, words)
                inside = words
        if inside:
            selections.append({"kind": "ellipse", **region})
    unique = selections
    return {"controls": controls, "selections": unique,
            "rules": [_region(*rule, width, height) for rule in rules], "lines": cleaned}
