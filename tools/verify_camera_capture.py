"""Check that camera captures read like scans, using fictional forms only.

1. Words: each page of the bundled scanned practice forms (record SYNTH-PACE-0002)
   is turned into a simulated camera photo (perspective, uneven light, JPEG), prepared
   by ``page_capture`` and combined into a PDF. Scan and capture are read the way
   scanned pages are read (render, deskew, local OCR) and compared: how many of the
   scan's words the camera copy reads the same.
2. Marks: those forms carry printed answer codes, not pen marks, so checkbox and
   pen-circle reading is checked on a drawn form with a known answer (14 boxes,
   5 ticked, 3 circled) under several camera conditions.

    .venv/bin/python tools/verify_camera_capture.py [--forms 9] [--light 0.55] [--outline]

Needs local OCR (Apple Vision on a Mac, or Tesseract). No real patient data is used.
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import re
import sys
import tempfile
import time
import zipfile

from PIL import ImageDraw
import pypdfium2 as pdfium

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "tests"))
import page_capture  # noqa: E402
import pipeline  # noqa: E402
import raster_marks  # noqa: E402
from camera_fixtures import DEFAULT_QUAD, form_page, simulate_photo  # noqa: E402

PRACTICE = APP / "examples" / "pace-synthetic-practice.zip"
MARK_SCENES = {"normal light": {}, "dim side light": {"light": (.35, 1.0)}, "slight blur": {"blur": 2},
               "grainy": {"noise": 10}, "low resolution (1920x1440)": {"size": (1920, 1440)}}


def scanned_forms(limit):
    with zipfile.ZipFile(PRACTICE) as archive:
        names = sorted(n for n in archive.namelist() if n.startswith("scan/forms/") and n.endswith(".pdf"))
        return [(Path(n).name, archive.read(n)) for n in names[:limit]]


def capture_pdf(data: bytes, light, use_camera_outline: bool) -> tuple[bytes, list]:
    document = pdfium.PdfDocument(data)
    pages, reports = [], []
    try:
        for index in range(len(document)):
            page = document[index].render(scale=page_capture.CAPTURE_DPI / 72).to_pil().convert("L")
            photo = simulate_photo(page, light=light, seed=index)
            prepared = page_capture.prepare_page(photo, DEFAULT_QUAD if use_camera_outline else None)
            pages.append(prepared.image)
            reports.append(prepared)
    finally:
        document.close()
    return page_capture.pages_to_pdf(pages), reports


def mark_counts(marks: dict) -> dict:
    ticked = sum(1 for line in marks.get("lines", []) for word in line.get("words", []) if word["text"] == "X")
    return {"boxes": len(marks.get("controls", [])), "ticked": ticked, "circled": len(marks.get("selections", []))}


def read_pages(data: bytes) -> list[dict]:
    """OCR words and checkbox/pen marks per page, read exactly as a scanned PDF is read."""
    pages = []
    with tempfile.TemporaryDirectory() as folder:
        for page in pipeline._make_pdf_pages(data, Path(folder), capture_clinic=True):
            pipeline._deskew(page["path"])
            lines, _method, issue = pipeline._ocr(page["path"], page["width"], page["height"])
            marks = raster_marks.analyze(page["path"], lines, pipeline._crop_reader(page["path"], Path(folder))) if lines else {}
            words = Counter(token for line in marks.get("lines", lines) for word in line.get("words", [])
                            for token in re.findall(r"[a-z0-9]+", word["text"].casefold()))
            pages.append({"words": words, **mark_counts(marks), "issue": issue})
    return pages


def check_words(forms: int, light: float, outline: bool) -> float:
    scan_words = shared_words = 0
    for name, data in scanned_forms(forms):
        started = time.monotonic()
        captured, reports = capture_pdf(data, (light, 1.0), outline)
        for number, (original, photo) in enumerate(zip(read_pages(data), read_pages(captured)), 1):
            words = sum(original["words"].values())
            shared = sum((original["words"] & photo["words"]).values())
            scan_words += words
            shared_words += shared
            print(f"  {name} p{number}: {shared}/{words} scan words read the same ({shared / words:.0%})"
                  if words else f"  {name} p{number}: no words on the scan")
        issues = sorted({issue for report in reports for issue in report.issues})
        print(f"{name}: {len(reports)} page(s) in {time.monotonic() - started:.1f}s"
              + (f"; page checks: {' '.join(issues)}" if issues else ""))
    share = shared_words / scan_words if scan_words else 1.0
    print(f"Words: {shared_words}/{scan_words} scan words read the same from the camera ({share:.1%}).")
    return share


def marked_form():
    """The drawn test form with pen circles added: 14 boxes, 5 ticked, 3 circled."""
    page = form_page()
    draw = ImageDraw.Draw(page)
    for row in (1, 5, 9):
        y = 360 + row * 120
        draw.text((1300, y + 25), "Yes", fill=0)
        draw.ellipse([1285, y + 15, 1345, y + 50], outline=0, width=4)
    return page


def check_marks() -> bool:
    """Camera copies must read marks like a clean page (within one tick), or warn the user to retake."""
    page = marked_form()
    clean = read_pages(page_capture.pages_to_pdf([page]))[0]
    print("Marks on a drawn form (truth: 14 boxes, 5 ticked, 3 circled; the mark reader is not exact on a clean page either):")
    print(f"  clean digital page: {clean['boxes']} boxes, {clean['ticked']} ticked, {clean['circled']} circled")
    ok = True
    for scene, options in MARK_SCENES.items():
        prepared = page_capture.prepare_page(simulate_photo(page, **options))
        found = read_pages(page_capture.pages_to_pdf([prepared.image]))[0]
        close = found["boxes"] == clean["boxes"] and abs(found["ticked"] - clean["ticked"]) <= 1
        ok = ok and (close or bool(prepared.issues))
        print(f"  {scene}: {found['boxes']} boxes, {found['ticked']} ticked, {found['circled']} circled"
              + ("" if close else "  <- differs from the clean page")
              + (f"  [retake warning: {' '.join(prepared.issues)}]" if prepared.issues else ""))
    print("Marks: every scene matched the clean page within one tick, or warned the user to retake."
          if ok else "Marks: a scene differed from the clean page without a retake warning.")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--forms", type=int, default=9, help="how many practice forms to check (0 = marks only)")
    parser.add_argument("--light", type=float, default=.55, help="darkest light level across the page (0-1)")
    parser.add_argument("--outline", action="store_true", help="give the camera's page outline instead of finding it")
    args = parser.parse_args()
    if not pipeline.capabilities()["ocr"]:
        print("Local OCR is unavailable; this check needs Apple Vision or Tesseract.")
        return 2
    share = check_words(args.forms, args.light, args.outline) if args.forms else 1.0
    marks_ok = check_marks()
    return 0 if share >= .95 and marks_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
