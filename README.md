# QwikCap

QwikCap reads scanned patient forms and fills in the answers for your REDCap project.
You check the answers it highlights, approve each patient, and export a file ready for REDCap's Data Import Tool.
Everything runs on your computer. No patient data is sent anywhere.

## 1. Download and open

Download the latest version from [Releases](https://github.com/pranavdabeast24/QwikCap-Neuro/releases).
You do not need Python or anything else.

| Computer | Download | How to open |
|---|---|---|
| **Mac** (Apple Silicon: M1 or newer) | `QwikCap-Mac-arm64.dmg` | Open the .dmg and drag QwikCap to Applications. The first time, right-click QwikCap and choose **Open**. |
| **Windows** 10 or 11 (64-bit) | `QwikCap-Windows-x64-Setup.exe` | Run it. No administrator rights are needed. If Windows shows "Windows protected your PC", click **More info › Run anyway**. |

The warnings appear because the app is not yet signed by Apple or Microsoft.
On Windows, `QwikCap-Windows-x64.zip` is a portable copy: extract it and open `QwikCap.exe`, keeping the whole folder together.
Both versions read scanned forms on their own: the Mac app uses the Mac's built-in text recognition, and the Windows app includes Tesseract.

To run from source instead (Python 3.12):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python desktop.py
```

On Windows, use `.venv\Scripts\python.exe`. [More setup help](docs/GETTING_STARTED.md) · [Build the apps yourself](docs/BUILDING.md).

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

This is a prototype. Review every answer before you export. [Known limits](docs/V1_PROTOTYPE.md) ·
[Test results](docs/TESTING.md) · [Developer notes](docs/HANDOFF.md) · [Data storage](SECURITY.md)

This repository is private and proprietary. No open-source license has been granted.
