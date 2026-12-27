"""Wired iPhone camera protocol tests using a fake local usbmuxd and fake phone."""
from __future__ import annotations

from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import camera_capture as cc
import phone_camera as pc

USBMUX_HEADER = struct.Struct("<IIII")
FRAME_HEADER = struct.Struct("!I")


def make_jpeg(size=(64, 48), color="white") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def make_png(size=(32, 24), color="white") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("peer closed")
        buf.extend(chunk)
    return bytes(buf)


def send_frame(sock: socket.socket, obj: dict, payload: bytes | None = None):
    raw = json.dumps(obj).encode("utf-8")
    packet = FRAME_HEADER.pack(len(raw)) + raw
    if payload is not None:
        packet += payload
    sock.sendall(packet)


def read_frame(sock: socket.socket) -> tuple[dict, bytes | None]:
    (length,) = FRAME_HEADER.unpack(recv_exact(sock, 4))
    obj = json.loads(recv_exact(sock, length).decode("utf-8"))
    payload = None
    if "size" in obj:
        payload = recv_exact(sock, obj["size"])
    return obj, payload


class FakePhone:
    """In-memory stand-in for the QwikCap Camera iPhone app over a connected socket."""

    def __init__(self, sock: socket.socket, config: dict):
        self.sock = sock
        self.config = dict(config)
        self.send_lock = threading.Lock()
        self.commands: list[dict] = []
        self.hello_count = 0
        self.start_widths: list[int] = []
        self.stopped = threading.Event()
        self.peer_closed = threading.Event()
        self._jpeg_preview = make_jpeg((64, 48))
        self._jpeg_huge_preview = make_jpeg((2050, 100))
        self._jpeg_grab = make_jpeg((320, 240))
        self._jpeg_capture = make_jpeg((400, 300))
        self._png = make_png((32, 24))

    def emit(self, obj: dict, payload: bytes | None = None):
        with self.send_lock:
            send_frame(self.sock, obj, payload)

    def push_interrupted(self, reason: str):
        self.emit({"event": "interrupted", "reason": reason})

    def push_resumed(self):
        self.emit({"event": "resumed"})

    def push_preview(self, quad=None):
        self.emit(
            {
                "event": "frame",
                "size": len(self._jpeg_preview),
                "width": 64,
                "height": 48,
                "quad": quad,
            },
            self._jpeg_preview,
        )

    def serve(self):
        mode = self.config.get("mode", "ok")
        try:
            if mode == "busy_immediate":
                self.emit(
                    {
                        "event": "error",
                        "code": "busy",
                        "message": "QwikCap Camera is already connected to another Mac.",
                    }
                )
                # Closing with the client's hello still unread makes TCP on Windows discard the message above.
                read_frame(self.sock)
                return

            while True:
                cmd, _ = read_frame(self.sock)
                self.commands.append(cmd)
                name = cmd.get("cmd")

                if name == "hello":
                    self.hello_count += 1
                    if mode == "version":
                        self.emit(
                            {
                                "event": "error",
                                "code": "version",
                                "message": "Update QwikCap Camera on the iPhone to version 2.",
                            }
                        )
                        return
                    if mode == "busy":
                        self.emit(
                            {
                                "event": "error",
                                "code": "busy",
                                "message": "Another Mac is already using QwikCap Camera.",
                            }
                        )
                        return
                    if mode == "hello_wrong_version":
                        self.emit(
                            {
                                "event": "hello",
                                "version": 99,
                                "app": "QwikCap Camera",
                                "appVersion": "9.0",
                                "model": "iPhone 16e",
                            }
                        )
                        continue
                    self.emit(
                        {
                            "event": "hello",
                            "version": 1,
                            "app": "QwikCap Camera",
                            "appVersion": "1.0",
                            "model": "iPhone 16e",
                        }
                    )

                elif name == "start":
                    self.start_widths.append(cmd.get("previewWidth"))
                    if self.config.get("mode", mode) == "start_error":
                        self.emit(
                            {
                                "event": "error",
                                "code": "permission",
                                "message": self.config.get("error_message", "Camera access is off on the iPhone."),
                            }
                        )
                        continue
                    if self.config.get("emit_preview_suite", True):
                        # Non-JPEG preview (must be ignored)
                        self.emit(
                            {"event": "frame", "size": len(self._png), "width": 32, "height": 24, "quad": None},
                            self._png,
                        )
                        # Oversized >2000px preview (must be ignored)
                        self.emit(
                            {
                                "event": "frame",
                                "size": len(self._jpeg_huge_preview),
                                "width": 2050,
                                "height": 100,
                                "quad": None,
                            },
                            self._jpeg_huge_preview,
                        )
                        # Valid preview with valid quad
                        self.emit(
                            {
                                "event": "frame",
                                "size": len(self._jpeg_preview),
                                "width": 64,
                                "height": 48,
                                "quad": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]],
                            },
                            self._jpeg_preview,
                        )
                    self.emit(
                        {
                            "event": "started",
                            "videoWidth": 3024,
                            "videoHeight": 4032,
                            "photoWidth": 6048,
                            "photoHeight": 8064,
                        }
                    )
                    if self.config.get("emit_preview_suite", True):
                        # Valid preview with malformed quad (frame kept, quad dropped)
                        self.emit(
                            {
                                "event": "frame",
                                "size": len(self._jpeg_preview),
                                "width": 64,
                                "height": 48,
                                "quad": [[0, 0], [5, 5]],
                            },
                            self._jpeg_preview,
                        )

                elif name == "grab":
                    if mode == "disconnect_mid_grab":
                        # Write partial header or close immediately mid-request.
                        if self.config.get("partial_payload"):
                            header = json.dumps(
                                {"event": "grabbed", "size": 5000, "width": 320, "height": 240, "quad": None}
                            ).encode("utf-8")
                            with self.send_lock:
                                self.sock.sendall(FRAME_HEADER.pack(len(header)) + header + b"\xff\xd8partial")
                        return
                    if mode == "oversized_header":
                        with self.send_lock:
                            self.sock.sendall(FRAME_HEADER.pack(65537))
                        # Wait for client to close the socket.
                        self._wait_peer_close()
                        return
                    if mode == "zero_header":
                        with self.send_lock:
                            self.sock.sendall(FRAME_HEADER.pack(0))
                        self._wait_peer_close()
                        return
                    if mode == "oversized_size":
                        self.emit({"event": "grabbed", "size": 41943041, "width": 100, "height": 100, "quad": None})
                        self._wait_peer_close()
                        return
                    if mode == "negative_size":
                        self.emit({"event": "grabbed", "size": -1, "width": 100, "height": 100, "quad": None})
                        self._wait_peer_close()
                        return
                    if mode == "bool_size":
                        self.emit({"event": "grabbed", "size": True, "width": 100, "height": 100, "quad": None})
                        self._wait_peer_close()
                        return
                    if mode == "invalid_json":
                        bad = b"{not-json"
                        with self.send_lock:
                            self.sock.sendall(FRAME_HEADER.pack(len(bad)) + bad)
                        self._wait_peer_close()
                        return
                    if mode == "grab_png":
                        self.emit(
                            {"event": "grabbed", "size": len(self._png), "width": 32, "height": 24, "quad": None},
                            self._png,
                        )
                        continue
                    if mode == "grab_corrupt_jpeg":
                        corrupt = b"\xff\xd8not-actually-a-valid-jpeg-body"
                        self.emit(
                            {"event": "grabbed", "size": len(corrupt), "width": 32, "height": 24, "quad": None},
                            corrupt,
                        )
                        continue
                    if mode == "grab_error":
                        self.emit(
                            {
                                "event": "error",
                                "code": "capture",
                                "message": self.config.get("error_message", "Could not read video frame."),
                            }
                        )
                        continue
                    self.emit(
                        {
                            "event": "grabbed",
                            "size": len(self._jpeg_grab),
                            "width": 320,
                            "height": 240,
                            "quad": [[0.15, 0.1], [0.85, 0.1], [0.85, 0.9], [0.15, 0.9]],
                        },
                        self._jpeg_grab,
                    )

                elif name == "capture":
                    self.emit(
                        {
                            "event": "captured",
                            "size": len(self._jpeg_capture),
                            "width": 400,
                            "height": 300,
                            "quad": [[0.2, 0.1], [0.8, 0.1], [0.8, 0.9], [0.2, 0.9]],
                        },
                        self._jpeg_capture,
                    )

                elif name == "stop":
                    self.stopped.set()
                    if mode == "stop_fails_pending_grab":
                        self.emit({"event": "error", "code": "capture", "message": "The camera stopped before the frame arrived."})
                    self.emit({"event": "stopped"})

                elif name == "ping":
                    self.emit({"event": "pong"})

                else:
                    self.emit({"event": "error", "code": "command", "message": "Unknown command."})
        except (EOFError, OSError):
            self.peer_closed.set()
        finally:
            try:
                self.sock.close()
            except OSError:
                pass

    def _wait_peer_close(self):
        self.sock.settimeout(3.0)
        try:
            while self.sock.recv(1024):
                pass
        except OSError:
            pass
        self.peer_closed.set()


class FakeUsbmuxd:
    """Thread-based stand-in for Apple's usbmuxd: an AF_UNIX socket on a short temp path (Mac),
    or loopback TCP like Apple Mobile Device Service on Windows (``tcp=True``)."""

    def __init__(self, tcp: bool | None = None):
        self.tcp = not hasattr(socket, "AF_UNIX") if tcp is None else tcp
        self._tmpdir = tempfile.mkdtemp(dir=None if self.tcp or os.name == "nt" else "/tmp", prefix="qcmux-")
        self.devices: list[dict] = [
            {"DeviceID": 2, "Properties": {"ConnectionType": "USB", "SerialNumber": "FAKE-USB-2"}},
            {"DeviceID": 9, "Properties": {"ConnectionType": "Network", "SerialNumber": "FAKE-NET-9"}},
        ]
        self.phone_config: dict = {"mode": "ok"}
        self.bad_list_reply: bytes | None = None
        self.connect_result_override: int | None = None
        self.connect_requests: list[tuple[int, int]] = []
        self.phones: list[FakePhone] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._client_socks: list[socket.socket] = []
        self._threads: list[threading.Thread] = []

        if self.tcp:
            self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._server.bind(("127.0.0.1", 0))
            self.socket_path = ("127.0.0.1", self._server.getsockname()[1])
        else:
            self.socket_path = os.path.join(self._tmpdir, "u.sock")
            self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._server.bind(self.socket_path)
        self._server.listen(16)
        self._server.settimeout(0.1)
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                self._client_socks.append(conn)
            worker = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            with self._lock:
                self._threads.append(worker)
            worker.start()

    def _send_plist(self, conn: socket.socket, body: dict, tag: int):
        payload = plistlib.dumps(body, fmt=plistlib.FMT_XML)
        header = USBMUX_HEADER.pack(USBMUX_HEADER.size + len(payload), 1, 8, tag)
        conn.sendall(header + payload)

    def _handle_client(self, conn: socket.socket):
        handed_off = False
        try:
            raw_header = recv_exact(conn, USBMUX_HEADER.size)
            length, version, msg_type, tag = USBMUX_HEADER.unpack(raw_header)
            if version != 1 or msg_type != 8 or length < USBMUX_HEADER.size:
                return
            body = plistlib.loads(recv_exact(conn, length - USBMUX_HEADER.size))
            msg_type_name = body.get("MessageType")
            if msg_type_name == "ListDevices":
                if self.bad_list_reply is not None:
                    conn.sendall(self.bad_list_reply)
                    return
                with self._lock:
                    devices = list(self.devices)
                self._send_plist(conn, {"DeviceList": devices}, tag)
                return

            if msg_type_name == "Connect":
                device_id = body.get("DeviceID")
                raw_port = body.get("PortNumber")
                port = struct.unpack(">H", struct.pack("<H", raw_port))[0]
                with self._lock:
                    self.connect_requests.append((device_id, port))
                    usb_ids = {
                        d["DeviceID"]
                        for d in self.devices
                        if d.get("Properties", {}).get("ConnectionType") == "USB"
                    }
                    override = self.connect_result_override
                    config = dict(self.phone_config)

                if override is not None:
                    self._send_plist(conn, {"MessageType": "Result", "Number": override}, tag)
                    return

                if device_id in usb_ids and port == 61733:
                    self._send_plist(conn, {"MessageType": "Result", "Number": 0}, tag)
                    phone = FakePhone(conn, config)
                    with self._lock:
                        self.phones.append(phone)
                    handed_off = True
                    phone.serve()
                    return

                self._send_plist(conn, {"MessageType": "Result", "Number": 3}, tag)
                return
        except (EOFError, OSError, plistlib.InvalidFileException, struct.error):
            pass
        finally:
            if not handed_off:
                try:
                    conn.close()
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        try:
            self._server.close()
        except OSError:
            pass
        with self._lock:
            socks = list(self._client_socks)
            threads = list(self._threads)
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        self._accept_thread.join(timeout=2.0)
        for thread in threads:
            thread.join(timeout=2.0)
        shutil.rmtree(self._tmpdir, ignore_errors=True)


    def missing_address(self):
        """An address where no usbmuxd answers."""
        if not self.tcp:
            return os.path.join(self._tmpdir, "does-not-exist.sock")
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        return ("127.0.0.1", port)


def owner_only(test, path: Path, mode: int):
    """POSIX permission check; Windows keeps the user's Temp folder private through its own ACL."""
    if os.name != "nt":
        test.assertEqual(oct(path.stat().st_mode & 0o777), oct(mode))


class PhoneCameraTests(unittest.TestCase):
    TCP = None   # None: Unix socket where available (Mac), else loopback TCP (Windows)

    def setUp(self):
        self.mux = FakeUsbmuxd(tcp=self.TCP)

    def tearDown(self):
        self.mux.close()

    def make_helper(self, socket_path=None, port: int = 61733) -> pc.PhoneCameraHelper:
        return pc.PhoneCameraHelper(
            socket_path=self.mux.socket_path if socket_path is None else socket_path,
            port=port,
        )

    def wait_for(self, predicate, message="condition not met", timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.01)
        self.fail(message)

    def test_only_usb_device_listed_and_wired_keyword_passed(self):
        with self.make_helper() as helper:
            devices = helper.list_devices()
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].id, "usbmux:2")
        self.assertEqual(devices[0].name, "iPhone (USB cable)")
        self.assertEqual(devices[0].kind, "usb-phone")
        self.assertTrue(devices[0].wired)

        # Verify wired=True is passed by keyword even when CameraDevice has wired in any position.
        @dataclass(frozen=True)
        class WiredCameraDevice:
            wired: bool
            id: str
            name: str
            kind: str

        with patch.object(pc, "CameraDevice", WiredCameraDevice):
            with self.make_helper() as helper:
                wired_devices = helper.list_devices()
        self.assertEqual(len(wired_devices), 1)
        self.assertTrue(wired_devices[0].wired)
        self.assertEqual(wired_devices[0].id, "usbmux:2")

    def test_missing_or_bad_usbmuxd_returns_empty_list(self):
        missing = self.mux.missing_address()
        with self.make_helper(socket_path=missing) as helper:
            self.assertEqual(helper.list_devices(), [])

        self.mux.bad_list_reply = b"not a valid usbmuxd packet"
        with self.make_helper() as helper:
            self.assertEqual(helper.list_devices(), [])

    def test_network_device_is_refused_before_connect(self):
        with self.make_helper() as helper:
            net_device = cc.CameraDevice("usbmux:9", "iPhone (Wi-Fi)", "usb-phone")
            with self.assertRaisesRegex(cc.CameraError, "USB cable"):
                helper.start(net_device)
        self.assertEqual(self.mux.connect_requests, [])

    def test_refused_connect_shows_open_app_message(self):
        with self.make_helper(port=61734) as helper:
            devices = helper.list_devices()
            with self.assertRaisesRegex(cc.CameraError, "Open the QwikCap Camera app"):
                helper.start(devices[0])

    def test_other_usbmux_connect_error_raises_plain_error(self):
        self.mux.connect_result_override = 2
        with self.make_helper() as helper:
            devices = helper.list_devices()
            with self.assertRaises(cc.CameraError) as ctx:
                helper.start(devices[0])
        self.assertLessEqual(len(str(ctx.exception)), 300)
        self.assertIn("USB", str(ctx.exception))

    def test_full_lifecycle_previews_grab_capture_permissions_and_cleanup(self):
        helper = self.make_helper()
        folder = helper.folder
        owner_only(self, folder, 0o700)

        devices = helper.list_devices()
        self.assertEqual([d.id for d in devices], ["usbmux:2"])

        info = helper.start(devices[0], preview_width=960)
        self.assertEqual(
            info,
            {"photoWidth": 6048, "photoHeight": 8064, "videoWidth": 3024, "videoHeight": 4032},
        )
        # Two valid JPEG previews were sent (PNG and >2000px were dropped); second had malformed quad.
        frame = self.wait_for(
            lambda: helper.latest_frame() if helper.latest_frame() and helper.latest_frame().sequence >= 2 else None,
            "preview frames did not arrive",
        )
        self.assertEqual(frame.image.size, (64, 48))
        self.assertIsNone(frame.quad)

        # Calling start() on the same device sends start again without reconnecting or re-sending hello.
        self.mux.phones[0].config["emit_preview_suite"] = False
        info2 = helper.start(devices[0], preview_width=640)
        self.assertEqual(info2["videoWidth"], 3024)
        self.assertEqual(len(self.mux.connect_requests), 1)
        self.assertEqual(self.mux.phones[0].hello_count, 1)
        self.assertEqual(self.mux.phones[0].start_widths, [960, 640])

        # Push another preview with a valid quad and verify sequence increments.
        self.mux.phones[0].push_preview(quad=[[0.1, 0.2], [0.9, 0.2], [0.9, 0.8], [0.1, 0.8]])
        frame3 = self.wait_for(
            lambda: helper.latest_frame() if helper.latest_frame() and helper.latest_frame().sequence >= 3 else None,
            "third preview frame did not arrive",
        )
        self.assertEqual(frame3.quad, [[0.1, 0.2], [0.9, 0.2], [0.9, 0.8], [0.1, 0.8]])

        grabbed = helper.grab()
        self.assertTrue(grabbed.path.is_file())
        self.assertEqual(grabbed.path.parent, folder)
        self.assertEqual(grabbed.path.name, "frame-1.jpg")
        owner_only(self, grabbed.path, 0o600)
        self.assertEqual((grabbed.width, grabbed.height), (320, 240))
        self.assertEqual(grabbed.quad, [[0.15, 0.1], [0.85, 0.1], [0.85, 0.9], [0.15, 0.9]])

        photo = helper.capture()
        self.assertTrue(photo.path.is_file())
        self.assertEqual(photo.path.parent, folder)
        self.assertEqual(photo.path.name, "capture-2.jpg")
        owner_only(self, photo.path, 0o600)
        self.assertEqual((photo.width, photo.height), (400, 300))
        self.assertEqual(photo.quad, [[0.2, 0.1], [0.8, 0.1], [0.8, 0.9], [0.2, 0.9]])
        self.assertNotEqual(grabbed.path.name, photo.path.name)

        grabbed2 = helper.grab()
        self.assertEqual(grabbed2.path.name, "frame-3.jpg")
        self.assertNotIn(grabbed2.path.name, {grabbed.path.name, photo.path.name})

        helper.stop()
        self.assertIsNone(helper.latest_frame())

        helper.close()
        self.assertFalse(folder.exists())
        self.assertTrue(self.mux.phones[0].stopped.is_set())
        # close() is idempotent
        helper.close()
        helper.close()

    def test_start_different_device_closes_old_connection_first(self):
        self.mux.devices.append(
            {"DeviceID": 3, "Properties": {"ConnectionType": "USB", "SerialNumber": "FAKE-USB-3"}}
        )
        with self.make_helper() as helper:
            devices = helper.list_devices()
            self.assertEqual([d.id for d in devices], ["usbmux:2", "usbmux:3"])
            helper.start(devices[0])
            first_phone = self.mux.phones[0]
            helper.start(devices[1])
            self.assertTrue(first_phone.peer_closed.wait(timeout=2.0))
            self.assertEqual(len(self.mux.connect_requests), 2)
            self.assertEqual([req[0] for req in self.mux.connect_requests], [2, 3])

    def test_version_mismatch(self):
        self.mux.phone_config = {"mode": "version"}
        with self.make_helper() as helper:
            device = helper.list_devices()[0]
            with self.assertRaisesRegex(cc.CameraError, "version 2"):
                helper.start(device)

        self.mux.phone_config = {"mode": "hello_wrong_version"}
        with self.make_helper() as helper:
            device = helper.list_devices()[0]
            with self.assertRaisesRegex(cc.CameraError, "different version"):
                helper.start(device)

    def test_busy_on_hello_and_immediate_busy(self):
        for mode, pattern in (
            ("busy", "Another Mac is already using QwikCap Camera"),
            ("busy_immediate", "already connected to another Mac"),
        ):
            with self.subTest(mode=mode):
                self.mux.phone_config = {"mode": mode}
                with self.make_helper() as helper:
                    device = helper.list_devices()[0]
                    with self.assertRaisesRegex(cc.CameraError, pattern):
                        helper.start(device)

    def test_phone_error_message_passed_through_and_bounded(self):
        self.mux.phone_config = {"mode": "start_error", "error_message": "Camera access is off in Settings."}
        with self.make_helper() as helper:
            device = helper.list_devices()[0]
            with self.assertRaisesRegex(cc.CameraError, "Camera access is off in Settings"):
                helper.start(device)

        long_msg = "E" * 500
        self.mux.phone_config = {"mode": "grab_error", "error_message": long_msg}
        with self.make_helper() as helper:
            device = helper.list_devices()[0]
            helper.start(device)
            with self.assertRaises(cc.CameraError) as ctx:
                helper.grab()
            self.assertEqual(str(ctx.exception), "E" * 300)

    def test_interrupted_and_resumed_notice(self):
        self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
        with self.make_helper() as helper:
            device = helper.list_devices()[0]
            self.assertIsNone(helper.notice())
            helper.start(device)
            self.assertIsNone(helper.notice())

            phone = self.mux.phones[0]
            phone.push_interrupted("QwikCap Camera moved to the background.")
            notice = self.wait_for(lambda: helper.notice(), "interrupted notice not set")
            self.assertEqual(notice, "QwikCap Camera moved to the background.")

            phone.push_resumed()
            self.wait_for(lambda: helper.notice() is None, "resumed did not clear notice")
            self.assertIsNone(helper.notice())

    def test_disconnect_mid_grab_and_reconnect(self):
        self.mux.phone_config = {"mode": "disconnect_mid_grab", "partial_payload": True, "emit_preview_suite": False}
        expected = "The iPhone was disconnected. Plug in the cable and open QwikCap Camera."
        with self.make_helper() as helper:
            device = helper.list_devices()[0]
            helper.start(device)
            with self.assertRaises(cc.CameraError) as ctx:
                helper.grab()
            self.assertEqual(str(ctx.exception), expected)

            # Later commands fail the same way until start() reconnects.
            with self.assertRaises(cc.CameraError) as ctx2:
                helper.capture()
            self.assertEqual(str(ctx2.exception), expected)
            with self.assertRaises(cc.CameraError) as ctx3:
                helper.stop()
            self.assertEqual(str(ctx3.exception), expected)

            # Reconnecting via start() recovers cleanly.
            self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
            helper.start(device)
            photo = helper.grab()
            self.assertTrue(photo.path.is_file())

    def test_oversized_header_and_size_raise_and_close_connection(self):
        for mode in ("oversized_header", "zero_header", "oversized_size", "negative_size", "bool_size", "invalid_json"):
            with self.subTest(mode=mode):
                self.mux.phone_config = {"mode": mode, "emit_preview_suite": False}
                with self.make_helper() as helper:
                    device = helper.list_devices()[0]
                    helper.start(device)
                    phone = self.mux.phones[-1]
                    conn = helper._conn
                    with self.assertRaises(cc.CameraError) as ctx:
                        helper.grab()
                    self.assertLessEqual(len(str(ctx.exception)), 300)
                    self.assertTrue(phone.peer_closed.wait(timeout=2.0), f"connection not closed for {mode}")
                    self.assertEqual(conn.sock.fileno(), -1)

    def test_close_sends_stop_while_running_and_is_idempotent(self):
        self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
        helper = self.make_helper()
        folder = helper.folder
        device = helper.list_devices()[0]
        helper.start(device)
        phone = self.mux.phones[0]
        helper.close()
        self.assertTrue(phone.stopped.wait(timeout=2.0))
        self.assertTrue(phone.peer_closed.wait(timeout=2.0))
        self.assertFalse(folder.exists())
        helper.close()

    def test_non_jpeg_grab_payload_rejected_with_no_file_left_behind(self):
        for mode in ("grab_png", "grab_corrupt_jpeg"):
            with self.subTest(mode=mode):
                self.mux.phone_config = {"mode": mode, "emit_preview_suite": False}
                with self.make_helper() as helper:
                    device = helper.list_devices()[0]
                    helper.start(device)
                    with self.assertRaisesRegex(cc.CameraError, "invalid image"):
                        helper.grab()
                    self.assertEqual([path.name for path in helper.folder.iterdir()], [".qwikcap-owner"])


    def test_stop_ignores_the_failed_pending_grab_and_clears_the_preview(self):
        self.mux.phone_config = {"mode": "stop_fails_pending_grab", "emit_preview_suite": False}
        with self.make_helper() as helper:
            helper.start(helper.list_devices()[0])
            self.mux.phones[-1].push_preview()
            self.wait_for(helper.latest_frame, "no preview frame")
            helper.stop()
            self.assertIsNone(helper.latest_frame())
            self.assertIsNone(helper.notice())

    def test_usb_watchdog_closes_the_link_when_the_phone_leaves_the_cable(self):
        self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
        with patch.object(pc, "USB_WATCH_SECONDS", 0.05), self.make_helper() as helper:
            helper.start(helper.list_devices()[0])
            phone = self.mux.phones[-1]
            with self.mux._lock:
                self.mux.devices = [{"DeviceID": 2, "Properties": {"ConnectionType": "Network"}}]
            self.assertTrue(phone.peer_closed.wait(timeout=3.0))
            with self.assertRaises(cc.CameraError) as ctx:
                helper.grab()
            self.assertEqual(str(ctx.exception), pc.DISCONNECTED_MESSAGE)

    def test_usb_watchdog_closes_the_link_when_usbmuxd_stops_answering(self):
        self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
        with patch.object(pc, "USB_WATCH_SECONDS", 0.05), self.make_helper() as helper:
            helper.start(helper.list_devices()[0])
            phone = self.mux.phones[-1]
            self.mux.bad_list_reply = b"garbage-garbage-"
            self.assertTrue(phone.peer_closed.wait(timeout=3.0))

    def test_a_payload_on_a_message_that_never_carries_one_closes_the_link(self):
        self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
        with self.make_helper() as helper:
            helper.start(helper.list_devices()[0])
            phone = self.mux.phones[-1]
            phone.emit({"event": "pong", "size": 3}, b"abc")
            self.assertTrue(phone.peer_closed.wait(timeout=2.0))

    def test_a_flood_of_unrequested_messages_closes_the_link(self):
        self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
        with self.make_helper() as helper:
            helper.start(helper.list_devices()[0])
            phone = self.mux.phones[-1]
            try:
                for _ in range(pc.MAX_QUEUED_EVENTS + 8):
                    phone.emit({"event": "pong"})
            except OSError:
                pass
            self.assertTrue(phone.peer_closed.wait(timeout=2.0))
            with self.assertRaises(cc.CameraError):
                helper.grab()

    def test_start_error_on_reused_connection_cleans_up_and_allows_reconnect(self):
        self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
        with self.make_helper() as helper:
            device = helper.list_devices()[0]
            helper.start(device)
            first_phone = self.mux.phones[0]
            first_phone.push_preview()
            self.wait_for(helper.latest_frame, "preview frame did not arrive")
            first_phone.push_interrupted("Camera paused.")
            self.wait_for(helper.notice, "interrupted notice did not arrive")

            # Fail the second start() on the reused connection.
            first_phone.config["mode"] = "start_error"
            first_phone.config["error_message"] = "Camera access is off on the iPhone."
            with self.assertRaisesRegex(cc.CameraError, "Camera access is off"):
                helper.start(device)

            self.assertIsNone(helper._conn)
            self.assertIsNone(helper._device_id)
            self.assertIsNone(helper.latest_frame())
            self.assertIsNone(helper.notice())
            self.assertTrue(first_phone.peer_closed.wait(timeout=2.0))

            # A subsequent start() opens a fresh connection cleanly.
            helper.start(device)
            self.assertEqual(len(self.mux.connect_requests), 2)
            photo = helper.grab()
            self.assertTrue(photo.path.is_file())

    def test_malformed_xml_from_usbmuxd_is_a_protocol_error(self):
        body = b"<?xml version='1.0'?><plist><dict><key>DeviceList</key>"
        self.mux.bad_list_reply = USBMUX_HEADER.pack(USBMUX_HEADER.size + len(body), 1, 8, 1) + body
        with self.make_helper() as helper:
            self.assertEqual(helper.list_devices(), [])

    def test_restarting_on_the_same_link_clears_an_old_pause_notice(self):
        self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
        with self.make_helper() as helper:
            device = helper.list_devices()[0]
            helper.start(device)
            self.mux.phones[-1].push_interrupted("QwikCap Camera left the screen.")
            self.wait_for(helper.notice, "no notice")
            helper.start(device)
            self.assertIsNone(helper.notice())

    def test_nothing_is_written_after_close_starts(self):
        self.mux.phone_config = {"mode": "ok", "emit_preview_suite": False}
        helper = self.make_helper()
        helper.start(helper.list_devices()[0])
        folder = helper.folder
        with helper._close_lock:
            helper._closed = True
        with self.assertRaisesRegex(cc.CameraError, "closed"):
            helper.grab()
        self.assertEqual([path.name for path in folder.iterdir()], [".qwikcap-owner"])
        helper._closed = False
        helper.close()
        self.assertFalse(folder.exists())


if __name__ == "__main__":
    unittest.main()


class PhoneCameraTcpTests(PhoneCameraTests):
    """The same tests over loopback TCP, the way QwikCap reaches Apple Mobile Device Service on Windows."""
    TCP = True


class UsbmuxAddressTests(unittest.TestCase):
    def test_default_address_matches_the_platform(self):
        with patch.object(pc.os, "name", "nt"):
            self.assertEqual(pc.default_usbmux_address(), ("127.0.0.1", 27015))
        with patch.object(pc.os, "name", "posix"):
            self.assertEqual(pc.default_usbmux_address(), "/var/run/usbmuxd")

    def test_usbmuxd_is_only_reached_on_loopback(self):
        for address in (("192.168.1.20", 27015), ("0.0.0.0", 27015), ("localhost", 27015), ("127.0.0.1", 0)):
            with self.subTest(address=address), self.assertRaises(ValueError):
                pc.PhoneCameraHelper(socket_path=address)

    def test_windows_service_message_names_the_apple_devices_app(self):
        with patch.object(pc.os, "name", "nt"):
            self.assertIn("Apple Devices app", pc._service_message())
