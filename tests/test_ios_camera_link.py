"""The iPhone app's protocol code (ios/QwikCapCamera), run on this Mac with a stand-in camera.

tests/ios_link_harness/main.swift wraps the app's real Wire.swift, CameraTypes.swift and CameraLink.swift.
These tests speak docs/USB_CAMERA_PROTOCOL.md to it over loopback, the way usbmuxd delivers the
USB cable's connection on the phone. No phone, camera or network is used.
"""
import io
import json
from pathlib import Path
import plistlib
import queue
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "ios" / "QwikCapCamera" / "QwikCapCamera"
SOURCES = [APP / "Wire.swift", APP / "CameraTypes.swift", APP / "CameraLink.swift", ROOT / "tests" / "ios_link_harness" / "main.swift"]


def jpeg(size, color):
    data = io.BytesIO()
    Image.new("RGB", size, color).save(data, "JPEG")
    return data.getvalue()


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Client:
    """A bare protocol client: 4-byte big-endian header length, JSON header, optional payload."""

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)

    def send(self, header):
        data = json.dumps(header).encode()
        self.sock.sendall(struct.pack(">I", len(data)) + data)

    def _exact(self, count):
        data = b""
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def read(self):
        length = struct.unpack(">I", self._exact(4))[0]
        header = json.loads(self._exact(length))
        payload = self._exact(header["size"]) if "size" in header else None
        return header, payload

    def expect(self, event, skip=("frame",)):
        while True:
            header, payload = self.read()
            if header["event"] not in skip:
                if header["event"] != event:
                    raise AssertionError(f"expected {event}, got {header}")
                return header, payload

    def closed_by_peer(self):
        try:
            while True:
                self.read()
        except (EOFError, ConnectionResetError):
            return True
        except socket.timeout:
            return False

    def close(self):
        self.sock.close()


class HarnessCase(unittest.TestCase):
    """Compiles the harness once per class and runs a fresh copy for each test."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        folder = Path(cls.folder.name)
        cls.binary = folder / "ios_link_harness"
        subprocess.run(["swiftc", "-Onone", "-module-cache-path", str(folder / "cache"), *map(str, SOURCES),
                        "-o", str(cls.binary)], check=True, capture_output=True, timeout=300)
        cls.preview, cls.full = folder / "preview.jpg", folder / "full.jpg"
        cls.preview.write_bytes(jpeg((48, 64), "white"))
        cls.full.write_bytes(jpeg((300, 400), "gray"))

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def setUp(self):
        self.start_harness()

    def start_harness(self, *extra):
        self.port = free_port()
        self.process = subprocess.Popen([str(self.binary), str(self.port), str(self.preview), str(self.full), *extra],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.lines = queue.Queue()
        threading.Thread(target=lambda: [self.lines.put(line.strip()) for line in self.process.stdout], daemon=True).start()
        self.wait_line("listening")
        self.addCleanup(self.stop_harness)

    def stop_harness(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=5)
        self.process.stdout.close()
        self.process.stdin.close()

    def wait_line(self, prefix, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self.lines.get(timeout=deadline - time.monotonic())
            except queue.Empty:
                break
            if line.startswith(prefix):
                return line
        self.fail(f"harness never printed {prefix!r}")

    def harness(self, line):
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def client(self, hello=True):
        client = Client(self.port)
        self.addCleanup(client.close)
        if hello:
            client.send({"cmd": "hello", "version": 1})
            reply, _ = client.expect("hello")
            self.assertEqual((reply["version"], reply["app"]), (1, "QwikCap Camera"))
            self.assertTrue(reply["model"])
        return client


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "Needs swiftc on a Mac.")
class IosCameraLinkTests(HarnessCase):
    def test_listens_on_loopback_only(self):
        result = subprocess.run(["lsof", "-nP", "-a", "-p", str(self.process.pid), "-iTCP", "-sTCP:LISTEN"],
                                capture_output=True, text=True, timeout=10)
        listening = [line for line in result.stdout.splitlines() if "LISTEN" in line]
        self.assertEqual(len(listening), 1, result.stdout)
        self.assertIn(f"127.0.0.1:{self.port}", listening[0])

    def test_hello_must_come_first_and_match_the_version(self):
        early = self.client(hello=False)
        early.send({"cmd": "start"})
        header, _ = early.read()
        self.assertEqual((header["event"], header["code"]), ("error", "command"))
        self.assertTrue(early.closed_by_peer())
        wrong = self.client(hello=False)
        wrong.send({"cmd": "hello", "version": 2})
        header, _ = wrong.read()
        self.assertEqual((header["event"], header["code"]), ("error", "version"))
        self.assertTrue(wrong.closed_by_peer())

    def test_streams_previews_grabs_and_captures_in_memory(self):
        client = self.client()
        client.send({"cmd": "grab"})
        self.assertEqual(client.expect("error")[0]["code"], "capture")
        client.send({"cmd": "start", "previewWidth": 5000, "fps": 50})
        started, _ = client.expect("started")
        self.assertEqual((started["videoWidth"], started["videoHeight"]), (3024, 4032))
        self.assertEqual(self.wait_line("camera:start"), "camera:start 1600 10")   # clamped
        header, payload = client.read()
        self.assertEqual(header["event"], "frame")
        self.assertEqual(payload, self.preview.read_bytes())
        self.assertEqual(header["quad"], [[.1, .1], [.9, .1], [.9, .9], [.1, .9]])
        client.send({"cmd": "grab"})
        client.send({"cmd": "grab"})   # one at a time
        self.assertEqual(client.expect("error")[0]["code"], "capture")
        header, payload = client.expect("grabbed")
        self.assertEqual((header["width"], header["height"], header["quad"]), (300, 400, None))
        self.assertEqual(payload, self.full.read_bytes())
        client.send({"cmd": "capture"})
        header, payload = client.expect("captured")
        self.assertEqual(payload, self.full.read_bytes())
        self.harness("status")
        self.assertEqual(self.wait_line("pages:"), "pages:2")   # the phone flashes "Page sent" for each
        client.send({"cmd": "ping"})
        client.expect("pong")
        client.send({"cmd": "stop"})
        client.expect("stopped")
        self.wait_line("camera:stop")
        client.send({"cmd": "nonsense"})
        self.assertEqual(client.expect("error")[0]["code"], "command")

    def test_second_mac_connection_is_refused_while_one_is_active(self):
        self.client()
        other = self.client(hello=False)
        header, _ = other.read()
        self.assertEqual((header["event"], header["code"]), ("error", "busy"))
        self.assertTrue(other.closed_by_peer())

    def test_camera_turns_off_when_the_mac_disconnects(self):
        client = self.client()
        client.send({"cmd": "start"})
        client.expect("started")
        self.wait_line("camera:start")
        client.close()
        self.wait_line("camera:stop")
        again = self.client()   # the phone is free for the next connection
        again.send({"cmd": "ping"})
        again.expect("pong")

    def test_interruptions_are_reported(self):
        client = self.client()
        client.send({"cmd": "start"})
        client.expect("started")
        self.harness("interrupt Another app is using the iPhone camera.")
        self.assertEqual(client.expect("interrupted")[0]["reason"], "Another app is using the iPhone camera.")
        self.harness("resume")
        client.expect("resumed")

    def test_interruptions_are_not_sent_while_the_camera_is_off(self):
        client = self.client()
        self.harness("interrupt Another app is using the iPhone camera.")
        self.harness("resume")
        client.send({"cmd": "ping"})
        header, _ = client.read()
        self.assertEqual(header["event"], "pong")

    def test_commands_pipelined_after_a_refused_hello_are_ignored(self):
        early = self.client(hello=False)
        messages = b"".join(struct.pack(">I", len(data)) + data for data in (
            json.dumps(item).encode() for item in ({"cmd": "start"}, {"cmd": "hello", "version": 1}, {"cmd": "start"})))
        early.sock.sendall(messages)
        header, _ = early.read()
        self.assertEqual((header["event"], header["code"]), ("error", "command"))
        self.assertTrue(early.closed_by_peer())
        self.harness("status")
        self.assertEqual(self.wait_line("camera:o"), "camera:off")

    def test_leaving_the_screen_stops_the_camera_and_refuses_connections(self):
        client = self.client()
        client.send({"cmd": "start"})
        client.expect("started")
        self.wait_line("camera:start")
        self.harness("deactivate")
        self.assertEqual(client.expect("interrupted")[0]["reason"], "QwikCap Camera left the iPhone screen.")
        self.assertTrue(client.closed_by_peer())
        self.wait_line("camera:stop")
        deadline = time.monotonic() + 5
        while True:
            try:
                probe = socket.create_connection(("127.0.0.1", self.port), timeout=1)
            except ConnectionRefusedError:
                break
            probe.close()
            self.assertLess(time.monotonic(), deadline, "the listener kept accepting after the app left the screen")
            time.sleep(.05)
        self.harness("activate")
        self.wait_line("listening")
        again = self.client()
        again.send({"cmd": "ping"})
        again.expect("pong")

    def test_oversized_or_malformed_headers_close_the_connection(self):
        client = self.client()
        client.sock.sendall(struct.pack(">I", 65537) + b"{}")
        self.assertTrue(client.closed_by_peer())
        bad = self.client(hello=False)
        bad.sock.sendall(struct.pack(">I", 5) + b"nope!")
        self.assertTrue(bad.closed_by_peer())

    def test_a_mac_that_leaves_while_the_camera_starts_leaves_it_off(self):
        self.stop_harness()
        self.start_harness("slow")
        client = self.client()
        client.send({"cmd": "start"})
        time.sleep(.1)
        client.close()                         # unplugged before the camera finished starting
        self.wait_line("camera:start")
        self.wait_line("camera:stop")
        self.harness("status")
        self.assertEqual(self.wait_line("camera:o"), "camera:off")

    def test_camera_permission_off_is_explained(self):
        self.stop_harness()
        self.start_harness("deny")
        client = self.client()
        client.send({"cmd": "start"})
        header, _ = client.expect("error")
        self.assertEqual(header["code"], "permission")
        self.assertIn("Settings", header["message"])



class FakeUsbmuxd:
    """Stands in for /var/run/usbmuxd: lists one USB and one network-paired phone, and relays a
    Connect to the harness's loopback port the way the USB cable does. ``unplug`` cuts every relay."""

    def __init__(self, folder: Path, port: int):
        self.path = str(folder / "mux")
        self.port = port
        self.connects = []
        self._pairs = []
        self._threads = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen(4)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    @staticmethod
    def _exact(sock, count):
        data = b""
        while len(data) < count:
            chunk = sock.recv(count - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def _reply(self, sock, tag, body):
        data = plistlib.dumps(body)
        sock.sendall(struct.pack("<IIII", 16 + len(data), 1, 8, tag) + data)

    def _handle(self, client):
        try:
            length, _version, _kind, tag = struct.unpack("<IIII", self._exact(client, 16))
            request = plistlib.loads(self._exact(client, length - 16))
        except (EOFError, OSError, ValueError):
            client.close()
            return
        if request.get("MessageType") == "ListDevices":
            self._reply(client, tag, {"DeviceList": [
                {"DeviceID": 2, "MessageType": "Attached", "Properties": {"ConnectionType": "USB", "DeviceID": 2}},
                {"DeviceID": 9, "MessageType": "Attached", "Properties": {"ConnectionType": "Network", "DeviceID": 9}}]})
            client.close()
            return
        port = struct.unpack(">H", struct.pack("<H", request.get("PortNumber", 0)))[0]
        self.connects.append((request.get("DeviceID"), port))
        if request.get("MessageType") != "Connect" or request.get("DeviceID") != 2 or port != 61733:
            self._reply(client, tag, {"MessageType": "Result", "Number": 3})
            client.close()
            return
        phone = socket.create_connection(("127.0.0.1", self.port))
        self._reply(client, tag, {"MessageType": "Result", "Number": 0})
        self._pairs.append((client, phone))
        for source, target in ((client, phone), (phone, client)):
            thread = threading.Thread(target=self._pump, args=(source, target), daemon=True)
            self._threads.append(thread)
            thread.start()

    @staticmethod
    def _pump(source, target):
        try:
            while chunk := source.recv(65536):
                target.sendall(chunk)
        except OSError:
            pass
        for sock in (source, target):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        source.close()   # each relay thread closes the socket it reads; the other thread closes the other

    def unplug(self):
        pairs, self._pairs = self._pairs, []
        for pair in pairs:
            for sock in pair:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        for thread in self._threads:
            thread.join(timeout=2)
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        for pair in pairs:
            for sock in pair:
                sock.close()

    def close(self):
        self.unplug()
        self.server.close()


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "Needs swiftc on a Mac.")
class PhoneHelperEndToEndTests(HarnessCase):
    """The Mac's phone_camera.PhoneCameraHelper against the iPhone app's real protocol code."""

    def setUp(self):
        try:
            import phone_camera
        except ImportError:
            self.skipTest("phone_camera.py is not present.")
        super().setUp()
        self.mux_folder = Path(tempfile.mkdtemp(prefix="qc", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.mux_folder, True)
        # The phone app always uses port 61733; the harness listens on a free port and the mux maps it.
        self.mux = FakeUsbmuxd(self.mux_folder, self.port)
        self.addCleanup(self.mux.close)
        self.phone_camera = phone_camera

    def test_phone_helper_reads_the_phone_over_the_cable(self):
        from camera_capture import CameraError
        helper = self.phone_camera.PhoneCameraHelper(socket_path=self.mux.path)
        self.addCleanup(helper.close)
        devices = helper.list_devices()
        self.assertEqual([(d.kind, d.wired) for d in devices], [("usb-phone", True)])   # network phone hidden
        info = helper.start(devices[0])
        self.assertEqual(self.mux.connects, [(2, 61733)])
        self.assertEqual((info["videoWidth"], info["videoHeight"], info["photoWidth"]), (3024, 4032, 6048))
        deadline = time.monotonic() + 5
        while helper.latest_frame() is None and time.monotonic() < deadline:
            time.sleep(.02)
        frame = helper.latest_frame()
        self.assertEqual(frame.image.size, (48, 64))
        self.assertEqual(frame.quad, [[.1, .1], [.9, .1], [.9, .9], [.1, .9]])
        grabbed = helper.grab()
        self.assertEqual(grabbed.path.read_bytes(), self.full.read_bytes())
        self.assertEqual(grabbed.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(grabbed.path.parent, helper.folder)
        captured = helper.capture()
        self.assertNotEqual(captured.path, grabbed.path)
        self.harness("interrupt Another app is using the iPhone camera.")
        deadline = time.monotonic() + 5
        while helper.notice() is None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(helper.notice(), "Another app is using the iPhone camera.")
        self.harness("resume")
        deadline = time.monotonic() + 5
        while helper.notice() is not None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertIsNone(helper.notice())
        self.mux.unplug()
        self.wait_line("camera:stop")
        with self.assertRaisesRegex(CameraError, "disconnected"):
            helper.grab()
        folder = helper.folder
        helper.close()
        self.assertFalse(folder.exists())

    def test_app_not_open_on_the_phone_is_explained(self):
        from camera_capture import CameraError
        helper = self.phone_camera.PhoneCameraHelper(socket_path=self.mux.path, port=61734)
        self.addCleanup(helper.close)
        with self.assertRaisesRegex(CameraError, "QwikCap Camera"):
            helper.start(helper.list_devices()[0])


if __name__ == "__main__":
    unittest.main()
