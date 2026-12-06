"""Simulated camera photos of form pages, so capture can be tested without a camera.

A page image is placed on a dark desk under perspective, uneven light, optional
blur and glare, then JPEG-compressed like a phone or document-camera photo.
"""
from __future__ import annotations

import io
import random
from pathlib import Path
import sys

from PIL import Image, ImageDraw, ImageFilter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from page_capture import _solve  # noqa: E402

# A page held a little off-square, as an overhead camera on an arm sees it.
DEFAULT_QUAD = [(.25, .08), (.73, .1), (.76, .93), (.22, .91)]


def _mapping(targets, sources):
    """Perspective coefficients mapping each output point in ``targets`` to ``sources``."""
    matrix, values = [], []
    for (x, y), (u, v) in zip(targets, sources):
        matrix.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        values.append(u)
        matrix.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        values.append(v)
    return _solve(matrix, values)


def simulate_photo(page: Image.Image, *, size=(4032, 3024), quad=DEFAULT_QUAD, desk=55, light=(.6, 1.0),
                   blur=0.0, glare=False, noise=4, quality=88, seed=7) -> Image.Image:
    """Return an RGB photo of ``page`` lying at the normalized ``quad`` on a desk."""
    width, height = size
    corners = [(x * width, y * height) for x, y in quad]
    page = page.convert("L")
    rectangle = [(0, 0), (page.width, 0), (page.width, page.height), (0, page.height)]
    coefficients = _mapping(corners, rectangle)
    warped = page.transform(size, Image.Transform.PERSPECTIVE, coefficients, resample=Image.Resampling.BICUBIC, fillcolor=0)
    mask = Image.new("L", page.size, 255).transform(size, Image.Transform.PERSPECTIVE, coefficients, fillcolor=0)
    rng = random.Random(seed)
    background = Image.effect_noise(size, 6).point(lambda v: max(0, min(255, desk + (v - 128) // 8)))
    photo = Image.composite(warped, background, mask)
    # Light falls off across the page from one side, as from a desk lamp.
    gradient = Image.linear_gradient("L").rotate(rng.choice((30, 120, 210, 300)), expand=True).resize(size)
    low, high = light
    gradient = gradient.point(lambda v: round(255 * (low + (high - low) * v / 255)))
    photo = Image.composite(photo, Image.new("L", size, 0), gradient)
    if glare:
        spot = Image.new("L", size, 0)
        cx, cy = (corners[0][0] + corners[2][0]) / 2, (corners[0][1] + corners[2][1]) / 2
        radius = width * .12
        ImageDraw.Draw(spot).ellipse([cx - radius, cy - radius * .7, cx + radius, cy + radius * .7], fill=255)
        spot = spot.filter(ImageFilter.GaussianBlur(radius * .25))
        photo = Image.composite(Image.new("L", size, 255), photo, spot)
    if blur:
        photo = photo.filter(ImageFilter.GaussianBlur(blur))
    if noise:
        grain = Image.effect_noise(size, noise * 4)
        photo = Image.blend(photo, grain, .04)
    output = io.BytesIO()
    photo.convert("RGB").save(output, "JPEG", quality=quality)
    return Image.open(io.BytesIO(output.getvalue())).convert("RGB")


def form_page(width=1700, height=2200) -> Image.Image:
    """A drawn form page: title, labelled answer lines, checkboxes and a ticked box."""
    page = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(page)
    draw.rectangle([120, 120, width - 120, 260], outline=0, width=4)
    draw.text((150, 170), "PATIENT INTAKE FORM", fill=0)
    for row in range(14):
        y = 360 + row * 120
        draw.text((150, y - 30), f"Question {row + 1}", fill=0)
        draw.line([(500, y), (width - 160, y)], fill=0, width=3)
        draw.rectangle([150, y + 20, 180, y + 50], outline=0, width=3)
        if row % 3 == 0:
            draw.line([(155, y + 35), (165, y + 45), (178, y + 22)], fill=0, width=4)
        draw.text((520, y - 26), "answer " * (row % 4 + 1), fill=40)
    return page
