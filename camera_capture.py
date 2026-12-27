"""Live camera access through a local camera helper process.

On a Mac the helper is native_camera.swift (AVFoundation). On Windows it is camera_helper.py
(Media Foundation through OpenCV), bundled as QwikCapCamera.exe. Both speak the same JSON
lines: they list cameras, stream small preview frames with the page outline they see, read
full-resolution frames from the live video stream, and take full-resolution still photos.

Preview frames stay in memory. A captured photo or grabbed video frame is written
only inside this object's private folder and the caller deletes it once the page
is prepared; ``close`` removes the folder. Nothing is logged, and helper messages
carry no document text.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from importlib import util as import_util
import io
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from PIL import Image

from private_files import make_private_dir, remove_private_dir

ROOT = Path(__file__).resolve().parent
MAX_EVENT_BYTES = 8 * 1024 * 1024
MAX_PREVIEW_SIDE = 2000
READY_TIMEOUT = 90       # the first uncompiled run builds the Swift helper
COMMAND_TIMEOUT = 15
START_TIMEOUT = 60       # includes the first-run camera permission prompt
CAPTURE_TIMEOUT = 25


class CameraError(RuntimeError):
    """The camera or its helper is unavailable or reported a problem."""


@dataclass(frozen=True)
class CameraDevice:
    id: str
    name: str
    kind: str   # "usb-phone", "continuity", "builtin" or "external"
    wired: bool = False


@dataclass(frozen=True)
class PreviewFrame:
    image: Image.Image
    quad: list | None
    sequence: int


@dataclass(frozen=True)
class CapturedPhoto:
    path: Path
    width: int
    height: int
    quad: list | None


WINDOWS_HELPER = Path("camera") / "QwikCapCamera.exe"   # inside the Windows app's _internal folder
DOCUMENT_CAMERA_WORDS = ("document", "doc cam", "doccam", "visualizer", "visualiser", "ipevo", "czur",
                         "okiocam", "hovercam", "elmo", "aver", "joyusing", "inswan", "scanner")


def _windows_helper_command() -> list[str] | None:
    # The Windows download ships the helper inside the app folder (QwikCap/_internal/camera).
    here = Path(sys.executable).resolve().parent
    for base in (ROOT, here / "_internal", Path(getattr(sys, "_MEIPASS", ROOT))):
        bundled = base / WINDOWS_HELPER
        if bundled.is_file():
            return [str(bundled)]
    script = ROOT / "camera_helper.py"
    if (not getattr(sys, "frozen", False) and script.is_file()
            and import_util.find_spec("cv2") is not None and import_util.find_spec("numpy") is not None):
        return [sys.executable, str(script)]
    return None


def helper_command(cache_dir: Path) -> list[str] | None:
    """The command that runs the helper, or None where live capture is unsupported."""
    if sys.platform == "win32":
        return _windows_helper_command()
    if sys.platform != "darwin":
        return None
    binary = ROOT / "native_camera"
    if binary.is_file() and os.access(binary, os.X_OK):
        return [str(binary)]
    swift = shutil.which("swift")
    source = ROOT / "native_camera.swift"
    if swift and source.is_file():
        return [swift, "-module-cache-path", str(cache_dir), str(source)]
    return None


def camera_supported() -> bool:
    return helper_command(Path(tempfile.gettempdir())) is not None


def is_document_camera(name: str) -> bool:
    name = name.casefold()
    return any(word in name for word in DOCUMENT_CAMERA_WORDS)


def preferred_device(devices: list[CameraDevice]) -> CameraDevice | None:
    """Prefer a wired iPhone, then a USB document camera, then another USB camera, then a built-in one."""
    ranked = ranked_devices(devices)
    return ranked[0] if ranked else None


def ranked_devices(devices: list[CameraDevice]) -> list[CameraDevice]:
    """All devices, best first, in the order ``preferred_device`` picks them."""
    def rank(device: CameraDevice):
        if device.kind == "usb-phone":
            tier = 0
        elif device.kind == "continuity" or any(word in device.name.casefold() for word in ("iphone", "ipad")):
            tier = 1
        elif device.kind == "external":
            tier = 2
        elif device.kind == "builtin":
            tier = 3
        else:
            tier = 4
        return (tier, not is_document_camera(device.name), device.name.casefold())
    return sorted(devices, key=rank)


def _quad(value) -> list | None:
    if value is None:
        return None
    try:
        points = [[float(x), float(y)] for x, y in value]
    except (TypeError, ValueError):
        return None
    if len(points) != 4 or not all(-.05 <= v <= 1.05 for point in points for v in point):
        return None
    return points


class CameraHelper:
    """One running helper process. Methods block; call them off the UI thread."""

    def __init__(self, command: list[str] | None = None):
        self.folder = make_private_dir("qwikcap-camera-")
        command = command or helper_command(self.folder / "swift-cache")
        if not command:
            self._remove_folder()
            raise CameraError("Live camera capture is not available on this computer. Scan the forms and use Add documents.")
        self._events: queue.Queue = queue.Queue()
        self._frame: PreviewFrame | None = None
        self._frame_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._command_lock = threading.Lock()
        self._captures = 0
        self._closed = False
        self._notice: str | None = None
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {"start_new_session": True}
        try:
            self._process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL, **options)
        except OSError as exc:
            self._remove_folder()
            raise CameraError("The camera helper could not be started.") from exc
        self._reader = threading.Thread(target=self._read, name="QwikCapCameraReader", daemon=True)
        self._reader.start()
        try:
            self._wait({"ready"}, READY_TIMEOUT)
        except CameraError:
            self.close()
            raise

    # -- process I/O -----------------------------------------------------------------

    def _read(self):
        stream = self._process.stdout
        sequence = 0
        try:
            while True:
                line = stream.readline(MAX_EVENT_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_EVENT_BYTES or not line.endswith(b"\n"):
                    # Oversized message: skip the rest of it rather than buffering it.
                    while line and not line.endswith(b"\n"):
                        line = stream.readline(MAX_EVENT_BYTES)
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("event") == "frame":
                    frame = self._decode_frame(event, sequence + 1)
                    if frame is not None:
                        sequence += 1
                        with self._frame_lock:
                            self._frame = frame
                    continue
                if event.get("event") == "error" and event.get("code") == "camera":
                    # The camera went away on its own (for example, the USB cable came out).
                    self._notice = str(event.get("message") or "The camera stopped.")[:300]
                    continue
                self._events.put(event)
        except (OSError, ValueError):
            pass
        finally:
            self._events.put({"event": "exit"})

    @staticmethod
    def _decode_frame(event, sequence) -> PreviewFrame | None:
        try:
            data = base64.b64decode(event["jpeg"], validate=True)
            with Image.open(io.BytesIO(data)) as source:
                if source.format != "JPEG" or max(source.size) > MAX_PREVIEW_SIDE:
                    return None
                image = source.convert("RGB")
        except (KeyError, TypeError, ValueError, OSError, Image.DecompressionBombError):
            return None
        return PreviewFrame(image, _quad(event.get("quad")), sequence)

    def _send(self, command: dict):
        data = (json.dumps(command, ensure_ascii=True) + "\n").encode()
        with self._send_lock:
            try:
                self._process.stdin.write(data)
                self._process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise CameraError("The camera helper stopped. Close and reopen camera capture.") from exc

    def _wait(self, kinds: set[str], timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CameraError("The camera did not respond in time. Check that it is connected and not in use by another app.")
            try:
                event = self._events.get(timeout=remaining)
            except queue.Empty:
                continue
            kind = event.get("event")
            if kind in kinds:
                return event
            if kind == "error":
                raise CameraError(str(event.get("message") or "The camera reported a problem.")[:300])
            if kind == "exit":
                self._events.put(event)
                raise CameraError("The camera helper stopped. Close and reopen camera capture.")

    def _drain(self):
        """Drop stale events (for example, a late error from an earlier command)."""
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                return
            if event.get("event") == "exit":
                self._events.put(event)
                return

    # -- commands --------------------------------------------------------------------

    def list_devices(self) -> list[CameraDevice]:
        with self._command_lock:
            self._drain()
            self._send({"cmd": "list"})
            event = self._wait({"devices"}, COMMAND_TIMEOUT)
        devices = []
        for item in event.get("devices", [])[:32]:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("name"), str):
                devices.append(CameraDevice(
                    item["id"][:200],
                    item["name"][:120],
                    str(item.get("kind", "external"))[:20],
                    wired=item.get("wired") is True,
                ))
        return devices

    def start(self, device: CameraDevice, preview_width: int = 960) -> dict:
        with self._command_lock:
            self._drain()
            with self._frame_lock:
                self._frame = None
            self._notice = None
            self._send({"cmd": "start", "device": device.id, "previewWidth": int(preview_width)})
            event = self._wait({"started"}, START_TIMEOUT)
        return {
            "photoWidth": event.get("photoWidth"),
            "photoHeight": event.get("photoHeight"),
            "videoWidth": event.get("videoWidth"),
            "videoHeight": event.get("videoHeight"),
        }

    def latest_frame(self) -> PreviewFrame | None:
        with self._frame_lock:
            return self._frame

    def notice(self) -> str | None:
        return self._notice

    def capture(self) -> CapturedPhoto:
        return self._take("capture", "captured", "capture")

    def grab(self) -> CapturedPhoto:
        return self._take("grab", "grabbed", "frame")

    def _take(self, command: str, expected_event: str, prefix: str) -> CapturedPhoto:
        with self._command_lock:
            self._drain()
            self._captures += 1
            path = self.folder / f"{prefix}-{self._captures}.jpg"
            self._send({"cmd": command, "path": str(path)})
            event = self._wait({expected_event}, CAPTURE_TIMEOUT)
        if event.get("path") != str(path) or not path.is_file():
            path.unlink(missing_ok=True)
            raise CameraError("The camera returned an unexpected photo.")
        return CapturedPhoto(path, int(event.get("width") or 0), int(event.get("height") or 0), _quad(event.get("quad")))

    def stop(self):
        with self._command_lock:
            self._drain()
            self._send({"cmd": "stop"})
            self._wait({"stopped"}, COMMAND_TIMEOUT)
        self._notice = None
        with self._frame_lock:
            self._frame = None

    def close(self):
        """Release the camera, end the helper and delete every photo it wrote."""
        if self._closed:
            return
        self._closed = True
        process = getattr(self, "_process", None)
        if process is not None:
            try:
                with self._send_lock:
                    process.stdin.write(b'{"cmd":"quit"}\n')
                    process.stdin.flush()
                    process.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            reader = getattr(self, "_reader", None)
            if reader is not None:
                reader.join(timeout=2)
            if not (reader is not None and reader.is_alive()):
                try:
                    process.stdout.close()
                except (OSError, ValueError):
                    pass
        self._remove_folder()

    def _remove_folder(self):
        remove_private_dir(self.folder)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
