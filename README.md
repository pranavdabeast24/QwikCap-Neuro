# QwikCap

QwikCap reads scanned patient forms and fills in the answers for your REDCap project.
You check the answers it highlights, approve each patient, and export a file ready for REDCap's Data Import Tool.
Everything runs on your computer. No patient data is sent anywhere.

## 1. Install QwikCap

QwikCap works on Windows 10 or 11 and on Macs with Apple's own chip (2020 or newer).
You don't need to install anything else.

### Get the newest version

1. Open the [download page](https://github.com/pranavdabeast24/QwikCap-Neuro/releases).
2. Go to the version at the **top** of the page. It is the newest.
3. Under **Assets**, click the file for your computer:
   - **Windows:** `QwikCap-Windows-x64-Setup.exe`
   - **Mac:** `QwikCap-Mac-arm64.dmg`

### Windows

1. Open the file you downloaded (it is usually in your **Downloads** folder).
2. If a blue box says **Windows protected your PC**, click **More info**, then **Run anyway**.
3. Click **Next** until it finishes. You don't need an administrator password.
4. Open QwikCap from the **Start** menu.

### Mac

1. Open the file you downloaded (it is usually in your **Downloads** folder).
2. In the window that appears, drag the **QwikCap** icon onto the **Applications** folder.
3. Open your **Applications** folder. The first time only, **right-click** QwikCap and choose **Open**, then click **Open** again.
   After that, open it like any other app.

The warnings in these steps show up because QwikCap is new and not yet registered with Microsoft or Apple. They appear only the first time.

**Not sure your Mac will work?** Click the Apple logo in the top-left corner of the screen, then **About This Mac**. If it says **Chip: Apple M1** (or M2, M3 and so on), it will. If it says **Intel**, this version won't run on it.

### Updating to a newer version

Download and install the newest version the same way. It replaces the old one.
Your REDCap setup and correction history are kept. On a Mac, choose **Replace** when asked.

<details>
<summary>For IT staff and developers</summary>

- The download page also has `QwikCap-Windows-x64.zip`, a copy that runs without installing. Extract it and open `QwikCap.exe`, keeping the whole folder together.
- QwikCap reads scanned forms on the computer itself. The Mac app uses the Mac's built-in text recognition. The Windows app includes Tesseract (Apache 2.0 licence).
- Settings are stored in `%LOCALAPPDATA%\QwikCap` on Windows and `~/Library/Application Support/QwikCap` on Mac. Updating or uninstalling the app keeps them.
- To run from source with Python 3.12:

  ```bash
  python3 -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
  .venv/bin/python desktop.py
  ```

  On Windows, use `.venv\Scripts\python.exe`. See also [setup help](docs/GETTING_STARTED.md), [Windows notes](docs/WINDOWS.md) and [building the apps](docs/BUILDING.md).

</details>

## 2. Connect your REDCap project (first launch only)

QwikCap asks for two files. Download both from your project in REDCap.

| File | Where to find it in REDCap | Type |
|---|---|---|
| **Data Import Template** | Applications › Data Import Tool › Download your Data Import Template | .csv |
| **Codebook** | Codebook › Print page › Save as PDF | .pdf |

The Data Dictionary (.csv, from Project Setup) works in place of the Codebook.
QwikCap checks that both files come from the same project, then sets up every field and export column.
It remembers them, so you only do this once. To switch projects, choose **File › Set up REDCap project…**.

## 3. Take the tour

After setup, QwikCap offers a short guided tour. Arrows point at each step in turn.
Tick **Don't show this again** to skip it in future. You can replay it from **Help › Guided walkthrough**.

## 4. Review a patient

1. Click **Add documents** and choose one patient's scanned PDFs, or a small batch.
2. Check each patient's name and birth date against the sticker, then add them.
3. Look over the **Answers** list next to the original page.
   - **Amber rows** need a look: the answer was blank, unreadable or read from a scan.
   - **Unhighlighted rows** matched a box on the form.
4. Click **Confirm N matched** to confirm all the unhighlighted answers at once.
5. For each amber row, compare it with the page, fix it if needed, and click **Confirm & next**.
6. Enter your name in **Reviewer** and click **Approve patient**.

Tips:
- Click an answer's ✓ to confirm or unconfirm it.
- Right-click an answer to redraw where it was read from.
- Use − / ＋ to zoom the page, or double-click it.

## 5. Export

Open the **Export** tab, check the preview, and click **Confirm column mapping**.
Then click **Export CSV…** or **Export XLSX…** and import the file into REDCap.

Calculated fields, such as a total score, are left blank on purpose. REDCap calculates them itself.

## Good to know

- **Save your work:** choose **File › Save project as…** to keep documents and answers.
- **Correction log:** every approval is logged on this computer, so you can see how often answers needed fixing.
  Open it from **Advanced › Review › Correction report…**. Names, MRNs and birth dates are never logged.
- **More buttons:** **Advanced › Show advanced controls** shows the less-used tools.
- **Practice files:** [synthetic patient forms](datasets/sih-variants-synthetic/README.md) are included for testing.
  All patients in them are fictional.
- **Camera capture (v2 preview, Windows and Mac):** read forms from a USB document camera or an iPhone on a cable,
  with no Wi-Fi or Bluetooth. See [Capture forms from a camera](docs/CAMERA_CAPTURE.md).

This is a prototype. Review every answer before you export. [Known limits](docs/V1_PROTOTYPE.md) ·
[Test results](docs/TESTING.md) · [Developer notes](docs/HANDOFF.md) · [Data storage](SECURITY.md)

This repository is private and proprietary. No open-source license has been granted.
