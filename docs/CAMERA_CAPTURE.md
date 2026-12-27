# Capture forms from a camera (v2 preview)

Camera capture works on Windows 10 or 11 and on a Mac, with the same window, buttons and steps.
In the clinic, use **Windows with a USB document camera**. The iPhone app and the Mac are for development.

QwikCap reads paper forms in two ways. Both end in the same review screen:

- **Add documents**: scanned PDFs or photos, as in v1.
- **Capture from camera**: a camera over the desk, connected **by cable only**.

The app has three parts that run at the same time:

| Part | What it does | Code |
|---|---|---|
| 1. Ingestion | Add documents, or capture pages from a camera | `desktop.py`, `capture_window.py` |
| 2. Wired camera link | A USB document camera, or an iPhone over its USB cable | `camera_helper.py` (Windows), `native_camera.swift` (Mac), `phone_camera.py`, `camera_sources.py`, `ios/QwikCapCamera` |
| 3. Extraction | Reads the pages (unchanged from v1) | `pipeline.py` and the readers |

While the app reads one form, you can keep capturing the next. Sent forms wait in line and are read in order.

## Cable only: no Wi-Fi or Bluetooth

The whole setup is a camera, the computer running QwikCap, and a cable between them.

- **USB document cameras** (such as the IPEVO V4K) are plain USB cameras. They need no software or pairing.
- **iPhone**: the **QwikCap Camera** app sends the camera view to the computer through the USB cable only.
  It listens on the phone's internal loopback address, which only the cable link reaches. QwikCap
  connects only to phones that Apple's USB service reports as connected by USB.
- **Only cameras on a USB cable are offered.** On Windows that excludes network cameras, virtual cameras
  and Phone Link cameras. On a Mac it excludes Apple's Continuity Camera, which needs Wi-Fi and Bluetooth
  even when a cable is plugged in.

## What is kept, and where

- Nothing is saved on the iPhone. The app never touches the photo library.
- With **Read from live video (no photo)** turned on (the default), no photo is taken: QwikCap keeps
  one full-size frame of the still page from the video stream.
- That frame is written to a private temporary folder on the computer, straightened,
  and deleted right away. Each patient's pages become one temporary PDF, named by patient number, never
  by MRN, and deleted once it is imported. Leftover folders from a crash are removed the next time
  QwikCap starts.
- The private folder is in your own temporary folder. On a Mac it is owner-only (0700); on Windows it is
  inside `%LOCALAPPDATA%\Temp`, which only your account (and administrators) can open.
- The capture window shows only the last four digits of an MRN.
- Preview frames stay in memory. Nothing is logged.
- On the iPhone the camera view is covered in the app switcher and hidden while the screen is recorded
  or mirrored. The camera turns off when the cable is unplugged, the Mac closes the link, or the app
  leaves the screen.

## Set up a camera

**USB document camera:** plug it into the computer. That's all: document cameras are standard USB
(UVC) cameras and need no driver. QwikCap picks a document camera before other USB cameras and uses
the largest picture it offers (usually 8 to 13 megapixels).

On Windows, if the camera does not open:

- Close other apps that use it (Teams, Zoom, the Camera app). Only one app can use a camera at a time.
- Open **Settings › Privacy & security › Camera** and turn on **Camera access** and
  **Let desktop apps access your camera**.

**iPhone:** install QwikCap Camera once ([steps](../ios/QwikCapCamera/README.md)). Then:

1. Connect the iPhone to the computer with a USB cable. Tap **Trust** on the phone if it asks.
   On Windows, install Apple's **Apple Devices** app from the Microsoft Store first; it provides the
   USB service. Installing QwikCap Camera on the phone needs a Mac with Xcode.
2. Open **QwikCap Camera**. Keep it on screen; the phone stays awake while QwikCap is connected.
3. Mount the phone above the desk, camera down, about 30–40 cm (12–16 in) above the page.

For either camera: put the page on a dark, plain surface, and use even light from above or both sides.
A single lamp to one side leaves a shadow across the page.

## Capture pages, one patient at a time

Feed each patient's forms, then the next patient's. A patient may bring any of their forms (registration,
headache questionnaires, HIT-6, CSF form, imaging reports), in any order, and not every patient has all of them.

1. In QwikCap choose **Capture from camera** (also in **File › Capture from camera…**).
   On a Mac, the first time, macOS asks to allow camera access for QwikCap, or for Terminal when running
   from source. On Windows, camera access is the Settings switch above.
2. Pick the camera. An iPhone on a cable is chosen first, then a USB document camera. Both work the same way.
3. Place a page. A green outline shows the page QwikCap sees. Press **Space** (**Capture page**) to take it.
   Nothing is captured until you press it.
4. Each page is read on the computer at once: which form, which page of it, and the MRN on the sticker.
   **Captured pages** lists the patient's pages sorted by form and page number, whatever order they
   came in. The heading shows the patient number and the last four digits of the MRN.
5. Swap in the next page. To retake a page, press **Space** again: the new copy replaces the old one when its
   MRN matches this patient. If the MRN was not read, the page is not added, because it may be the next
   patient's copy: press **Next patient**, or remove the old page first and capture it again.
6. **Next patient** happens by itself when a page shows a different MRN (unless the name and birth date
   match, which means the MRN was misread). The finished patient is sent for reading in the background.
   When the next patient's sticker cannot be read, press **Next patient** or **Return** yourself.
   A page that was just refused as a repeat moves to the new patient, because it was most likely the
   next patient's copy of the same form, unless its MRN, or its name and birth date, show it belongs
   to the patient just finished.
7. Check the **Check** column. "Form not recognized", "MRN not read" or "MRN differs from this patient"
   means look at that page; **Remove page** takes it out. **Rotate ↻** fixes a sideways camera.
8. Choose **Done scanning** after the last page. The last patient is sent, the camera closes, and every
   scanned patient is loaded. (**Close** also stops the camera, but first asks whether to send or discard
   the last patient's pages.)
9. **Check patient groups** opens once the pages have been read (it does not interrupt you while the
   camera window is open). Confirm each patient's sticker and pages there, then review and export as with PDFs.

A foot pedal or a one-button USB keypad that types **Space** or **Return** can capture pages or start
the next patient hands-free. Use a wired one: wireless pedals use Bluetooth.

**Known limit (v1 reader):** the PACE automatic reader checks printed answer options and page layouts
against the text of digital PDFs. On photographed or scanned pages it often cannot. Those answers are
left blank and listed under **To fill in or check during review**, and each one must be entered or
confirmed blank before the patient can be approved. A group is **Blocked** only when the patient is in
doubt (a missing MRN, or stickers that disagree), when no form was recognized, or when the same form
appears twice.

The four "past 28 days" boxes are read one by one from the full-detail picture. If the numbers do not
add up to 28, all four are pointed out for review.

Checkboxes are found on the full-detail picture and judged by the ink inside them. A box that is neither
clearly ticked nor clearly empty, or whose printed label cannot be matched, is left for review.

Before reading, each photographed page is levelled along its own printed lines, so table rows stay together.
Ticks in tables and rings around printed answers are then looked for on the full-detail picture. A row with
unclear marks, or a ring whose answer cannot be read, is left for review.

### Optional second reader for handwriting

A small language model on this computer (Qwen3-VL 4B, run by llama.cpp) can check handwritten sentences,
dates and numbers. It is asked only where there is pen writing; it never reads empty answers, checkboxes,
circled choices, or the patient's name, birth date and MRN. Nothing is sent over the internet. An answer is filled in only when the ordinary text
recognition sees the same writing in the same place, and dates and numbers must match exactly. Otherwise the
model's reading is shown as a suggestion under the page, and the reviewer decides.

Set it up once per computer (about 5 GB): run `tools/setup-handwriting-windows.bat` on Windows or
`tools/setup-handwriting-mac.command` on a Mac, then open QwikCap again. To remove it, delete the
`handwriting` folder in QwikCap's settings folder (`%LOCALAPPDATA%\QwikCap` or
`~/Library/Application Support/QwikCap`).

## Sharpness and distance

Forms read best at 150–200 dots per inch. The window shows the camera's size when it starts.
An 8-megapixel document camera (3264 × 2448) gives about 280 dpi on a letter page that fills the view.
The iPhone app sends frames up to 12 megapixels (3024 × 4032), about 350 dpi. If QwikCap says "The page is small in the photo", move the camera closer.

## Run from source

On a Mac:

```bash
cd ~/Documents/QwikCap-Neuro-v2 && .venv/bin/python desktop.py
```

The Mac camera helper (`native_camera.swift`) is compiled on first use, which takes about a minute.
To build it ahead of time:

```bash
swiftc -O native_camera.swift -o native_camera
```

On Windows, `pip install -r requirements.txt` also installs OpenCV, which the Windows camera helper
(`camera_helper.py`) uses. The Windows app bundles it as `_internal\camera\QwikCapCamera.exe`.

```powershell
.venv\Scripts\python.exe desktop.py
```

The Windows app reads pages with Tesseract instead of Apple's text recognition, so form, page and MRN
detection can differ slightly. Check with `tools/verify_camera_workflow.py --ocr tesseract`.

## Tests and checks

- `tests/test_page_capture.py`, `tests/test_camera_capture.py`, `tests/test_camera_sources.py`,
  `tests/test_capture_window.py`, `tests/test_phone_camera.py`: the computer side, with stand-in cameras.
  The iPhone tests run twice: over a Unix socket (Mac) and over loopback TCP (Windows).
- `tests/test_camera_helper.py`: the Windows camera helper with a stand-in camera, driven through the app's
  camera client; with OpenCV installed it also reads a recorded document-camera stream.
- `tools/verify_windows_release.py` (Windows build check): runs every test on Windows, then starts the
  bundled camera helper from the extracted app with no Python on PATH.
- `tests/test_ios_camera_link.py`: the iPhone app's protocol code, compiled for the Mac with a stand-in camera,
  checked on its own and together with the Mac's phone client.
- `tools/verify_camera_capture.py`: turns the bundled fictional practice forms into simulated camera photos,
  reads them, and compares them with the scans.
- `tests/test_capture_session.py`: sorting pages into patients (MRN changes, repeats, retakes, form order).
- `tests/test_private_files.py`: owner-only temporary folders that are removed at exit and after a crash.
- `tests/test_ios_privacy.py`: the iPhone app has no logging, file, network, photo-library or clipboard code.
- `tools/verify_camera_workflow.py`: simulates desk sessions with the fictional clinic packet: patients
  one after another, a random subset of each patient's forms in random order, accidental repeats, and
  simulated camera photos. It checks every page lands with the right patient. With `--import` it also
  reads each patient with the PACE import.

```bash
.venv/bin/python tools/verify_camera_capture.py
```

Last result: 97.6% of scanned words read the same from the simulated camera (9 forms, 26 pages).
Checkbox and circle marks matched the clean page within one tick, or the page showed a retake warning.
