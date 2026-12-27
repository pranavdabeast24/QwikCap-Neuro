"""Capture window and desktop hand-off, driven by a fake camera."""
import io
import os
from pathlib import Path
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import capture_window
from camera_capture import CameraDevice, CameraError, CapturedPhoto, PreviewFrame
from capture_session import PageInfo, UNKNOWN
from camera_sources import CameraSources
from camera_fixtures import DEFAULT_QUAD, form_page, simulate_photo


class FakeHelper:
    def __init__(self, fail_ids=None):
        self.folder = Path(tempfile.mkdtemp())
        self.frame = None
        self.notice_text = None
        self.started = None
        self.closed = False
        self.fail_ids = dict(fail_ids or {})
        self.photos = []
        self.captures = []
        self.grabs = []
        self.photo = simulate_photo(form_page())

    def list_devices(self):
        return [
            CameraDevice("cam", "FaceTime HD Camera", "builtin", wired=True),
            CameraDevice("phone", "Test iPhone Camera", "external", wired=True),
        ]

    def start(self, device, preview_width=960):
        if device.id in self.fail_ids:
            raise CameraError(self.fail_ids[device.id])
        self.started = device
        return {"photoWidth": 4032, "photoHeight": 3024, "videoWidth": 1920, "videoHeight": 1440}

    def latest_frame(self):
        return self.frame

    def notice(self):
        return self.notice_text

    def capture(self):
        path = self.folder / f"capture-{len(self.photos) + 1}.jpg"
        self.photo.save(path, "JPEG")
        self.photos.append(path)
        self.captures.append(path)
        return CapturedPhoto(path, *self.photo.size, [list(p) for p in DEFAULT_QUAD])

    def grab(self):
        path = self.folder / f"frame-{len(self.photos) + 1}.jpg"
        self.photo.save(path, "JPEG")
        self.photos.append(path)
        self.grabs.append(path)
        return CapturedPhoto(path, *self.photo.size, [list(p) for p in DEFAULT_QUAD])

    def close(self):
        self.closed = True


def destroy(root):
    for pending in root.tk.call("after", "info"):
        root.after_cancel(pending)
    root.destroy()


def collect_on_this_thread(case):
    """Free closed windows and their Tk root here, on the Tk thread.

    Windows hold reference cycles; left to the cycle collector, they could be freed on a
    worker thread, which Tk does not allow."""
    import gc
    for name in ("window", "root", "app"):
        if hasattr(case, name):
            setattr(case, name, None)
    gc.collect()


def pump(root, condition, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if condition():
            return True
        time.sleep(.01)
    return False


class CaptureWindowTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            if os.name == "nt":
                self.fail(f"Windows acceptance requires a native Tk display: {exc}")
            self.skipTest(f"Native Tk display is unavailable: {exc}")
        self.root.withdraw()
        self.helper = FakeHelper()
        self.handed = []
        self.accept = True
        self.infos = []          # what the fake page reader "reads" from each captured page, in order
        self.closed_calls = []
        for name, value in (("STILL_SECONDS", .05), ("NEW_PAGE_SECONDS", .05)):
            patcher = patch.object(capture_window, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.window = capture_window.CaptureWindow(self.root, self.on_finish, helper_factory=lambda: self.helper,
                                                   identify=self.identify, on_close=lambda: self.closed_calls.append(True))
        self.assertTrue(pump(self.root, lambda: self.window.helper is self.helper))

    def tearDown(self):
        self.window.close()
        destroy(self.root)
        collect_on_this_thread(self)

    def on_finish(self, path, cleanup):
        self.handed.append((path, cleanup))
        return self.accept

    def identify(self, image, folder):
        self.assertTrue(Path(folder).name.startswith("qwikcap-capture-"))
        return self.infos.pop(0) if self.infos else UNKNOWN

    def capture_now(self, info=UNKNOWN):
        """Capture one page by hand and wait until it has been read."""
        before = self.window.batch._order
        self.infos.append(info)
        self.window.capture()
        self.assertTrue(pump(self.root, lambda: self.window.batch._order == before + 1 and not self.window.capturing))

    def show(self, quad, sequence, image=None):
        image = image or Image.new("RGB", (160, 120), (60, 60, 60))
        self.helper.frame = PreviewFrame(image, quad, sequence)
        pump(self.root, lambda: self.window._frame_sequence == sequence)

    def hold_still(self, start, count=6):
        for sequence in range(start, start + count):
            self.show(DEFAULT_QUAD, sequence)
            time.sleep(.02)

    def test_opens_the_iphone_and_auto_captures_each_new_page_once(self):
        self.window.auto_var.set(True)
        self.assertEqual(self.helper.started.id, "phone")
        self.assertIn("Test iPhone Camera", self.window.status.get())
        self.assertIn("Live video is 1920 × 1440.", self.window.status.get())
        self.assertIn("4032 × 3024", self.window.status.get())
        self.hold_still(1)
        self.assertTrue(pump(self.root, lambda: len(self.window.pages) == 1 and not self.window.capturing))
        self.assertFalse(self.helper.photos[0].exists())   # photo deleted once the page is prepared
        self.assertEqual(self.window.pages[0].image.size, (2380, 3080))   # letter paper at 280 dots per inch
        self.assertIn("Page 1 captured", self.window.status.get())
        self.hold_still(10)                                  # the same page stays put: no second capture
        self.assertEqual(len(self.window.pages), 1)
        self.show(None, 20)                                  # page taken away, the next one placed
        time.sleep(.08)
        self.show(None, 21)
        self.hold_still(22)
        self.assertTrue(pump(self.root, lambda: len(self.window.pages) == 2 and not self.window.capturing))
        self.assertEqual(self.window.tree.get_children(), ("0", "1"))
        self.assertEqual(self.window.next_button.cget("text"), "Next patient (Return)")
        self.assertEqual(self.window.close_button.cget("text"), "Close")

    def test_a_dropped_outline_or_lighting_change_does_not_capture_the_same_page_again(self):
        """The reported bug: one page sitting still was captured three times."""
        self.window.auto_var.set(True)
        self.hold_still(1)
        self.assertTrue(pump(self.root, lambda: len(self.window.pages) == 1 and not self.window.capturing))
        sequence = 10
        for _ in range(4):
            self.show(None, sequence)                       # the phone misses the outline for one frame
            sequence += 1
            bright = Image.new("RGB", (160, 120), (200, 200, 200))   # and the exposure jumps
            for _ in range(4):
                self.show(DEFAULT_QUAD, sequence, bright)
                sequence += 1
                time.sleep(.03)
        self.assertEqual(len(self.window.pages), 1)
        self.assertEqual(len(self.helper.grabs), 1)

    def test_a_new_page_placed_where_the_outline_moves_is_captured_once(self):
        self.window.auto_var.set(True)
        self.hold_still(1)
        self.assertTrue(pump(self.root, lambda: len(self.window.pages) == 1 and not self.window.capturing))
        moved = [(x + .15, y) for x, y in DEFAULT_QUAD]       # the next sheet lies a little to the right
        for sequence in range(10, 22):
            self.show(moved, sequence)
            time.sleep(.03)
        self.assertTrue(pump(self.root, lambda: len(self.window.pages) == 2 and not self.window.capturing))
        for sequence in range(30, 40):                         # and stays there: captured once
            self.show(moved, sequence)
            time.sleep(.02)
        self.assertEqual(len(self.window.pages), 2)

    def test_manual_capture_rotation_and_removal(self):
        self.window.auto_var.set(False)
        self.hold_still(1)
        self.assertEqual(self.window.pages, [])
        self.window.rotate()
        self.capture_now()
        self.assertEqual(self.window.pages[0].image.size, (3080, 2380))
        self.window.rotate(), self.window.rotate(), self.window.rotate()
        self.capture_now()
        self.assertEqual(len(self.window.pages), 2)
        self.window.tree.selection_set("1")
        self.window.remove_page()
        self.assertEqual(len(self.window.pages), 1)

    def test_video_mode_uses_grab_by_default_and_photo_mode_uses_capture(self):
        self.window.auto_var.set(False)
        self.assertTrue(self.window.video_var.get())
        self.window.capture()
        self.assertEqual(self.window.status.get(), "Reading the page from live video…")
        self.assertTrue(pump(self.root, lambda: len(self.window.pages) == 1 and not self.window.capturing))
        self.assertEqual(len(self.helper.grabs), 1)
        self.assertEqual(len(self.helper.captures), 0)
        self.assertFalse(self.helper.grabs[0].exists())

        self.window.video_var.set(False)
        self.window.capture()
        self.assertEqual(self.window.status.get(), "Taking the photo… hold still.")
        self.assertTrue(pump(self.root, lambda: len(self.window.pages) == 2 and not self.window.capturing))
        self.assertEqual(len(self.helper.grabs), 1)
        self.assertEqual(len(self.helper.captures), 1)
        self.assertFalse(self.helper.captures[0].exists())

    def test_default_helper_factory_is_camera_sources(self):
        import inspect
        default = inspect.signature(capture_window.CaptureWindow.__init__).parameters["helper_factory"].default
        self.assertIs(default, CameraSources)

    def test_next_patient_hands_one_private_pdf_per_patient_in_form_order(self):
        self.window.auto_var.set(False)
        hit6 = PageInfo("hit6", True, 1, 1, "00123456")
        q2 = PageInfo("duke_neuroradiology_headache_questionnaire_patient", False, 2, 4, "00123456")
        q1 = PageInfo("duke_neuroradiology_headache_questionnaire_patient", True, 1, 4, "00123456")
        for info in (hit6, q2, q1):
            self.capture_now(info)
        self.assertEqual(self.window.patient_title.get(), "Patient 1 · MRN ••3456")
        forms = [self.window.tree.set(item, "form") for item in self.window.tree.get_children()]
        self.assertEqual(forms, ["HIT-6", "Headache questionnaire (patient), page 1 of 4", "Headache questionnaire (patient), page 2 of 4"])
        self.window.next_patient()
        self.assertTrue(pump(self.root, lambda: bool(self.handed)))
        path, cleanup = self.handed[0]
        self.assertTrue(Path(path).name.startswith("camera-patient-1-"))
        self.assertNotIn("3456", Path(path).name)            # no MRN in file names
        if os.name != "nt":   # Windows keeps the user's Temp folder private through its ACL
            self.assertEqual(oct(Path(path).stat().st_mode & 0o777), "0o600")
            self.assertEqual(oct(Path(path).parent.stat().st_mode & 0o777), "0o700")
        self.assertEqual(len(PdfReader(path).pages), 3)
        self.assertTrue(self.window.alive)
        self.assertFalse(self.helper.closed)
        self.assertEqual(self.window.pages, [])
        self.assertEqual(self.window.patient_title.get(), "Patient 2")
        self.assertIn("Patient 1 sent for review (3 pages)", self.window.status.get())
        self.assertEqual(self.window.sent_text.get(), "Sent for review: 1 patient")
        cleanup()
        self.assertFalse(Path(path).parent.exists())

    def test_a_new_mrn_sends_the_previous_patient_by_itself(self):
        self.window.auto_var.set(False)
        self.capture_now(PageInfo("hit6", True, 1, 1, "00123456"))
        self.capture_now(PageInfo("patient_records", True, 1, 1, ""))       # sticker not read: stays
        self.capture_now(PageInfo("hit6", True, 1, 1, "00987654"))
        self.assertTrue(pump(self.root, lambda: len(self.handed) == 1))
        self.assertEqual(len(PdfReader(self.handed[0][0]).pages), 2)
        self.assertEqual(self.window.patient_title.get(), "Patient 2 · MRN ••7654")
        self.assertIn("New patient (MRN ••7654). Patient 1 sent for review.", self.window.status.get())

    def test_the_same_page_again_is_ignored_when_automatic_and_replaced_when_taken_by_hand(self):
        self.window.auto_var.set(True)
        hit6 = PageInfo("hit6", True, 1, 1, "00123456")
        self.infos += [hit6, hit6]
        self.hold_still(1)
        self.assertTrue(pump(self.root, lambda: len(self.window.pages) == 1 and not self.window.capturing))
        first = self.window.pages[0]
        self.show(None, 10)
        time.sleep(.08)
        self.show(None, 11)
        self.hold_still(12)
        self.assertTrue(pump(self.root, lambda: self.window.batch._order == 2 and not self.window.capturing))
        self.assertEqual(self.window.pages, [first])
        self.assertIn("HIT-6 is already captured for this patient", self.window.status.get())
        self.window.auto_var.set(False)
        self.capture_now(hit6)
        self.assertEqual(len(self.window.pages), 1)
        self.assertIsNot(self.window.pages[0], first)
        self.assertEqual(self.window.status.get(), "Retake: replaced HIT-6.")

    def test_next_patient_after_an_ignored_page_starts_the_next_patient_with_it(self):
        hit6 = PageInfo("hit6", True, 1, 1, "")
        self.window.auto_var.set(False)
        self.capture_now(hit6)
        self.window.auto_var.set(True)
        self.infos.append(hit6)
        self.show(None, 10)
        time.sleep(.08)
        self.show(None, 11)
        self.hold_still(12)
        self.assertTrue(pump(self.root, lambda: self.window.batch._order == 2 and not self.window.capturing))
        self.assertEqual(len(self.window.pages), 1)
        self.window.next_patient()
        self.assertTrue(pump(self.root, lambda: bool(self.handed)))
        self.assertEqual(len(self.window.pages), 1)
        self.assertIn("Patient 2 started with HIT-6.", self.window.status.get())

    def test_next_patient_with_nothing_captured_says_so(self):
        self.window.next_patient()
        self.assertIn("No pages captured for this patient yet", self.window.status.get())
        self.assertEqual(self.handed, [])

    def test_phone_notice_is_shown_as_error_and_cleared_when_resumed(self):
        with patch.object(capture_window, "NOTICE_POLL_SECONDS", .01):
            self.helper.notice_text = "QwikCap Camera left the screen."
            self.assertTrue(pump(self.root, lambda: "Camera paused on the iPhone: QwikCap Camera left the screen." in self.window.status.get()))
            self.assertEqual(self.window.status_label.cget("style"), "Error.TLabel")
            self.helper.notice_text = None
            self.assertTrue(pump(self.root, lambda: "Camera paused on the iPhone" not in self.window.status.get()))
            self.assertEqual(self.window.status_label.cget("style"), "Small.TLabel")

    def test_a_document_camera_that_stops_is_reported(self):
        with patch.object(capture_window, "NOTICE_POLL_SECONDS", .01):
            self.window.camera_var.set("FaceTime HD Camera")
            self.helper.notice_text = "The camera stopped sending pictures. Check its USB cable, then choose it again."
            self.assertTrue(pump(self.root, lambda: self.window.status.get().startswith("Camera stopped: The camera stopped")))
            self.assertEqual(self.window.status_label.cget("style"), "Error.TLabel")

    def test_closing_offers_to_send_the_last_patient(self):
        self.window.auto_var.set(False)
        self.capture_now()
        with patch.object(capture_window.messagebox, "askyesnocancel", return_value=None):
            self.window.request_close()
        self.assertTrue(self.window.alive)
        with patch.object(capture_window.messagebox, "askyesnocancel", return_value=True):
            self.window.request_close()
        self.assertTrue(pump(self.root, lambda: not self.window.alive))
        self.assertEqual(len(self.handed), 1)
        self.assertEqual(self.closed_calls, [True])
        deadline = time.monotonic() + 5
        while not self.helper.closed and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(self.helper.closed)
        self.handed[0][1]()

    def test_closing_can_discard_the_last_patient_and_removes_the_private_folder(self):
        self.window.auto_var.set(False)
        self.capture_now()
        folder = self.window._folder
        self.assertTrue(folder.exists())
        with patch.object(capture_window.messagebox, "askyesnocancel", return_value=False):
            self.window.request_close()
        self.assertFalse(self.window.alive)
        self.assertEqual(self.handed, [])
        deadline = time.monotonic() + 5
        while folder.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertFalse(folder.exists())

    def test_done_scanning_sends_every_patient_without_asking_and_closes(self):
        self.window.auto_var.set(False)
        self.capture_now(PageInfo("hit6", True, 1, 1, "00123456"))
        self.capture_now(PageInfo("hit6", True, 1, 1, "00999999"))
        with patch.object(capture_window.messagebox, "askyesnocancel") as ask:
            self.window.done_button.invoke()
            self.assertTrue(pump(self.root, lambda: not self.window.alive))
            ask.assert_not_called()
        self.assertEqual(len(self.handed), 2)
        self.assertEqual(self.closed_calls, [True])
        for _path, cleanup in self.handed:
            cleanup()

    def test_done_scanning_waits_for_the_page_being_read_and_includes_it(self):
        self.window.auto_var.set(False)
        self.window.capture()
        self.window.done_scanning()
        self.assertTrue(self.window.alive)
        self.assertTrue(pump(self.root, lambda: not self.window.alive))
        self.assertEqual(len(self.handed), 1)
        self.handed[0][1]()

    def test_done_scanning_stays_open_when_the_last_page_or_hand_off_fails(self):
        self.window.auto_var.set(False)
        with patch.object(self.helper, "grab", side_effect=capture_window.CameraError("Camera busy")):
            self.window.capture()
            self.window.done_scanning()
            self.assertTrue(pump(self.root, lambda: not self.window.capturing))
        self.assertTrue(self.window.alive)
        self.assertFalse(self.window._done_after_capture)
        self.assertIn("Camera busy", self.window.status.get())
        self.accept = False
        self.capture_now()
        self.window.done_scanning()
        self.assertTrue(pump(self.root, lambda: self.window._sending == 0 and not self.window._close_after_send))
        self.assertTrue(self.window.alive)
        self.assertIn("could not accept", self.window.status.get())

    def test_a_still_page_is_not_captured_until_space_is_pressed(self):
        self.hold_still(1, count=8)
        self.assertEqual(self.window.batch._order, 0)
        self.assertFalse(self.window.capturing)
        self.window.capture()
        self.assertTrue(pump(self.root, lambda: self.window.batch._order == 1 and not self.window.capturing))

    def test_choosing_a_camera_gives_the_keyboard_back_so_space_captures(self):
        with patch.object(self.window.window, "focus_set") as focus:
            self.window._camera_chosen()
        focus.assert_called_once_with()

    def test_done_scanning_with_nothing_scanned_says_so(self):
        self.window.done_scanning()
        self.assertTrue(self.window.alive)
        self.assertIn("Nothing has been scanned yet", self.window.status.get())

    def test_done_scanning_after_the_last_patient_was_sent_just_closes(self):
        self.window.auto_var.set(False)
        self.capture_now()
        self.window.next_patient()
        self.assertTrue(pump(self.root, lambda: self.window.sent_patients == 1))
        self.window.done_scanning()
        self.assertFalse(self.window.alive)
        self.assertEqual(len(self.handed), 1)
        self.handed[0][1]()

    def test_a_refused_hand_off_deletes_the_pdf(self):
        self.accept = False
        self.window.auto_var.set(False)
        self.capture_now()
        self.window.next_patient()
        self.assertTrue(pump(self.root, lambda: bool(self.handed) and "could not accept" in self.window.status.get()))
        self.assertFalse(Path(self.handed[0][0]).exists())

    def test_next_patient_does_not_report_dropped_same_patient_repeat(self):
        hit6 = PageInfo("hit6", True, 1, 1, "00123456")
        self.window.auto_var.set(False)
        self.capture_now(hit6)
        self.window.auto_var.set(True)
        self.infos.append(hit6)
        self.show(None, 10)
        time.sleep(.08)
        self.show(None, 11)
        self.hold_still(12)
        self.assertTrue(pump(self.root, lambda: self.window.batch._order == 2 and not self.window.capturing))
        self.window.next_patient()
        self.assertTrue(pump(self.root, lambda: bool(self.handed)))
        self.assertEqual(self.window.pages, [])
        self.assertNotIn("started with HIT-6", self.window.status.get())
        self.assertIn("Place the first page of patient 2.", self.window.status.get())
        self.handed[0][1]()

    def test_request_close_waits_for_capture_and_blocks_capture_while_asking(self):
        self.window.auto_var.set(False)
        self.capture_now()
        self.window.capturing = True
        with patch.object(capture_window.messagebox, "askyesnocancel") as ask:
            self.window.request_close()
            ask.assert_not_called()
        self.assertTrue(self.window.alive)
        self.assertEqual(self.window.status.get(), "Wait for the page being read, then close.")
        self.assertEqual(self.window.status_label.cget("style"), "Error.TLabel")
        self.window.capturing = False

        grabs_before = len(self.helper.grabs)
        def ask_and_try_capture(*_args, **_kwargs):
            self.assertTrue(self.window._asking)
            self.window.capture()
            self.assertFalse(self.window.capturing)
            return None
        with patch.object(capture_window.messagebox, "askyesnocancel", side_effect=ask_and_try_capture):
            self.window.request_close()
        self.assertFalse(self.window._asking)
        self.assertTrue(self.window.alive)
        self.assertEqual(len(self.helper.grabs), grabs_before)

    def test_closing_stays_open_when_send_or_handoff_fails(self):
        self.window.auto_var.set(False)
        # 1. on_finish returns False
        self.accept = False
        self.capture_now()
        with patch.object(capture_window.messagebox, "askyesnocancel", return_value=True):
            self.window.request_close()
        self.assertTrue(pump(self.root, lambda: self.window._sending == 0 and not self.window._close_after_send))
        self.assertTrue(self.window.alive)
        self.assertIn("could not accept", self.window.status.get())

        # 2. send job raises an error
        self.accept = True
        self.capture_now()
        with patch.object(capture_window, "pages_to_pdf", side_effect=ValueError("PDF failed")), \
             patch.object(capture_window.messagebox, "askyesnocancel", return_value=True):
            self.window.request_close()
            self.assertTrue(pump(self.root, lambda: self.window._sending == 0 and not self.window._close_after_send))
        self.assertTrue(self.window.alive)
        self.assertIn("could not be combined", self.window.status.get())

        # 3. _hand_off raises OSError
        self.capture_now()
        with patch.object(capture_window, "write_private_file", side_effect=OSError("disk full")), \
             patch.object(capture_window.messagebox, "askyesnocancel", return_value=True):
            self.window.request_close()
            self.assertTrue(pump(self.root, lambda: self.window._sending == 0 and not self.window._close_after_send))
        self.assertTrue(self.window.alive)
        self.assertIn("could not be saved", self.window.status.get())

    def test_falls_back_to_next_camera_when_preferred_camera_fails(self):
        helper = FakeHelper(fail_ids={"phone": "Open the QwikCap Camera app"})
        window = capture_window.CaptureWindow(
            self.root, self.on_finish, helper_factory=lambda: helper, identify=self.identify
        )
        try:
            self.assertTrue(pump(self.root, lambda: window.helper is helper))
            self.assertEqual(helper.started.id, "cam")
            self.assertIn("Using FaceTime HD Camera", window.status.get())
            self.assertIn("Test iPhone Camera was skipped", window.status.get())
            self.assertEqual([d.id for d in window.devices], ["cam", "phone"])
            self.assertEqual(list(window.camera_box.cget("values")), ["FaceTime HD Camera", "Test iPhone Camera"])
        finally:
            window.close()

    def test_reports_every_distinct_error_when_all_cameras_fail(self):
        helper = FakeHelper(fail_ids={
            "phone": "Open the QwikCap Camera app.",
            "cam": "Close other apps that use it.",
        })
        window = capture_window.CaptureWindow(
            self.root, self.on_finish, helper_factory=lambda: helper, identify=self.identify
        )
        try:
            self.assertTrue(pump(self.root, lambda: window.status.get() != "Starting the camera…"))
            self.assertTrue(helper.closed)
            self.assertIsNone(window.helper)
            status = window.status.get()
            self.assertIn("Test iPhone Camera", status)
            self.assertIn("Open the QwikCap Camera app.", status)
            self.assertIn("FaceTime HD Camera", status)
            self.assertIn("Close other apps that use it.", status)
        finally:
            window.close()


class DesktopHandOffTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            if os.name == "nt":
                self.fail(f"Windows acceptance requires a native Tk display: {exc}")
            self.skipTest(f"Native Tk display is unavailable: {exc}")
        self.app = None

    def tearDown(self):
        if self.app is not None:
            self.app.commands.put(None)
            self.app.thread.join(timeout=1)
            self.app.session.close()
        destroy(self.root)
        collect_on_this_thread(self)

    def make_app(self, supported):
        import desktop
        with patch.object(desktop, "camera_supported", return_value=supported):
            self.app = desktop.DesktopApp(self.root)
        return self.app

    def test_camera_button_shows_where_live_capture_is_supported(self):
        app = self.make_app(True)
        self.root.update()
        self.assertEqual(app.camera_button.winfo_manager(), "grid")

    def test_camera_button_hides_where_live_capture_is_unsupported(self):
        app = self.make_app(False)
        self.root.update()
        self.assertEqual(app.camera_button.winfo_manager(), "")
        app.capture_from_camera()
        self.assertIsNone(app.capture_window)

    def test_captured_pdf_is_imported_then_deleted_even_when_import_fails(self):
        app = self.make_app(True)
        for outcome in ({"added": [], "failed": [], "groups": []}, ValueError("Not a PACE form.")):
            cleanup = Mock()
            def importer(paths, *_args, outcome=outcome, **_kwargs):
                self.assertEqual(paths, ["/private/capture.pdf"])
                self.assertFalse(cleanup.called)   # still on disk while it is read
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            with patch.object(app.session, "import_pace_documents", side_effect=importer), \
                 patch.object(app.session, "import_documents", side_effect=importer), \
                 patch.object(capture_window.messagebox, "showerror"), \
                 patch("desktop.messagebox.showerror"):
                self.assertTrue(app._add_captured_pdf("/private/capture.pdf", cleanup))
                self.assertTrue(pump(self.root, lambda: cleanup.called and not app.busy))
            cleanup.assert_called_once_with()
        app.closing = True
        self.assertFalse(app._add_captured_pdf("/private/capture.pdf", Mock()))
        app.closing = False

    def test_captured_pdfs_queue_while_busy_and_import_after_job_finishes(self):
        import threading
        app = self.make_app(True)
        imported = []
        first_started = threading.Event()
        release_first = threading.Event()
        cleanup_1, cleanup_2, cleanup_3 = Mock(), Mock(), Mock()

        def importer(paths, *_args, **_kwargs):
            imported.append(list(paths))
            if paths[0] == "/private/first.pdf":
                first_started.set()
                release_first.wait(timeout=5)
            return {"added": [], "failed": [], "groups": []}

        with patch.object(app.session, "import_pace_documents", side_effect=importer), \
             patch.object(app.session, "import_documents", side_effect=importer), \
             patch("desktop.messagebox.showerror"):
            self.assertTrue(app._add_captured_pdf("/private/first.pdf", cleanup_1))
            self.assertTrue(first_started.wait(timeout=5))
            self.assertTrue(app.busy)

            self.assertTrue(app._add_captured_pdf("/private/second.pdf", cleanup_2))
            self.assertIn("1 waiting", app.status.get())
            self.assertFalse(cleanup_2.called)

            self.assertTrue(app._add_captured_pdf("/private/third.pdf", cleanup_3))
            self.assertIn("2 waiting", app.status.get())
            self.assertFalse(cleanup_3.called)

            release_first.set()
            self.assertTrue(pump(self.root, lambda: cleanup_3.called and not app.busy))

        self.assertEqual([path for paths in imported for path in paths], ["/private/first.pdf", "/private/second.pdf", "/private/third.pdf"])
        if app.snapshot.get("profile") == "pace-auto-v1":
            # Patients that waited are read together, into one patient-group check.
            self.assertEqual(imported, [["/private/first.pdf"], ["/private/second.pdf", "/private/third.pdf"]])
        cleanup_1.assert_called_once_with()
        cleanup_2.assert_called_once_with()
        cleanup_3.assert_called_once_with()

    def test_captured_patients_wait_while_the_patient_group_check_is_open(self):
        app = self.make_app(True)
        imported = []
        dialog = Mock()
        dialog.winfo_exists.return_value = True
        app.patient_groups_dialog = dialog
        with patch.object(app.session, "import_pace_documents", side_effect=lambda paths, **kw: imported.append((list(paths), kw)) or {"added": [], "failed": [], "groups": []}), \
             patch.object(app.session, "import_documents", side_effect=lambda paths, *_a: imported.append((list(paths), {})) or {"added": [], "failed": []}):
            cleanup = Mock()
            self.assertTrue(app._add_captured_pdf("/private/p1.pdf", cleanup))
            for _ in range(10):
                self.root.update()
                time.sleep(.01)
            self.assertEqual(imported, [])
            self.assertIn("1 waiting", app.status.get())
            app._preview_hint(None)   # the pointer moving over the page keeps the waiting count in view
            self.assertIn("1 waiting", app.status.get())
            dialog.winfo_exists.return_value = False
            self.assertTrue(pump(self.root, lambda: cleanup.called and not app.busy))
        self.assertEqual(imported[0][0], ["/private/p1.pdf"])
        if app.snapshot.get("profile") == "pace-auto-v1":
            self.assertEqual(imported[0][1], {"merge": True})

    def test_queued_captures_are_cleaned_up_on_close(self):
        app = self.make_app(True)
        app.busy = True
        c1, c2 = Mock(), Mock()
        self.assertTrue(app._add_captured_pdf("/private/q1.pdf", c1))
        self.assertTrue(app._add_captured_pdf("/private/q2.pdf", c2))
        app.busy = False
        for pending in self.root.tk.call("after", "info"):
            self.root.after_cancel(pending)
        app._finish_close()
        app.thread.join(timeout=1)
        app.session.close()
        self.app = None
        c1.assert_called_once_with()
        c2.assert_called_once_with()
        self.root = tk.Tk()

    def test_camera_button_and_capture_window_stay_usable_while_busy(self):
        app = self.make_app(True)
        self.root.update()
        helper = FakeHelper()
        real_capture_window = capture_window.CaptureWindow
        with patch.object(capture_window, "CaptureWindow",
                          side_effect=lambda root, cb, **kw: real_capture_window(root, cb, helper_factory=lambda: helper, **kw)):
            app.busy = True
            app._set_busy(True)
            self.assertNotIn("disabled", app.camera_button.state())
            self.assertIn("disabled", app.add_documents_button.state())
            app.capture_from_camera()
            self.assertIsNotNone(app.capture_window)
            self.assertTrue(pump(self.root, lambda: app.capture_window.helper is helper))
            # Re-entering _set_busy while the capture window is open must not disable capture controls.
            app._set_busy(False)
            app._set_busy(True)
            self.assertNotIn("disabled", app.camera_button.state())
            self.assertIn("disabled", app.add_documents_button.state())
            self.assertNotIn("disabled", app.capture_window.capture_button.state())
            self.assertNotIn("disabled", app.capture_window.next_button.state())
            # Calling capture_from_camera again while busy lifts the existing window.
            with patch.object(app.capture_window, "lift") as lift:
                app.capture_from_camera()
                lift.assert_called_once_with()
            app.capture_window.close()
        app._set_busy(False)
        app.busy = False
        self.assertNotIn("disabled", app.add_documents_button.state())

    def test_dirty_draft_keeps_queue_without_retry_loop_and_cleans_up_on_close(self):
        app = self.make_app(True)
        app._draft_unsent = True
        app._choices_error = True
        cleanup = Mock()
        with patch.object(app, "_with_draft", wraps=app._with_draft) as with_draft, \
             patch.object(app, "_start_next_queued_capture", wraps=app._start_next_queued_capture) as start_next:
            self.assertTrue(app._add_captured_pdf("/private/dirty.pdf", cleanup))
            self.assertEqual(len(app._capture_queue), 1)
            self.assertFalse(cleanup.called)
            self.assertEqual(
                app.status.get(),
                "Camera pages queued for review (1 waiting). Save or undo your edits so they can be read.",
            )
            self.assertEqual(with_draft.call_count, 1)
            # Multiple _poll ticks must not retry while edits remain unsaved.
            self.assertTrue(pump(self.root, lambda: start_next.call_count >= 4, timeout=2))
            self.assertEqual(with_draft.call_count, 1)
            self.assertEqual(len(app._capture_queue), 1)
            self.assertFalse(cleanup.called)
        # Closing while queued deletes the temp PDF.
        for pending in self.root.tk.call("after", "info"):
            self.root.after_cancel(pending)
        app._finish_close()
        app.thread.join(timeout=1)
        app.session.close()
        self.app = None
        cleanup.assert_called_once_with()
        self.root = tk.Tk()

    def test_failed_review_draft_save_keeps_queue_and_does_not_loop(self):
        app = self.make_app(True)
        app.reviewer_var.set("Dr. Reviewer")
        cleanup = Mock()
        save_calls = []

        def fake_save_review(callback=None):
            save_calls.append(True)
            app._submit("Saving review draft", lambda: (_ for _ in ()).throw(ValueError("Draft failed")), callback)

        with patch.object(app, "_record", return_value={"id": "r1", "filename": "r1.pdf", "values": {}, "confirmed": []}), \
             patch.object(app, "_render", side_effect=lambda s: setattr(app, "snapshot", s)), \
             patch.object(app, "save_review", side_effect=fake_save_review), \
             patch.object(app, "_start_next_queued_capture", wraps=app._start_next_queued_capture) as start_next, \
             patch.object(app.session, "import_pace_documents") as importer, \
             patch("desktop.messagebox.showerror"), \
             patch("desktop.messagebox.showwarning"):
            self.assertTrue(app._add_captured_pdf("/private/failed-draft.pdf", cleanup))
            self.assertTrue(pump(self.root, lambda: not app.busy))
            # Wait through several _poll cycles; save_review must not be retried while reviewer stays dirty.
            self.assertTrue(pump(self.root, lambda: start_next.call_count >= 4, timeout=2))
            importer.assert_not_called()
        self.assertEqual(len(save_calls), 1)
        self.assertEqual(len(app._capture_queue), 1)
        self.assertFalse(cleanup.called)
        app._discard_capture_queue()
        cleanup.assert_called_once_with()

    def test_patient_groups_dialog_waits_while_camera_open_or_queue_nonempty(self):
        app = self.make_app(True)
        app.snapshot["pendingPatientGroups"] = [{"id": "g1"}]
        cleanup_q = Mock()
        app._capture_queue.append(("/private/waiting.pdf", cleanup_q))
        with patch.object(app, "show_pace_groups") as show_groups:
            app._capture_window_closed()
            show_groups.assert_not_called()

        # Also check complete_pace keeps scanning status while another patient is still queued.
        cleanup_1 = Mock()
        def importer(paths, **kw):
            app._capture_queue.append(("/private/still-waiting.pdf", Mock()))
            return {"added": [], "failed": [], "groups": [{"id": "g1"}]}

        app._capture_queue.clear()
        with patch.object(app.session, "import_pace_documents", side_effect=importer), \
             patch.object(app.session, "snapshot", return_value={"profile": "pace-auto-v1", "pendingPatientGroups": [{"id": "g1"}], "records": [], "schema": [], "dirty": False}), \
             patch.object(app, "_render", side_effect=lambda s: setattr(app, "snapshot", s)), \
             patch.object(app, "show_pace_groups") as show_groups, \
             patch.object(app, "_start_next_queued_capture"):
            app._import_paths(["/private/first.pdf"], cleanup=cleanup_1, from_camera=True)
            self.assertTrue(pump(self.root, lambda: not app.busy and cleanup_1.called))
            show_groups.assert_not_called()
            self.assertIn("Keep scanning, or choose Check patient groups.", app.status.get())
        app._discard_capture_queue()

    def test_project_switching_and_redcap_setup_blocked_while_camera_active(self):
        app = self.make_app(True)
        app._capture_queue.append(("/private/queued.pdf", Mock()))
        with patch("desktop.messagebox.showinfo") as info, \
             patch("desktop.filedialog.askopenfilename") as ask_open, \
             patch.object(app, "_submit") as submit:
            app.open_project()
            app.new_project()
            ask_open.assert_not_called()
            submit.assert_not_called()
            self.assertEqual(info.call_count, 2)
            self.assertEqual(info.call_args_list[0].args[0], "Camera capture is open")
            self.assertEqual(info.call_args_list[1].args[0], "Camera capture is open")

        with patch.object(app, "_submit") as submit:
            app.show_redcap_setup()
            dialog = app.redcap_dialog
            self.assertIsNotNone(dialog)
            # Find the "Set up project" button and invoke its command directly.
            buttons = []
            def walk(widget):
                for child in widget.winfo_children():
                    if isinstance(child, capture_window.ttk.Button):
                        buttons.append(child)
                    walk(child)
            walk(dialog)
            setup_btn = next(b for b in buttons if b.cget("text") == "Set up project")
            setup_btn.state(["!disabled"])
            setup_btn.invoke()
            submit.assert_not_called()
            labels = []
            def walk_labels(widget):
                for child in widget.winfo_children():
                    if isinstance(child, capture_window.ttk.Label):
                        labels.append(child)
                    walk_labels(child)
            walk_labels(dialog)
            error_texts = [dialog.getvar(lbl.cget("textvariable")) for lbl in labels if lbl.cget("style") == "Error.TLabel" and lbl.cget("textvariable")]
            self.assertTrue(any("Close camera capture" in t for t in error_texts))
            dialog.destroy()
            app.redcap_dialog = None
        app._discard_capture_queue()


if __name__ == "__main__":
    unittest.main()
