# Version log

Newest first. Every version here has a Git tag, so you can always go back to it. See
[Go back to an earlier version](#go-back-to-an-earlier-version).

| Version | Date | Tag or commit | In short |
| --- | --- | --- | --- |
| Camera 2.1 | 2026-12-26 | `camera-2.1` | Reads camera pages far more completely; optional local handwriting model |
| Camera 2.0 (**base**) | 2026-12-05 | `camera-2.0-base` (`4fdda5a`) | First live camera capture; the starting point for 2.1 |
| Before the camera | 2026-11-30 | `main` at `a2335c1` | PDF import and review only, with Mac and Windows builds |
| Prototypes | up to 2026-11-30 | `v1.0.0-prototype` to `v1.2.0-prototype` | Earlier releases |

## Camera 2.1 (2026-12-26)

### Capture

| Change | Before (2.0) | Now | Main files |
| --- | --- | --- | --- |
| Taking a page | Automatic when the page was still | **Space** only. The automatic code is still there, switched off | `capture_window.py` |
| Finishing | Close, then answer a question | **Done scanning** sends the last patient and loads everyone | `capture_window.py` |
| Ignored key presses | Nothing happened | A message says why (still reading, or no camera) | `capture_window.py` |
| Picture size on a Mac | 1920 x 1080 from USB cameras | The camera's largest usable picture (3264 x 2448 on the IPEVO V4K), kept at up to 280 dpi | `native_camera.swift`, `page_capture.py` |
| Choosing a camera | Stopped if the first choice would not start | Tries the next camera and says which was skipped | `camera_capture.py`, `capture_window.py` |
| Sideways or upside-down pages | Not corrected | Turned upright (Mac only) | `capture_session.py` |
| Retaking a page with Space | Always replaced the old copy | Replaces it only when the MRN matches, so another patient's page is not lost | `capture_session.py` |

### Finding the patient and the form

- A scanned form can be recognized by its printed title or headings when its small form code is not read.
- An unreadable answer no longer blocks a patient. It is left blank and listed under **To fill in or check
  during review**. A missing MRN, disagreeing stickers or a repeated form still block.
- A name that differs between pages by about one misread letter is allowed only when the MRN and birth date agree.
- Main files: `pace_auto.py`, `clinic_profile.py`, `desktop_model.py`, `desktop.py`.

### Reading answers

| New | What it does | File |
| --- | --- | --- |
| Page levelling | Straightens tilt and curl along the form's own printed lines, so table rows stay together | `flatten.py` |
| Checkboxes | Finds printed boxes on the full-detail picture and judges the ink inside | `checkboxes.py` |
| Table ticks and circled answers | Looks in every table cell, and finds circles that touch lines or each other | `penmarks.py` |
| 28-day boxes | Reads the four numbers one by one and checks that they add up to 28 | `number_boxes.py` |
| Handwriting check | Compares the normal reading with a small local model (below) | `handwriting.py`, `local_model.py` |

Pages are also read side by side, and the Mac text reader starts with the app so the first page is quicker.
`pipeline.py` connects all of these. An unclear mark is left for the reviewer.

### Optional handwriting model

- **Model:** Qwen3-VL 4B Instruct (Q8_0), run by llama.cpp build b13726. About 5 GB, set up once per computer
  with `tools/setup-handwriting-mac.command` or `tools/setup-handwriting-windows.bat`. The model is not in this
  repository, and QwikCap works without it.
- **Private:** it runs on the same computer. Pages are not sent over the internet.
- **Only for handwriting:** it is asked only where there is pen writing. It never reads checkboxes, circled
  answers, names, birth dates or MRNs.
- **A second check:** its reading is filled in only when the normal reader sees the same writing. Dates and
  numbers must match exactly. Otherwise it appears as a suggestion.

### Results

Camera scans of two fictional practice patients, compared with the original digital forms. Mac, with the model on.

| Patient | Answers filled in | Wrong | Left blank |
| --- | --- | --- | --- |
| Practice patient 1 | 115 of 116 | 0 | Spinal tap opening pressure |
| Practice patient 2 | 112 of 114 | 0 | Start date in question 8, circled "other" in question 9 |

Reading took about 15 to 25 seconds per patient.

### Known limits

- The reading was tuned on these same two patients. Expect other pages to do somewhat worse.
- Small, faint or messy marks and very short handwriting may be left blank.
- The Windows app has been built and checked only on GitHub's computers. It has not been tried on a real PC with a
  camera, and the Windows model setup has never been run.
- Windows reads with Tesseract, which is weaker on handwriting than Apple's reader, so expect more blanks there.
- On Windows, sideways or upside-down pages are not turned automatically.

### After the tag

**Automated tests removed (2026-12-28).** The `tests` folder, the `verify_*` checking scripts,
`tools/replay_pace_packets.py` and the GitHub workflow "Verify Windows portable desktop" are gone. "Build QwikCap
desktop" still makes the Mac and Windows downloads, without testing them first. The app itself is unchanged.
From here on, changes are checked by using the app with the document camera. The tests are still in Git history,
up to commit `35debe8`. To bring them back:

```bash
git restore --source 35debe8 -- tests 'tools/verify_*.py' tools/replay_pace_packets.py 'verify_*.py' .github/workflows/windows-build.yml
```

**USB cameras only.** The iPhone option is removed: its connection code, the QwikCap Camera iPhone app, its tests
and its instructions. The camera list now shows USB cameras only, so built-in cameras are no longer offered either.
The tag `camera-2.1` still has the iPhone option.
Commit `c535d17`. Build result on Windows: 541 tests run, none failed; fewer than before because the iPhone tests are gone.
([Installer build](https://github.com/pranavdabeast24/QwikCap-Neuro/actions/runs/52069863687),
[portable build](https://github.com/pranavdabeast24/QwikCap-Neuro/actions/runs/52069866180)). Not yet tried with a camera.
Commit `00c9642` gives one camera test more time on slow build computers; the app itself is unchanged. With it, all
tests pass on GitHub's Mac (541 run, 13 skipped) and Windows (541 run, 10 skipped), and GitHub makes both downloads.
([Build](https://github.com/pranavdabeast24/QwikCap-Neuro/actions/runs/52077155704))

These earlier commits do not change how the app works. They were needed to build it for Windows:

- `8c09d86`: tests updated for 280 dpi pages; the handwriting setup files are included in the Windows downloads.
- `36c3eef`: a timing failure fixed in one iPhone connection test.

Build result for `36c3eef` on Windows: 621 tests run, none failed, 20 skipped. The packaged app also passed its
checks. ([Installer build](https://github.com/pranavdabeast24/QwikCap-Neuro/actions/runs/52052021378),
[portable build](https://github.com/pranavdabeast24/QwikCap-Neuro/actions/runs/52052023956))

## Camera 2.0, the base version (2026-12-05)

Commit `4fdda5a`, tag `camera-2.0-base`. This is the version to return to for the original camera technology.

- Live capture from a USB document camera, built-in camera or iPhone, with automatic capture of still pages.
- Pages sorted into patients by MRN.
- One reading of each page by Apple text recognition (Mac) or Tesseract (Windows). No language model, no
  page levelling and no close-up reading of boxes, ticks or circles.

## Go back to an earlier version

Commit or copy any unsaved work first. These commands do not delete newer versions.

Look at the base version:

```bash
git fetch --tags && git switch --detach camera-2.0-base
```

Start new work from the base version:

```bash
git switch -c from-base camera-2.0-base
```

Return to the newest version:

```bash
git switch v2/live-camera-capture
```

Bring back only one file from the base version (this replaces your current copy of that file):

```bash
git restore --source camera-2.0-base -- capture_window.py
```

See everything that changed between the two:

```bash
git diff camera-2.0-base camera-2.1
```

Switching the source does not change an installed app. Rebuild it as described in [Build the app](BUILDING.md).

To turn off only the handwriting model, close QwikCap and rename or delete its `handwriting` folder. The
location is in the [camera guide](CAMERA_CAPTURE.md#optional-second-reader-for-handwriting).

## Adding a version

Add a row and a section at the top: what changed, which files, what was checked, and what was not. Then tag it.
Tags that start with `v` also start the Mac and Windows app builds on GitHub.
