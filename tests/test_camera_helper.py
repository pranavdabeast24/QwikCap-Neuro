"""The Windows camera helper (camera_helper.py), with a stand-in camera so no device is needed.

The helper runs as a real child process and is driven through camera_capture.CameraHelper,
exactly as the app drives it on Windows. All pages are drawn test pages.
"""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import camera_capture as cc
import camera_helper as ch
from camera_fixtures import form_page, simulate_photo

USB_DOC = r"\\?\usb#vid_1778&pid_0219&mi_00#7&2b1f0e3a&0&0000#{e5323777-f976-4f5b-9b55-b94699c46e44}\global"
USB_LAPTOP = r"\\?\usb#vid_04f2&pid_b6be&mi_00#6&1a2b3c4d&0&0000#{e5323777-f976-4f5b-9b55-b94699c46e44}\global"
VIRTUAL = r"\\?\swd#vcamdevapi#{a3f0a7c1-2b8e-4d3f-9c11-0f1e2d3c4b5a}#{e5323777-f976-4f5b-9b55-b94699c46e44}\global"
CAMERAS = [
    ch.CameraInfo(0, "Integrated Camera", USB_LAPTOP),
    ch.CameraInfo(1, "IPEVO V4K", USB_DOC),
    ch.CameraInfo(2, "Phone Link Camera", VIRTUAL),
]

FAKE_MAIN = textwrap.dedent(r'''
    import sys, time
    sys.path[:0] = [sys.argv[1], sys.argv[1] + "/tests"]
    import camera_helper as ch
    from camera_fixtures import form_page, simulate_photo
    MODE = sys.argv[2]
    USB = r"\\?\usb#vid_1778&pid_0219&mi_00#7&2b1f0e3a&0&0000#{e5323777-f976-4f5b-9b55-b94699c46e44}\global"
    NET = r"\\?\swd#vcamdevapi#{a3f0a7c1-2b8e-4d3f-9c11-0f1e2d3c4b5a}#{e5323777-f976-4f5b-9b55-b94699c46e44}\global"
    PHOTO = simulate_photo(form_page(850, 1100), size=(1600, 1200))

    class Source:
        size = PHOTO.size
        def __init__(self, index):
            if MODE == "busy-camera":
                raise OSError("in use")
            self.reads = 0
        def grab(self):
            time.sleep(.02)
            self.reads += 1
            return not (MODE == "unplug" and self.reads > 15)
        def retrieve(self):
            return PHOTO.copy()
        def release(self):
            pass

    sys.exit(ch.main(list_cameras=lambda: [ch.CameraInfo(0, "IPEVO V4K", USB), ch.CameraInfo(1, "Network Camera", NET)],
                     open_source=Source))
''')


class Lines(io.RawIOBase):
    """Collects what the helper writes, one JSON event per line."""

    def __init__(self):
        self.events = []
        self.lock = threading.Lock()
        self.buffer = b""

    def writable(self):
        return True

    def write(self, data):
        with self.lock:
            self.buffer += bytes(data)
            while b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                self.events.append(json.loads(line))
        return len(data)

    def wait(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                found = [event for event in self.events if predicate(event)]
            if found:
                return found[-1]
            time.sleep(.01)
        raise AssertionError("event did not arrive")


class FakeSource:
    def __init__(self, photo, *, fail_after=None):
        self.size = photo.size
        self.photo = photo
        self.reads = 0
        self.fail_after = fail_after
        self.released = False

    def grab(self):
        time.sleep(.01)
        self.reads += 1
        return self.fail_after is None or self.reads <= self.fail_after

    def retrieve(self):
        return self.photo.copy()

    def release(self):
        self.released = True


class DeviceListTests(unittest.TestCase):
    def test_only_usb_cameras_are_wired_and_ids_hide_the_device_path(self):
        described = [ch.describe(info) for info in CAMERAS]
        self.assertEqual([d["wired"] for d in described], [True, True, False])
        self.assertEqual([d["kind"] for d in described], ["builtin", "external", "external"])
        for entry in described:
            self.assertTrue(entry["id"].startswith("win-"))
            self.assertNotIn("usb", entry["id"])
        self.assertEqual(ch.describe(CAMERAS[1])["id"], ch.describe(ch.CameraInfo(5, "Renamed", USB_DOC))["id"])

    def test_document_camera_is_preferred_over_other_usb_cameras(self):
        devices = [cc.CameraDevice(d["id"], d["name"], d["kind"], d["wired"]) for d in map(ch.describe, CAMERAS)]
        devices.insert(0, cc.CameraDevice("x", "Logitech BRIO", "external", True))
        self.assertEqual(cc.preferred_device([d for d in devices if d.wired]).name, "IPEVO V4K")

    @unittest.skipUnless(sys.platform == "win32", "Media Foundation is Windows-only.")
    def test_media_foundation_listing_runs(self):
        cameras = ch.media_foundation_cameras()   # CI runners have no camera: an empty list, never a crash
        self.assertIsInstance(cameras, list)
        for info in cameras:
            self.assertIsInstance(info.name, str)

    def test_media_foundation_listing_is_empty_off_windows(self):
        if sys.platform != "win32":
            self.assertEqual(ch.media_foundation_cameras(), [])


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.photo = simulate_photo(form_page(850, 1100), size=(1600, 1200))
        self.folder = Path(tempfile.mkdtemp(prefix="qwikcap-camera-"))
        self.out = Lines()
        self.opened = []
        self.sources = []

        def open_source(index):
            self.opened.append(index)
            source = FakeSource(self.photo, fail_after=self.fail_after)
            self.sources.append(source)
            return source
        self.fail_after = None
        self.helper = ch.Helper(self.out, lambda: CAMERAS, open_source)

    def tearDown(self):
        self.helper.stop()
        for path in self.folder.iterdir():
            path.unlink()
        self.folder.rmdir()

    def send(self, **command):
        return self.helper.handle(json.dumps(command).encode())

    def doc_id(self):
        return ch.describe(CAMERAS[1])["id"]

    def test_a_camera_that_is_not_wired_is_never_opened(self):
        self.send(cmd="start", device=ch.describe(CAMERAS[2])["id"])
        error = self.out.wait(lambda e: e["event"] == "error")
        self.assertEqual(error["message"], ch.NOT_WIRED)
        self.assertEqual(self.opened, [])

    def test_unknown_camera_and_bad_commands_are_refused(self):
        self.send(cmd="start", device="win-unknown")
        self.assertEqual(self.out.wait(lambda e: e["event"] == "error")["code"], "device")
        self.helper.handle(b"not json")
        self.helper.handle(b'{"cmd": "dance"}')
        self.assertEqual(sum(e["event"] == "error" for e in self.out.events), 3)

    def test_starts_streams_previews_with_page_outline_and_saves_a_frame(self):
        self.send(cmd="start", device=self.doc_id(), previewWidth=640)
        started = self.out.wait(lambda e: e["event"] == "started")
        self.assertEqual((started["videoWidth"], started["videoHeight"]), (1600, 1200))
        self.assertEqual(self.opened, [1])
        frame = self.out.wait(lambda e: e["event"] == "frame")
        self.assertEqual(frame["width"], 640)
        self.assertIsNotNone(frame["quad"])
        self.assertEqual(len(frame["quad"]), 4)
        path = self.folder / "frame-1.jpg"
        self.send(cmd="grab", path=str(path))
        grabbed = self.out.wait(lambda e: e["event"] == "grabbed")
        self.assertEqual(grabbed["path"], str(path))
        self.assertEqual((grabbed["width"], grabbed["height"]), (1600, 1200))
        self.assertIsNotNone(grabbed["quad"])
        with Image.open(path) as saved:
            self.assertEqual(saved.format, "JPEG")
            self.assertEqual(saved.size, (1600, 1200))
            self.assertFalse(saved.getexif())         # no EXIF or other metadata
        self.assertNotIn(b"Exif", path.read_bytes()[:4096])

    def test_photos_only_go_into_the_private_camera_folder(self):
        self.send(cmd="start", device=self.doc_id())
        self.out.wait(lambda e: e["event"] == "started")
        elsewhere = Path(tempfile.gettempdir()) / "qwikcap-not-private.jpg"
        for path in ("relative.jpg", str(self.folder / "photo.png"), str(elsewhere)):
            self.send(cmd="capture", path=path)
        self.assertEqual(sum(e["event"] == "error" and e["code"] == "command" for e in self.out.events), 3)
        self.assertFalse(elsewhere.exists())

    def test_a_second_photo_waits_and_stop_ends_the_first(self):
        self.send(cmd="capture", path=str(self.folder / "early.jpg"))
        self.assertIn("Start the camera", self.out.wait(lambda e: e["event"] == "error")["message"])
        self.send(cmd="start", device=self.doc_id())
        self.out.wait(lambda e: e["event"] == "started")
        with patch.object(self.sources[0], "grab", lambda: (time.sleep(.05), False)[1]):
            self.send(cmd="capture", path=str(self.folder / "one.jpg"))
            self.send(cmd="capture", path=str(self.folder / "two.jpg"))
            self.assertEqual(self.out.wait(lambda e: e["event"] == "error" and e["code"] == "busy")["code"], "busy")
            self.send(cmd="stop")
        self.out.wait(lambda e: e["event"] == "stopped")
        self.assertTrue(any(e.get("message") == ch.STOPPED_EARLY for e in self.out.events))
        self.assertTrue(self.sources[0].released)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_an_unplugged_camera_is_reported_and_released(self):
        self.fail_after = 10
        self.send(cmd="start", device=self.doc_id())
        # The helper gives up after 40 failed reads with a pause after each: about 2 seconds, but several
        # times that on a busy build computer whose pauses run long.
        started = time.monotonic()
        try:
            lost = self.out.wait(lambda e: e["event"] == "error" and e["code"] == "camera", timeout=30)
        except AssertionError:
            self.fail(f"The lost camera was not reported: {self.sources[0].reads} reads "
                      f"in {time.monotonic() - started:.1f} s")
        self.assertIn("USB cable", lost["message"])
        self.assertTrue(self.sources[0].released)

    def test_a_camera_in_use_reports_how_to_free_it(self):
        def busy(_index):
            raise OSError("in use")
        helper = ch.Helper(self.out, lambda: CAMERAS, busy)
        helper.handle(json.dumps({"cmd": "start", "device": self.doc_id()}).encode())
        self.assertEqual(self.out.wait(lambda e: e["event"] == "error")["message"], ch.START_ERROR)


class ThroughTheAppTests(unittest.TestCase):
    """The helper as a child process, driven by camera_capture.CameraHelper like on Windows."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.script = Path(self.folder.name) / "helper_main.py"
        self.script.write_text(FAKE_MAIN)

    def tearDown(self):
        self.folder.cleanup()

    def helper(self, mode="ok"):
        return cc.CameraHelper([sys.executable, str(self.script), str(ROOT), mode])

    def test_lists_starts_and_captures_a_page(self):
        with self.helper() as helper:
            devices = helper.list_devices()
            self.assertEqual([(d.name, d.wired) for d in devices], [("IPEVO V4K", True), ("Network Camera", False)])
            info = helper.start(devices[0])
            self.assertEqual((info["photoWidth"], info["photoHeight"]), (1600, 1200))
            deadline = time.monotonic() + 10
            while helper.latest_frame() is None and time.monotonic() < deadline:
                time.sleep(.02)
            frame = helper.latest_frame()
            self.assertIsNotNone(frame)
            self.assertIsNotNone(frame.quad)
            photo = helper.capture()
            self.assertEqual(photo.path.parent, helper.folder)
            self.assertEqual((photo.width, photo.height), (1600, 1200))
            self.assertIsNotNone(photo.quad)
            grabbed = helper.grab()
            self.assertNotEqual(grabbed.path, photo.path)
            with self.assertRaisesRegex(cc.CameraError, "wired cameras only"):
                helper.start(devices[1])
            folder = helper.folder
        self.assertFalse(folder.exists())

    def test_a_busy_camera_explains_itself(self):
        with self.helper("busy-camera") as helper:
            with self.assertRaisesRegex(cc.CameraError, "Let desktop apps access your camera"):
                helper.start(helper.list_devices()[0])

    def test_an_unplugged_camera_shows_a_notice(self):
        with self.helper("unplug") as helper:
            helper.start(helper.list_devices()[0])
            deadline = time.monotonic() + 10
            while helper.notice() is None and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertIn("USB cable", helper.notice() or "")
            with self.assertRaisesRegex(cc.CameraError, "Start the camera"):
                helper.grab()


class HelperCommandTests(unittest.TestCase):
    def test_windows_uses_the_bundled_helper(self):
        with tempfile.TemporaryDirectory() as folder:
            bundled = Path(folder) / cc.WINDOWS_HELPER
            bundled.parent.mkdir()
            bundled.write_bytes(b"MZ")
            with patch.object(cc.sys, "platform", "win32"), patch.object(cc, "ROOT", Path(folder)):
                self.assertEqual(cc.helper_command(Path(folder)), [str(bundled)])

    def test_windows_source_checkout_runs_the_script_when_opencv_is_installed(self):
        with patch.object(cc.sys, "platform", "win32"), \
                patch.object(cc.import_util, "find_spec", lambda name: object()):
            self.assertEqual(cc.helper_command(ROOT), [sys.executable, str(ROOT / "camera_helper.py")])
        with patch.object(cc.sys, "platform", "win32"), \
                patch.object(cc.import_util, "find_spec", lambda name: None):
            self.assertIsNone(cc.helper_command(ROOT))


@unittest.skipUnless(__import__("importlib").util.find_spec("cv2"), "OpenCV is installed for the Windows camera helper.")
class OpenCVSourceTests(unittest.TestCase):
    def test_reads_a_recorded_document_camera_stream(self):
        import cv2
        import numpy
        photo = simulate_photo(form_page(850, 1100), size=(1280, 960))
        with tempfile.TemporaryDirectory() as folder:
            video = str(Path(folder) / "stream.avi")
            writer = cv2.VideoWriter(video, cv2.VideoWriter_fourcc(*"MJPG"), 15, photo.size)
            frame = cv2.cvtColor(numpy.asarray(photo), cv2.COLOR_RGB2BGR)
            for _ in range(40):
                writer.write(frame)
            writer.release()
            source = ch.OpenCVSource(video)
            try:
                self.assertEqual(source.size, (1280, 960))
                self.assertTrue(source.grab())
                image = source.retrieve()
                self.assertEqual(image.size, (1280, 960))
                self.assertEqual(image.mode, "RGB")
                self.assertIsNotNone(ch.Helper(Lines(), list, list)._quad(image))
            finally:
                source.release()


if __name__ == "__main__":
    unittest.main()
