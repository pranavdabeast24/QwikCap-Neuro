"""Find printed checkboxes on a full-detail scan and tell ticked ones from empty ones.

Works from the ink alone: a box needs four straight edges, and a tick is ink well inside them. A box
whose ink is neither clearly there nor clearly absent is reported as unsure, never guessed.
Pure Pillow; no network.
"""
from __future__ import annotations

from difflib import SequenceMatcher
import re

from PIL import Image

import raster_marks

SIDE = (.0085, .0165)      # box side as a share of the page's longer edge
EDGE_COVERAGE = .85
PEN = 45                   # grey levels between paper and ink; show-through from the back is fainter
EMPTY, TICKED = .03, .08   # share of dark pixels inside the edges


def _edges(mask, width, height, left, top, side, slack) -> float:
    """The weakest of the four edges: how much of it is inked, within ``slack`` pixels."""
    if left - slack < 0 or top - slack < 0 or left + side + slack >= width or top + side + slack >= height:
        return 0.0
    def share(cells):
        return sum(cells) / side
    rows = [mask[y * width + left:y * width + left + side] for y in range(top - slack, top + slack + 1)]
    upper = share(any(row[x] for row in rows) for x in range(side))
    rows = [mask[y * width + left:y * width + left + side] for y in range(top + side - slack, top + side + slack + 1)]
    lower = share(any(row[x] for row in rows) for x in range(side))
    first = share(any(mask[(top + y) * width + left - slack:(top + y) * width + left + slack + 1]) for y in range(side))
    second = share(any(mask[(top + y) * width + left + side - slack:(top + y) * width + left + side + slack + 1]) for y in range(side))
    # Round letters (o, D, 0) have no ink in the corners; a printed box does.
    reach = slack + 1
    for cx, cy in ((left, top), (left + side, top), (left, top + side), (left + side, top + side)):
        if not any(1 in mask[y * width + cx - reach:y * width + cx + reach + 1] for y in range(cy - 1, cy + 2)):
            return 0.0
    return min(upper, lower, first, second)


def find(page: Image.Image, region: dict) -> list[dict]:
    """Boxes inside ``region`` as {"x", "y", "width", "height", "ink", "marked": True/False/None}."""
    left, top = max(0, int(region["x"] * page.width)), max(0, int(region["y"] * page.height))
    right, bottom = min(page.width, int((region["x"] + region["width"]) * page.width)), min(page.height, int((region["y"] + region["height"]) * page.height))
    if right - left < 40 or bottom - top < 40:
        return []
    crop = page.crop((left, top, right, bottom)).convert("L")
    grey, (width, height) = crop.tobytes(), crop.size
    histogram, seen, paper = crop.histogram(), 0, 255
    for level in range(255, -1, -1):       # the desk beside the page is dark, so take a light level as paper
        seen += histogram[level]
        if seen >= width * height * .35:
            paper = level
            break
    mask = crop.point(lambda value: 1 if value < paper - PEN else 0).tobytes()
    longest = max(page.size)
    small, large = int(SIDE[0] * longest), int(SIDE[1] * longest)
    # Answer lines, table rules and the desk are long runs; dropping them keeps strokes apart.
    mask = re.sub(rb"\x01{%d,}" % (large * 3), lambda run: bytes(len(run[0])), mask)
    slack = max(1, round(small * .1))
    boxes = []
    for x1, y1, x2, y2, _pixels in raster_marks._components(mask, width, height, large * 2):
        across, down = x2 - x1, y2 - y1
        if not (small <= across <= large * 2 and small <= down <= large * 2):
            continue
        best = (0.0, None)
        for side in range(small, min(across, down, large) + 1):
            for y in range(y1, y2 - side + 1, 2):
                for x in range(x1, x2 - side + 1, 2):
                    score = _edges(mask, width, height, x, y, side, slack)
                    if score > best[0] or score == best[0] and best[1] and side > best[1][2]:
                        best = (score, (x, y, side))
            if across > large * 1.5:
                break
        if best[0] < EDGE_COVERAGE:
            continue
        x, y, side = best[1]
        inset = max(2, round(side * .24))
        inside = [value for row in range(y + inset, y + side - inset) for value in grey[row * width + x + inset:row * width + x + side - inset]]
        ink = sum(value < paper - PEN for value in inside) / max(1, len(inside))
        boxes.append({"x": (left + x) / page.width, "y": (top + y) / page.height, "width": side / page.width, "height": side / page.height,
                      "ink": round(ink, 3), "marked": True if ink >= TICKED else False if ink <= EMPTY else None})
    # The boxes of one form are the same size. Empty ones are certain, so they set the size.
    sides = sorted(box["width"] for box in boxes if box["marked"] is False)
    if not sides:
        return []
    usual = sides[len(sides) // 2]
    boxes.sort(key=lambda box: abs(box["width"] - usual))
    single: list[dict] = []
    for box in boxes:       # the same box found twice
        if not any(abs(box["x"] - kept["x"]) < usual * .7 and abs(box["y"] - kept["y"]) < kept["height"] * .7 for kept in single):
            single.append(box)
    boxes = single
    return sorted((box for box in boxes if abs(box["width"] - usual) <= usual * .15), key=lambda box: (box["y"], box["x"]))


def match(labels: list[str], options: dict[str, str]) -> list[str | None]:
    """Give each printed label its option: the closest wording, clearly ahead of the next, each used once."""
    def likeness(label, option):
        if not label or not option:
            return 0.0
        if min(len(label), len(option)) >= 8 and (label.startswith(option) or option.startswith(label)):
            return .99 if label != option else 1.0
        return SequenceMatcher(None, label, option, autojunk=False).ratio()

    found: list[str | None] = [None] * len(labels)
    for index, label in enumerate(labels):
        ranked = sorted(((likeness(label, text), name) for name, text in options.items()), reverse=True)
        if not ranked or ranked[0][0] < .75:
            continue
        (best, name), (second, other) = ranked[0], ranked[1] if len(ranked) > 1 else (0.0, "")
        # "Unilateral …" and "Bilateral …" differ only in how they begin.
        begins = label[:3] == options[name][:3] != options.get(other, "")[:3]
        if best == 1.0 > second or best - second >= (.02 if begins else .06):
            found[index] = name
    found = [name if name and found.count(name) == 1 else None for name in found]
    # One cut-off label and one option left over belong together when the wording agrees as far as it goes.
    left = [index for index, name in enumerate(found) if name is None and len(labels[index]) >= 8]
    unused = [name for name in options if name not in found]
    if len(left) == len(unused) == 1 and options[unused[0]].startswith(labels[left[0]]):
        found[left[0]] = unused[0]
    return found
