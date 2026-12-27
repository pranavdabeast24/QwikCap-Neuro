"""Bounded, local-only document extraction and deterministic form suggestions.

The returned values are *suggestions*: callers must require human review before
export. No document bytes or OCR text leave this process or local OCR subprocess.
Regions use a top-left origin and values normalized to the page dimensions.
"""

from __future__ import annotations

import csv
import hashlib
from decimal import Decimal, InvalidOperation
from enum import Enum
import ctypes
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
import uuid
import sys
import tempfile
from typing import Any

from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError
from neurology_profile import extract as extract_neurology
import checkboxes
import flatten
import handwriting
import number_boxes
import penmarks
import raster_marks
from extraction_profiles import (PROFILES, profile_id, is_profile, is_patient_profile,
                                 is_clinic_profile, is_auto_profile, applicable_fields)
from limits import MAX_FIELDS, MAX_SCHEMA_BYTES, MAX_PAGES, MAX_RENDER_PIXELS, MAX_ASSET_BYTES

try:
    import pypdfium2 as pdfium
except ImportError:
    pdfium = None

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

MAX_BYTES = 12 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_DIMENSION = 12_000
MAX_TEXT = 500_000
MAX_WORDS = 50_000
MAX_PDF_OBJECTS = 50_000
MAX_REGION_RETRIES = MAX_FIELDS
OCR_TIMEOUT = 45
_OCR_LAST_OPERATIONAL: bool | None = None


class DocumentError(ValueError):
    """An upload cannot be processed within the supported safety limits."""


class _OCRLayout(Enum):
    AUTO = "3"           # whole-page layout analysis: columns, boxes and stickers (camera page identification)
    BLOCK = "6"
    SINGLE_LINE = "7"
    SPARSE = "11"


def _tesseract_path() -> str | None:
    override = os.environ.get("FORMBRIDGE_TESSERACT")
    def executable(value):
        candidate = Path(value)
        if (candidate.is_absolute() and candidate.name.casefold() in {"tesseract", "tesseract.exe"}
                and candidate.is_file() and os.access(candidate, os.X_OK)):
            return str(candidate.resolve())
        return None
    if override is not None:
        return executable(override)
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        # The Windows download ships Tesseract inside the app folder (QwikCap/_internal/tesseract).
        # The GUI runs from QwikCap/ and the worker from QwikCap/_internal/helpers/.
        here = Path(sys.executable).resolve().parent
        for base in (here / "_internal", here.parent, Path(getattr(sys, "_MEIPASS", here))):
            found = executable(base / "tesseract" / "tesseract.exe")
            if found:
                return found
    found = shutil.which("tesseract")
    if sys.platform == "darwin" and not found:
        for location in ("/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract"):
            found = executable(location)
            if found:
                return found
    if sys.platform != "win32":
        return found
    if found:
        return executable(found)
    for variable, folder in (("ProgramFiles", "Tesseract-OCR"),
                             ("LOCALAPPDATA", "Programs/Tesseract-OCR")):
        base = os.environ.get(variable)
        if base:
            found = executable(Path(base) / folder / "tesseract.exe")
            if found:
                return found
    return None


def _vision_available() -> bool:
    binary = Path(__file__).with_name("native_ocr")
    return (
        sys.platform == "darwin"
        and ((binary.is_file() and os.access(binary, os.X_OK))
             or (bool(shutil.which("swift"))
                 and Path(__file__).with_name("native_ocr.swift").is_file()))
    )


def _ocr_engine() -> tuple[str, str | None]:
    """Choose the local OCR engine: ("apple-vision" | "tesseract" | "unavailable", tesseract path).

    On macOS, Apple Vision reads handwriting-style answers and sticker dates more reliably than
    Tesseract, so it is preferred when available. FORMBRIDGE_TESSERACT (an explicit executable) or
    FORMBRIDGE_OCR_ENGINE=tesseract keeps Tesseract.
    """
    tesseract = _tesseract_path()
    forced_tesseract = "FORMBRIDGE_TESSERACT" in os.environ or os.environ.get("FORMBRIDGE_OCR_ENGINE", "").casefold() == "tesseract"
    vision = not forced_tesseract and _vision_available()
    if vision and (sys.platform == "darwin" or not tesseract):
        return "apple-vision", None
    if tesseract:
        return "tesseract", tesseract
    return "unavailable", None


def capabilities() -> dict[str, Any]:
    """Describe detected local capabilities without starting or downloading OCR."""
    engine, _ = _ocr_engine()
    tesseract = vision = engine != "unavailable"
    return {
        "pdf": pdfium is not None and PdfReader is not None,
        "ocr": bool(tesseract or vision),
        "ocrEngine": None if engine == "unavailable" else engine,
        "ocrDetected": bool(tesseract or vision),
        "ocrOperational": _OCR_LAST_OPERATIONAL,
        "ocrStatus": "verified" if _OCR_LAST_OPERATIONAL is True else "last-attempt-failed" if _OCR_LAST_OPERATIONAL is False else "detected-not-verified" if tesseract or vision else "unavailable",
        "ocrLanguages": ["en"],
        "platform": sys.platform,
        "localOnly": True,
        "limits": {"maxBytes": MAX_BYTES, "maxPages": MAX_PAGES, "maxPixelsPerPage": MAX_PIXELS},
        "supportedTypes": ["pdf", "png", "jpeg", "tiff", "webp", "bmp", "txt"],
    }


def _identify(data: bytes, filename: str) -> str:
    if not isinstance(data, bytes) or not data:
        raise DocumentError("The uploaded document is empty.")
    if len(data) > MAX_BYTES:
        raise DocumentError("Documents must be 12 MB or smaller.")
    suffix = Path(filename).suffix.casefold()
    if data.startswith(b"%PDF-"):
        kind = "pdf"
        allowed = {".pdf"}
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        kind, allowed = "image", {".png"}
    elif data.startswith(b"\xff\xd8\xff"):
        kind, allowed = "image", {".jpg", ".jpeg"}
    elif data.startswith((b"II*\x00", b"MM\x00*")):
        kind, allowed = "image", {".tif", ".tiff"}
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        kind, allowed = "image", {".webp"}
    elif data.startswith(b"BM"):
        kind, allowed = "image", {".bmp"}
    elif suffix == ".txt":
        try:
            value = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise DocumentError("Text uploads must use UTF-8 encoding.") from exc
        if any(ord(ch) < 32 and ch not in "\t\n\r" for ch in value):
            raise DocumentError("This file contains binary data, not supported plain text.")
        if len(value) > MAX_TEXT:
            raise DocumentError("Text documents must contain no more than 500,000 characters.")
        return "text"
    else:
        raise DocumentError("Use a PDF, PNG, JPEG, TIFF, WebP, BMP, or UTF-8 TXT document.")
    if suffix not in allowed:
        raise DocumentError("The file extension does not match its document signature.")
    return kind


def _region(x: float, y: float, width: float, height: float) -> dict[str, float]:
    x, y = max(0.0, min(1.0, x)), max(0.0, min(1.0, y))
    width, height = max(0.0, min(1.0 - x, width)), max(0.0, min(1.0 - y, height))
    return {"x": round(x, 6), "y": round(y, 6), "width": round(width, 6), "height": round(height, 6)}


def _union(words: list[dict[str, Any]]) -> dict[str, float]:
    left = min(word["x"] for word in words)
    top = min(word["y"] for word in words)
    right = max(word["x"] + word["width"] for word in words)
    bottom = max(word["y"] + word["height"] for word in words)
    return _region(left, top, right - left, bottom - top)


def _line(words: list[dict[str, Any]], text: str | None = None) -> dict[str, Any]:
    return {"text": text if text is not None else " ".join(w["text"] for w in words), "words": words, **_union(words)}


def _pdf_font_name(textpage: Any, index: int) -> str:
    flags = ctypes.c_int()
    size = pdfium.raw.FPDFText_GetFontInfo(textpage, index, None, 0, ctypes.byref(flags))
    if not 1 <= size <= 2048:
        return ""
    buffer = ctypes.create_string_buffer(size)
    if not pdfium.raw.FPDFText_GetFontInfo(textpage, index, buffer, size, ctypes.byref(flags)):
        return ""
    return buffer.value.decode("utf-8", errors="replace").split("+", 1)[-1][:256]


def _pdf_lines(page: Any, pixel_width: int, pixel_height: int, *, capture_styles: bool = False) -> list[dict[str, Any]]:
    """Use PDFium's page-to-device transform, including crop/rotation, for boxes."""
    textpage = page.get_textpage()
    try:
        count = textpage.count_chars()
        if count > MAX_TEXT:
            raise DocumentError("A PDF page exceeds the 500,000 character limit.")
        words: list[dict[str, Any]] = []
        lines: list[dict[str, Any]] = []
        chars: list[str] = []
        boxes: list[dict[str, Any]] = []
        word_font = ""

        def flush_word() -> None:
            if chars:
                text = "".join(chars).strip()
                if text and boxes:
                    word = {"text": text, **_union(boxes)}
                    if capture_styles:
                        word["font"] = word_font
                    words.append(word)
                chars.clear()
                boxes.clear()

        def flush_line() -> None:
            flush_word()
            if words:
                lines.append(_line(list(words)))
                words.clear()

        for index in range(count):
            char = textpage.get_text_range(index, 1)
            if not char:
                continue
            if char in "\r\n":
                flush_line()
                continue
            if char.isspace():
                flush_word()
                continue
            if ord(char[0]) < 32:
                continue
            if capture_styles:
                font = _pdf_font_name(textpage, index)
                if chars and font != word_font:
                    flush_word()
                word_font = font
            left, bottom, right, top = textpage.get_charbox(index)
            corners = []
            for px, py in ((left, bottom), (right, top), (left, top), (right, bottom)):
                dx, dy = ctypes.c_int(), ctypes.c_int()
                pdfium.raw.FPDF_PageToDevice(page, 0, 0, pixel_width, pixel_height, 0, px, py, ctypes.byref(dx), ctypes.byref(dy))
                corners.append((dx.value / pixel_width, dy.value / pixel_height))
            xs, ys = [p[0] for p in corners], [p[1] for p in corners]
            box = _region(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
            chars.append(char)
            boxes.append(box)
        flush_line()
        return lines
    finally:
        textpage.close()


def _tesseract_lines(path: Path, width: int, height: int, executable: str, *, layout: _OCRLayout = _OCRLayout.BLOCK) -> list[dict[str, Any]]:
    with path.open("rb") as image_input:
        result = subprocess.run(
            [executable, "stdin", "stdout", "--psm", layout.value, "tsv"],
            stdin=image_input, capture_output=True, timeout=OCR_TIMEOUT, check=False,
        )
    if result.returncode:
        raise DocumentError("Local Tesseract OCR could not read this page.")
    if len(result.stdout) > 12_000_000:
        raise DocumentError("Local OCR output exceeds the processing limit.")
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    word_count = 0
    for row in csv.DictReader(io.StringIO(result.stdout.decode("utf-8", "replace")), delimiter="\t"):
        value = (row.get("text") or "").strip()
        if not value or row.get("level") != "5":
            continue
        try:
            x, y, w, h = (float(row[key]) for key in ("left", "top", "width", "height"))
        except (ValueError, TypeError, KeyError):
            continue
        if not all(math.isfinite(n) for n in (x, y, w, h)) or w <= 0 or h <= 0:
            continue
        key = tuple(row.get(k, "") for k in ("page_num", "block_num", "par_num", "line_num"))
        groups.setdefault(key, []).append({"text": value, **_region(x / width, y / height, w / width, h / height)})
        word_count += 1
        if word_count > MAX_WORDS:
            raise DocumentError("Local OCR produced too many words on this page.")
    return [_line(words) for words in groups.values() if words]


def _merge_rows(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Join OCR blocks that share a printed row into one left-to-right line.

    Apple Vision returns a label ("MRN") and its value ("02521199") as separate blocks when they
    are spaced apart. PDF text layers and Tesseract keep them on one line, which the identity and
    form readers expect, so rows are rebuilt from the word boxes.
    """
    rows: list[list[dict[str, Any]]] = []
    for line in sorted(lines, key=lambda item: (item["y"] + item["height"] / 2, item["x"])):
        center, height = line["y"] + line["height"] / 2, line["height"]
        for row in rows:
            anchor = row[0]
            anchor_center = anchor["y"] + anchor["height"] / 2
            if abs(center - anchor_center) <= .5 * min(height, anchor["height"]):
                row.append(line)
                break
        else:
            rows.append([line])
    merged = []
    for row in rows:
        row.sort(key=lambda item: item["x"])
        words = [word for item in row for word in item["words"]]
        merged.append(row[0] if len(row) == 1 else _line(words, " ".join(item["text"] for item in row)))
    # Rows are already top-to-bottom and each row left-to-right, like a PDF text layer. Sorting by
    # raw y would put "First name" (a pixel higher) before "Last name" on the same printed row.
    return merged


# Apple Vision sometimes returns handwritten English as look-alike Cyrillic ("попе" for "none").
# The supported forms are English-only, so map those letters back to Latin in OCR text.
_CONFUSABLES = str.maketrans("аеорсухпнкмтвАЕОРСУХПНКМТВ", "aeopcyxnnkmtbAEOPCYXNHKMTB")


READ_WORKERS = max(1, min(4, (os.cpu_count() or 2) // 2))


def warm_vision_reader() -> None:
    """Read a small sample so macOS prepares its recognition model before the first real page.

    The first read by a newly installed copy can take most of a minute. Run off the main thread; never raises.
    """
    if sys.platform != "darwin":
        return
    try:
        with tempfile.TemporaryDirectory(prefix="qwikcap-warm-") as folder:
            sample = Path(folder) / "warm" / "sample.png"
            sample.parent.mkdir()
            image = Image.new("RGB", (900, 200), "white")
            ImageDraw.Draw(image).text((40, 60), "Page 1 of 4", fill="black", font_size=60)
            image.save(sample)
            _vision_raw(sample)
    except Exception:
        pass


def _vision_lines(path: Path) -> list[dict[str, Any]]:
    return _merge_rows(_vision_raw(path))


def _vision_raw(path: Path) -> list[dict[str, Any]]:
    """Lines as Apple Vision reports them, words in reading order whichever way the page lies."""
    import json

    binary = Path(__file__).with_name("native_ocr")
    if binary.is_file() and os.access(binary, os.X_OK):
        command = [str(binary), str(path)]
    else:
        # The real path: swift fails when its cache is reached through a symlink (/var on a Mac).
        cache = path.resolve().parent.parent / ".swift-module-cache"
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        command = [shutil.which("swift") or "/usr/bin/swift", "-module-cache-path", str(cache), str(Path(__file__).with_name("native_ocr.swift")), str(path)]
    result = subprocess.run(
        command,
        stdin=subprocess.DEVNULL, capture_output=True, timeout=OCR_TIMEOUT, check=False,
    )
    if result.returncode:
        raise DocumentError("Built-in Apple Vision OCR could not read this page.")
    if len(result.stdout) > 12_000_000:
        raise DocumentError("Local OCR output exceeds the processing limit.")
    try:
        decoded = json.loads(result.stdout)
        observations = decoded["lines"]
    except (ValueError, KeyError, TypeError) as exc:
        raise DocumentError("Built-in Apple Vision returned an invalid OCR result.") from exc
    lines = []
    word_count = 0
    for entry in observations:
        words = []
        for item in entry.get("words", []):
            try:
                coords = [float(item[key]) for key in ("x", "y", "width", "height")]
                text = str(item["text"]).strip().translate(_CONFUSABLES)
            except (ValueError, TypeError, KeyError):
                continue
            if text and all(math.isfinite(n) for n in coords):
                words.append({"text": text, **_region(*coords)})
                word_count += 1
        if word_count > MAX_WORDS:
            raise DocumentError("Local OCR produced too many words on this page.")
        if words:
            lines.append(_line(words, str(entry.get("text", "")).translate(_CONFUSABLES)))
    return lines


def _skew_angle(image: Image.Image) -> float:
    """Page tilt in degrees: the rotation at which ink rows are sharpest (projection profile)."""
    small = image.convert("L")
    small.thumbnail((700, 700))
    ink = small.point(lambda value: 255 if value < 150 else 0)
    def sharpness(angle: float) -> float:
        rows = list(ink.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=0).resize((1, ink.height), Image.Resampling.BOX).getdata())
        mean = sum(rows) / len(rows)
        return sum((row - mean) ** 2 for row in rows)
    best = max((step / 10 for step in range(-30, 31)), key=sharpness)
    return best if sharpness(best) > sharpness(0) * 1.02 else 0.0


def _deskew(path: Path) -> float:
    """Straighten a scanned page in place (|tilt| <= 3 degrees) so rules and boxes are axis-aligned."""
    with Image.open(path) as image:
        angle = _skew_angle(image)
        if abs(angle) < .15:
            return 0.0
        straight = image.convert("RGB").rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor="white")
    straight.save(path, "PNG")
    os.chmod(path, 0o600)
    return angle


def _flatten(path: Path) -> list[float] | None:
    """Level the rows of a photographed page in place; returns the correction, or None when it was flat."""
    try:
        with Image.open(path) as image:
            shape = flatten.measure(image)
            if shape is None:
                return None
            level = flatten.apply(image.convert("RGB"), shape, "white")
    except (ArithmeticError, ValueError):
        return None
    level.save(path, "PNG")
    os.chmod(path, 0o600)
    return shape


def _crop_reader(path: Path, folder: Path):
    """OCR a small pixel crop (enlarged, with a white margin) and return its text."""
    def read(left: int, top: int, right: int, bottom: int) -> str:
        if right - left < 4 or bottom - top < 4:
            return ""
        target = folder / f"crop-{uuid.uuid4().hex}.png"
        try:
            with Image.open(path) as image:
                crop = image.crop((left, top, right, bottom))
                crop = crop.resize((crop.width * 3, crop.height * 3), Image.Resampling.LANCZOS)
                ImageOps.expand(crop.convert("RGB"), border=40, fill="white").save(target, "PNG")
            os.chmod(target, 0o600)
            lines, _method, _issue = _ocr(target, (right - left) * 3 + 80, (bottom - top) * 3 + 80)
            return " ".join(line["text"] for line in lines)
        finally:
            target.unlink(missing_ok=True)
    return read


BOX_SCALE = 4.0   # 288 dots per inch: all the detail a captured page holds


def _full_detail(data: bytes, page: dict[str, Any]) -> Image.Image:
    document = pdfium.PdfDocument(data)
    try:
        source = document[page["page"] - 1]
        width, height = source.get_size()
        scale = min(BOX_SCALE, math.sqrt(MAX_PIXELS / (width * height)) * .99, MAX_DIMENSION / max(width, height))
        picture = source.render(scale=scale, may_draw_forms=False).to_pil().convert("L")
    finally:
        document.close()
    if page.get("deskew"):
        picture = picture.rotate(page["deskew"], resample=Image.Resampling.BICUBIC, fillcolor=255)
    if page.get("flatten"):
        picture = flatten.apply(picture, page["flatten"])
    return picture


def _read_up_close(data: bytes, pages: list[dict[str, Any]], folder: Path, types: dict[str, str]) -> None:
    """Read number boxes and handwritten answers again from full-detail pictures. Never raises.

    Fills ``dayBoxes`` and ``handReads`` on each page; the form readers prefer them to the first reading.
    """
    def read_lines(sheet):
        target = folder / f"crop-{uuid.uuid4().hex}.png"
        try:
            sheet.save(target, "PNG")
            os.chmod(target, 0o600)
            return _ocr(target, *sheet.size)[0]
        finally:
            target.unlink(missing_ok=True)

    jobs, places = [], []
    for page in pages:
        try:
            columns = number_boxes.day_columns([word for line in page["lines"] for word in line.get("words", [])])
            regions = page.get("answerRegions", {})
            lists = page.get("boxRegions", {})
            circled, tables = page.get("ringRegions", []), page.get("tickTables", [])
            if not columns and not regions and not lists and not circled and not tables:
                continue
            picture = _full_detail(data, page)
            for prefix, region in lists.items():
                if found := checkboxes.find(picture, region):
                    page.setdefault("closeBoxes", {})[prefix] = found
            for heads, rows in tables:
                page.setdefault("closeTicks", {}).update(penmarks.ticks(picture, heads, rows))
            if circled:
                found = penmarks.rings(picture, circled, page.get("rules", []))
                penmarks.read_rings(picture, found, read_lines)
                page["closeRings"] = found
            if columns:
                page["dayBoxes"] = number_boxes.read_days(picture, columns, read_lines)
                for key, box in page["dayBoxes"].items():
                    if not box["text"]:
                        around = {"x": box["x"] - .03, "y": box["y"] - .003, "width": box["width"] + .06, "height": box["height"] + .006}
                        cut, area = handwriting.crop(picture, around, "number")
                        jobs.append((cut, "number", True))   # number_boxes already found ink here
                        places.append((page, "day", key, area))
            for name, item in regions.items():
                kind = {"date": "date", "integer": "number", "number": "number"}.get(types.get(name), "text")
                if name.endswith(("_date_v2", "_dates_v2", "_date", "_dates")):
                    kind = "date"
                cut, area = handwriting.crop(picture, item["region"], kind)
                jobs.append((cut, kind, handwriting.has_ink(picture, item["region"], page.get("rules", []))))
                places.append((page, kind, name, area))
        except Exception:
            continue   # the page keeps what the ordinary reading found
    for (page, kind, name, area), result in zip(places, handwriting.read(jobs, read_lines)):
        try:
            if kind == "day":
                # One faint box: accepted only when it completes exactly 28 days with the other three.
                others = [box["text"] for key, box in page["dayBoxes"].items() if key != name]
                number = re.fullmatch(r"\s*(\d{1,2})\s*", str(result.get("model", "")))
                if number and len(others) == 3 and all(others) and sum(map(int, others)) + int(number[1]) == number_boxes.DAYS_TOTAL:
                    page["dayBoxes"][name]["text"] = str(int(number[1]))
                continue
            settled = handwriting.settle(kind, result, area, page.get("rules", []), page["answerRegions"][name]["first"])
            if settled:
                page.setdefault("handReads", {})[name] = settled
        except Exception:
            continue


def _ocr(path: Path, width: int, height: int, *, layout: _OCRLayout = _OCRLayout.BLOCK) -> tuple[list[dict[str, Any]], str, str | None]:
    global _OCR_LAST_OPERATIONAL
    method, executable = _ocr_engine()
    if method == "unavailable":
        _OCR_LAST_OPERATIONAL = False
        return [], method, "Local OCR is unavailable. Install Tesseract locally to read scanned pages; manual entry remains available."
    try:
        lines = _tesseract_lines(path, width, height, executable, layout=layout) if method == "tesseract" else _vision_lines(path)
        _OCR_LAST_OPERATIONAL = True
        return lines, method, None if lines else "Local OCR found no readable text on this page."
    except subprocess.TimeoutExpired:
        _OCR_LAST_OPERATIONAL = False
        return [], method, "Local OCR exceeded its 45-second page limit. Enter fields manually or upload a smaller page."
    except (OSError, DocumentError) as exc:
        _OCR_LAST_OPERATIONAL = False
        return [], method, str(exc) if isinstance(exc, DocumentError) else "The local OCR program could not be started."


def _path_control_kind(obj: Any, count: int) -> str | None:
    segments = [pdfium.raw.FPDFPath_GetPathSegment(obj, i) for i in range(count)]
    if not all(segments):
        return None
    points, kinds = [], []
    for segment in segments:
        x, y = ctypes.c_float(), ctypes.c_float()
        if not pdfium.raw.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y)):
            return None
        if not math.isfinite(x.value) or not math.isfinite(y.value):
            return None
        points.append((x.value, y.value))
        kinds.append(pdfium.raw.FPDFPathSegment_GetType(segment))
    if kinds[0] != pdfium.raw.FPDF_SEGMENT_MOVETO or pdfium.raw.FPDF_SEGMENT_MOVETO in kinds[1:]:
        return None
    same_point = lambda a, b: all(abs(x - y) < .01 for x, y in zip(a, b))
    if not pdfium.raw.FPDFPathSegment_GetClose(segments[-1]) and not same_point(points[0], points[-1]):
        return None
    if all(kind == pdfium.raw.FPDF_SEGMENT_LINETO for kind in kinds[1:]):
        vertices = points[:-1] if same_point(points[0], points[-1]) else points
        if len(vertices) != 4:
            return None
        left, right = min(p[0] for p in vertices), max(p[0] for p in vertices)
        bottom, top = min(p[1] for p in vertices), max(p[1] for p in vertices)
        expected = [(left, bottom), (left, top), (right, bottom), (right, top)]
        if not all(sum(same_point(vertex, corner) for vertex in vertices) == 1 for corner in expected):
            return None
        if all((abs(a[0] - b[0]) < .01) != (abs(a[1] - b[1]) < .01)
               for a, b in zip(vertices, vertices[1:] + vertices[:1])):
            return "square"
        return None
    if not all(kind == pdfium.raw.FPDF_SEGMENT_BEZIERTO for kind in kinds[1:]) or (count - 1) % 3:
        return None
    if not same_point(points[0], points[-1]):
        return None
    left, right = min(p[0] for p in points), max(p[0] for p in points)
    bottom, top = min(p[1] for p in points), max(p[1] for p in points)
    rx, ry = (right - left) / 2, (top - bottom) / 2
    if min(rx, ry) <= 0:
        return None
    cx, cy = (left + right) / 2, (bottom + top) / 2
    angles = []
    for index in range(1, count, 3):
        curve = points[index - 1:index + 3]
        for t in (0, .25, .5, .75, 1):
            weights = ((1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t ** 2, t ** 3)
            x, y = (sum(weight * point[axis] for weight, point in zip(weights, curve)) for axis in (0, 1))
            nx, ny = (x - cx) / rx, (y - cy) / ry
            if abs(math.hypot(nx, ny) - 1) > .03:
                return None
            angles.append(math.atan2(ny, nx))
    winding = sum(math.atan2(math.sin(b - a), math.cos(b - a)) for a, b in zip(angles, angles[1:]))
    return "circle" if abs(abs(winding) - 2 * math.pi) < .1 else None


def _clinic_selection_path(obj: Any, count: int) -> bool:
    contours = []
    for index in range(count):
        segment = pdfium.raw.FPDFPath_GetPathSegment(obj, index)
        x, y = ctypes.c_float(), ctypes.c_float()
        if not segment or not pdfium.raw.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y)):
            return False
        if not math.isfinite(x.value) or not math.isfinite(y.value):
            return False
        kind = pdfium.raw.FPDFPathSegment_GetType(segment)
        if kind == pdfium.raw.FPDF_SEGMENT_MOVETO:
            if len(contours) >= 4:
                return False
            contours.append([])
        if not contours:
            return False
        contours[-1].append(((x.value, y.value), kind, bool(pdfium.raw.FPDFPathSegment_GetClose(segment))))
    fill_mode, stroke = ctypes.c_int(), ctypes.c_int()
    if not pdfium.raw.FPDFPath_GetDrawMode(obj, ctypes.byref(fill_mode), ctypes.byref(stroke)):
        return False
    if not stroke.value and fill_mode.value == pdfium.raw.FPDF_FILLMODE_NONE:
        return False
    if not stroke.value and len(contours) < 2:
        return False
    fitted = []
    for contour in contours:
        first, last = contour[0][0], contour[-1][0]
        if not contour[-1][2] and math.dist(first, last) > .01:
            return False
        samples, straight, cubic_count = [first], [], 0
        position, index = first, 1
        while index < len(contour):
            point, kind, _closed = contour[index]
            if kind == pdfium.raw.FPDF_SEGMENT_LINETO:
                straight.append(math.dist(position, point))
                samples.append(point)
                position, index = point, index + 1
            elif (kind == pdfium.raw.FPDF_SEGMENT_BEZIERTO and index + 2 < len(contour)
                  and all(item[1] == pdfium.raw.FPDF_SEGMENT_BEZIERTO for item in contour[index:index + 3])):
                curve = [position] + [item[0] for item in contour[index:index + 3]]
                for t in (.25, .5, .75, 1):
                    weights = ((1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t ** 2, t ** 3)
                    samples.append(tuple(sum(weight * point[axis] for weight, point in zip(weights, curve))
                                         for axis in (0, 1)))
                position, index = curve[-1], index + 3
                cubic_count += 1
            else:
                return False
        if cubic_count < 4:
            return False
        left, right = min(p[0] for p in samples), max(p[0] for p in samples)
        bottom, top = min(p[1] for p in samples), max(p[1] for p in samples)
        rx, ry = (right - left) / 2, (top - bottom) / 2
        if min(rx, ry) <= 0 or any(length > .25 * min(rx, ry) for length in straight):
            return False
        cx, cy = (left + right) / 2, (bottom + top) / 2
        normalized = [((x - cx) / rx, (y - cy) / ry) for x, y in samples]
        errors = [abs(math.hypot(x, y) - 1) for x, y in normalized]
        if max(errors) > .20 or sum(errors) / len(errors) > .08:
            return False
        angles = [math.atan2(y, x) for x, y in normalized]
        winding = sum(math.atan2(math.sin(b - a), math.cos(b - a))
                      for a, b in zip(angles, angles[1:] + angles[:1]))
        if abs(abs(winding) - 2 * math.pi) > .25:
            return False
        fitted.append((cx, cy, rx, ry, winding))
    reference = max(fitted, key=lambda item: item[2] * item[3])
    if any(abs(item[0] - reference[0]) > .12 * reference[2]
           or abs(item[1] - reference[1]) > .12 * reference[3]
           or min(item[2] / reference[2], item[3] / reference[3]) < .5 for item in fitted):
        return False
    if not stroke.value and fill_mode.value != pdfium.raw.FPDF_FILLMODE_ALTERNATE:
        if len({item[4] > 0 for item in fitted}) < 2:
            return False
    return True


def _pdf_geometry(page: Any, pixel_width: int, pixel_height: int, *, capture_clinic: bool = False) -> dict[str, list[dict[str, Any]]]:
    """Read bounded native row rules and closed answer-control paths.

    Text marks alone cannot establish that an unmarked checkbox exists. Keep
    the printed controls separately, using the text layer's device transform.
    Geometry is evidence only; field/code association belongs to the adapter.
    """
    rules, controls, selections = [], [], []
    for object_count, obj in enumerate(page.get_objects(max_depth=15), 1):
        if object_count > MAX_PDF_OBJECTS:
            raise DocumentError("A PDF page exceeds the 50,000 object processing limit.")
        if obj.type == pdfium.raw.FPDF_PAGEOBJ_FORM and obj.level >= 14 and pdfium.raw.FPDFFormObj_CountObjects(obj):
            raise DocumentError("Nested PDF geometry exceeds the supported 15-level processing limit.")
        if obj.type != pdfium.raw.FPDF_PAGEOBJ_PATH:
            continue
        left, bottom, right, top = obj.get_bounds()
        # get_bounds includes the path's own matrix, but not its containing
        # Form XObjects. Compose their matrices before the page transform.
        ancestor, transform = obj.container, pdfium.PdfMatrix()
        for _ in range(15):
            if ancestor is None:
                break
            transform = transform.multiply(ancestor.get_matrix())
            ancestor = ancestor.container
        if ancestor is not None:
            raise DocumentError("Nested PDF geometry exceeds the supported 15-level processing limit.")
        native_corners = [transform.on_point(px, py) for px, py in
                          ((left, bottom), (right, top), (left, top), (right, bottom))]
        left, bottom = min(p[0] for p in native_corners), min(p[1] for p in native_corners)
        right, top = max(p[0] for p in native_corners), max(p[1] for p in native_corners)
        if not all(math.isfinite(v) for v in (left, bottom, right, top)):
            continue
        native_width, native_height = right - left, top - bottom
        if native_width <= 0 or native_height < 0:
            continue
        corners = []
        for px, py in native_corners:
            dx, dy = ctypes.c_int(), ctypes.c_int()
            pdfium.raw.FPDF_PageToDevice(page, 0, 0, pixel_width, pixel_height, 0,
                                        px, py, ctypes.byref(dx), ctypes.byref(dy))
            corners.append((dx.value / pixel_width, dy.value / pixel_height))
        xs, ys = [p[0] for p in corners], [p[1] for p in corners]
        if min(xs + ys) < -.001 or max(xs + ys) > 1.001:
            continue
        box = _region(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
        # Keep long rules even on rotated pages. Exclude answer underlines only
        # at the adapter boundary, where full-row width is known.
        if (native_width >= 60 and native_height <= 2) or (native_height >= 60 and native_width <= 2):
            rules.append(box)
            continue
        small_control = (4 <= native_width <= 20 and 4 <= native_height <= 20
                         and .8 <= native_width / native_height <= 1.25)
        selection_candidate = capture_clinic and 10 <= native_width <= 400 and 6 <= native_height <= 40
        if not small_control and not selection_candidate:
            continue
        count = pdfium.raw.FPDFPath_CountSegments(obj)
        if not 4 <= count <= (2048 if selection_candidate else 512):
            continue
        if selection_candidate and _clinic_selection_path(obj, count):
            selections.append({"kind": "ellipse", **box})
        if small_control and count <= 512:
            kind = _path_control_kind(obj, count)
            if kind:
                controls.append({"kind": kind, **box})
    result = {"rules": rules, "controls": controls}
    if capture_clinic:
        result["selections"] = selections
    return result


def _make_pdf_pages(data: bytes, folder: Path, *, capture_geometry: bool = False,
                    capture_clinic: bool = False) -> list[dict[str, Any]]:
    if pdfium is None or PdfReader is None:
        raise DocumentError("PDF support is unavailable. Install the documented local Python dependencies.")
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise DocumentError("Encrypted PDFs are unsupported. Upload an unencrypted research copy.")
        if len(reader.pages) > MAX_PAGES:
            raise DocumentError(f"Documents may contain at most {MAX_PAGES} pages.")
    except DocumentError:
        raise
    except Exception as exc:
        raise DocumentError("The PDF is damaged or could not be opened.") from exc
    pages = []
    render_pixels = 0
    try:
        document = pdfium.PdfDocument(data)
        try:
            if not 1 <= len(document) <= MAX_PAGES:
                raise DocumentError(f"Documents must contain between 1 and {MAX_PAGES} pages.")
            for index in range(len(document)):
                page = document[index]
                try:
                    pw, ph = page.get_size()
                    if not all(math.isfinite(v) and v > 0 for v in (pw, ph)) or max(pw, ph) > 14400:
                        raise DocumentError("A PDF page has unsupported dimensions.")
                    scale = min(2.0, math.sqrt(MAX_PIXELS / (pw * ph)) * 0.99, MAX_DIMENSION / max(pw, ph))
                    render_pixels += math.ceil(pw * scale) * math.ceil(ph * scale)
                    if render_pixels > MAX_RENDER_PIXELS:
                        raise DocumentError("Document rendering exceeds the aggregate 120-megapixel limit.")
                    bitmap = page.render(scale=scale, may_draw_forms=False)
                    try:
                        rendered = bitmap.to_pil().convert("RGB")
                        width, height = rendered.size
                        if width * height > MAX_PIXELS or max(width, height) > MAX_DIMENSION:
                            raise DocumentError("A rendered PDF page exceeds the image limit.")
                        path = folder / f"page-{index + 1}.png"
                        rendered.save(path, "PNG")
                        os.chmod(path, 0o600)
                        rendered.close()
                        _check_asset_bytes(folder)
                    finally:
                        bitmap.close()
                    # PDFium exposes images nested in Form XObjects without
                    # decoding them again. Bound both recursion and enumeration.
                    has_raster = False
                    for object_count, obj in enumerate(page.get_objects(max_depth=15), 1):
                        if object_count > MAX_PDF_OBJECTS:
                            raise DocumentError("A PDF page exceeds the 50,000 object processing limit.")
                        if obj.type == pdfium.raw.FPDF_PAGEOBJ_IMAGE:
                            has_raster = True
                            break
                    lines = _pdf_lines(page, width, height, capture_styles=True) if capture_clinic else _pdf_lines(page, width, height)
                    geometry = (_pdf_geometry(page, width, height, capture_clinic=True) if capture_clinic
                                else _pdf_geometry(page, width, height) if capture_geometry else {})
                    pages.append({"page": index + 1, "width": width, "height": height, "path": path, "lines": lines, "method": "pdf-text" if lines else None, "hasRaster": has_raster, **geometry})
                finally:
                    page.close()
        finally:
            document.close()
    except DocumentError:
        raise
    except Exception as exc:
        raise DocumentError("The PDF could not be rendered safely.") from exc
    return pages


def _make_image_pages(data: bytes, folder: Path) -> list[dict[str, Any]]:
    pages = []
    render_pixels = 0
    try:
        with Image.open(io.BytesIO(data)) as source:
            count = getattr(source, "n_frames", 1)
            if not 1 <= count <= MAX_PAGES:
                raise DocumentError(f"Image documents may contain at most {MAX_PAGES} frames.")
            for index in range(count):
                source.seek(index)
                width, height = source.size
                if width * height > MAX_PIXELS or max(width, height) > MAX_DIMENSION:
                    raise DocumentError("Images must be at most 20 megapixels and 12,000 pixels per side.")
                render_pixels += width * height
                if render_pixels > MAX_RENDER_PIXELS:
                    raise DocumentError("Document rendering exceeds the aggregate 120-megapixel limit.")
                frame = ImageOps.exif_transpose(source).convert("RGB")
                width, height = frame.size
                path = folder / f"page-{index + 1}.png"
                frame.save(path, "PNG")
                os.chmod(path, 0o600)
                frame.close()
                _check_asset_bytes(folder)
                pages.append({"page": index + 1, "width": width, "height": height, "path": path, "lines": [], "method": None})
    except DocumentError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, EOFError, Image.DecompressionBombError) as exc:
        raise DocumentError("The image is damaged or could not be decoded safely.") from exc
    return pages


def _check_asset_bytes(folder):
    if sum(path.stat().st_size for path in folder.glob("*.png")) > MAX_ASSET_BYTES:
        raise DocumentError("Rendered page assets exceed the aggregate 128 MiB limit.")


def _labels(field: dict[str, Any]) -> list[str]:
    labels = [field.get("label", ""), field.get("name", "").replace("_", " ")]
    aliases = field.get("aliases", [])
    if isinstance(aliases, list):
        labels.extend(aliases[:30])
    return sorted({str(item).strip() for item in labels if isinstance(item, str) and 0 < len(item.strip()) <= 200}, key=len, reverse=True)


def _label_value(text: str, labels: list[str], separator_only: bool = False) -> str | None:
    """Match escaped literal labels at the start, never a user-supplied regex."""
    for label in labels:
        # Label punctuation/spacing may vary, but matching is never fuzzy.
        parts = re.split(r"[\s_]+", label.casefold())
        literal = r"[\s_]+".join(re.escape(part) for part in parts)
        separator = r"\s*[:=]\s*" if separator_only else r"(?:\s*[:=]\s*|\s+|$)"
        match = re.match(r"^\s*" + literal + separator + r"(.*)$", text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return None


def _valid_region(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    try:
        page = int(value.get("page", 1))
        x, y, w, h = (float(value[key]) for key in ("x", "y", "width", "height"))
    except (TypeError, ValueError, KeyError, OverflowError):
        return None
    if not all(math.isfinite(n) for n in (x, y, w, h)) or not (1 <= page <= MAX_PAGES and 0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 - x + 1e-9 and 0 < h <= 1 - y + 1e-9):
        return None
    return {"page": page, "x": x, "y": y, "width": w, "height": h}


def _in_region(word: dict[str, Any], region: dict[str, Any]) -> bool:
    center_x, center_y = word["x"] + word["width"] / 2, word["y"] + word["height"] / 2
    return region["x"] <= center_x <= region["x"] + region["width"] and region["y"] <= center_y <= region["y"] + region["height"]


def _frame_inset(image: Image.Image) -> int:
    if min(image.size) <= 6:
        return 0
    with image.convert("L") as gray:
        pixels = gray.load()
        horizontal = lambda y: sum(pixels[x, y] < 160 for x in range(gray.width)) >= 0.9 * gray.width
        vertical = lambda x: sum(pixels[x, y] < 160 for y in range(gray.height)) >= 0.9 * gray.height
        framed = (any(horizontal(y) for y in range(3))
                  and any(horizontal(y) for y in range(gray.height - 3, gray.height))
                  and any(vertical(x) for x in range(3))
                  and any(vertical(x) for x in range(gray.width - 3, gray.width)))
    return 3 if framed else 0


def _retry_empty_regions(schema: list, pages: list[dict[str, Any]], folder: Path, rendered_pixels=None) -> tuple[int, int, list[str]]:
    """Retry bounded empty or invalid typed boxes without replacing source lines."""
    attempts, recovered = 0, 0
    render_pixels = rendered_pixels if rendered_pixels is not None else sum(page["width"] * page["height"] for page in pages)
    issues = []
    for field in schema:
        if attempts >= MAX_REGION_RETRIES:
            break
        if not isinstance(field, dict):
            continue
        region = _valid_region(field.get("region"))
        if not region:
            continue
        page = next((item for item in pages if item["page"] == region["page"]), None)
        if not page or page["method"] not in {"tesseract", "apple-vision"} or not page["lines"]:
            continue
        single_line = bool(_choice_pairs(field)) or field.get("type") in {"number", "integer", "date"}
        selected = [" ".join(word["text"] for word in line["words"] if _in_region(word, region)) for line in page["lines"]]
        raw = "\n".join(text for text in selected if text).strip()
        if raw:
            stripped = _label_value(raw, _labels(field))
            if not single_line or not _validate_value(stripped if stripped is not None else raw, field)[1]:
                continue
        attempts += 1
        path = folder / f"region-ocr-{attempts}.png"
        try:
            with Image.open(page["path"]) as image:
                x0, y0 = math.floor(region["x"] * image.width), math.floor(region["y"] * image.height)
                x1, y1 = math.ceil((region["x"] + region["width"]) * image.width), math.ceil((region["y"] + region["height"]) * image.height)
                crop = image.crop((x0, y0, x1, y1)).convert("RGB")
            inset = _frame_inset(crop) if single_line else 0
            if inset:
                interior = crop.crop((inset, inset, crop.width - inset, crop.height - inset))
                crop.close()
                crop = interior
                x0, y0 = x0 + inset, y0 + inset
            scale = min(2.0, math.sqrt(2_000_000 / max(1, crop.width * crop.height)))
            resized_width, resized_height = max(1, round(crop.width * scale)), max(1, round(crop.height * scale))
            sx, sy = resized_width / crop.width, resized_height / crop.height
            enlarged = crop.resize((resized_width, resized_height), Image.Resampling.LANCZOS)
            crop.close()
            border = 20
            padded = ImageOps.expand(enlarged, border=border, fill="white")
            enlarged.close()
            crop_width, crop_height = padded.size
            render_pixels += crop_width * crop_height
            if render_pixels > MAX_RENDER_PIXELS:
                padded.close()
                raise DocumentError("Document rendering exceeds the aggregate 120-megapixel limit.")
            padded.save(path, "PNG")
            os.chmod(path, 0o600)
            padded.close()
            _check_asset_bytes(folder)
            layout = _OCRLayout.SINGLE_LINE if single_line else _OCRLayout.BLOCK
            lines, method, issue = _ocr(path, crop_width, crop_height, layout=layout)
            if issue:
                issues.append(f"Field region {field.get('name', '')}: {issue}")
            new_lines = []
            for line in lines:
                words = []
                for word in line["words"]:
                    box = _region(
                        (x0 + (word["x"] * crop_width - border) / sx) / page["width"],
                        (y0 + (word["y"] * crop_height - border) / sy) / page["height"],
                        word["width"] * crop_width / sx / page["width"],
                        word["height"] * crop_height / sy / page["height"],
                    )
                    mapped_word = {"text": word["text"], **box}
                    if _in_region(mapped_word, region):
                        words.append(mapped_word)
                if words:
                    new_lines.append(_line(words))
            if new_lines:
                pages.append({**page, "lines": new_lines, "method": method})
                recovered += 1
        except (OSError, ValueError):
            issues.append(f"Field region {field.get('name', '')}: The local OCR region retry could not be rendered.")
        finally:
            path.unlink(missing_ok=True)
    return attempts, recovered, issues


def _choice_pairs(field: dict[str, Any]) -> list[tuple[str, str]]:
    choices = field.get("choices", [])
    if isinstance(choices, dict):
        return [(str(code), str(label)) for code, label in choices.items()]
    result = []
    if isinstance(choices, list):
        for item in choices[:500]:
            if isinstance(item, dict):
                code = item.get("value", item.get("code", ""))
                label = item.get("label", code)
                result.append((str(code), str(label)))
            elif isinstance(item, str):
                result.append((item, item))
    return result


def _adjacent_value(label_line: dict[str, Any], page: dict[str, Any], all_labels: list[list[str]]) -> dict[str, Any] | None:
    """Pair an exact, empty label with the nearest distinct text on its row."""
    label_right = label_line["x"] + label_line["width"]
    label_center = label_line["y"] + label_line["height"] / 2
    neighbors = []
    for other in page["lines"]:
        gap = other["x"] - label_right
        if other is label_line or gap < -0.002 or gap > 0.6:
            continue
        center = other["y"] + other["height"] / 2
        if abs(center - label_center) > max(label_line["height"], other["height"]) * 0.6:
            continue
        # A different configured field label is never consumed as a value.
        if any(_label_value(other["text"], labels) is not None for labels in all_labels):
            continue
        neighbors.append(other)
    return min(neighbors, key=lambda line: line["x"]) if neighbors else None


def _validate_value(raw: str, field: dict[str, Any]) -> tuple[str, str | None]:
    value = raw.strip()
    if len(value) > 4000:
        return "", "The extracted value exceeds 4,000 characters and needs manual review."
    if not value:
        return "", None
    kind = str(field.get("type", "text")).casefold()
    choices = _choice_pairs(field)
    if choices:
        matches = {code for code, label in choices if value.casefold() in {code.casefold(), label.casefold()}}
        if len(matches) == 1:
            return matches.pop(), None
        return "", "The extracted choice does not uniquely match a configured code or label."
    if kind in {"number", "integer", "float", "decimal", "numeric"}:
        grammar = r"-?[0-9]+" if kind == "integer" else r"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
        if not re.fullmatch(grammar, value):
            return "", "The extracted value is not a valid number."
        try:
            number = Decimal(value)
        except InvalidOperation:
            return "", "The extracted value is not valid for this numeric field."
        if not number.is_finite():
            return "", "The extracted value is not valid for this numeric field."
        for limit, comparator in (("min", lambda x, y: x < y), ("max", lambda x, y: x > y)):
            try:
                bound = Decimal(str(field[limit]))
            except (KeyError, TypeError, ValueError, InvalidOperation):
                continue
            if bound.is_finite() and comparator(number, bound):
                return "", f"The extracted value is outside the configured {limit} limit."
    elif kind in {"date", "date_ymd"}:
        from datetime import date
        try:
            if field.get("sourceDateFormat") == "mdy" and re.fullmatch(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}", value):
                month, day, year = map(int, value.split("/"))
                value = date(year, month, day).isoformat()
            elif not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                raise ValueError("Non-ISO date")
            date.fromisoformat(value)
        except ValueError:
            return "", "Dates must use YYYY-MM-DD; the source value needs manual review."
    elif kind in {"yesno", "boolean", "bool"}:
        boolean_values = {"yes": "1", "true": "1", "1": "1", "no": "0", "false": "0", "0": "0"}
        if value.casefold() not in boolean_values:
            return "", "The extracted value does not exactly match Yes/No or 1/0."
        return boolean_values[value.casefold()], None
    return value, None


def _map_fields(schema: list[dict[str, Any]], pages: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, Any], list[str]]:
    values: dict[str, str] = {}
    evidence: dict[str, Any] = {}
    issues: list[str] = []
    all_labels = [_labels(field) for field in schema if isinstance(field, dict)]
    for field in schema:
        if not isinstance(field, dict):
            continue
        name = str(field.get("name", ""))
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,99}", name):
            continue
        values[name] = ""
        if field.get("pattern"):
            issues.append(f"{name}: Custom regular expressions are not executed; use a label or page region.")
        requested_region = field.get("region")
        region = _valid_region(requested_region)
        if requested_region and region is None:
            issues.append(f"{name}: The configured region is invalid; mapping was skipped.")
            continue
        candidates: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        explicit_candidates: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for page in pages:
            if region and page["page"] != region["page"]:
                continue
            if region:
                selected = []
                selected_text = []
                for line in page["lines"]:
                    words = [word for word in line["words"] if _in_region(word, region)]
                    if words:
                        selected.extend(words)
                        selected_text.append(" ".join(word["text"] for word in words))
                if selected:
                    joined = "\n".join(selected_text).strip()
                    # A region can contain only a value, or an entire labeled line.
                    stripped = _label_value(joined, _labels(field))
                    candidates.append((stripped if stripped is not None else joined, page, _union(selected)))
            else:
                for line in page["lines"]:
                    candidate = _label_value(line["text"], _labels(field))
                    explicit = _label_value(line["text"], _labels(field), separator_only=True)
                    if candidate is not None and candidate:
                        entry = (candidate, page, {key: line[key] for key in ("x", "y", "width", "height")})
                        candidates.append(entry)
                        if explicit is not None:
                            explicit_candidates.append(entry)
                    elif candidate == "":
                        neighbor = _adjacent_value(line, page, all_labels)
                        if neighbor:
                            entry = (neighbor["text"], page, _union(line["words"] + neighbor["words"]))
                            candidates.append(entry)
                            if explicit is not None:
                                explicit_candidates.append(entry)
        if explicit_candidates:
            # Prefer explicit separators within a source, but do not discard a
            # disagreement merely because another extraction lost punctuation.
            explicit_methods = {candidate[1]["method"] for candidate in explicit_candidates}
            explicit_ids = {id(candidate) for candidate in explicit_candidates}
            candidates = [candidate for candidate in candidates if id(candidate) in explicit_ids or candidate[1]["method"] not in explicit_methods]
        if not candidates:
            if field.get("required"):
                issues.append(f"{name}: Required field was not found; enter or verify it manually.")
            continue
        if region and (_choice_pairs(field) or field.get("type") in {"number", "integer", "date"}):
            valid_candidates = [candidate for candidate in candidates if not _validate_value(candidate[0], field)[1]]
            if valid_candidates:
                candidates = valid_candidates
        unique = {candidate[0].strip() for candidate in candidates}
        if len(unique) > 1:
            methods = ", ".join(sorted({candidate[1]["method"] for candidate in candidates}))
            issues.append(f"{name}: Multiple different source values were found ({methods}); no value was selected.")
            continue
        raw, page, box = candidates[0]
        value, problem = _validate_value(raw, field)
        evidence[name] = {"text": raw, "page": page["page"], "region": box, "method": page["method"], "mapping": "region" if region else "label"}
        if problem:
            issues.append(f"{name}: {problem}")
        else:
            values[name] = value
    return values, evidence, issues


def _extract_fields(schema, pages, data):
    if is_patient_profile(schema):
        return PROFILES[profile_id(schema)].extract(pages)
    values, evidence, issues = (extract_neurology(pages, hashlib.sha256(data).hexdigest())
                                if is_profile(schema) else _map_fields(schema, pages))
    return {"values": values, "evidence": evidence, "issues": issues}


def process_document(data: bytes, filename: str, schema: list, asset_dir: Path, record_id: str) -> dict[str, Any]:
    """Render and extract an upload into a new local asset directory.

    ``asset_dir`` is the root containing per-record folders. A record directory
    must not already exist, preventing accidental overwrite of prior evidence.
    The caller owns cleanup if processing raises ``DocumentError``.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", record_id):
        raise DocumentError("Invalid local record identifier.")
    if not isinstance(schema, list) or len(schema) > MAX_FIELDS:
        raise DocumentError(f"The form schema must contain at most {MAX_FIELDS} fields.")
    if len(json.dumps(schema, ensure_ascii=True).encode()) > MAX_SCHEMA_BYTES:
        raise DocumentError("The form schema must be at most 1 MiB.")
    kind = _identify(data, filename)
    root = Path(asset_dir)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = root / record_id
    folder.mkdir(mode=0o700, exist_ok=False)
    issues: list[str] = []
    pipeline = [{"stage": "Validate upload", "status": "complete", "detail": "File signature, size, and supported document type checked locally."}]
    if kind == "text":
        text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        lines = []
        source_lines = text.splitlines() or [""]
        for index, value in enumerate(source_lines):
            words = []
            for match in re.finditer(r"\S+", value):
                words.append({"text": match.group(), **_region(match.start() / max(len(value), 1), index / len(source_lines), len(match.group()) / max(len(value), 1), 1 / len(source_lines))})
            if words:
                lines.append(_line(words, value))
        pages = [{"page": 1, "lines": lines, "method": "plain-text", "width": 0, "height": 0}]
        pipeline.append({"stage": "Read document", "status": "complete", "detail": "UTF-8 text read locally; no document preview is generated."})
    else:
        pdf_options = {"capture_geometry": is_patient_profile(schema)}
        if is_clinic_profile(schema) or is_auto_profile(schema):
            pdf_options["capture_clinic"] = True
        pages = (_make_pdf_pages(data, folder, **pdf_options)
                 if kind == "pdf" else _make_image_pages(data, folder))
        regions = [region for field in schema if isinstance(field, dict)
                   if (region := _valid_region(field.get("region")))]
        multicolumn_pages = set()
        for index, region in enumerate(regions):
            for other in regions[index + 1:]:
                if region["page"] != other["page"]:
                    continue
                side_by_side = (region["x"] + region["width"] <= other["x"]
                                or other["x"] + other["width"] <= region["x"])
                same_row = max(region["y"], other["y"]) < min(region["y"] + region["height"], other["y"] + other["height"])
                if side_by_side and same_row:
                    multicolumn_pages.add(region["page"])
        pipeline.append({"stage": "Render pages", "status": "complete", "detail": f"Rendered {len(pages)} page(s) into bounded local PNG previews."})
        def read_scan(page):
            if pdf_options.get("capture_clinic"):
                page["deskew"] = _deskew(page["path"])
                page["flatten"] = _flatten(page["path"])
            layout = _OCRLayout.SPARSE if page["page"] in multicolumn_pages else _OCRLayout.BLOCK
            lines, method, issue = _ocr(page["path"], page["width"], page["height"], layout=layout)
            page["lines"], page["method"] = lines, method
            if not issue and lines and pdf_options.get("capture_clinic"):
                # Scans carry ticks and pen circles only as pixels; recover them as the
                # same controls/selections a text PDF provides.
                page.update(raster_marks.analyze(page["path"], lines, _crop_reader(page["path"], folder)))
            return issue
        scans = [page for page in pages if page["method"] is None]
        if scans:
            # The readers are separate programs, so pages can be read side by side.
            with ThreadPoolExecutor(min(READ_WORKERS, len(scans))) as pool:
                for page, issue in zip(scans, pool.map(read_scan, scans)):
                    if issue:
                        issues.append(f"Page {page['page']}: {issue}")
            if kind == "pdf" and pdf_options.get("capture_clinic"):
                for page in scans:
                    page["answerRegions"], page["boxRegions"] = {}, {}
                    page["ringRegions"], page["tickTables"] = [], []
                _extract_fields(schema, pages, data)   # finds where each answer is written
                _read_up_close(data, scans, folder, {f["name"]: f.get("type", "") for f in schema})
                for page in scans:
                    del page["answerRegions"], page["boxRegions"], page["ringRegions"], page["tickTables"]
        # Native text can cover only a heading while answers remain in a raster.
        # Keep OCR as a distinct mapping layer: concatenating both layers would
        # duplicate region answers and lose the method behind each suggestion.
        mapping_pages = list(pages)
        initial = _extract_fields(schema, pages, data)
        initial_values = initial["values"]
        unresolved = any(not initial_values.get(name) for name in applicable_fields(schema, initial_values, initial))
        fallback_pages = [page for page in pages if page["method"] == "pdf-text" and page.get("hasRaster")] if unresolved else []
        for page in fallback_pages:
            layout = _OCRLayout.SPARSE if page["page"] in multicolumn_pages else _OCRLayout.BLOCK
            lines, method, issue = _ocr(page["path"], page["width"], page["height"], layout=layout)
            mapping_pages.append({**page, "lines": lines, "method": method})
            if issue:
                issues.append(f"Page {page['page']} mixed-content OCR fallback: {issue}")
        if fallback_pages:
            pipeline.append({"stage": "Read mixed-content pages", "status": "complete" if any(page["lines"] for page in mapping_pages[len(pages):]) else "needs-review", "detail": f"Retried {len(fallback_pages)} native-text page(s) with local OCR because schema fields remained unresolved; native and OCR candidates are compared independently."})
        methods = sorted({page["method"] for page in mapping_pages})
        pipeline.append({"stage": "Extract text", "status": "complete" if any(p["lines"] for p in mapping_pages) else "needs-review", "detail": "Local extraction method(s): " + ", ".join(methods) + "."})
        retry_pages = [page for page in mapping_pages if page["method"] in {"tesseract", "apple-vision"}]
        original_retry_page_count = len(retry_pages)
        attempts, recovered, retry_issues = _retry_empty_regions(schema, retry_pages, folder,
                                                              sum(page["width"] * page["height"] for page in pages))
        mapping_pages.extend(retry_pages[original_retry_page_count:])
        issues.extend(retry_issues)
        if attempts:
            pipeline.append({"stage": "Retry field regions", "status": "complete" if recovered else "needs-review", "detail": f"Retried {attempts} empty or invalid configured region(s) with local OCR; recovered text in {recovered}."})
    if kind == "text":
        mapping_pages = pages
    source_pages = []
    for page in pages:
        native_text = {line["text"].strip() for line in page["lines"]}
        lines = [line["text"] for line in page["lines"]]
        for layer in mapping_pages[len(pages):]:
            if layer["page"] == page["page"]:
                lines.extend(line["text"] for line in layer["lines"] if line["text"].strip() not in native_text)
        source_pages.append("\n".join(lines))
    source_text = "\n\n".join(source_pages)
    if len(source_text) > MAX_TEXT:
        raise DocumentError("Extracted text exceeds the 500,000 character document limit.")
    extracted = _extract_fields(schema, mapping_pages, data)
    values, evidence, mapping_issues = extracted["values"], extracted["evidence"], extracted["issues"]
    values = {f["name"]: values.get(f["name"], "") for f in schema}
    if is_profile(schema):
        for field in schema:
            value, problem = _validate_value(values[field["name"]], field)
            values[field["name"]] = value
            if problem:
                mapping_issues.append(f"{field['name']}: {problem}")
    issues.extend(mapping_issues)
    populated = sum(bool(value) for value in values.values())
    active_count = len(applicable_fields(schema, values, extracted))
    pipeline.append({"stage": "Match form fields", "status": "complete" if populated else "needs-review", "detail": f"Suggested {populated} of {active_count} applicable fields using literal labels and source geometry. Human review is required."})
    previews = [{"page": page["page"], "url": f"/api/assets/{record_id}/page-{page['page']}.png", "width": page["width"], "height": page["height"]} for page in pages if page.get("path")]
    result = {"sourceText": source_text, "values": values, "pages": previews, "previewUrl": previews[0]["url"] if previews else None, "evidence": evidence, "pipeline": pipeline, "issues": issues}
    if is_patient_profile(schema):
        result["applicableFields"] = sorted(applicable_fields(schema, values, extracted))
        result["sourceContext"] = extracted["sourceContext"]
        result["profileBlockingIssues"] = list(extracted["sourceContext"]["blockingIssues"])
        if is_auto_profile(schema):
            result["pacePages"] = [{key: value for key, value in page.items() if key not in {"path", "image"}} for page in mapping_pages]
    elif is_profile(schema):
        result["applicableFields"] = sorted(applicable_fields(schema, values))
        result["sourceInstrumentFamily"] = values.get("instrument_family", "")
        result["profileBlockingIssues"] = [issue for issue in mapping_issues if issue.startswith(("patient_name: Repeated", "patient_dob: Repeated", "patient_mrn: Repeated", "patient_dob: Invalid"))]
    return result
