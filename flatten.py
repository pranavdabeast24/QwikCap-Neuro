"""Flatten a photographed page so its printed lines run level.

A camera sees a page slightly turned, tilted and curled, so one row of a table can end higher or lower
than it starts and a tick appears to belong to the row beside it. The form's own long printed lines show
how the page is bent; a smooth correction fitted to them levels everything between. Pure Pillow.
"""
from __future__ import annotations

import re

from PIL import Image, ImageChops

WORK = 1200                # width in pixels at which lines are followed
SHORTEST = .18             # a line must cross this share of the page
CONTRAST = 14              # a thin line is this much darker than the paper just above and below it
LEAST, MOST = .0012, .04   # bends smaller than this are left alone, larger ones are not believed
TERMS = [(1, 0), (1, 1), (1, 2), (2, 0), (2, 1), (3, 0)]


def _tracks(picture: Image.Image) -> tuple[list[list[tuple[float, float]]], int, int]:
    """Long thin lines as lists of (x, y) points in pixels of the reduced picture."""
    grey = picture.convert("L")
    grey = grey.resize((WORK, max(1, round(grey.height * WORK / grey.width))), Image.Resampling.BOX)
    width, height = grey.size
    around = ImageChops.darker(ImageChops.offset(grey, 0, 5), ImageChops.offset(grey, 0, -5))
    mask = ImageChops.subtract(around, grey).point(lambda value: 1 if value >= CONTRAST else 0).tobytes()
    pattern = re.compile(rb"\x01{14,}")
    runs = sorted((match.start(), row, match.end()) for row in range(6, height - 6)
                  for match in pattern.finditer(mask[row * width:(row + 1) * width]))
    chains: list[list[tuple[int, int, int]]] = []
    by_row: dict[int, list[list[tuple[int, int, int]]]] = {}
    for run in runs:           # left to right: join each run to the line that ends just before it
        start, row, end = run
        best = None
        for near in range(row - 2, row + 3):
            for chain in by_row.get(near, []):
                last = chain[-1]
                if last[1] == near and last[2] < end and -30 <= start - last[2] <= 14:
                    score = abs(start - last[2]) + 3 * abs(near - row)
                    if best is None or score < best[0]:
                        best = (score, chain)
        if best:
            best[1].append(run)
            by_row.setdefault(row, []).append(best[1])
        else:
            chain = [run]
            chains.append(chain)
            by_row.setdefault(row, []).append(chain)
    tracks = []
    for chain in chains:
        if chain[-1][2] - chain[0][0] >= SHORTEST * width:
            tracks.append([((start + end) / 2, float(row)) for start, row, end in chain for _ in range(max(1, (end - start) // 20))])
    return tracks, width, height


def _solve(matrix, vector):
    size = len(vector)
    rows = [list(row) + [value] for row, value in zip(matrix, vector)]
    for column in range(size):
        pivot = max(range(column, size), key=lambda row: abs(rows[row][column]))
        if abs(rows[pivot][column]) < 1e-12:
            return None
        rows[column], rows[pivot] = rows[pivot], rows[column]
        for row in range(size):
            if row != column:
                factor = rows[row][column] / rows[column][column]
                rows[row] = [a - factor * b for a, b in zip(rows[row], rows[column])]
    return [rows[index][size] / rows[index][index] for index in range(size)]


def _bend(shape, x, y):
    return sum(value * x ** i * y ** j for value, (i, j) in zip(shape, TERMS))


def measure(picture: Image.Image) -> list[float] | None:
    """How the page is bent, or None when it is flat or its lines do not agree."""
    tracks, width, height = _tracks(picture)
    lines = [[(x / width - .5, y / height - .5) for x, y in track] for track in tracks]

    def fit(chosen):
        size = len(TERMS)
        matrix, vector = [[0.0] * size for _ in range(size)], [0.0] * size
        for line in chosen:
            rows = [[x ** i * y ** j for i, j in TERMS] for x, y in line]
            middle = [sum(column) / len(rows) for column in zip(*rows)]
            level = sum(y for _, y in line) / len(line)
            for row, (_, y) in zip(rows, line):
                row = [a - b for a, b in zip(row, middle)]
                for a in range(size):
                    vector[a] -= row[a] * (y - level)
                    for b in range(size):
                        matrix[a][b] += row[a] * row[b]
        for a in range(size):
            matrix[a][a] += .02    # keeps parts of the page without lines calm
        return _solve(matrix, vector)

    def unevenness(shape, line):
        level = [y + _bend(shape, x, y) for x, y in line]
        return max(level) - min(level)

    if len(lines) < 4:
        return None
    shape = fit(lines)
    for _ in range(3):             # drop strokes that are not level lines (drawings, the desk's edge)
        if shape is None:
            return None
        errors = sorted(unevenness(shape, line) for line in lines)
        limit = max(.0025, errors[len(errors) // 2] * 2.5)
        kept = [line for line in lines if unevenness(shape, line) <= limit]
        if len(kept) < 4 or len(kept) < len(lines) * .5:
            return None
        shape = fit(kept)
    if shape is None:
        return None
    largest = max(abs(_bend(shape, x / 10, y / 10)) for x in range(-5, 6) for y in range(-5, 6))
    return [round(value, 6) for value in shape] if LEAST <= largest <= MOST else None


def apply(picture: Image.Image, shape: list[float], fill=255) -> Image.Image:
    """The picture with its lines level; positions at the middle of the page keep their height."""
    width, height = picture.size
    across, down = 16, 24

    def source(x, y):
        found = y
        for _ in range(6):
            found = y - _bend(shape, x, found)
        return found

    xs = [round(width * i / across) for i in range(across + 1)]
    ys = [round(height * i / down) for i in range(down + 1)]
    at = {(x, y): (source(x / width - .5, y / height - .5) + .5) * height for x in xs for y in ys}
    mesh = []
    for left, right in zip(xs, xs[1:]):
        for top, bottom in zip(ys, ys[1:]):
            mesh.append(((left, top, right, bottom), (left, at[left, top], left, at[left, bottom],
                                                      right, at[right, bottom], right, at[right, top])))
    return picture.transform(picture.size, Image.Transform.MESH, mesh, Image.Resampling.BICUBIC, fillcolor=fill)
