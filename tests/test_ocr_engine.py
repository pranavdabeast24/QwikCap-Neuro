"""Local OCR engine choice and Apple Vision row reconstruction."""
from pathlib import Path
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pipeline


def block(text, x, y, width=.08, height=.01):
    words, cursor = [], x
    for word in text.split():
        size = width * len(word) / max(1, len(text.replace(" ", "")))
        words.append({"text": word, "x": cursor, "y": y, "width": size, "height": height})
        cursor += size + .005
    return pipeline._line(words, text)


class EngineChoiceTests(unittest.TestCase):
    def choose(self, platform, tesseract, vision, env=None):
        with patch.object(pipeline.sys, "platform", platform), patch.object(pipeline, "_tesseract_path", return_value=tesseract), \
                patch.object(pipeline, "_vision_available", return_value=vision), patch.dict(os.environ, env or {}, clear=False):
            for key in ("FORMBRIDGE_TESSERACT", "FORMBRIDGE_OCR_ENGINE"):
                if key not in (env or {}):
                    os.environ.pop(key, None)
            return pipeline._ocr_engine()

    def test_macos_prefers_apple_vision_over_installed_tesseract(self):
        self.assertEqual(self.choose("darwin", "/opt/homebrew/bin/tesseract", True), ("apple-vision", None))

    def test_tesseract_can_be_requested_explicitly(self):
        self.assertEqual(self.choose("darwin", "/opt/t/tesseract", True, {"FORMBRIDGE_OCR_ENGINE": "tesseract"}), ("tesseract", "/opt/t/tesseract"))
        self.assertEqual(self.choose("darwin", "/opt/t/tesseract", True, {"FORMBRIDGE_TESSERACT": "/opt/t/tesseract"})[0], "tesseract")

    def test_fallbacks(self):
        self.assertEqual(self.choose("darwin", "/opt/t/tesseract", False), ("tesseract", "/opt/t/tesseract"))
        self.assertEqual(self.choose("win32", "C:/t/tesseract.exe", False), ("tesseract", "C:/t/tesseract.exe"))
        self.assertEqual(self.choose("darwin", None, False), ("unavailable", None))


class RowMergeTests(unittest.TestCase):
    def test_label_and_value_blocks_on_one_row_become_one_line(self):
        lines = pipeline._merge_rows([block("02521199", .16, .30), block("MRN", .06, .301, .04)])
        self.assertEqual([line["text"] for line in lines], ["MRN 02521199"])
        self.assertAlmostEqual(lines[0]["x"], .06)

    def test_rows_join_left_to_right_and_keep_printed_row_order(self):
        # "First name" sits a pixel higher than "Last name" on the same printed row.
        lines = pipeline._merge_rows([block("First name Kwame", .5, .159, .15), block("Last name Romero", .06, .16, .15),
                                      block("Date of birth", .06, .18, .12)])
        self.assertEqual([line["text"] for line in lines], ["Last name Romero First name Kwame", "Date of birth"])

    def test_vision_cyrillic_lookalikes_become_latin(self):
        self.assertEqual("попе".translate(pipeline._CONFUSABLES), "none")

if __name__ == "__main__":
    unittest.main()
