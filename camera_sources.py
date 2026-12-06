"""Wired-only camera source multiplexer for Mac cameras and USB-cabled iPhones.

Combines the macOS AVFoundation helper (``camera_capture.CameraHelper``) and the
wired iPhone helper (``phone_camera.PhoneCameraHelper``) behind one interface,
enforcing the wired-only policy so wireless, Continuity Camera and virtual devices
are excluded unless explicitly allowed.
"""
from __future__ import annotations

import threading

from camera_capture import CameraDevice, CameraError, CapturedPhoto, PreviewFrame

NO_CAMERA_MESSAGE = (
    "No camera is available. Connect a USB document camera, "
    "or an iPhone with the cable and the QwikCap Camera app."
)


def _default_mac_factory():
    from camera_capture import CameraHelper
    return CameraHelper()


def _default_phone_factory():
    from phone_camera import PhoneCameraHelper
    return PhoneCameraHelper()


class CameraSources:
    """Combines wired camera backends behind the CameraHelper interface."""

    def __init__(self, *, mac_factory=None, phone_factory=None):
        # There is deliberately no setting that turns wireless cameras on.
        self._op_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._owners: dict[str, object] = {}
        self._active = None
        self._closed = False

        mac_factory = _default_mac_factory if mac_factory is None else mac_factory
        phone_factory = _default_phone_factory if phone_factory is None else phone_factory

        self._mac = None
        self._phone = None
        first_error: CameraError | None = None

        try:
            self._mac, first_error = self._start_backend(mac_factory, first_error)
            self._phone, first_error = self._start_backend(phone_factory, first_error)
        except Exception:
            for backend in (self._phone, self._mac):
                if backend is not None:
                    try:
                        backend.close()
                    except Exception:
                        pass
            raise

        self._backends = [backend for backend in (self._phone, self._mac) if backend is not None]
        if not self._backends:
            if first_error is not None:
                raise first_error
            raise CameraError(NO_CAMERA_MESSAGE)

    @staticmethod
    def _start_backend(factory, first_error: CameraError | None):
        try:
            return factory(), first_error
        except CameraError as exc:
            return None, first_error if first_error is not None else exc
        except (ImportError, OSError):
            return None, first_error

    def list_devices(self) -> list[CameraDevice]:
        with self._op_lock:
            if self._closed:
                raise CameraError("The camera is closed.")
            devices: list[CameraDevice] = []
            owners: dict[str, object] = {}
            first_error: CameraError | None = None
            succeeded = False
            for backend in self._backends:
                try:
                    listed = backend.list_devices()
                except CameraError as exc:
                    if first_error is None:
                        first_error = exc
                    continue
                succeeded = True
                for device in listed:
                    if not device.wired:
                        continue
                    if device.id not in owners:
                        owners[device.id] = backend
                        devices.append(device)
            if not succeeded and first_error is not None:
                raise first_error
            with self._state_lock:
                self._owners = owners
            return devices

    def start(self, device: CameraDevice, preview_width: int = 960) -> dict:
        with self._op_lock:
            if self._closed:
                raise CameraError("The camera is closed.")
            if not device.wired:
                raise CameraError("Only wired cameras are allowed. Connect a USB camera or an iPhone with a USB cable.")
            with self._state_lock:
                owner = self._owners.get(device.id)
                previous = self._active
            if owner is None:
                raise CameraError("That camera is not available. Reopen camera capture to refresh the list.")
            if previous is not None and previous is not owner:
                with self._state_lock:
                    self._active = None
                try:
                    previous.stop()
                except CameraError:
                    pass
            else:
                with self._state_lock:
                    self._active = None
            info = owner.start(device, preview_width=preview_width)
            with self._state_lock:
                self._active = owner
            return info

    def latest_frame(self) -> PreviewFrame | None:
        with self._state_lock:
            active = None if self._closed else self._active
        return active.latest_frame() if active is not None else None

    def notice(self) -> str | None:
        with self._state_lock:
            active = None if self._closed else self._active
        return active.notice() if active is not None else None

    def grab(self) -> CapturedPhoto:
        with self._op_lock:
            active = self._require_active()
            return active.grab()

    def capture(self) -> CapturedPhoto:
        with self._op_lock:
            active = self._require_active()
            return active.capture()

    def stop(self):
        with self._op_lock:
            active = self._require_active()
            with self._state_lock:
                self._active = None
            active.stop()

    def _require_active(self):
        with self._state_lock:
            active = None if self._closed else self._active
        if active is None:
            raise CameraError("Start the camera first.")
        return active

    def close(self):
        with self._op_lock:
            with self._state_lock:
                if self._closed:
                    return
                self._closed = True
                self._active = None
                self._owners = {}
            for backend in self._backends:
                try:
                    backend.close()
                except Exception:
                    pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
