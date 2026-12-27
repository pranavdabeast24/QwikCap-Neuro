"""Second reading of handwritten answers on scanned pages, on this computer only.

Each answer area is cropped from the full-detail page and read twice: by the ordinary text
recognition (Apple Vision or Tesseract) and by a small local language model (local_model). The model
reads handwriting well but can answer with something that is not there, so its answer is filled in
only when the ordinary recognition sees the same thing in the same place; dates and numbers must
match exactly. An answer without that support is offered as a suggestion and never filled in.
Without the model the first reading is kept.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
import re

from PIL import Image

import local_model

WORKERS = 4
PEN = 45               # grey levels between paper and pen
MIN_WRITING = .024     # width of ink on an answer line that counts as writing, as a share of the page
ASK = {
    "text": "Copy the handwritten answer.",
    "date": "Copy the handwritten date, like 01/31/2024. If there are several, separate them with commas. Ignore Yes and No.",
    "number": "Copy the handwritten number. Reply with digits only.",
}
_DATE = re.compile(r"(?<!\d)\d{1,2}/\d{1,2}/\d{4}(?!\d)")


def has_ink(page: Image.Image, region: dict, rules) -> bool | None:
    """Whether there is pen writing on the field's printed answer line; None when it has no line."""
    end = region["y"] + region["height"] + .006
    lines = [rule for rule in rules if region["y"] <= rule["y"] <= end and rule["x"] >= region["x"] - .01
             and rule["x"] + rule["width"] <= region["x"] + region["width"] + .01]
    if not lines:
        return None
    lowest = max(rule["y"] for rule in lines)      # higher lines belong to the question before
    for rule in lines:
        if lowest - rule["y"] > .012:
            continue
        band = page.crop((int(rule["x"] * page.width), int((rule["y"] - .013) * page.height),
                          int((rule["x"] + rule["width"]) * page.width), int((rule["y"] - .0025) * page.height)))
        grey, width = band.tobytes(), band.width
        paper = sorted(grey)[len(grey) * 3 // 4]
        # Show-through from the back of the page is lighter than PEN and does not count.
        if sum(min(grey[column::width]) < paper - PEN for column in range(width)) >= MIN_WRITING * page.width:
            return True
    return False


_WRITTEN = {"date": re.compile(r"[\dO]{0,2}/[\dO]{2,}"), "number": re.compile(r"(?<![\d.])\d{1,3}(?![\d.])")}


def read(jobs: list[tuple[Image.Image, str, bool | None]], read_lines) -> list[dict]:
    """Read each (picture, kind, ink) both ways: {"lines", "model"}. [] without the model.

    The model is asked only where someone wrote something: there is ink on the answer line, or, in a
    table cell without a line, the ordinary recognition sees part of a date or number. Asked about an
    empty space, a model may invent an answer.
    """
    if not jobs or not local_model.available():
        return []

    def both(job):
        picture, kind, ink = job
        if ink is False:
            return {"lines": [], "model": ""}
        lines = read_lines(picture)
        if ink is None:
            written = _WRITTEN.get(kind)
            if written is None or not any(written.search(line["text"]) for line in lines):
                return {"lines": lines, "model": ""}
        # The picture is enlarged for the ordinary recognition; the model reads its original size, which is faster.
        return {"lines": lines, "model": local_model.read(picture.reduce(2), ASK[kind])}

    with ThreadPoolExecutor(WORKERS) as pool:
        return list(pool.map(both, jobs))


def crop(page: Image.Image, region: dict, kind: str) -> tuple[Image.Image, dict]:
    """The answer area, enlarged, and the page area it shows."""
    wider = .03 if kind == "date" else 0      # table dates start left of their column heading
    left, top = max(0.0, region["x"] - wider), max(0.0, region["y"] - .002)
    right, bottom = min(1.0, region["x"] + region["width"]), min(1.0, region["y"] + region["height"] + .002)
    picture = page.crop((int(left * page.width), int(top * page.height),
                         max(int(left * page.width) + 8, int(right * page.width)), max(int(top * page.height) + 8, int(bottom * page.height))))
    return (picture.resize((picture.width * 2, picture.height * 2), Image.Resampling.LANCZOS),
            {"x": left, "y": top, "width": right - left, "height": bottom - top})


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def _share_seen(answer: str, seen: str) -> float:
    """How much of ``answer`` appears, in order, in ``seen``."""
    answer, seen = _plain(answer), _plain(seen)
    if not answer:
        return 0.0
    return sum(block.size for block in SequenceMatcher(None, answer, seen, autojunk=False).get_matching_blocks()) / len(answer)


def _on_page(box: dict, area: dict) -> dict:
    return {"x": area["x"] + box["x"] * area["width"], "y": area["y"] + box["y"] * area["height"],
            "width": box["width"] * area["width"], "height": box["height"] * area["height"]}


def _on_rule(box: dict, rules) -> bool:
    """Whether the writing sits on a printed answer line."""
    bottom = box["y"] + box["height"]
    return any(abs(rule["y"] - bottom) < .012 and rule["x"] < box["x"] + box["width"] and rule["x"] + rule["width"] > box["x"]
               for rule in rules)


def settle(kind: str, result: dict, area: dict, rules, first: str = "") -> dict | None:
    """Agree on one answer: {"text", x, y, width, height}, {"suggest": …} when unconfirmed, or None to keep the first reading."""
    lines = [line for line in result.get("lines", []) if line.get("text")]
    model = " ".join(str(result.get("model", "")).split("\n")[0].split()) if kind != "text" else str(result.get("model", "")).strip()
    seen = " ".join(line["text"] for line in lines)
    if kind in ("date", "number"):
        pattern = _DATE if kind == "date" else re.compile(r"(?<![\d./])\d{1,4}(?![\d./])")
        ours, theirs = pattern.findall(seen), pattern.findall(model)
        if theirs and ours == theirs:
            line = next((line for line in lines if theirs[0] in line["text"]), None)
            return {"text": ", ".join(theirs), **_on_page(line, area)} if line else None
        return {"suggest": ", ".join(theirs)} if theirs else None
    answers = [part.strip() for part in model.split("\n") if part.strip() and part.strip().casefold() not in ("other", "other:", "blank", "yes", "no")]
    if len(answers) != 1 or re.search(r"[☐☑☒✓✔]", answers[0]) or not _plain(answers[0]):
        return None                       # nothing written, or printed choices copied from the form
    answer = " ".join(answers[0].split())
    matches = [line for line in lines if _share_seen(line["text"], answer) >= .5 or _share_seen(answer, line["text"]) >= .5]
    if not matches or _share_seen(answer, " ".join(line["text"] for line in matches)) < .75:
        return {"suggest": answer[:300]}
    left, top = min(line["x"] for line in matches), min(line["y"] for line in matches)
    box = _on_page({"x": left, "y": top, "width": max(line["x"] + line["width"] for line in matches) - left,
                    "height": max(line["y"] + line["height"] for line in matches) - top}, area)
    if not _on_rule(box, rules) and _share_seen(first, answer) < .6:
        return None                       # not on an answer line: most likely printed text
    return {"text": answer, **box}
