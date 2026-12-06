"""Live camera access to a wired iPhone over USB through usbmuxd.

Talks to the QwikCap Camera iPhone app strictly over the USB cable via the local
usbmuxd service (see docs/USB_CAMERA_PROTOCOL.md): the /var/run/usbmuxd socket on a Mac,
and Apple Mobile Device Service on 127.0.0.1:27015 on Windows (installed with Apple's
Apple Devices app or iTunes). Network-paired devices are never listed and never connected.

Preview frames stay in memory. A captured photo or grabbed video frame is
written only inside this object's private 0700 folder as a 0600 file and the
caller deletes it once the page is prepared; ``close`` removes the folder.
Nothing is logged or printed, and messages carry no document text.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import plistlib
import queue
import socket
import struct
import threading
import time
from xml.parsers.expat import ExpatError

from PIL import Image

from camera_capture import CameraDevice, CameraError, CapturedPhoto, PreviewFrame, _quad
from private_files import make_private_dir, remove_private_dir, write_private_file

DEFAULT_SOCKET_PATH = "/var/run/usbmuxd"
WINDOWS_USBMUXD = ("127.0.0.1", 27015)
LOOPBACK_HOSTS = ("127.0.0.1", "::1")
DEFAULT_PORT = 61733
PROTOCOL_VERSION = 1
DEFAULT_PREVIEW_WIDTH = 960
MIN_PREVIEW_WIDTH = 160
MAX_PREVIEW_WIDTH = 1600
DEFAULT_FPS = 5

USBMUX_VERSION = 1
USBMUX_TYPE_PLIST = 8
USBMUX_HEADER = struct.Struct("<IIII")
MAX_USBMUX_BYTES = 1 * 1024 * 1024
MAX_USB_DEVICES = 32

FRAME_HEADER = struct.Struct("!I")
MAX_HEADER_BYTES = 65536
MAX_PAYLOAD_BYTES = 41943040
MAX_PREVIEW_SIDE = 2000
RECV_CHUNK = 65536

USBMUX_TIMEOUT = 5
HELLO_TIMEOUT = 5
START_TIMEOUT = 20
GRAB_TIMEOUT = 10
CAPTURE_TIMEOUT = 15
STOP_TIMEOUT = 5
USB_WATCH_SECONDS = 3.0   # how often an open link checks that the phone is still on the USB cable
MAX_QUEUED_EVENTS = 64
PAYLOAD_EVENTS = {"frame", "grabbed", "captured"}

DISCONNECTED_MESSAGE = "The iPhone was disconnected. Plug in the cable and open QwikCap Camera."
APP_CLOSED_MESSAGE = "Open the QwikCap Camera app on the iPhone, keep it on screen, then try again."


class _Disconnected(Exception):
    """The peer closed the stream or the socket reset."""


class _ProtocolError(Exception):
    """A message header, size or encoding violated the protocol."""


def _clean_message(value, fallback: str) -> str:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text[:300]
    return fallback[:300]


def _opt_int(value) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _positive_int(value) -> int | None:
    number = _opt_int(value)
    return number if number is not None and number > 0 else None


def _usb_device(device_id: int) -> CameraDevice:
    return CameraDevice(
        id=f"usbmux:{device_id}",
        name="iPhone (USB cable)",
        kind="usb-phone",
        wired=True,
    )


def _parse_device_id(device: CameraDevice) -> int:
    if not isinstance(device, CameraDevice) or not isinstance(device.id, str):
        raise CameraError("Select an iPhone connected by USB cable.")
    prefix = "usbmux:"
    if not device.id.startswith(prefix):
        raise CameraError("Select an iPhone connected by USB cable.")
    raw = device.id[len(prefix):]
    if not raw or not raw.isascii() or not raw.isdigit():
        raise CameraError("Select an iPhone connected by USB cable.")
    return int(raw)


def _usbmux_port(port: int) -> int:
    return struct.unpack("<H", struct.pack(">H", port))[0]


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    if count == 0:
        return b""
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(min(count - len(buf), RECV_CHUNK))
        if not chunk:
            raise _Disconnected()
        buf.extend(chunk)
    return bytes(buf)


def _send_usbmux(sock: socket.socket, body: dict, tag: int) -> dict:
    payload = plistlib.dumps(body, fmt=plistlib.FMT_XML)
    header = USBMUX_HEADER.pack(
        USBMUX_HEADER.size + len(payload),
        USBMUX_VERSION,
        USBMUX_TYPE_PLIST,
        tag,
    )
    sock.sendall(header + payload)
    raw_header = _recv_exact(sock, USBMUX_HEADER.size)
    length, version, msg_type, reply_tag = USBMUX_HEADER.unpack(raw_header)
    if (
        length < USBMUX_HEADER.size
        or length > MAX_USBMUX_BYTES
        or version != USBMUX_VERSION
        or msg_type != USBMUX_TYPE_PLIST
        or reply_tag != tag
    ):
        raise _ProtocolError("The iPhone USB service sent an unexpected reply.")
    raw_body = _recv_exact(sock, length - USBMUX_HEADER.size)
    try:
        reply = plistlib.loads(raw_body)
    except (plistlib.InvalidFileException, ValueError, TypeError, ExpatError) as exc:
        raise _ProtocolError("The iPhone USB service sent an unreadable reply.") from exc
    if not isinstance(reply, dict):
        raise _ProtocolError("The iPhone USB service sent an unexpected reply.")
    return reply


def default_usbmux_address():
    """Where this computer's usbmuxd listens: a Unix socket on a Mac, loopback TCP on Windows."""
    return WINDOWS_USBMUXD if os.name == "nt" else DEFAULT_SOCKET_PATH


def _usbmux_address(address):
    if address is None:
        return default_usbmux_address()
    if isinstance(address, tuple):
        host, port = address
        if host not in LOOPBACK_HOSTS or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("usbmuxd must be reached on this computer's loopback address.")
        return (host, port)
    return str(address)


def _usbmux_socket(address) -> socket.socket:
    """A connected socket to usbmuxd. Never leaves this computer."""
    if isinstance(address, tuple):
        family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
    else:
        family = getattr(socket, "AF_UNIX", None)
        if family is None:
            raise OSError("Unix sockets are not available here.")
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(USBMUX_TIMEOUT)
        sock.connect(address)
    except BaseException:
        sock.close()
        raise
    return sock


def _query_usb_device_ids(socket_path) -> list[int]:
    sock = _usbmux_socket(socket_path)
    try:
        reply = _send_usbmux(
            sock,
            {
                "MessageType": "ListDevices",
                "ClientVersionString": "qwikcap",
                "ProgName": "qwikcap",
            },
            tag=1,
        )
    finally:
        sock.close()
    raw_list = reply.get("DeviceList")
    if not isinstance(raw_list, list):
        raise _ProtocolError("The iPhone USB service sent an unexpected device list.")
    ids: list[int] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        device_id = entry.get("DeviceID")
        props = entry.get("Properties")
        if (
            isinstance(device_id, int)
            and not isinstance(device_id, bool)
            and device_id >= 0
            and isinstance(props, dict)
            and props.get("ConnectionType") == "USB"
        ):
            ids.append(device_id)
            if len(ids) >= MAX_USB_DEVICES:
                break
    return ids


def _connect_usbmux(socket_path, device_id: int, port: int) -> socket.socket:
    if not (1 <= port <= 65535):
        raise CameraError("The USB camera port setting is invalid.")
    try:
        sock = _usbmux_socket(socket_path)
    except OSError as exc:
        raise CameraError(_service_message()) from exc
    try:
        reply = _send_usbmux(
            sock,
            {
                "MessageType": "Connect",
                "DeviceID": device_id,
                "PortNumber": _usbmux_port(port),
                "ClientVersionString": "qwikcap",
                "ProgName": "qwikcap",
            },
            tag=1,
        )
    except (OSError, _Disconnected, _ProtocolError) as exc:
        sock.close()
        raise CameraError("Could not connect to the iPhone over USB. Reconnect the cable and try again.") from exc
    except BaseException:
        sock.close()
        raise
    if reply.get("MessageType") != "Result":
        sock.close()
        raise CameraError("Could not connect to the iPhone over USB. Reconnect the cable and try again.")
    number = _opt_int(reply.get("Number"))
    if number == 0:
        sock.settimeout(None)
        return sock
    sock.close()
    if number == 3:
        raise CameraError(APP_CLOSED_MESSAGE)
    raise CameraError("Could not connect to the iPhone over USB. Unlock the phone, trust this computer, and try again.")


def _service_message() -> str:
    if os.name == "nt":
        return ("Could not reach Apple's iPhone USB service. Install the Apple Devices app from the "
                "Microsoft Store, reconnect the cable and try again.")
    return "Could not reach the iPhone USB service. Reconnect the cable and try again."


def _validate_jpeg(payload: bytes | None) -> tuple[int, int]:
    if not payload or len(payload) < 2 or payload[:2] != b"\xff\xd8":
        raise CameraError("The iPhone returned an invalid image.")
    try:
        with Image.open(io.BytesIO(payload)) as source:
            if source.format != "JPEG":
                raise CameraError("The iPhone returned an invalid image.")
            width, height = source.size
            source.verify()
    except CameraError:
        raise
    except (OSError, ValueError, TypeError, Image.DecompressionBombError) as exc:
        raise CameraError("The iPhone returned an invalid image.") from exc
    return width, height


def _write_private_file(folder: Path, name: str, data: bytes) -> Path:
    try:
        return write_private_file(folder, name, data)
    except OSError as exc:
        raise CameraError("Could not save the photo from the iPhone.") from exc


class _Connection:
    """One live raw stream over usbmuxd with its dedicated reader thread."""

    def __init__(self, sock: socket.socket, on_frame, on_notice):
        self.sock = sock
        self._on_frame = on_frame
        self._on_notice = on_notice
        self.events: queue.Queue[tuple[dict, bytes | None]] = queue.Queue(maxsize=MAX_QUEUED_EVENTS)
        self.ended = threading.Event()   # set once the link is closed, for the USB watchdog
        self.send_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.dead = False
        self.closing = False
        self.terminal_error: str | None = None
        self.reader = threading.Thread(
            target=self._read,
            name="QwikCapPhoneCameraReader",
            daemon=True,
        )

    def start_reader(self):
        self.reader.start()

    def _close_socket(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def _put_closed(self, msg: str):
        """Queue the end-of-link marker even if the queue is full (oldest events are dropped)."""
        self.ended.set()
        while True:
            try:
                self.events.put_nowait(({"event": "_closed", "message": msg}, None))
                return
            except queue.Full:
                try:
                    self.events.get_nowait()
                except queue.Empty:
                    pass

    def _finish(self, error_message: str):
        with self.state_lock:
            if not self.dead:
                self.dead = True
                if self.terminal_error is None:
                    self.terminal_error = error_message[:300]
            msg = self.terminal_error or DISCONNECTED_MESSAGE
        self._close_socket()
        self._put_closed(msg)

    def _read(self):
        try:
            while True:
                raw_len = _recv_exact(self.sock, FRAME_HEADER.size)
                (header_len,) = FRAME_HEADER.unpack(raw_len)
                if header_len < 1 or header_len > MAX_HEADER_BYTES:
                    self._finish("The iPhone sent a message outside the allowed size.")
                    return
                raw_header = _recv_exact(self.sock, header_len)
                try:
                    event = json.loads(raw_header.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    self._finish("The iPhone sent an unreadable message.")
                    return
                if not isinstance(event, dict):
                    self._finish("The iPhone sent an unexpected message.")
                    return
                payload: bytes | None = None
                if "size" in event:
                    size = event["size"]
                    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > MAX_PAYLOAD_BYTES:
                        self._finish("The iPhone sent an image outside the allowed size.")
                        return
                    payload = _recv_exact(self.sock, size)
                kind = event.get("event")
                if payload is not None and kind not in PAYLOAD_EVENTS:
                    self._finish("The iPhone sent an unexpected message.")
                    return
                if kind == "frame":
                    self._on_frame(self, event, payload)
                    continue
                if kind == "interrupted":
                    text = _clean_message(event.get("reason"), "The iPhone camera paused.")
                    self._on_notice(self, text)
                    continue
                if kind == "resumed":
                    self._on_notice(self, None)
                    continue
                try:
                    self.events.put_nowait((event, payload))
                except queue.Full:
                    self._finish("The iPhone sent more messages than expected.")
                    return
        except (_Disconnected, OSError):
            self._finish(DISCONNECTED_MESSAGE)

    def _pop_error_before_closed(self) -> str | None:
        """If the phone sent an error event (such as busy) right before closing, surface it."""
        kept: list[tuple[dict, bytes | None]] = []
        found: str | None = None
        while True:
            try:
                item = self.events.get_nowait()
            except queue.Empty:
                break
            event = item[0]
            if found is None and event.get("event") == "error":
                found = _clean_message(event.get("message"), "The iPhone reported a problem.")
                continue
            if event.get("event") == "_closed":
                kept.append(item)
        for item in kept:
            self._put_closed(item[0].get("message") or DISCONNECTED_MESSAGE)
        return found

    def send(self, command: dict):
        header = json.dumps(command, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        if len(header) < 1 or len(header) > MAX_HEADER_BYTES:
            raise CameraError("The camera command was too large to send.")
        packet = FRAME_HEADER.pack(len(header)) + header
        with self.send_lock:
            with self.state_lock:
                err = (self.terminal_error or DISCONNECTED_MESSAGE) if self.dead else None
            if err is not None:
                queued_error = self._pop_error_before_closed()
                raise CameraError(queued_error or err)
            try:
                self.sock.sendall(packet)
            except OSError as exc:
                self._close_socket()
                if self.reader.is_alive() and self.reader is not threading.current_thread():
                    self.reader.join(timeout=0.2)
                queued_error = self._pop_error_before_closed()
                with self.state_lock:
                    if not self.dead:
                        self.dead = True
                        if self.terminal_error is None:
                            self.terminal_error = DISCONNECTED_MESSAGE
                    err = self.terminal_error or DISCONNECTED_MESSAGE
                raise CameraError(queued_error or err) from exc

    def close(self, send_stop: bool = False):
        with self.state_lock:
            already_dead = self.dead
            self.closing = True
            self.dead = True
            if self.terminal_error is None:
                self.terminal_error = DISCONNECTED_MESSAGE
            msg = self.terminal_error
        if send_stop and not already_dead:
            if self.send_lock.acquire(timeout=0.5):
                try:
                    header = b'{"cmd":"stop"}'
                    packet = FRAME_HEADER.pack(len(header)) + header
                    self.sock.settimeout(0.5)
                    self.sock.sendall(packet)
                except OSError:
                    pass
                finally:
                    self.send_lock.release()
        self._close_socket()
        self._put_closed(msg)
        if self.reader.is_alive() and self.reader is not threading.current_thread():
            self.reader.join(timeout=2.0)


class PhoneCameraHelper:
    """Client for a wired iPhone running QwikCap Camera over usbmuxd.

    Methods block; call them off the UI thread.
    """

    def __init__(self, socket_path=None, port: int = DEFAULT_PORT):
        self._socket_path = _usbmux_address(socket_path)
        self._port = int(port)
        self.folder = make_private_dir("qwikcap-phone-")
        self._conn: _Connection | None = None
        self._device_id: int | None = None
        self._frame: PreviewFrame | None = None
        self._frame_seq = 0
        self._frame_lock = threading.Lock()
        self._notice: str | None = None
        self._notice_lock = threading.Lock()
        self._command_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._captures = 0
        self._closed = False

    # -- reader callbacks ------------------------------------------------------------

    def _handle_frame(self, conn: _Connection, event: dict, payload: bytes | None):
        decoded = self._decode_frame(event, payload)
        if decoded is None:
            return
        image, quad = decoded
        with self._frame_lock:
            if self._conn is conn and not conn.closing:
                self._frame_seq += 1
                self._frame = PreviewFrame(image, quad, self._frame_seq)

    @staticmethod
    def _decode_frame(event: dict, payload: bytes | None):
        if not payload or len(payload) < 2 or payload[:2] != b"\xff\xd8":
            return None
        try:
            with Image.open(io.BytesIO(payload)) as source:
                if source.format != "JPEG" or max(source.size) > MAX_PREVIEW_SIDE:
                    return None
                image = source.convert("RGB")
        except (TypeError, ValueError, OSError, Image.DecompressionBombError):
            return None
        return image, _quad(event.get("quad"))

    def _handle_notice(self, conn: _Connection, text: str | None):
        with self._notice_lock:
            if self._conn is conn and not conn.closing:
                self._notice = text

    # -- event queue helpers ---------------------------------------------------------

    def _wait(self, conn: _Connection, kinds: set[str], timeout: float, *, skip_errors: frozenset = frozenset()) -> tuple[dict, bytes | None]:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CameraError(
                    "The iPhone did not respond in time. Keep QwikCap Camera open on screen and try again."
                )
            try:
                event, payload = conn.events.get(timeout=remaining)
            except queue.Empty:
                continue
            kind = event.get("event")
            if kind in kinds:
                return event, payload
            if kind == "error":
                if event.get("code") in skip_errors:
                    continue
                raise CameraError(_clean_message(event.get("message"), "The iPhone reported a problem."))
            if kind == "_closed":
                conn._put_closed(event.get("message") or DISCONNECTED_MESSAGE)
                raise CameraError(_clean_message(event.get("message"), DISCONNECTED_MESSAGE))

    def _drain(self, conn: _Connection):
        """Drop stale non-terminal events (for example, a late reply from an earlier command)."""
        while True:
            try:
                event, payload = conn.events.get_nowait()
            except queue.Empty:
                return
            if event.get("event") == "_closed":
                conn._put_closed(event.get("message") or DISCONNECTED_MESSAGE)
                return

    def _require_connection(self) -> _Connection:
        if self._closed:
            raise CameraError("The iPhone camera helper is closed.")
        conn = self._conn
        if conn is None:
            raise CameraError("Start the iPhone camera before taking a photo.")
        with conn.state_lock:
            if conn.dead:
                raise CameraError(conn.terminal_error or DISCONNECTED_MESSAGE)
        return conn

    # -- public API ------------------------------------------------------------------

    def list_devices(self) -> list[CameraDevice]:
        try:
            usb_ids = _query_usb_device_ids(self._socket_path)
        except (OSError, _Disconnected, _ProtocolError):
            return []
        return [_usb_device(device_id) for device_id in usb_ids]

    def start(self, device: CameraDevice, preview_width: int = DEFAULT_PREVIEW_WIDTH) -> dict:
        device_id = _parse_device_id(device)
        width = max(MIN_PREVIEW_WIDTH, min(MAX_PREVIEW_WIDTH, int(preview_width)))
        with self._command_lock:
            if self._closed:
                raise CameraError("The iPhone camera helper is closed.")
            existing = self._conn
            if existing is not None and not existing.dead and self._device_id == device_id:
                self._drain(existing)
                with self._frame_lock:
                    self._frame = None
                with self._notice_lock:
                    self._notice = None
                try:
                    existing.send({"cmd": "start", "previewWidth": width, "fps": DEFAULT_FPS})
                    started, _ = self._wait(existing, {"started"}, START_TIMEOUT)
                except CameraError:
                    with self._close_lock:
                        if self._conn is existing:
                            self._conn = None
                    self._device_id = None
                    existing.close(send_stop=not existing.dead)
                    with self._frame_lock:
                        self._frame = None
                    with self._notice_lock:
                        self._notice = None
                    raise
                return {
                    "photoWidth": _opt_int(started.get("photoWidth")),
                    "photoHeight": _opt_int(started.get("photoHeight")),
                    "videoWidth": _opt_int(started.get("videoWidth")),
                    "videoHeight": _opt_int(started.get("videoHeight")),
                }

            if existing is not None:
                self._conn = None
                self._device_id = None
                existing.close(send_stop=not existing.dead)

            with self._frame_lock:
                self._frame = None
            with self._notice_lock:
                self._notice = None

            try:
                usb_ids = _query_usb_device_ids(self._socket_path)
            except (OSError, _Disconnected, _ProtocolError) as exc:
                raise CameraError(_service_message()) from exc
            if device_id not in usb_ids:
                raise CameraError(
                    "That iPhone is not connected over a USB cable. Plug in the cable and try again."
                )

            sock = _connect_usbmux(self._socket_path, device_id, self._port)
            conn = _Connection(sock, self._handle_frame, self._handle_notice)
            with self._close_lock:
                if self._closed:
                    conn.close(send_stop=False)
                    raise CameraError("The iPhone camera helper is closed.")
                self._conn = conn
            conn.start_reader()

            try:
                conn.send({"cmd": "hello", "version": PROTOCOL_VERSION})
                hello, _ = self._wait(conn, {"hello"}, HELLO_TIMEOUT)
                if _opt_int(hello.get("version")) != PROTOCOL_VERSION:
                    raise CameraError(
                        "QwikCap Camera on the iPhone uses a different version. Update both apps and try again."
                    )
                conn.send({"cmd": "start", "previewWidth": width, "fps": DEFAULT_FPS})
                started, _ = self._wait(conn, {"started"}, START_TIMEOUT)
            except CameraError:
                with self._close_lock:
                    if self._conn is conn:
                        self._conn = None
                self._device_id = None
                conn.close(send_stop=False)
                with self._frame_lock:
                    self._frame = None
                with self._notice_lock:
                    self._notice = None
                raise

            self._device_id = device_id
            threading.Thread(target=self._watch_usb, args=(conn, device_id), name="QwikCapPhoneUsbWatch", daemon=True).start()
            return {
                "photoWidth": _opt_int(started.get("photoWidth")),
                "photoHeight": _opt_int(started.get("photoHeight")),
                "videoWidth": _opt_int(started.get("videoWidth")),
                "videoHeight": _opt_int(started.get("videoHeight")),
            }

    def latest_frame(self) -> PreviewFrame | None:
        with self._frame_lock:
            return self._frame

    def notice(self) -> str | None:
        with self._notice_lock:
            return self._notice

    def grab(self) -> CapturedPhoto:
        return self._take("grab", "grabbed", "frame", GRAB_TIMEOUT)

    def capture(self) -> CapturedPhoto:
        return self._take("capture", "captured", "capture", CAPTURE_TIMEOUT)

    def _take(self, command: str, expected_event: str, prefix: str, timeout: float) -> CapturedPhoto:
        with self._command_lock:
            conn = self._require_connection()
            self._drain(conn)
            conn.send({"cmd": command})
            event, payload = self._wait(conn, {expected_event}, timeout)
            img_width, img_height = _validate_jpeg(payload)
            # Nothing is written once close() has started, so its folder removal is always complete.
            with self._close_lock:
                if self._closed:
                    raise CameraError("The iPhone camera helper is closed.")
                self._captures += 1
                path = _write_private_file(self.folder, f"{prefix}-{self._captures}.jpg", payload)
        width = _positive_int(event.get("width")) or img_width
        height = _positive_int(event.get("height")) or img_height
        return CapturedPhoto(path, width, height, _quad(event.get("quad")))

    def stop(self):
        with self._command_lock:
            if self._closed:
                raise CameraError("The iPhone camera helper is closed.")
            conn = self._conn
            if conn is None:
                with self._frame_lock:
                    self._frame = None
                with self._notice_lock:
                    self._notice = None
                return
            with conn.state_lock:
                if conn.dead:
                    raise CameraError(conn.terminal_error or DISCONNECTED_MESSAGE)
            self._drain(conn)
            try:
                conn.send({"cmd": "stop"})
                # A grab or capture that timed out here is failed by the phone before "stopped".
                self._wait(conn, {"stopped"}, STOP_TIMEOUT, skip_errors=frozenset({"capture"}))
            finally:
                with self._frame_lock:
                    self._frame = None
                with self._notice_lock:
                    self._notice = None

    def _watch_usb(self, conn: _Connection, device_id: int):
        """Close the link if the phone is no longer listed on the USB cable (fail closed)."""
        failures = 0
        while not conn.ended.wait(USB_WATCH_SECONDS):
            try:
                listed = device_id in _query_usb_device_ids(self._socket_path)
                failures = 0
            except Exception:
                failures += 1
                listed = failures < 2   # one slow answer is tolerated; two in a row close the link
            if not listed:
                conn._finish(DISCONNECTED_MESSAGE)
                return

    def close(self):
        """Stop the camera if connected, close the socket and remove the private folder."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            conn = self._conn
            self._conn = None
            self._device_id = None
        if conn is not None:
            conn.close(send_stop=True)
        with self._frame_lock:
            self._frame = None
        with self._notice_lock:
            self._notice = None
        self._remove_folder()

    def _remove_folder(self):
        with self._close_lock:
            remove_private_dir(self.folder)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
