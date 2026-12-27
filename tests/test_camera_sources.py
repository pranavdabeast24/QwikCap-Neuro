"""Only USB cameras are offered or started, using a stand-in helper."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from camera_capture import CameraDevice, CameraError, CameraHelper
from camera_sources import CameraSources

DOCUMENT = CameraDevice("doc", "IPEVO V4K", "external", wired=True)
WEBCAM = CameraDevice("web", "Brio 100", "external", wired=True)
REFUSED = (
    CameraDevice("built", "FaceTime HD Camera", "builtin", wired=True),
    CameraDevice("virtual", "Virtual Camera", "external", wired=False),
    CameraDevice("phone", "Jane's iPhone Camera", "external", wired=True),
    CameraDevice("tablet", "Jane's iPad Camera", "external", wired=True),
)


class CameraSourcesTests(unittest.TestCase):
    def setUp(self):
        self.sources = CameraSources.__new__(CameraSources)   # no helper process

    def test_lists_only_usb_cameras(self):
        with patch.object(CameraHelper, "list_devices", return_value=[REFUSED[0], DOCUMENT, *REFUSED[1:], WEBCAM]):
            self.assertEqual(self.sources.list_devices(), [DOCUMENT, WEBCAM])

    def test_starts_a_usb_camera_and_refuses_the_rest(self):
        with patch.object(CameraHelper, "start", return_value={"videoWidth": 1920}) as start:
            self.assertEqual(self.sources.start(DOCUMENT, preview_width=800), {"videoWidth": 1920})
            start.assert_called_once_with(DOCUMENT, preview_width=800)
            for device in REFUSED:
                with self.subTest(device=device.name), self.assertRaisesRegex(CameraError, "USB cameras only"):
                    self.sources.start(device)
            start.assert_called_once()

    def test_there_is_no_option_to_allow_other_cameras(self):
        with self.assertRaises(TypeError):
            CameraSources(allow_wireless=True)


if __name__ == "__main__":
    unittest.main()
