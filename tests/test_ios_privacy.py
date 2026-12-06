"""Static privacy guards for the QwikCap Camera iPhone app (ios/QwikCapCamera). No Xcode needed.

The app must keep nothing, log nothing, and talk only over the USB cable's loopback link. These checks
read the Swift sources (comments removed), the privacy manifest and the project settings.
"""
from pathlib import Path
import plistlib
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "ios" / "QwikCapCamera" / "QwikCapCamera"
PROJECT = ROOT / "ios" / "QwikCapCamera" / "QwikCapCamera.xcodeproj" / "project.pbxproj"

# Each pattern is something the app must never use: logging, storage, network stacks other than the
# loopback socket, the photo library, the clipboard, location, the keychain, or an open listener.
FORBIDDEN = {
    "printing or logging": r"\bprint\(|\bdebugPrint\b|\bdump\(|\bNSLog\b|\bos_log\b|\bLogger\(|^\s*import\s+(os|OSLog)\b",
    "files": r"\bFileManager\b|\.write\(to:|\bFileHandle\b|\bNSKeyedArchiver\b",
    "stored settings": r"\bUserDefaults\b|@AppStorage\b|@SceneStorage\b|\bNSUbiquitousKeyValueStore\b",
    "network code": r"\bURLSession\b|^\s*import\s+Network\b|\bNWListener\b|\bNWConnection\b|\bCFSocket\b|\bMultipeerConnectivity\b",
    "photo library": r"\bPHPhotoLibrary\b|^\s*import\s+Photos(UI)?\b|\bUIImageWriteToSavedPhotosAlbum\b",
    "clipboard and sharing": r"\bUIPasteboard\b|\bShareLink\b|\bUIActivityViewController\b",
    "location": r"\bCLLocationManager\b|^\s*import\s+CoreLocation\b",
    "keychain": r"\bSecItemAdd\b",
    "open listener": r"\bINADDR_ANY\b|\"0\.0\.0\.0\"|\bin6addr_any\b",
}


def strip_comments(source):
    """Remove // and /* */ comments, keeping string literals (which may contain //)."""
    out, index, length = [], 0, len(source)
    while index < length:
        if source.startswith("//", index):
            index = source.find("\n", index)
            index = length if index < 0 else index
        elif source.startswith("/*", index):
            end = source.find("*/", index + 2)
            index = length if end < 0 else end + 2
        elif source[index] == '"':
            end = index + 1
            while end < length and source[end] != '"':
                end += 2 if source[end] == "\\" else 1
            out.append(source[index:end + 1])
            index = end + 1
        else:
            out.append(source[index])
            index += 1
    return "".join(out)


class IosPrivacyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = {path.name: strip_comments(path.read_text()) for path in sorted(APP.glob("*.swift"))}

    def test_sources_were_found(self):
        self.assertTrue({"Wire.swift", "CameraLink.swift", "CameraEngine.swift", "QwikCapCameraApp.swift"} <= set(self.sources))

    def test_comment_stripping(self):
        self.assertEqual(strip_comments('a // print(x)\nb /* NSLog */ c "http://x"'), 'a \nb  c "http://x"')

    def test_no_logging_storage_network_or_sharing_code(self):
        for name, source in self.sources.items():
            for what, pattern in FORBIDDEN.items():
                match = re.search(pattern, source, re.MULTILINE)
                self.assertIsNone(match, f"{name} uses {what}: {match and match.group(0)!r}")

    def test_listener_binds_loopback_only(self):
        wire = self.sources["Wire.swift"]
        self.assertIn('inet_addr("127.0.0.1")', wire)
        self.assertEqual(len(re.findall(r"\bbind\(", wire)), 1)

    def test_images_leave_without_metadata(self):
        engine = self.sources["CameraEngine.swift"]
        self.assertIn("settingProperties([:])", engine)
        self.assertEqual(engine.count("jpegRepresentation("), 1)   # the one encoder, which strips properties

    def test_privacy_manifest_says_no_tracking_and_no_collected_data(self):
        manifest = plistlib.loads((APP / "PrivacyInfo.xcprivacy").read_bytes())
        self.assertIs(manifest["NSPrivacyTracking"], False)
        self.assertEqual(manifest["NSPrivacyTrackingDomains"], [])
        self.assertEqual(manifest["NSPrivacyCollectedDataTypes"], [])
        reasons = {item["NSPrivacyAccessedAPIType"]: item["NSPrivacyAccessedAPITypeReasons"]
                   for item in manifest["NSPrivacyAccessedAPITypes"]}
        self.assertEqual(reasons, {"NSPrivacyAccessedAPICategorySystemBootTime": ["35F9.1"]})

    def test_app_settings_allow_no_background_running_or_file_sharing(self):
        project = PROJECT.read_text()
        self.assertNotIn("UIBackgroundModes", project)
        # Absent means off; nothing may turn on Files-app or iTunes access to the app's folder.
        self.assertNotRegex(project, r"UIFileSharingEnabled\s*=\s*YES")
        self.assertIn("INFOPLIST_KEY_LSSupportsOpeningDocumentsInPlace = NO;", project)
        self.assertIn("INFOPLIST_KEY_ITSAppUsesNonExemptEncryption = NO;", project)
        self.assertNotIn("Entitlements", project)
        self.assertFalse(list(APP.parent.rglob("*.entitlements")))

    def test_preview_is_hidden_from_snapshots_and_screen_sharing(self):
        app = self.sources["QwikCapCameraApp.swift"]
        self.assertIn("PrivacyCover()", app)
        self.assertIn("phase != .active", app)
        self.assertIn("sceneCaptureState", app)


if __name__ == "__main__":
    unittest.main()
