"""Camera capture window: live preview, page outline, capture, and hand-off to review.

Pages are photographed, straightened and flattened (``page_capture``), checked for
problems a person can fix by retaking, and read on this computer for their form and the
MRN on the sticker (``capture_session``). Pages are sorted into patients: a new MRN, or
Next patient, sends the finished patient as one image-only PDF through the same import as
scanned PDFs, while capture carries on. Photos are deleted as soon as each page is
prepared; prepared pages stay in memory until the patient is handed off.
"""
from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from PIL import Image, ImageTk

from camera_capture import CameraError, ranked_devices
from camera_sources import CameraSources
from capture_session import PatientBatch, identify_page, masked_mrn
from page_capture import MAX_CAPTURE_PAGES, PageNotFound, pages_to_pdf, prepare_page
from private_files import make_private_dir, remove_private_dir, write_private_file

PREVIEW_BG = "#20242b"
OUTLINE_STILL, OUTLINE_MOVING = "#2fbf71", "#f0a020"
POLL_MS = 60
NOTICE_POLL_SECONDS = 0.25
STILL_SECONDS = 1.0      # the page must hold still this long before auto-capture
STILL_MOVE = .012        # largest corner movement between frames that counts as still
NEW_PAGE_MOVE = .08      # corner movement from the captured outline that means the page moved
NEW_PAGE_FRAMES = 2      # after a capture, the page must be gone or moved for this many frames
NEW_PAGE_SECONDS = .4    # and for this long, before the next automatic capture (one dropped
                         # outline or a lighting change never counts as a new page)
ROTATIONS = (0, 90, 180, 270)


def _rotate_point(point, rotation):
    x, y = point
    return {0: (x, y), 90: (1 - y, x), 180: (1 - x, 1 - y), 270: (y, 1 - x)}[rotation]


def _movement(first, second) -> float:
    if first is None or second is None:
        return float("inf")
    return max(max(abs(a[0] - b[0]), abs(a[1] - b[1])) for a, b in zip(first, second))


class _Worker:
    """Runs camera and page-processing jobs in order, off the Tk thread."""

    def __init__(self):
        self.jobs: queue.Queue = queue.Queue()
        self.results: queue.Queue = queue.Queue()
        self.thread = threading.Thread(target=self._run, name="QwikCapCapture", daemon=True)
        self.thread.start()

    def submit(self, name, function):
        self.jobs.put((name, function))

    def stop(self):
        self.jobs.put(None)

    def _run(self):
        while True:
            job = self.jobs.get()
            if job is None:
                return
            name, function = job
            try:
                self.results.put((name, function(), None))
            except Exception as exc:  # reported to the window; never logged
                self.results.put((name, None, exc))


class CaptureWindow:
    """A Toplevel that captures pages patient by patient.

    Each finished patient is passed as one PDF to ``on_finish(path, cleanup)``, which returns
    True when it accepted the PDF (and will call ``cleanup`` once the PDF has been read).
    ``identify(image, folder)`` reads a page's form and MRN (``capture_session.identify_page``).
    """

    def __init__(self, root: tk.Misc, on_finish, *, helper_factory=CameraSources, identify=identify_page, on_close=None):
        self.root = root
        self.on_finish = on_finish
        self.on_close = on_close
        self.helper_factory = helper_factory
        self.identify = identify
        self.helper = None
        self.devices = []
        self.batch = PatientBatch()
        self.sent_patients = 0
        self.rotation = 0
        self.capturing = False
        self.alive = True
        self._sending = 0
        self._close_after_send = False
        self._done_after_capture = False   # Done scanning was pressed while a page was being read
        self._send_failed = False
        self._asking = False
        self._folder_box = [None]   # private folder for reading pages; made by the worker on first use
        self._shown = []
        self._frame_sequence = 0
        self._photo = None
        self._page_photo = None
        self._last_quad = None
        self._still_since = None
        self._armed = True
        self._capture_quad = None
        self._disturbed_frames = 0
        self._disturbed_since = None
        self._last_frame = None
        self._last_notice_poll = 0.0
        self._active_notice = None
        self.worker = _Worker()

        window = self.window = tk.Toplevel(root)
        window.title("Capture from camera")
        window.geometry("1180x760")
        window.minsize(900, 600)
        window.protocol("WM_DELETE_WINDOW", self.request_close)
        window.bind("<Escape>", lambda _event: self.request_close())
        window.bind("<space>", self._space)
        window.bind("<Return>", self._return)
        window.bind("<KP_Enter>", self._return)
        self.status = tk.StringVar(value="Starting the camera…")
        # Pages are taken by hand (Space). Automatic capture stays built but off, with no switch for it.
        self.auto_var = tk.BooleanVar(value=False)
        self.video_var = tk.BooleanVar(value=True)
        self.camera_var = tk.StringVar()
        self._build()
        factory, opener = self.helper_factory, self._open_camera   # a plain function: no window inside
        self.worker.submit("open", lambda: opener(factory))
        window.after(POLL_MS, self._poll)

    # -- layout ----------------------------------------------------------------------

    def _build(self):
        frame = ttk.Frame(self.window, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        top = ttk.Frame(frame)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="Camera").grid(row=0, column=0, padx=(0, 8))
        self.camera_box = ttk.Combobox(top, textvariable=self.camera_var, state="readonly", width=34)
        self.camera_box.grid(row=0, column=1, sticky="w")
        self.camera_box.bind("<<ComboboxSelected>>", self._camera_chosen)
        ttk.Checkbutton(top, text="Read from live video (no photo)", variable=self.video_var).grid(row=0, column=3, padx=(6, 12))
        ttk.Button(top, text="Rotate ↻", command=self.rotate).grid(row=0, column=4)
        self.status_label = ttk.Label(frame, textvariable=self.status, style="Small.TLabel", wraplength=1100)
        self.status_label.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 8))

        self.preview = tk.Canvas(frame, background=PREVIEW_BG, highlightthickness=0)
        self.preview.grid(row=2, column=0, sticky="nsew")

        side = ttk.Frame(frame, padding=(14, 0, 0, 0))
        side.grid(row=2, column=1, sticky="ns")
        side.rowconfigure(1, weight=1)
        self.patient_title = tk.StringVar(value="Patient 1")
        ttk.Label(side, textvariable=self.patient_title, style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        listing = ttk.Frame(side)
        listing.grid(row=1, column=0, sticky="nsew", pady=(6, 6))
        listing.rowconfigure(0, weight=1)
        listing.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(listing, columns=("page", "form", "check"), show="headings", selectmode="browse", height=8)
        self.tree.heading("page", text="#")
        self.tree.heading("form", text="Form")
        self.tree.heading("check", text="Check")
        self.tree.column("page", width=34, stretch=False)
        self.tree.column("form", width=210)
        self.tree.column("check", width=130)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(listing, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._show_selected())
        self.tree.bind("<Delete>", lambda _event: self.remove_page())
        self.tree.bind("<BackSpace>", lambda _event: self.remove_page())
        tools = ttk.Frame(side)
        tools.grid(row=2, column=0, sticky="ew")
        self.sent_text = tk.StringVar(value="No patients sent yet")
        ttk.Label(tools, textvariable=self.sent_text, style="Small.TLabel").pack(side="left")
        ttk.Button(tools, text="Remove page", style="Compact.TButton", command=self.remove_page).pack(side="right")
        self.page_view = tk.Canvas(side, width=380, height=330, background=PREVIEW_BG, highlightthickness=0)
        self.page_view.grid(row=3, column=0, pady=(10, 0))

        bottom = ttk.Frame(frame)
        bottom.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self.capture_button = ttk.Button(bottom, text="Capture page (Space)", style="Accent.TButton", command=self.capture)
        self.capture_button.pack(side="left")
        self.next_button = ttk.Button(bottom, text="Next patient (Return)", command=self.next_patient)
        self.next_button.pack(side="left", padx=8)
        self.done_button = ttk.Button(bottom, text="Done scanning", command=self.done_scanning)
        self.done_button.pack(side="right")
        self.close_button = ttk.Button(bottom, text="Close", command=self.request_close)
        self.close_button.pack(side="right", padx=8)
        ttk.Label(bottom, text="A new MRN starts the next patient by itself.",
                  style="Small.TLabel").pack(side="left", padx=6)

    def lift(self):
        if self.alive:
            self.window.deiconify()
            self.window.lift()
            self.window.focus_force()

    def _say(self, text, error=False):
        self.status.set(text)
        self.status_label.configure(style="Error.TLabel" if error else "Small.TLabel")

    @property
    def pages(self):
        """The current patient's pages, in the order they were captured."""
        return [entry.page for entry in sorted(self.batch.current.entries, key=lambda entry: entry.order)]

    # -- camera jobs (worker thread) -------------------------------------------------

    # Worker jobs never hold the window itself: Tk objects must only be freed on the Tk thread.

    @staticmethod
    def _open_camera(factory):
        # Try the cameras best first. A camera that will not start (an iPhone on the cable
        # without the QwikCap Camera app open, a camera busy in another app) must not hide
        # the others: fall back to the next one and report why the better one was skipped.
        helper = factory()
        try:
            devices = helper.list_devices()
            skipped = []
            for device in ranked_devices(devices):
                try:
                    info = helper.start(device)
                except CameraError as exc:
                    skipped.append((device, exc))
                    continue
                return helper, devices, device, info, skipped
            if skipped:
                if len({str(exc) for _, exc in skipped}) > 1:
                    raise CameraError(" ".join(f"{d.name}: {exc}" for d, exc in skipped))
                raise skipped[0][1]
        except Exception:
            helper.close()
            raise
        return helper, devices, None, {}, []

    @property
    def _folder(self):
        return self._folder_box[0]

    @staticmethod
    def _capture_job(helper, identify, folder_box, rotation, video=True, manual=True):
        photo = helper.grab() if video else helper.capture()
        try:
            with Image.open(photo.path) as image:
                image.load()
                page = prepare_page(image, photo.quad, rotate=rotation)
        finally:
            photo.path.unlink(missing_ok=True)
        if folder_box[0] is None:
            folder_box[0] = make_private_dir("qwikcap-capture-")
        info = identify(page.image, folder_box[0])
        if info.turn:
            # The page lay sideways or upside down. Its form may still be readable, but its answers are not.
            page.image = page.image.rotate(-info.turn, expand=True)
            if info.turn != 180:
                page.inches = (page.inches[1], page.inches[0])
            info = identify(page.image, folder_box[0])
        return page, info, manual

    # -- Tk thread -------------------------------------------------------------------

    def _poll(self):
        if not self.alive:
            return
        while True:
            try:
                name, result, error = self.worker.results.get_nowait()
            except queue.Empty:
                break
            self._job_done(name, result, error)
            if not self.alive:
                return
        if self.helper is not None:
            frame = self.helper.latest_frame()
            if frame is not None and frame.sequence != self._frame_sequence:
                self._frame_sequence = frame.sequence
                self._last_frame = frame
                self._track(frame)
                self._draw_preview(frame)
            now = time.monotonic()
            if now - self._last_notice_poll >= NOTICE_POLL_SECONDS:
                self._last_notice_poll = now
                self._poll_notice()
        self.window.after(POLL_MS, self._poll)

    def _poll_notice(self):
        notice_fn = getattr(self.helper, "notice", None)
        raw = notice_fn() if notice_fn is not None else None
        notice = raw.strip() if isinstance(raw, str) and raw.strip() else None
        if notice == self._active_notice:
            return
        self._active_notice = notice
        device = next((d for d in self.devices if d.name == self.camera_var.get()), None)
        phone = device is not None and (device.kind == "usb-phone" or "iphone" in device.name.casefold())
        prefix = "Camera paused on the iPhone:" if phone else "Camera stopped:"
        if notice is not None:
            self._say(f"{prefix} {notice}", error=True)
        elif self.status.get().startswith(("Camera paused on the iPhone:", "Camera stopped:")):
            self._say("Camera resumed.")

    def _job_done(self, name, result, error):
        if name == "open":
            if error is not None:
                self._say(self._message(error), error=True)
                return
            self.helper, self.devices, device, info, skipped = result
            self.camera_box.configure(values=[d.name for d in self.devices])
            if device is None:
                self._say("No camera found. Connect a USB document camera, or an iPhone with the cable and the QwikCap Camera app, then reopen this window.", error=True)
                return
            self.camera_var.set(device.name)
            self._started(device, info)
            if skipped:
                notes = " ".join(f"{d.name} was skipped: {exc}" for d, exc in skipped)
                self._say(f"{self.status.get()} ({notes})")
        elif name == "start":
            if error is not None:
                self._say(self._message(error), error=True)
            else:
                device, info = result
                self._started(device, info)
        elif name == "capture":
            self.capturing = False
            done, self._done_after_capture = self._done_after_capture, False
            if error is not None:
                # The page was not read, so stay open: the person may want to take it again.
                self._say(self._message(error), error=True)
                return
            self._page_captured(*result)
            if done:
                self.done_scanning()
        elif name == "send":
            self._sending -= 1
            number, count, data = result if error is None else (None, 0, None)
            if error is not None:
                self._send_failed = True
                self._say(f"A patient's pages could not be combined: {self._message(error)} Capture them again.", error=True)
            else:
                if not self._hand_off(number, count, data):
                    self._send_failed = True
            if self._close_after_send and self._sending == 0:
                if self._send_failed:
                    self._close_after_send = False
                else:
                    self.close()

    def _page_captured(self, page, info, manual):
        outcome = self.batch.add(page, info, manual=manual)
        patient = outcome.patient
        mrn = masked_mrn(info.mrn)
        if outcome.kind == "repeat":
            unread = "" if info.mrn else " Its MRN was not read."
            self._say(f"{info.label} is already captured for this patient, so it was not added.{unread} "
                      "If this is the next patient's copy, press Next patient. To retake it, remove the old page first.", error=manual)
            self._refresh_pages()
            return
        if outcome.kind == "new-patient":
            self._send(outcome.finished)
            text = (f"New patient ({mrn}). Patient {outcome.finished.number} sent for review. "
                    f"Patient {patient.number}, page 1: {info.label}.")
        elif outcome.kind == "replaced":
            text = f"Retake: replaced {info.label}."
        else:
            text = f"Page {len(patient.entries)} captured: {info.label}" + (f", {mrn}" if mrn else "") + ". Place the next page."
        entry = next(item for item in patient.entries if item.page is page)
        problems = list(page.issues) + patient.notes(entry)
        if problems:
            text += " Check it: " + "; ".join(problems) + "."
        self._refresh_pages(select=entry)
        self._say(text, error=bool(page.issues) or "MRN differs from this patient" in problems)

    def _started(self, device, info):
        sizes = []
        if info.get("videoWidth") and info.get("videoHeight"):
            sizes.append(f"Live video is {info['videoWidth']} × {info['videoHeight']}.")
        if info.get("photoWidth") and info.get("photoHeight"):
            sizes.append(f"Photos are {info['photoWidth']} × {info['photoHeight']}.")
        size = (" " + " ".join(sizes)) if sizes else ""
        self._say(f"Using {device.name}.{size} Place a page flat under the camera, on a dark surface if you can. "
                  "Press Space to capture each page. Feed one patient's forms in any order, then the next patient's.")

    @staticmethod
    def _message(error) -> str:
        if isinstance(error, (CameraError, PageNotFound, ValueError)):
            return str(error)
        return "The camera step failed. Try again, or close and reopen camera capture."

    def _camera_chosen(self, _event=None):
        self.window.focus_set()   # the list would otherwise keep the keyboard, and Space would not capture
        device = next((d for d in self.devices if d.name == self.camera_var.get()), None)
        if device is None or self.helper is None:
            return
        self._last_quad = self._still_since = None
        self._active_notice = None
        self._last_notice_poll = 0.0
        self._say(f"Switching to {device.name}…")
        helper = self.helper
        self.worker.submit("start", lambda: (device, helper.start(device)))

    def _track(self, frame):
        """Follow the page outline and capture automatically once a new page holds still.

        After a capture, the next automatic capture waits until the page has been taken away
        or moved: the outline gone, or far from where it was, for several frames in a row.
        """
        now = time.monotonic()
        quad = frame.quad
        if not self._armed:
            disturbed = quad is None or (self._capture_quad is not None and _movement(quad, self._capture_quad) > NEW_PAGE_MOVE)
            if disturbed:
                if self._disturbed_since is None:
                    self._disturbed_since, self._disturbed_frames = now, 0
                self._disturbed_frames += 1
                if self._disturbed_frames >= NEW_PAGE_FRAMES and now - self._disturbed_since >= NEW_PAGE_SECONDS:
                    self._armed = True
            else:
                self._disturbed_since, self._disturbed_frames = None, 0
        if quad is None:
            self._last_quad = self._still_since = None
            return
        if _movement(quad, self._last_quad) > STILL_MOVE or self._still_since is None:
            self._still_since = now
        self._last_quad = quad
        if (self.auto_var.get() and self._armed and not self.capturing
                and now - self._still_since >= STILL_SECONDS):
            self.capture(manual=False)

    def _draw_preview(self, frame):
        canvas = self.preview
        width, height = max(canvas.winfo_width(), 50), max(canvas.winfo_height(), 50)
        image = frame.image.rotate(-self.rotation, expand=True) if self.rotation else frame.image
        scale = min(width / image.width, height / image.height)
        shown = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))), Image.Resampling.BILINEAR)
        self._photo = ImageTk.PhotoImage(shown, master=self.window)
        left, top = (width - shown.width) // 2, (height - shown.height) // 2
        canvas.delete("all")
        canvas.create_image(left, top, image=self._photo, anchor="nw")
        if frame.quad is not None:
            still = self._still_since is not None and time.monotonic() - self._still_since >= STILL_SECONDS
            points = []
            for point in frame.quad:
                x, y = _rotate_point(point, self.rotation)
                points += [left + x * shown.width, top + y * shown.height]
            canvas.create_polygon(*points, outline=OUTLINE_STILL if still else OUTLINE_MOVING, fill="", width=3)
        elif not self.capturing:
            canvas.create_text(width // 2, height - 24, text="No page found in view", fill="#e8eaed")

    def _space(self, event):
        if isinstance(event.widget, (ttk.Combobox, ttk.Entry)):
            return None
        self.capture()
        return "break"

    def _return(self, event):
        if isinstance(event.widget, (ttk.Combobox, ttk.Entry)):
            return None
        self.next_patient()
        return "break"

    def capture(self, manual=True):
        if self._close_after_send or self._asking or not self.alive:
            return
        if self.capturing or self.helper is None:
            if manual:   # never ignore a key press silently
                self._say("Still reading the last page. The first page after opening QwikCap can take up to a minute."
                          if self.capturing else "The camera is not on. Choose it in the list at the top, or plug it in again.", error=True)
            return
        if len(self.batch.current.entries) >= MAX_CAPTURE_PAGES:
            self._say(f"This patient has {MAX_CAPTURE_PAGES} pages, the most one patient can hold. "
                      "Press Next patient, or remove a page.", error=True)
            return
        self.capturing = True
        frame = self._last_frame
        # From now on, only a page that is taken away or moved re-arms automatic capture.
        self._armed = False
        self._capture_quad = frame.quad if frame else None
        self._disturbed_since, self._disturbed_frames = None, 0
        video = self.video_var.get()
        self._say("Reading the page from live video…" if video else "Taking the photo… hold still.")
        rotation, helper, identify, box, job = self.rotation, self.helper, self.identify, self._folder_box, self._capture_job
        self.worker.submit("capture", lambda: job(helper, identify, box, rotation, video, manual))

    def rotate(self):
        self.rotation = ROTATIONS[(ROTATIONS.index(self.rotation) + 1) % 4]
        self._say(f"New pages will be turned {self.rotation}° clockwise. Pages already captured keep their turn.")
        if self._last_frame is not None:
            self._draw_preview(self._last_frame)

    # -- the current patient's pages -------------------------------------------------

    def _refresh_pages(self, select=None):
        patient = self.batch.current
        mrn = masked_mrn(patient.mrn)
        self.patient_title.set(f"Patient {patient.number}" + (f" · {mrn}" if mrn else ""))
        self.tree.delete(*self.tree.get_children())
        self._shown = patient.ordered()
        for index, entry in enumerate(self._shown):
            problems = list(entry.page.issues) + patient.notes(entry)
            self.tree.insert("", "end", iid=str(index), values=(index + 1, entry.info.label, problems[0] if problems else "Looks good"))
        if self.sent_patients:
            self.sent_text.set(f"Sent for review: {self.sent_patients} patient{'s' if self.sent_patients != 1 else ''}")
        if select is not None and select in self._shown:
            iid = str(self._shown.index(select))
            self.tree.selection_set(iid)
            self.tree.see(iid)
        self._show_selected()

    def _selected(self):
        selection = self.tree.selection()
        index = int(selection[0]) if selection else None
        return self._shown[index] if index is not None and index < len(self._shown) else None

    def _show_selected(self):
        canvas = self.page_view
        canvas.delete("all")
        entry = self._selected()
        if entry is None:
            self._page_photo = None
            canvas.create_text(190, 165, text="Select a page to see it", fill="#e8eaed")
            return
        page = entry.page.image
        scale = min(380 / page.width, 330 / page.height)
        shown = page.resize((max(1, int(page.width * scale)), max(1, int(page.height * scale))), Image.Resampling.LANCZOS)
        self._page_photo = ImageTk.PhotoImage(shown, master=self.window)
        canvas.create_image(190, 165, image=self._page_photo)

    def remove_page(self):
        entry = self._selected()
        if entry is None:
            return
        index = self._shown.index(entry)
        self.batch.remove(entry)
        self._refresh_pages()
        if self._shown:
            self.tree.selection_set(str(min(index, len(self._shown) - 1)))
        self._say("Page removed. Capture it again if you need it.")

    # -- patients --------------------------------------------------------------------

    def next_patient(self):
        """Send the current patient for review and start the next one."""
        if not self.alive or self._close_after_send or self._asking:
            return
        if self.capturing:
            self._say("Wait for the page being read, then press Next patient.", error=True)
            return
        moved = self.batch.skipped
        finished = self.batch.next_patient()
        current = self.batch.current
        if moved is not None and not any(entry is moved for entry in current.entries):
            moved = None
        if finished is None and moved is None:
            self._say("No pages captured for this patient yet. Place the first page.", error=True)
            return
        text = []
        if finished is not None:
            self._send(finished)
            text.append(f"Patient {finished.number} sent for review ({len(finished.entries)} page{'s' if len(finished.entries) != 1 else ''}).")
        if moved is not None:
            text.append(f"Patient {current.number} started with {moved.info.label}.")
        else:
            text.append(f"Place the first page of patient {current.number}.")
        self._refresh_pages(select=moved)
        self._say(" ".join(text))

    def _send(self, patient):
        images = [entry.page.image for entry in patient.ordered()]
        number = patient.number
        self._sending += 1
        self.worker.submit("send", lambda: (number, len(images), pages_to_pdf(images)))

    def _hand_off(self, number, count, data: bytes) -> bool:
        folder = None
        try:
            folder = make_private_dir("qwikcap-capture-")
            path = write_private_file(folder, time.strftime(f"camera-patient-{number}-%Y%m%d-%H%M%S.pdf"), data)
        except OSError:
            remove_private_dir(folder)
            self._say(f"Patient {number} could not be saved for review. Check free disk space, then capture the pages again.", error=True)
            return False

        def cleanup():
            remove_private_dir(folder)
        if self.on_finish(str(path), cleanup):
            self.sent_patients += 1
            self._refresh_pages(select=self._selected())
            return True
        cleanup()
        self._say(f"The app could not accept patient {number} right now. Capture the pages again.", error=True)
        return False

    def done_scanning(self):
        """Send the last patient without asking, close the camera, and let the app load everyone scanned."""
        if not self.alive or self._close_after_send or self._asking:
            return
        if self.capturing:
            self._done_after_capture = True
            self._say("Reading the last page, then loading the scanned patients…")
            return
        if not self.batch.current.entries and not self.sent_patients and not self._sending:
            self._say("Nothing has been scanned yet. Place the first page, or choose Close.", error=True)
            return
        self._send_last_and_close()

    def _send_last_and_close(self):
        """Hand off the current patient, if any, and close once every patient has been handed off."""
        finished = self.batch.next_patient()
        if finished is not None:
            self._send(finished)
        if self._sending:
            self._send_failed = False
            self._close_after_send = True
            self._say("Sending the last patient for review…")
            return
        self.close()

    def request_close(self):
        if not self.alive or self._close_after_send or self._asking:
            return
        if self.capturing:
            self._say("Wait for the page being read, then close.", error=True)
            return
        pages = len(self.batch.current.entries)
        if pages:
            self._asking = True
            try:
                answer = messagebox.askyesnocancel(
                    "Send this patient for review?",
                    f"Send the {pages} captured page{'s' if pages != 1 else ''} of patient {self.batch.current.number} for review before closing?\n\n"
                    "Choose No to discard them.", parent=self.window)
            finally:
                self._asking = False
            if not self.alive or answer is None:
                return
            if answer:
                if self.capturing:
                    self._say("Wait for the page being read, then close.", error=True)
                    return
                self._send_last_and_close()
                return
        if self._sending:
            self._send_failed = False
            self._close_after_send = True
            self._say("Sending the last patient for review…")
            return
        self.close()

    def close(self):
        """Release the camera and forget every captured page."""
        if not self.alive:
            return
        self.alive = False
        self.batch = PatientBatch()
        self._shown = []
        self._photo = self._page_photo = None
        helper = self.helper
        self.helper = None
        if helper is not None:
            self.worker.submit("close", helper.close)
        else:
            # The camera may still be opening. Jobs run in order, so by the time this
            # runs the opening job has finished: close the helper it returned.
            results = self.worker.results

            def close_late():
                while True:
                    try:
                        name, result, _error = results.get_nowait()
                    except queue.Empty:
                        return
                    if name == "open" and result:
                        result[0].close()
            self.worker.submit("close", close_late)
        # Pages being read are deleted with the private folder once the jobs before it finish.
        box = self._folder_box
        self.worker.submit("forget", lambda: remove_private_dir(box[0]))
        self.worker.stop()
        try:
            self.window.destroy()
        except tk.TclError:
            pass
        if self.on_close is not None:
            try:
                self.on_close()
            except Exception:
                pass
