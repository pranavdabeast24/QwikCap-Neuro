"""The camera helper protocol, using a stand-in helper so no camera is needed."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import camera_capture as cc

ROOT = Path(__file__).resolve().parents[1]

FAKE_HELPER = textwrap.dedent(r'''
    import base64, io, json, sys
    from PIL import Image
    MODE = sys.argv[1]

    def emit(obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    if MODE == "die":
        sys.exit(3)
    emit({"event": "ready"})
    jpeg = io.BytesIO()
    Image.new("RGB", (64, 48), "white").save(jpeg, "JPEG")
    frame = base64.b64encode(jpeg.getvalue()).decode()
    png = io.BytesIO()
    Image.new("RGB", (8, 8)).save(png, "PNG")
    for line in sys.stdin:
        command = json.loads(line)
        name = command.get("cmd")
        if name == "list":
            if MODE == "wired":
                emit({"event": "devices", "devices": [
                    {"id": "w-true", "name": "USB Doc", "kind": "external", "wired": True},
                    {"id": "w-false", "name": "Continuity", "kind": "continuity", "wired": False},
                    {"id": "w-int", "name": "Int Flag", "kind": "external", "wired": 1},
                    {"id": "w-str", "name": "Str Flag", "kind": "external", "wired": "true"},
                    {"id": "w-missing", "name": "No Flag", "kind": "builtin"}]})
                continue
            emit({"event": "devices", "devices": [
                {"id": "cam-1", "name": "FaceTime HD Camera", "kind": "builtin", "wired": True},
                {"id": "doc-1", "name": "IPEVO V4K", "kind": "external", "wired": True},
                {"id": "phone-1", "name": "Test iPhone Camera", "kind": "external", "wired": True},
                {"bad": "entry"}]})
        elif name == "start":
            if MODE == "deny":
                emit({"event": "error", "code": "permission", "message": "Camera access is off."})
                continue
            sys.stdout.write("x" * 200 + "\n")                                  # not JSON: ignored
            emit({"event": "frame", "jpeg": base64.b64encode(png.getvalue()).decode(), "quad": None})  # not JPEG
            emit({"event": "frame", "jpeg": frame, "width": 64, "height": 48,
                  "quad": [[.1, .1], [.9, .1], [.9, .9], [.1, .9]]})
            emit({"event": "started", "device": command["device"], "photoWidth": 4032, "photoHeight": 3024,
                  "videoWidth": 1920, "videoHeight": 1440})
            emit({"event": "frame", "jpeg": frame, "width": 64, "height": 48, "quad": [[0, 0], [5, 5]]})
        elif name == "capture":
            path = command["path"]
            if MODE == "wrongpath":
                emit({"event": "captured", "path": path + ".other", "width": 1, "height": 1, "quad": None})
                continue
            Image.new("RGB", (400, 300), "white").save(path, "JPEG")
            emit({"event": "captured", "path": path, "width": 400, "height": 300,
                  "quad": [[.2, .1], [.8, .1], [.8, .9], [.2, .9]]})
        elif name == "grab":
            path = command["path"]
            if MODE == "wrongpath":
                emit({"event": "grabbed", "path": path + ".other", "width": 1, "height": 1, "quad": None})
                continue
            Image.new("RGB", (1920, 1440), "white").save(path, "JPEG")
            emit({"event": "grabbed", "path": path, "width": 1920, "height": 1440,
                  "quad": [[.15, .1], [.85, .1], [.85, .9], [.15, .9]]})
        elif name == "stop":
            emit({"event": "stopped"})
        elif name == "quit":
            break
''')


class FakeHelperTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.script = Path(self.folder.name) / "fake_helper.py"
        self.script.write_text(FAKE_HELPER)

    def tearDown(self):
        self.folder.cleanup()

    def helper(self, mode="ok"):
        return cc.CameraHelper([sys.executable, str(self.script), mode])

    def wait_for_frame(self, helper, sequence=1):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            frame = helper.latest_frame()
            if frame is not None and frame.sequence >= sequence:
                return frame
            time.sleep(.02)
        self.fail("No preview frame arrived.")

    def test_lists_starts_previews_captures_and_cleans_up(self):
        helper = self.helper()
        folder = helper.folder
        if os.name != "nt":   # Windows keeps the user's Temp folder private through its ACL
            self.assertEqual(oct(folder.stat().st_mode & 0o777), "0o700")
        devices = helper.list_devices()
        self.assertEqual([d.id for d in devices], ["cam-1", "doc-1", "phone-1"])
        self.assertTrue(all(d.wired for d in devices))
        self.assertIsNone(helper.notice())
        self.assertEqual(cc.preferred_device(devices).id, "phone-1")
        info = helper.start(devices[2])
        self.assertEqual(info, {"photoWidth": 4032, "photoHeight": 3024, "videoWidth": 1920, "videoHeight": 1440})
        frame = self.wait_for_frame(helper, 2)
        self.assertEqual(frame.image.size, (64, 48))
        self.assertIsNone(frame.quad)   # malformed outline is dropped, the frame is kept
        photo = helper.capture()
        self.assertTrue(photo.path.is_file())
        self.assertEqual(photo.path.parent, folder)
        self.assertEqual((photo.width, photo.height), (400, 300))
        self.assertEqual(photo.quad, [[.2, .1], [.8, .1], [.8, .9], [.2, .9]])
        grabbed = helper.grab()
        self.assertTrue(grabbed.path.is_file())
        self.assertEqual(grabbed.path.parent, folder)
        self.assertEqual((grabbed.width, grabbed.height), (1920, 1440))
        self.assertEqual(grabbed.quad, [[.15, .1], [.85, .1], [.85, .9], [.15, .9]])
        self.assertNotEqual(grabbed.path.name, photo.path.name)
        self.assertEqual(photo.path.name, "capture-1.jpg")
        self.assertEqual(grabbed.path.name, "frame-2.jpg")
        helper.stop()
        self.assertIsNone(helper.latest_frame())
        helper.close()
        self.assertFalse(folder.exists())
        self.assertIsNotNone(helper._process.poll())
        helper.close()   # idempotent

    def test_errors_are_reported_in_plain_language(self):
        with self.helper("deny") as helper:
            with self.assertRaisesRegex(cc.CameraError, "Camera access is off"):
                helper.start(cc.CameraDevice("cam-1", "FaceTime HD Camera", "builtin"))
        with self.helper("wrongpath") as helper:
            with self.assertRaisesRegex(cc.CameraError, "unexpected photo"):
                helper.capture()
            with self.assertRaisesRegex(cc.CameraError, "unexpected photo"):
                helper.grab()
        with self.assertRaisesRegex(cc.CameraError, "stopped"):
            self.helper("die")

    def test_wired_flag_defaults_false_and_requires_json_true(self):
        self.assertFalse(cc.CameraDevice("x", "Default", "external").wired)
        with self.helper("wired") as helper:
            devices = {d.id: d for d in helper.list_devices()}
        self.assertTrue(devices["w-true"].wired)
        self.assertFalse(devices["w-false"].wired)
        self.assertFalse(devices["w-int"].wired)
        self.assertFalse(devices["w-str"].wired)
        self.assertFalse(devices["w-missing"].wired)

    def test_preferred_device_order(self):
        other = cc.CameraDevice("z", "Virtual Camera", "virtual")
        builtin = cc.CameraDevice("a", "FaceTime HD Camera", "builtin", wired=True)
        usb = cc.CameraDevice("b", "IPEVO V4K", "external", wired=True)
        continuity = cc.CameraDevice("c", "Someone's Camera", "continuity")
        usb_phone = cc.CameraDevice("d", "iPhone (USB cable)", "usb-phone", wired=True)
        self.assertIsNone(cc.preferred_device([]))
        self.assertEqual(cc.preferred_device([other, builtin]), builtin)
        self.assertEqual(cc.preferred_device([builtin, usb]), usb)
        self.assertEqual(cc.preferred_device([builtin, usb, continuity]), continuity)
        self.assertEqual(cc.preferred_device([builtin, usb, continuity, usb_phone]), usb_phone)
        self.assertEqual(cc.preferred_device([builtin, usb, usb_phone]), usb_phone)

    def test_ranked_devices_order(self):
        other = cc.CameraDevice("z", "Virtual Camera", "virtual")
        builtin = cc.CameraDevice("a", "FaceTime HD Camera", "builtin", wired=True)
        usb = cc.CameraDevice("b", "IPEVO V4K", "external", wired=True)
        generic_usb = cc.CameraDevice("e", "Brio 100", "external", wired=True)
        continuity = cc.CameraDevice("c", "Someone's Camera", "continuity")
        usb_phone = cc.CameraDevice("d", "iPhone (USB cable)", "usb-phone", wired=True)
        self.assertEqual(
            cc.ranked_devices([builtin, other, usb, generic_usb, usb_phone, continuity]),
            [usb_phone, continuity, usb, generic_usb, builtin, other],
        )

    def test_unsupported_platform_says_how_to_continue(self):
        # Linux has no helper; Windows has none when neither the bundled helper nor OpenCV is there.
        for platform in ("linux", "win32"):
            with self.subTest(platform=platform), patch.object(cc.sys, "platform", platform), \
                    patch.object(cc, "_windows_helper_command", return_value=None):
                self.assertIsNone(cc.helper_command(Path(self.folder.name)))
                self.assertFalse(cc.camera_supported())
                with self.assertRaisesRegex(cc.CameraError, "Add documents"):
                    cc.CameraHelper()


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "The native camera helper is macOS-only.")
class NativeHelperTests(unittest.TestCase):
    def test_native_helper_compiles_lists_cameras_and_rejects_bad_commands(self):
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder) / "native_camera"
            subprocess.run(["swiftc", "-O", "-module-cache-path", str(Path(folder) / "cache"),
                            str(ROOT / "native_camera.swift"), "-o", str(binary)],
                           check=True, capture_output=True, timeout=300)
            # Listing cameras needs no camera permission and opens no camera.
            result = subprocess.run(
                [str(binary)],
                input=b'{"cmd":"list"}\n{"cmd":"nonsense"}\nnot json\n{"cmd":"grab","path":"/tmp/qwikcap-test-frame.jpg"}\n',
                capture_output=True, timeout=30)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(events[0], {"event": "ready"})
        self.assertEqual(events[1]["event"], "devices")
        self.assertIsInstance(events[1]["devices"], list)
        for device in events[1]["devices"]:
            self.assertIn("wired", device)
            self.assertIsInstance(device["wired"], bool)
        self.assertEqual([e["code"] for e in events[2:]], ["command", "command", "capture"])


if __name__ == "__main__":
    unittest.main()
