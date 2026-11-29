"""Optical mark reading on a drawn, image-only page."""
from pathlib import Path
import sys
import tempfile
import unittest

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import raster_marks

W, H = 1224, 1584


def word(text, x, y, w, h=18):
    return {"text": text, "x": x / W, "y": y / H, "width": w / W, "height": h / H}


def line(*words):
    return {"text": " ".join(w["text"] for w in words), "words": list(words),
            "x": words[0]["x"], "y": words[0]["y"], "width": .3, "height": words[0]["height"]}


class RasterMarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.path = Path(cls.folder.name) / "page.png"
        image = Image.new("RGB", (W, H), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle([100, 200, 117, 217], outline="black", width=2)            # empty box
        draw.rectangle([100, 240, 117, 257], outline="black", width=2)            # ticked box
        draw.line([(103, 249), (108, 254), (115, 243)], fill="black", width=2)
        draw.ellipse([400, 300, 450, 328], outline="black", width=3)              # pen circle around "No"
        draw.text((413, 306), "No", fill="black")
        draw.line([(200, 420), (600, 420)], fill="black", width=2)                # answer line after a label
        draw.rectangle([60, 80, 1160, 140], outline="black", width=2)             # table frame, not a box
        image.save(cls.path)
        cls.lines = [line(word("Empty", 125, 200, 60)), line(word("Ticked", 125, 240, 60)),
                     line(word("Yes", 340, 305, 30)),  # OCR dropped the circled "No"
                     line(word("If", 120, 400, 15), word("other:", 140, 400, 50), word("Loeys-Dietz", 220, 400, 110))]
        cls.result = raster_marks.analyze(cls.path, cls.lines, lambda *box: "No")

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_boxes_and_only_the_ticked_box_gets_a_mark(self):
        self.assertEqual(len(self.result["controls"]), 2)
        marks = [w for l in self.result["lines"] for w in l["words"] if w.get("font") == "ocr-mark"]
        self.assertEqual(len(marks), 1)
        self.assertAlmostEqual(marks[0]["y"] * H, 240, delta=3)

    def test_pen_circle_becomes_a_selection_and_recovers_the_dropped_word(self):
        self.assertEqual(len(self.result["selections"]), 1)
        row = next(l for l in self.result["lines"] if "Yes" in l["text"])
        self.assertEqual(row["text"], "Yes No")

    def test_words_on_an_answer_line_are_answers_but_labels_are_not(self):
        fonts = {w["text"]: w.get("font") for l in self.result["lines"] for w in l["words"]}
        self.assertEqual(fonts["Loeys-Dietz"], "ocr-handwriting")
        self.assertIsNone(fonts["If"])


if __name__ == "__main__":
    unittest.main()
