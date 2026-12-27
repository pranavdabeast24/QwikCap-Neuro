"""Turning simulated camera photos into flat, scan-like pages."""
import io
from pathlib import Path
import sys
import tempfile
import unittest

from PIL import Image, ImageChops, ImageDraw, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import page_capture as pc
import pipeline
import source_bundle
from camera_fixtures import DEFAULT_QUAD, form_page, simulate_photo


def corner_error(found, expected):
    return max(max(abs(a[0] - b[0]), abs(a[1] - b[1])) for a, b in zip(found, expected))


def mean_difference(first, second, size=(340, 440)):
    return ImageStat.Stat(ImageChops.difference(first.convert("L").resize(size), second.convert("L").resize(size))).mean[0]


class GeometryTests(unittest.TestCase):
    def test_order_quad_starts_top_left_and_runs_clockwise(self):
        shuffled = [(.9, .9), (.1, .1), (.1, .9), (.9, .1)]
        self.assertEqual(pc.order_quad(shuffled), [(.1, .1), (.9, .1), (.9, .9), (.1, .9)])
        with self.assertRaises(ValueError):
            pc.order_quad([(.1, .1), (.1, .1), (.9, .9), (.1, .9)])
        with self.assertRaises(ValueError):
            pc.order_quad([(.1, .1), (.9, .9), (.1, .9)])

    def test_perspective_coefficients_map_page_corners_onto_the_outline(self):
        source = [(100, 80), (900, 120), (950, 1300), (60, 1250)]
        a, b, c, d, e, f, g, h = pc.perspective_coefficients((850, 1100), source)
        for (x, y), (u, v) in zip([(0, 0), (850, 0), (850, 1100), (0, 1100)], source):
            w = g * x + h * y + 1
            self.assertAlmostEqual((a * x + b * y + c) / w, u, places=6)
            self.assertAlmostEqual((d * x + e * y + f) / w, v, places=6)

    def test_page_size_snaps_to_letter_in_either_orientation(self):
        self.assertEqual(pc.page_size([(0, 0), (850, 0), (850, 1120), (0, 1100)]), (8.5, 11.0))
        self.assertEqual(pc.page_size([(0, 0), (1100, 0), (1100, 850), (0, 850)]), (11.0, 8.5))
        width, height = pc.page_size([(0, 0), (500, 0), (500, 1100), (0, 1100)])
        self.assertEqual(height, 11.0)
        self.assertAlmostEqual(width, 5.0, places=6)


class DetectionTests(unittest.TestCase):
    def test_finds_a_page_on_a_dark_desk_under_uneven_light(self):
        for light in ((.6, 1.0), (.3, 1.0)):
            with self.subTest(light=light):
                quad = pc.detect_page(simulate_photo(form_page(), light=light))
                self.assertIsNotNone(quad)
                self.assertLess(corner_error(quad, DEFAULT_QUAD), .012)

    def test_no_page_in_an_empty_or_uniform_view(self):
        self.assertIsNone(pc.detect_page(Image.new("RGB", (800, 600), (60, 60, 60))))
        self.assertIsNone(pc.detect_page(Image.effect_noise((800, 600), 30).convert("RGB")))


class PreparePageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = form_page()
        cls.photo = simulate_photo(cls.page)

    def test_straightens_a_photo_into_a_letter_page_that_matches_the_original(self):
        result = pc.prepare_page(self.photo)
        self.assertEqual(result.detected_by, "outline")
        self.assertEqual(result.size_inches, (8.5, 11.0))
        self.assertEqual(result.image.size, (round(8.5 * pc.CAPTURE_DPI), 11 * pc.CAPTURE_DPI))
        self.assertEqual(result.image.mode, "L")
        self.assertLess(corner_error(result.quad, DEFAULT_QUAD), .012)
        self.assertGreater(result.effective_dpi, 200)
        self.assertLess(mean_difference(result.image, self.page), 15)
        self.assertEqual(result.issues, [])

    def test_uses_the_camera_outline_when_one_is_supplied(self):
        result = pc.prepare_page(self.photo, DEFAULT_QUAD)
        self.assertEqual(result.detected_by, "camera")
        self.assertEqual(result.quad, [tuple(p) for p in DEFAULT_QUAD])
        # A nonsense outline from the camera falls back to the page finder.
        fallback = pc.prepare_page(self.photo, [(0, 0), (.01, 0), (.01, .01), (0, .01)])
        self.assertEqual(fallback.detected_by, "outline")

    def test_rotation_turns_the_finished_page(self):
        result = pc.prepare_page(self.photo, DEFAULT_QUAD, rotate=90)
        self.assertEqual(result.image.size, (11 * pc.CAPTURE_DPI, round(8.5 * pc.CAPTURE_DPI)))
        self.assertEqual(result.size_inches, (11.0, 8.5))
        with self.assertRaises(ValueError):
            pc.prepare_page(self.photo, DEFAULT_QUAD, rotate=45)

    def test_no_page_raises_a_plain_language_error(self):
        with self.assertRaisesRegex(pc.PageNotFound, "dark surface"):
            pc.prepare_page(Image.new("RGB", (800, 600), (60, 60, 60)))

    def test_lighting_is_flattened_so_paper_reads_white_and_ink_stays_dark(self):
        result = pc.prepare_page(simulate_photo(self.page, light=(.45, 1.0)), DEFAULT_QUAD)
        def area(*box):   # places on the form are given at 200 dots per inch
            return result.image.crop(tuple(round(value * pc.CAPTURE_DPI / 200) for value in box))
        paper = area(1300, 1000, 1500, 1100)   # blank margin area
        self.assertGreater(ImageStat.Stat(paper).mean[0], 225)
        heading_box = area(118, 118, 1582, 124)  # the drawn title frame
        self.assertLess(ImageStat.Stat(heading_box).mean[0], 120)

    def test_flags_problems_a_person_can_fix_by_retaking(self):
        small = pc.prepare_page(simulate_photo(self.page, size=(1920, 1440)), DEFAULT_QUAD)
        self.assertTrue(any("closer" in issue for issue in small.issues))
        blurred = pc.prepare_page(simulate_photo(self.page, blur=6), DEFAULT_QUAD)
        self.assertTrue(any("blurred" in issue for issue in blurred.issues))
        cut_off = pc.prepare_page(self.photo, [(0, .08), (.73, .1), (.76, .93), (.22, .91)])
        self.assertTrue(any("outside the photo" in issue for issue in cut_off.issues))

    def test_glare_and_dim_light_are_reported(self):
        warped = Image.new("L", (850, 1100), 200)
        ImageDraw.Draw(warped).ellipse([200, 300, 650, 700], fill=255)
        flat, paper = pc.flatten_lighting(warped)
        _metrics, issues = pc.assess(warped, flat, paper, DEFAULT_QUAD, 220)
        self.assertTrue(any("glare" in issue for issue in issues))
        dim = Image.new("L", (850, 1100), 60)
        flat, paper = pc.flatten_lighting(dim)
        _metrics, issues = pc.assess(dim, flat, paper, DEFAULT_QUAD, 220)
        self.assertTrue(any("dim" in issue for issue in issues))


class PdfTests(unittest.TestCase):
    def test_pages_become_an_image_only_letter_pdf_the_importers_accept(self):
        pages = [pc.prepare_page(simulate_photo(form_page()), DEFAULT_QUAD).image for _ in range(2)]
        data = pc.pages_to_pdf(pages)
        document = source_bundle._read_pdf("camera-capture.pdf", data)
        self.assertEqual(len(document.reader.pages), 2)
        self.assertEqual([round(float(v)) for v in document.reader.pages[0].mediabox], [0, 0, 612, 792])
        with tempfile.TemporaryDirectory() as folder:
            rendered = pipeline._make_pdf_pages(data, Path(folder), capture_clinic=True)
        self.assertEqual(len(rendered), 2)
        # No text layer: the readers OCR these pages exactly like a scanned PDF.
        self.assertTrue(all(page["method"] is None and page["hasRaster"] for page in rendered))
        self.assertEqual((rendered[0]["width"], rendered[0]["height"]), (1224, 1584))

    def test_page_count_is_bounded(self):
        page = Image.new("L", (170, 220), 255)
        with self.assertRaises(ValueError):
            pc.pages_to_pdf([])
        with self.assertRaises(ValueError):
            pc.pages_to_pdf([page] * (pc.MAX_CAPTURE_PAGES + 1))
        self.assertTrue(pc.pages_to_pdf([page] * pc.MAX_CAPTURE_PAGES).startswith(b"%PDF-"))


if __name__ == "__main__":
    unittest.main()
