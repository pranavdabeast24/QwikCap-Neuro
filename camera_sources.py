"""The cameras QwikCap offers: USB cameras on a cable, and nothing else.

The camera helper lists every camera the computer knows about. Built-in, phone, network
and virtual cameras are left out here, and there is deliberately no setting to allow them.
"""
from __future__ import annotations

from camera_capture import CameraDevice, CameraError, CameraHelper


def is_usb_camera(device: CameraDevice) -> bool:
    name = device.name.casefold()
    return device.wired and device.kind == "external" and "iphone" not in name and "ipad" not in name


class CameraSources(CameraHelper):
    """The camera helper, limited to USB cameras."""

    def list_devices(self) -> list[CameraDevice]:
        return [device for device in super().list_devices() if is_usb_camera(device)]

    def start(self, device: CameraDevice, preview_width: int = 960) -> dict:
        if not is_usb_camera(device):
            raise CameraError("QwikCap uses USB cameras only. Connect a USB document camera.")
        return super().start(device, preview_width=preview_width)
