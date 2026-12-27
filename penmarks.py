"""Ticks in table cells and pen rings around printed answers, found on the full-detail picture of a scan.

Both are judged by ink alone. A row with ink in more than one cell, or a ring whose printed answer cannot
be read, is reported as unsure and never guessed. Pure Pillow; no network.
"""
from __future__ import annotations

from difflib import SequenceMatcher
import math
import re

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

import raster_marks

PEN = 45                   # grey levels between paper and ink; show-through from the back is fainter
TICK = .025                # ink in a cell that counts as a tick, as a share of a square one row high
TRACE = .012               # less than this is an empty cell; between the two is unsure
HEIGHT = (.0135, .032)      # ring height as a share of the page
WIDE = .11                 # a ring around several words is wider than this share of the page
COVERAGE = .88             # share of directions in which a stroke follows the ring
ANGLES = [(math.cos(2 * math.pi * step / 48), math.sin(2 * math.pi * step / 48)) for step in range(48)]


def _ink(crop: Image.Image) -> bytes:
    """1 where a pixel is clearly darker than the paper around it."""
    paper = crop.resize((max(1, crop.width // 12), max(1, crop.height // 12)), Image.Resampling.BOX)
    paper = paper.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.BoxBlur(2)).resize(crop.size, Image.Resampling.BILINEAR)
    return ImageChops.subtract(paper, crop).point(lambda value: 1 if value > PEN else 0).tobytes()


def _without_runs(mask: bytes, width: int, height: int, across: int, down: int) -> bytes:
    """Erase straight strokes longer than ``across`` or ``down`` pixels (table lines)."""
    def erase(data, limit):
        return re.sub(rb"\x01{%d,}" % limit, lambda run: bytes(len(run[0])), data)
    rows = b"".join(erase(mask[row * width:(row + 1) * width], across) for row in range(height))
    turned = raster_marks._transpose(rows, width, height)
    turned = b"".join(erase(turned[row * height:(row + 1) * height], down) for row in range(width))
    return raster_marks._transpose(turned, height, width)


def _without_table(mask: bytes, width: int, height: int, edges: list[int]) -> bytes:
    """Erase the lines around the cells of one row: one near each column edge, one above and one below."""
    data = bytearray(mask)
    turned = raster_marks._transpose(mask, width, height)
    thick = max(3, round(height * .06))

    def line(source, length, middle, reach, last):
        """Middle of the straight line nearest ``middle``: a narrow band inked nearly all along."""
        best = (0, None)
        for place in sorted(range(max(0, middle - reach), min(last, middle + reach + 1)), key=lambda at: abs(at - middle)):
            bands = [source[at * length:(at + 1) * length] for at in range(max(0, place - 2), min(last, place + 3))]
            share = sum(map(any, zip(*bands))) / length
            if share > best[0] + .02:
                best = (share, place)
        return best[1] if best[0] >= .8 else None

    for edge in edges:
        place = line(turned, height, edge, round(height * .7), width)
        if place is not None:
            for column in range(max(0, place - thick), min(width, place + thick + 1)):
                data[column::width] = bytes(height)
    for middle in (0, height - 1):
        place = line(mask, width, middle, round(height * .25), height)
        if place is not None:
            for row in range(max(0, place - thick), min(height, place + thick + 1)):
                data[row * width:(row + 1) * width] = bytes(width)
    return bytes(data)


def ticks(page: Image.Image, columns: list[tuple[str, float]], rows: list[tuple[str, dict]]) -> dict[str, dict]:
    """{row name: {"code": column code, "" for an empty row, None when unsure, x, y, width, height}}."""
    columns = sorted(columns, key=lambda column: column[1])
    rows = sorted(rows, key=lambda row: row[1]["y"])
    centers = [box["y"] + box["height"] / 2 for _, box in rows]
    if len(columns) < 2 or len(rows) < 2:
        return {}
    gaps = sorted(b - a for a, b in zip(centers, centers[1:]))
    pitch = gaps[len(gaps) // 2]
    if pitch < .008 or gaps[0] < pitch * .6:
        return {}
    middles = [(a[1] + b[1]) / 2 for a, b in zip(columns, columns[1:])]
    edges = [columns[0][1] * 2 - middles[0], *middles, min(.99, columns[-1][1] * 2 - middles[-1])]
    found = {}
    for (name, _), center in zip(rows, centers):
        top, bottom = int((center - pitch * .5) * page.height), int((center + pitch * .5) * page.height)
        left, right = int(edges[0] * page.width), int(edges[-1] * page.width)
        crop = page.crop((left, top, right, bottom))
        width, height = crop.size
        mask = _without_table(_ink(crop), width, height, [round(edge * page.width) - left for edge in edges])
        mask = _without_runs(mask, width, height, int(height * 1.2), int(height * .8))
        amounts = [0] * len(columns)
        around: list[list[int] | None] = [None] * len(columns)
        for x1, y1, x2, y2, pixels in raster_marks._components(mask, width, height, height):
            middle = (left + (x1 + x2) / 2) / page.width
            if y2 - y1 < height * .15 or x2 - x1 < height * .08 or (y1 + y2) / 2 < height * .12 or (y1 + y2) / 2 > height * .88:
                continue           # what is left of a table line, or a mark that belongs to the next row
            index = max(0, min(len(columns) - 1, sum(middle >= edge for edge in edges[1:-1])))
            amounts[index] += len(pixels)
            box = around[index]
            around[index] = [x1, y1, x2, y2] if box is None else [min(box[0], x1), min(box[1], y1), max(box[2], x2), max(box[3], y2)]
        shares = [amount / height ** 2 for amount in amounts]
        marked = [index for index, share in enumerate(shares) if share >= TICK]
        unclear = [index for index, share in enumerate(shares) if TRACE < share < TICK]
        if not marked and not unclear:
            found[name] = {"code": "", "x": left / page.width, "y": top / page.height, "width": width / page.width, "height": height / page.height}
            continue
        x1, y1, x2, y2 = around[(marked or unclear)[0]]
        found[name] = {"code": columns[marked[0]][0] if len(marked) == 1 and not unclear else None,
                       "x": (left + x1) / page.width, "y": (top + y1) / page.height, "width": (x2 - x1) / page.width, "height": (y2 - y1) / page.height}
    return found


def _follows(thick: bytes, width: int, height: int, cx: float, cy: float, rx: float, ry: float) -> float:
    hits = 0
    for cosine, sine in ANGLES:
        x, y = int(cx + rx * cosine), int(cy + ry * sine)
        hits += 0 <= x < width and 0 <= y < height and thick[y * width + x]
    return hits / len(ANGLES)


def rings(page: Image.Image, regions: list[dict], rules=()) -> list[dict]:
    """Pen rings whose middle lies in one of ``regions``, as {"x", "y", "width", "height"} shares of the page."""
    # Long rings have flat edges that look like pieces of a table line, so they are looked for separately,
    # with only the longest lines erased.
    wide = [ring for ring in _rings(page, regions, .2) if ring["width"] > WIDE]
    def within(ring):
        x, y = ring["x"] + ring["width"] / 2, ring["y"] + ring["height"] / 2
        return any(big["x"] <= x <= big["x"] + big["width"] and big["y"] <= y <= big["y"] + big["height"] for big in wide)
    def written(ring):     # a loop in handwriting on an answer line is not a ring around a printed answer
        x, y = ring["x"] + ring["width"] / 2, ring["y"] + ring["height"] / 2
        return any(rule["x"] <= x <= rule["x"] + rule["width"] and y < rule["y"] < ring["y"] + ring["height"] + .006 for rule in rules)
    found = [*wide, *(ring for ring in _rings(page, regions, .1) if not within(ring) and not written(ring))]
    return sorted(found, key=lambda ring: (ring["y"], ring["x"]))


def _curved(thick: bytes, width: int, height: int, cx: float, cy: float, rx: float, ry: float) -> bool:
    """A ring leaves the corners around it free; print standing on a straight line does not."""
    def inked(x, y):
        x, y = int(x), int(y)
        return 0 <= x < width and 0 <= y < height and bool(thick[y * width + x])
    return not any(inked(cx - rx * .94, cy + side * ry) and inked(cx + rx * .94, cy + side * ry) for side in (-1, 1))


def _rings(page: Image.Image, regions: list[dict], longest: float) -> list[dict]:
    low, high = int(HEIGHT[0] * page.height), int(HEIGHT[1] * page.height)
    good, tangled = [], []
    for region in regions:
        pad = high // 2
        left, top = max(0, int(region["x"] * page.width)), max(0, int(region["y"] * page.height) - pad)
        right = min(page.width, int((region["x"] + region["width"]) * page.width))
        bottom = min(page.height, int((region["y"] + region["height"]) * page.height) + pad)
        if right - left < 40 or bottom - top < 20:
            continue
        crop = page.crop((left, top, right, bottom))
        width, height = crop.size
        mask = _without_runs(_ink(crop), width, height, int(page.width * longest), int(high * 1.6))
        thick = Image.frombytes("L", crop.size, mask).filter(ImageFilter.MaxFilter(2 * max(2, low // 9) + 1)).tobytes()
        for x1, y1, x2, y2, _pixels in raster_marks._components(mask, width, height, high * 4):
            across, down = x2 - x1, y2 - y1
            if down < low or across < low * 1.35:
                continue
            if down <= high and across >= down * 1.35 and \
                    _follows(thick, width, height, (x1 + x2) / 2, (y1 + y2) / 2, across / 2 - 1, down / 2 - 1) >= COVERAGE and \
                    (across < page.width * WIDE or _curved(thick, width, height, (x1 + x2) / 2, (y1 + y2) / 2, across / 2 - 1, down / 2 - 1)):
                good.append((left + x1, top + y1, left + x2, top + y2))
            elif across <= high * 8:
                tangled.append((left, top, width, height, thick, (x1, y1, x2, y2)))
    # A ring joined to another ring or to a table line: look for one the size of the page's clear rings.
    sizes = sorted({(round((r[2] - r[0]) / 6), round((r[3] - r[1]) / 4)) for r in good if r[2] - r[0] < (r[3] - r[1]) * 4})
    if len(sizes) > 12:
        sizes = [sizes[round(index * (len(sizes) - 1) / 11)] for index in range(12)]
    for left, top, width, height, thick, (x1, y1, x2, y2) in tangled:
        # First a single ring as wide as the whole stroke (a long answer whose letters touch the ring).
        across, down = x2 - x1, y2 - y1
        best = (0.0, None)
        for ry in range(max(low // 2, int(down * .35)), min(high, down) // 2 + 1, 2):
            for rx in range(max(ry * 2, int(across * .44)), across // 2 + 1, max(2, across // 60)):
                for cy in range(y1 + ry - 2, y2 - ry + 3, 2):
                    for cx in range(x1 + rx, x2 - rx + 1, max(3, across // 60)):
                        if thick[cy * width + max(0, cx - rx)] and thick[cy * width + min(width - 1, cx + rx)]:
                            share = _follows(thick, width, height, cx, cy, rx, ry)
                            if share >= best[0] and share >= .92 and (rx * 2 < page.width * WIDE or _curved(thick, width, height, cx, cy, rx, ry)):
                                best = (share, (cx, cy, rx, ry))
        if best[0] >= .92:
            cx, cy, rx, ry = best[1]
            good.append((left + cx - rx, top + cy - ry, left + cx + rx, top + cy + ry))
            continue
        options = []
        for wide, tall in sizes:
            rx, ry = wide * 3 - 1, tall * 2 - 1
            for cy in range(int(y1 + ry * .8), int(y2 - ry * .8) + 1, 2):
                for cx in range(int(x1 + rx * .8), int(x2 - rx * .8) + 1, 3):
                    share = _follows(thick, width, height, cx, cy, rx, ry)
                    if share >= .9:
                        options.append((share, cx, cy, rx, ry))
        for _share, cx, cy, rx, ry in sorted(options, key=lambda option: (min(option[0], .96), option[4], option[0]), reverse=True):   # the tallest good fit
            box = (left + cx - rx, top + cy - ry, left + cx + rx, top + cy + ry)
            if not any(abs(box[0] + box[2] - r[0] - r[2]) < 2 * rx and abs(box[1] + box[3] - r[1] - r[3]) < 2 * ry for r in good):
                good.append(tuple(int(value) for value in box))
    single = []
    for ring in good:
        inside = any(region["x"] <= (ring[0] + ring[2]) / 2 / page.width <= region["x"] + region["width"]
                     and region["y"] - .004 <= (ring[1] + ring[3]) / 2 / page.height <= region["y"] + region["height"] + .004 for region in regions)
        if inside and not any(abs(ring[0] - other[0]) < low and abs(ring[1] - other[1]) < low for other in single):
            single.append(ring)
    return [{"x": r[0] / page.width, "y": r[1] / page.height, "width": (r[2] - r[0]) / page.width, "height": (r[3] - r[1]) / page.height}
            for r in sorted(single, key=lambda r: (r[1], r[0]))]


def read_rings(page: Image.Image, found: list[dict], read_lines) -> None:
    """Add "text" to each ring: the print inside it, read with the pen stroke painted out."""
    if not found:
        return
    pieces = []
    for ring in found:
        left, top = int(ring["x"] * page.width), int(ring["y"] * page.height)
        across, down = int(ring["width"] * page.width), int(ring["height"] * page.height)
        piece = page.crop((left, top, left + across, top + down))
        keep = Image.new("L", piece.size, 0)
        edge = max(3, round(down * .16))
        piece = ImageOps.autocontrast(piece, cutoff=1)
        ImageDraw.Draw(keep).ellipse((edge, edge, across - edge, down - edge), fill=255)
        pieces.append(Image.composite(piece, Image.new("L", piece.size, 255), keep).resize((across * 2, down * 2), Image.Resampling.LANCZOS))
    # One sheet with one answer per row is read faster, and better, than many tiny pictures.
    step = max(piece.height for piece in pieces) + 30
    sheet = Image.new("L", (max(900, max(piece.width for piece in pieces) + 200), step * len(pieces) + 60), 255)
    for index, piece in enumerate(pieces):
        sheet.paste(piece, (100, 30 + index * step + (step - piece.height) // 2))
    words = [word for line in read_lines(sheet) for word in line.get("words", [])]
    for index, ring in enumerate(found):
        row = [word for word in words if int(((word["y"] + word["height"] / 2) * sheet.height - 30) // step) == index]
        ring["text"] = " ".join(word["text"] for word in sorted(row, key=lambda word: word["x"]))
        if not re.search(r"\w\w", ring["text"]):    # a lone short word is sometimes skipped: read it by itself
            piece = pieces[index]
            for picture in (piece, piece.reduce(2)):
                alone = Image.new("L", (picture.width + 600, picture.height + 600), 255)
                alone.paste(picture, (300, 300))
                text = " ".join(line["text"] for line in read_lines(alone))
                if re.search(r"\w\w", text):
                    ring["text"] = text
                    break


def choose(text: str, options: dict[str, list[str]]) -> str | None:
    """The one printed option that ``text`` can be; None when it is not clear."""
    text = re.sub(r"[^a-z0-9]", "", text.casefold())
    if not text:
        return None
    ranked = []
    for code, aliases in options.items():
        keys = [re.sub(r"[^a-z0-9]", "", alias.casefold()) for alias in aliases]
        ranked.append((max((SequenceMatcher(None, text, key, autojunk=False).ratio() for key in keys if key), default=0.0), str(code)))
    ranked.sort(reverse=True)
    if ranked[0][0] >= .66 and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= .08):
        return ranked[0][1]
    return None
