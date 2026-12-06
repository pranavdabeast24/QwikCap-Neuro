"""CameraSources multiplexer and wired-only enforcement, using fakes only."""
import builtins
import importlib
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from camera_capture import CameraDevice, CameraError, CapturedPhoto, PreviewFrame
import camera_sources


class FakeBackend:
    def __init__(self, devices=None, *, name="backend", close_error=None, capture_delay=0.0):
        self.name = name
        self.devices = list(devices or [])
        self.close_error = close_error
        self.capture_delay = capture_delay
        self.started = []
        self.stopped = 0
        self.closed = 0
        self.events = []
        self.frame = None
        self.notice_text = None
        self.grab_photo = CapturedPhoto(Path(f"/tmp/{name}-grab.jpg"), 1920, 1440, None)
        self.capture_photo = CapturedPhoto(Path(f"/tmp/{name}-capture.jpg"), 4032, 3024, None)
        self.in_capture = threading.Event()
        self.release_capture = threading.Event()

    def list_devices(self):
        return list(self.devices)

    def start(self, device, preview_width=960):
        self.started.append((device, preview_width))
        self.events.append(("start", self.name, device.id))
        return {"photoWidth": 4032, "photoHeight": 3024, "videoWidth": 1920, "videoHeight": 1440}

    def latest_frame(self):
        return self.frame

    def notice(self):
        return self.notice_text

    def grab(self):
        self.events.append(("grab", self.name))
        return self.grab_photo

    def capture(self):
        self.events.append(("capture", self.name))
        if self.capture_delay:
            self.in_capture.set()
            self.release_capture.wait(timeout=5)
        return self.capture_photo

    def stop(self):
        self.stopped += 1
        self.events.append(("stop", self.name))

    def close(self):
        self.closed += 1
        if self.close_error is not None:
            raise self.close_error


class CameraSourcesTests(unittest.TestCase):
    def setUp(self):
        self.phone_dev = CameraDevice("usbmux:1", "iPhone (USB cable)", "usb-phone", wired=True)
        self.builtin_dev = CameraDevice("cam-builtin", "FaceTime HD Camera", "builtin", wired=True)
        self.usb_doc_dev = CameraDevice("cam-usb", "IPEVO V4K", "external", wired=True)
        self.continuity_dev = CameraDevice("cam-cont", "Jane's iPhone", "continuity", wired=False)
        self.virtual_dev = CameraDevice("cam-virt", "Virtual Camera", "external", wired=False)

    def test_wired_filtering_and_order_hides_continuity_and_wireless(self):
        phone = FakeBackend([self.phone_dev], name="phone")
        mac = FakeBackend([self.builtin_dev, self.usb_doc_dev, self.continuity_dev, self.virtual_dev], name="mac")
        with camera_sources.CameraSources(mac_factory=lambda: mac, phone_factory=lambda: phone) as sources:
            devices = sources.list_devices()
            self.assertEqual(devices, [self.phone_dev, self.builtin_dev, self.usb_doc_dev])
            self.assertNotIn(self.continuity_dev, devices)
            self.assertNotIn(self.virtual_dev, devices)

    def test_there_is_no_option_to_allow_wireless_cameras(self):
        with self.assertRaises(TypeError):
            camera_sources.CameraSources(allow_wireless=True)

    def test_backend_failure_is_skipped_when_other_starts(self):
        mac = FakeBackend([self.usb_doc_dev], name="mac")
        phone = FakeBackend([self.phone_dev], name="phone")

        for exc in (ImportError("no phone_camera"), OSError("socket missing"), CameraError("phone unavailable")):
            def fail_phone(error=exc):
                raise error
            with camera_sources.CameraSources(mac_factory=lambda: mac, phone_factory=fail_phone) as sources:
                self.assertEqual(sources.list_devices(), [self.usb_doc_dev])

        def fail_mac():
            raise CameraError("mac helper unavailable")
        with camera_sources.CameraSources(mac_factory=fail_mac, phone_factory=lambda: phone) as sources:
            self.assertEqual(sources.list_devices(), [self.phone_dev])

    def test_both_backends_failing_raises_first_camera_error_or_default(self):
        with self.assertRaisesRegex(CameraError, "mac failed"):
            camera_sources.CameraSources(
                mac_factory=lambda: (_ for _ in ()).throw(CameraError("mac failed")),
                phone_factory=lambda: (_ for _ in ()).throw(CameraError("phone failed")),
            )

        with self.assertRaisesRegex(CameraError, "phone failed"):
            camera_sources.CameraSources(
                mac_factory=lambda: (_ for _ in ()).throw(ImportError("missing")),
                phone_factory=lambda: (_ for _ in ()).throw(CameraError("phone failed")),
            )

        with self.assertRaisesRegex(CameraError, "No camera is available"):
            camera_sources.CameraSources(
                mac_factory=lambda: (_ for _ in ()).throw(OSError("no binary")),
                phone_factory=lambda: (_ for _ in ()).throw(ImportError("no phone_camera")),
            )

    def test_routes_operations_and_stops_previous_backend_when_switching(self):
        order = []
        phone = FakeBackend([self.phone_dev], name="phone")
        mac = FakeBackend([self.usb_doc_dev], name="mac")
        phone.events = order
        mac.events = order
        phone.frame = PreviewFrame(Image.new("RGB", (16, 16)), None, 1)
        phone.notice_text = "Phone is too hot."
        mac.frame = PreviewFrame(Image.new("RGB", (32, 32)), None, 2)
        mac.notice_text = None

        with camera_sources.CameraSources(mac_factory=lambda: mac, phone_factory=lambda: phone) as sources:
            # Before any start
            self.assertIsNone(sources.latest_frame())
            self.assertIsNone(sources.notice())
            for op in (sources.grab, sources.capture, sources.stop):
                with self.assertRaisesRegex(CameraError, "Start the camera first."):
                    op()

            sources.list_devices()
            sources.start(self.phone_dev, preview_width=800)
            self.assertEqual(phone.started, [(self.phone_dev, 800)])
            self.assertIs(sources.latest_frame(), phone.frame)
            self.assertEqual(sources.notice(), "Phone is too hot.")
            self.assertIs(sources.grab(), phone.grab_photo)
            self.assertIs(sources.capture(), phone.capture_photo)

            # Switch to Mac backend: phone must be stopped before mac starts.
            sources.start(self.usb_doc_dev)
            self.assertEqual(phone.stopped, 1)
            self.assertEqual(mac.started, [(self.usb_doc_dev, 960)])
            stop_idx = order.index(("stop", "phone"))
            mac_start_idx = order.index(("start", "mac", self.usb_doc_dev.id))
            self.assertLess(stop_idx, mac_start_idx)

            self.assertIs(sources.latest_frame(), mac.frame)
            self.assertIsNone(sources.notice())
            self.assertIs(sources.grab(), mac.grab_photo)
            self.assertIs(sources.capture(), mac.capture_photo)

            sources.stop()
            self.assertEqual(mac.stopped, 1)
            self.assertIsNone(sources.latest_frame())
            self.assertIsNone(sources.notice())
            with self.assertRaisesRegex(CameraError, "Start the camera first."):
                sources.grab()

    def test_refuses_unknown_and_non_wired_devices(self):
        phone = FakeBackend([self.phone_dev], name="phone")
        mac = FakeBackend([self.builtin_dev, self.continuity_dev], name="mac")
        with camera_sources.CameraSources(mac_factory=lambda: mac, phone_factory=lambda: phone) as sources:
            # Before list_devices
            with self.assertRaises(CameraError):
                sources.start(self.phone_dev)

            sources.list_devices()
            # Unknown device
            with self.assertRaises(CameraError):
                sources.start(CameraDevice("unknown", "Mystery", "external", wired=True))
            # Continuity / non-wired device
            with self.assertRaises(CameraError):
                sources.start(self.continuity_dev)
            # Known id but wired=False
            with self.assertRaises(CameraError):
                sources.start(CameraDevice(self.builtin_dev.id, self.builtin_dev.name, "builtin", wired=False))

            # Device disappears on next listing -> refused
            phone.devices = []
            sources.list_devices()
            with self.assertRaises(CameraError):
                sources.start(self.phone_dev)

    def test_close_closes_both_swallows_errors_and_is_idempotent(self):
        phone = FakeBackend([self.phone_dev], name="phone", close_error=RuntimeError("boom"))
        mac = FakeBackend([self.builtin_dev], name="mac")
        sources = camera_sources.CameraSources(mac_factory=lambda: mac, phone_factory=lambda: phone)
        sources.close()
        self.assertEqual(phone.closed, 1)
        self.assertEqual(mac.closed, 1)
        sources.close()
        self.assertEqual(phone.closed, 1)
        self.assertEqual(mac.closed, 1)

    def test_module_imports_and_works_when_phone_camera_unavailable(self):
        real_import = builtins.__import__

        def block_phone(name, *args, **kwargs):
            if name == "phone_camera" or name.startswith("phone_camera."):
                raise ModuleNotFoundError("No module named 'phone_camera'")
            return real_import(name, *args, **kwargs)

        saved = sys.modules.pop("phone_camera", None)
        try:
            with patch.object(builtins, "__import__", side_effect=block_phone):
                reloaded = importlib.reload(camera_sources)
                mac = FakeBackend([self.usb_doc_dev], name="mac")
                with reloaded.CameraSources(mac_factory=lambda: mac) as sources:
                    self.assertEqual(sources.list_devices(), [self.usb_doc_dev])
        finally:
            if saved is not None:
                sys.modules["phone_camera"] = saved

    def test_latest_frame_and_notice_do_not_block_during_capture(self):
        phone = FakeBackend([self.phone_dev], name="phone", capture_delay=1.0)
        phone.frame = PreviewFrame(Image.new("RGB", (16, 16)), None, 7)
        phone.notice_text = "Paused"
        with camera_sources.CameraSources(mac_factory=lambda: (_ for _ in ()).throw(ImportError()),
                                          phone_factory=lambda: phone) as sources:
            sources.list_devices()
            sources.start(self.phone_dev)
            result = []
            worker = threading.Thread(target=lambda: result.append(sources.capture()))
            worker.start()
            self.assertTrue(phone.in_capture.wait(timeout=2))
            start = time.monotonic()
            self.assertIs(sources.latest_frame(), phone.frame)
            self.assertEqual(sources.notice(), "Paused")
            self.assertLess(time.monotonic() - start, 0.5)
            phone.release_capture.set()
            worker.join(timeout=2)
            self.assertEqual(result, [phone.capture_photo])


if __name__ == "__main__":
    unittest.main()
