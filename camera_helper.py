"""Camera helper for Windows: USB document cameras through Media Foundation.

The Windows counterpart of ``native_camera.swift``. It speaks the same JSON-lines protocol
(see that file), so ``camera_capture.CameraHelper``, the capture window and the
patient-by-patient workflow are the same on Windows and on a Mac.

- Cameras are listed with Media Foundation. Only cameras attached over USB are marked
  wired; network, virtual and phone-link cameras are listed as not wired and are never opened.
- Video is read with OpenCV's Media Foundation backend at the largest size the camera
  delivers (document cameras typically 8 to 13 megapixels).
- The page outline comes from ``page_capture.detect_page``, the same finder the app uses to
  flatten pages.
- A UVC document camera has no separate still-photo path, so "capture" and "grab" both save
  a fresh full-size video frame.

Preview frames stay in memory. A photo is written only to the path the app chose, inside its
private camera folder. Nothing is logged, and messages carry no document text.

Invocation: python camera_helper.py, or the bundled QwikCapCamera.exe. Exits when stdin closes.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Callable

from PIL import Image

PREVIEW_INTERVAL = 0.2         # about five preview frames a second, like the Mac helper
PREVIEW_QUALITY = 60
PHOTO_QUALITY = 92
GRAB_TIMEOUT = 5.0
READ_FAILURES_BEFORE_STOP = 40  # consecutive failed reads before the camera counts as gone
MAX_COMMAND_BYTES = 4096
CAMERA_FOLDER_PREFIX = "qwikcap-camera-"
REQUEST_FPS = 15
# Largest first. The camera keeps the first of these it really delivers, else the largest it gave.
FRAME_SIZES = (
    (4656, 3496), (4208, 3120), (4000, 3000), (3840, 2880), (3264, 2448), (3840, 2160),
    (2592, 1944), (2048, 1536), (1920, 1440), (1920, 1080), (1600, 1200), (1280, 960), (1280, 720),
)
BUILT_IN = re.compile(r"integrated|built[- ]?in|internal|front|rear|\bir\b|facetime", re.I)

START_ERROR = ("The camera could not be opened. Close other apps that use it (Teams, Zoom, the Camera app), "
               "and check Windows Settings > Privacy & security > Camera > Let desktop apps access your camera.")
NOT_WIRED = "This camera is not connected by cable. QwikCap uses wired cameras only."
STOPPED_EARLY = "The camera stopped before the photo was taken."


@dataclass(frozen=True)
class CameraInfo:
    """One camera as the operating system lists it. ``index`` is its OpenCV device index."""
    index: int
    name: str
    link: str     # Media Foundation symbolic link: identifies the device and how it is attached


def device_id(info: CameraInfo) -> str:
    """A short stable id. The symbolic link itself stays inside this process."""
    return "win-" + hashlib.sha256(info.link.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def is_wired(info: CameraInfo) -> bool:
    return info.link.casefold().startswith("\\\\?\\usb#")


def describe(info: CameraInfo) -> dict:
    name = " ".join(info.name.split())[:120] or "USB camera"
    return {"id": device_id(info), "name": name,
            "kind": "builtin" if BUILT_IN.search(name) else "external", "wired": is_wired(info)}


# -- Media Foundation (Windows) ---------------------------------------------------------

_SOURCE_TYPE = "c60ac5fe-252a-478f-a0ef-bc8fa5f7cad3"      # MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE
_SOURCE_TYPE_VIDCAP = "8ac3587a-4ae7-42d8-99e0-0a6013eef90f"  # ..._SOURCE_TYPE_VIDCAP_GUID
_FRIENDLY_NAME = "60d0e559-52f8-4fa2-bbce-acdb34a8ec01"    # MF_DEVSOURCE_ATTRIBUTE_FRIENDLY_NAME
_SYMBOLIC_LINK = "58f0aad8-22bf-4f8a-bb3d-d2c4978c6e2f"    # ..._SOURCE_TYPE_VIDCAP_SYMBOLIC_LINK
# IMFAttributes vtable slots (mfobjects.h): IUnknown 0-2, GetAllocatedString 13, SetGUID 24.
_RELEASE, _GET_ALLOCATED_STRING, _SET_GUID = 2, 13, 24


def media_foundation_cameras() -> list[CameraInfo]:
    """Video capture devices in Media Foundation order, which is OpenCV's MSMF index order."""
    if sys.platform != "win32":
        return []
    import ctypes
    import uuid

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                    ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]

    def guid(text: str) -> GUID:
        value = uuid.UUID(text)
        return GUID(value.fields[0], value.fields[1], value.fields[2], (ctypes.c_ubyte * 8)(*value.bytes[8:]))

    def method(pointer, slot, restype, *argtypes):
        vtable = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        function = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[slot])
        return lambda *args: function(pointer, *args)

    def release(pointer):
        method(pointer, _RELEASE, ctypes.c_ulong)()

    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = ()
    ole32.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
    ole32.CoTaskMemFree.restype = None
    mfplat = ctypes.WinDLL("mfplat")
    mfplat.MFCreateAttributes.argtypes = (ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32)
    mfplat.MFCreateAttributes.restype = ctypes.HRESULT
    mf = ctypes.WinDLL("mf")
    mf.MFEnumDeviceSources.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
                                       ctypes.POINTER(ctypes.c_uint32))
    mf.MFEnumDeviceSources.restype = ctypes.HRESULT

    initialized = ole32.CoInitializeEx(None, 0) >= 0   # COINIT_MULTITHREADED; S_FALSE also needs CoUninitialize
    attributes = ctypes.c_void_p()
    activates = ctypes.POINTER(ctypes.c_void_p)()
    count = ctypes.c_uint32()
    cameras: list[CameraInfo] = []
    key_type, vidcap = guid(_SOURCE_TYPE), guid(_SOURCE_TYPE_VIDCAP)
    key_name, key_link = guid(_FRIENDLY_NAME), guid(_SYMBOLIC_LINK)
    try:
        mfplat.MFCreateAttributes(ctypes.byref(attributes), 1)
        method(attributes, _SET_GUID, ctypes.HRESULT, ctypes.POINTER(GUID), ctypes.POINTER(GUID))(
            ctypes.byref(key_type), ctypes.byref(vidcap))
        mf.MFEnumDeviceSources(attributes, ctypes.byref(activates), ctypes.byref(count))
        for index in range(count.value):
            activate = ctypes.c_void_p(activates[index])
            try:
                values = []
                for key in (key_name, key_link):
                    text = ctypes.c_void_p()
                    length = ctypes.c_uint32()
                    try:
                        method(activate, _GET_ALLOCATED_STRING, ctypes.HRESULT, ctypes.POINTER(GUID),
                               ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32))(
                            ctypes.byref(key), ctypes.byref(text), ctypes.byref(length))
                        values.append(ctypes.wstring_at(text.value, length.value))
                    except OSError:
                        values.append("")
                    finally:
                        if text.value:
                            ole32.CoTaskMemFree(text)
                cameras.append(CameraInfo(index, values[0], values[1]))
            finally:
                release(activate)
    finally:
        if activates:
            ole32.CoTaskMemFree(ctypes.cast(activates, ctypes.c_void_p))
        if attributes.value:
            release(attributes)
        if initialized:
            ole32.CoUninitialize()
    return cameras


# -- frames ------------------------------------------------------------------------------

class OpenCVSource:
    """One opened camera through OpenCV's Media Foundation backend."""

    def __init__(self, index: int | str):
        """``index`` is the camera's device index; a video file path is accepted for tests."""
        os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")   # opens in about a second
        import cv2
        self._cv2 = cv2
        backend = cv2.CAP_MSMF if sys.platform == "win32" and isinstance(index, int) else cv2.CAP_ANY
        self._capture = cv2.VideoCapture(index, backend)
        if not self._capture.isOpened():
            self._capture.release()
            raise OSError("camera not opened")
        self._capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        self._capture.set(cv2.CAP_PROP_FPS, REQUEST_FPS)
        self.size = self._largest_size()

    def _try(self, width: int, height: int) -> tuple[int, int] | None:
        self._capture.set(self._cv2.CAP_PROP_FRAME_WIDTH, width)
        self._capture.set(self._cv2.CAP_PROP_FRAME_HEIGHT, height)
        ok, frame = self._capture.read()
        if not ok or frame is None:
            return None
        return int(frame.shape[1]), int(frame.shape[0])

    def _largest_size(self) -> tuple[int, int]:
        best = None
        for width, height in FRAME_SIZES:
            got = self._try(width, height)
            if got is None:
                continue
            if best is None or got[0] * got[1] > best[0] * best[1]:
                best = got
            if got[0] * got[1] >= .9 * width * height:
                break
        if best is None:
            raise OSError("no frames")
        if self._try(*best) != best:
            raise OSError("size not kept")
        return best

    def grab(self) -> bool:
        return bool(self._capture.grab())

    def retrieve(self) -> Image.Image | None:
        ok, frame = self._capture.retrieve()
        if not ok or frame is None:
            return None
        return Image.fromarray(self._cv2.cvtColor(frame, self._cv2.COLOR_BGR2RGB))

    def release(self):
        self._capture.release()


# -- the helper --------------------------------------------------------------------------

class Helper:
    def __init__(self, output, list_cameras: Callable[[], list[CameraInfo]], open_source: Callable[[int], object],
                 detect: Callable[[Image.Image], object] | None = None):
        if detect is None:
            from page_capture import detect_page as detect
        self._output = output
        self._out_lock = threading.Lock()
        self._list_cameras = list_cameras
        self._open_source = open_source
        self._detect = detect
        self._lock = threading.Lock()          # guards everything below
        self._source = None
        self._reader: threading.Thread | None = None
        self._running = threading.Event()
        self._preview_width = 960
        self._pending: tuple[str, str, int] | None = None   # (path, event, frames still to skip)
        self._pending_timer: threading.Timer | None = None

    # -- output ----------------------------------------------------------------------

    def emit(self, event: dict):
        data = (json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
        with self._out_lock:
            try:
                self._output.write(data)
                self._output.flush()
            except (OSError, ValueError):
                pass

    def fail(self, code: str, message: str):
        self.emit({"event": "error", "code": code, "message": message})

    # -- commands --------------------------------------------------------------------

    def handle(self, line: bytes) -> bool:
        """Runs one command line. Returns False when the helper should exit."""
        try:
            command = json.loads(line) if len(line) <= MAX_COMMAND_BYTES else None
        except ValueError:
            command = None
        if not isinstance(command, dict) or not isinstance(command.get("cmd"), str):
            self.fail("command", "Invalid camera command.")
            return True
        name = command["cmd"]
        if name == "list":
            self.emit({"event": "devices", "devices": [describe(info) for info in self._cameras()]})
        elif name == "start":
            self.start(command.get("device"), command.get("previewWidth"))
        elif name in ("capture", "grab"):
            self.take(command.get("path"), "captured" if name == "capture" else "grabbed")
        elif name == "stop":
            self.stop()
            self.emit({"event": "stopped"})
        elif name == "quit":
            self.stop()
            return False
        else:
            self.fail("command", "Unknown camera command.")
        return True

    def _cameras(self) -> list[CameraInfo]:
        try:
            return list(self._list_cameras())[:32]
        except Exception:
            return []

    def start(self, identifier, width):
        self.stop()
        if not isinstance(identifier, str) or not identifier:
            self.fail("command", "Choose a camera first.")
            return
        try:
            width = int(width) if width is not None else 960
        except (TypeError, ValueError):
            width = 960
        info = next((item for item in self._cameras() if device_id(item) == identifier), None)
        if info is None:
            self.fail("device", "That camera is no longer connected.")
            return
        if not is_wired(info):
            # Network, virtual and phone-link cameras are never opened, even if asked for.
            self.fail("device", NOT_WIRED)
            return
        try:
            source = self._open_source(info.index)
        except Exception:
            self.fail("start", START_ERROR)
            return
        width_px, height_px = source.size
        with self._lock:
            self._source = source
            self._preview_width = min(max(width, 320), 1600)
            self._pending = None
            self._running.set()
            self._reader = threading.Thread(target=self._read, args=(source,), name="QwikCapCameraFrames", daemon=True)
            self._reader.start()
        self.emit({"event": "started", "device": identifier, "videoWidth": width_px, "videoHeight": height_px,
                   "photoWidth": width_px, "photoHeight": height_px})

    def stop(self):
        with self._lock:
            source, reader = self._source, self._reader
            self._source = self._reader = None
            self._running.clear()
            pending = self._take_pending()
        if reader is not None:
            # The reader releases the camera on its way out, so the camera is never released while a
            # read is still in progress on that thread (OpenCV can crash if it is).
            reader.join(timeout=3)
        elif source is not None:
            self._release(source)
        if pending is not None:
            self.fail("capture", STOPPED_EARLY)

    def take(self, path, event: str):
        if not isinstance(path, str) or not os.path.isabs(path) or not path.endswith(".jpg"):
            self.fail("command", "The capture needs an absolute .jpg path.")
            return
        target = Path(path)
        if not target.parent.name.startswith(CAMERA_FOLDER_PREFIX) or not target.parent.is_dir():
            self.fail("command", "The capture must go into the private camera folder.")
            return
        with self._lock:
            if self._source is None or not self._running.is_set():
                running = False
            elif self._pending is not None:
                running = None
            else:
                running = True
                # Skip one frame: the next one read may have been waiting in the camera's buffer.
                self._pending = (path, event, 1)
                timer = threading.Timer(GRAB_TIMEOUT, self._timed_out, args=(path,))
                timer.daemon = True
                self._pending_timer = timer
                timer.start()
        if running is False:
            self.fail("capture", "Start the camera before capturing.")
        elif running is None:
            self.fail("busy", "A photo is already being taken.")

    def _take_pending(self):
        """Clears the pending capture. Call with ``_lock`` held."""
        pending, self._pending = self._pending, None
        if self._pending_timer is not None:
            self._pending_timer.cancel()
            self._pending_timer = None
        return pending

    def _timed_out(self, path):
        with self._lock:
            if self._pending is None or self._pending[0] != path:
                return
            self._take_pending()
        self.fail("capture", "No video frame arrived. Check the camera and try again.")

    # -- frames (reader thread) --------------------------------------------------------

    @staticmethod
    def _release(source):
        try:
            source.release()
        except Exception:
            pass

    def _read(self, source):
        try:
            lost = self._read_frames(source)
        except Exception:   # never leave the app waiting on a reader that died
            lost = self._camera_lost(source)
        finally:
            self._release(source)
        if lost:
            self.fail("camera", "The camera stopped sending pictures. Check its USB cable, then choose it again.")

    def _read_frames(self, source) -> bool:
        """Reads until stopped. Returns True when the camera itself went away."""
        last_preview = 0.0
        failures = 0
        while self._running.is_set():
            try:
                ok = source.grab()
            except Exception:
                ok = False
            if not self._running.is_set():
                return False
            if not ok:
                failures += 1
                if failures >= READ_FAILURES_BEFORE_STOP:
                    return self._camera_lost(source)
                time.sleep(.05)
                continue
            failures = 0
            now = time.monotonic()
            with self._lock:
                pending = self._pending
                if pending is not None and pending[2] > 0:
                    self._pending = (pending[0], pending[1], pending[2] - 1)
                    pending = None
                width = self._preview_width
            preview_due = now - last_preview >= PREVIEW_INTERVAL
            if pending is None and not preview_due:
                continue
            try:
                image = source.retrieve()
            except Exception:
                image = None
            if image is None:
                continue
            if pending is not None:
                with self._lock:
                    if self._pending is None or self._pending[0] != pending[0]:
                        pending = None
                    else:
                        self._take_pending()
                if pending is not None:
                    self._save(image, pending[0], pending[1])
            if preview_due:
                last_preview = now
                self._preview(image, width)
        return False

    def _camera_lost(self, source) -> bool:
        """Forgets a camera that stopped sending frames. The reader releases it and reports it."""
        with self._lock:
            if self._source is not source:
                return False
            self._source = self._reader = None
            self._running.clear()
            pending = self._take_pending()
        if pending is not None:
            self.fail("capture", STOPPED_EARLY)
        return True

    def _quad(self, image: Image.Image):
        try:
            quad = self._detect(image)
        except Exception:
            return None
        return [[round(float(x), 5), round(float(y), 5)] for x, y in quad] if quad else None

    def _preview(self, image: Image.Image, width: int):
        scale = min(1.0, width / max(image.width, 1))
        small = image if scale >= 1 else image.resize(
            (max(1, round(image.width * scale)), max(1, round(image.height * scale))), Image.Resampling.BILINEAR)
        buffer = io.BytesIO()
        small.save(buffer, "JPEG", quality=PREVIEW_QUALITY)
        self.emit({"event": "frame", "jpeg": base64.b64encode(buffer.getvalue()).decode("ascii"),
                   "width": small.width, "height": small.height, "quad": self._quad(small)})

    def _save(self, image: Image.Image, path: str, event: str):
        from private_files import write_private_file
        buffer = io.BytesIO()
        try:
            image.save(buffer, "JPEG", quality=PHOTO_QUALITY)   # Pillow adds no EXIF unless asked
        except (OSError, ValueError):
            self.fail("capture", "The photo could not be encoded.")
            return
        target = Path(path)
        try:
            write_private_file(target.parent, target.name, buffer.getvalue())
        except (OSError, ValueError):
            self.fail("write", "The photo could not be saved to the private capture folder.")
            return
        self.emit({"event": event, "path": path, "width": image.width, "height": image.height,
                   "quad": self._quad(image)})


def main(argv=None, *, stdin=None, stdout=None, list_cameras=None, open_source=None, detect=None) -> int:
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout.buffer
    helper = Helper(stdout, list_cameras or media_foundation_cameras, open_source or OpenCVSource, detect)
    helper.emit({"event": "ready"})
    try:
        while True:
            line = stdin.readline(MAX_COMMAND_BYTES + 1)
            if not line:
                break
            if len(line) > MAX_COMMAND_BYTES and not line.endswith(b"\n"):
                while line and not line.endswith(b"\n"):
                    line = stdin.readline(MAX_COMMAND_BYTES)
                helper.fail("command", "Invalid camera command.")
                continue
            if not helper.handle(line.strip()):
                return 0
    except (OSError, ValueError):
        pass
    # The app closed our input: release the camera and exit.
    helper.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
