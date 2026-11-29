# QwikCap v1 prototype

QwikCap is a desktop app that copies suggested answers from PDF forms into a PACE spreadsheet.
You check each answer beside its source before you export.
Files are processed on your computer.

## Open the app

1. Open the [updated prototype release](https://github.com/pranavdabeast24/capitolinus-form-extraction/releases/tag/v1.1.1-prototype). Sign in to GitHub with access to this private repository.
2. Download the ZIP for your computer and extract it.
3. On an Apple Silicon Mac, open **QwikCap.app**. On 64-bit Windows, open **QwikCap/QwikCap.exe**. Keep the whole extracted folder together.

The packaged app does not need Python or Excel.
To run a clone or edit the software, follow [Run from source](docs/GETTING_STARTED.md).

## Process a document

1. Click **Add documents**. Select all PDFs for a patient, or a small batch of patients.
2. Check every source sticker. MRN links the forms; name and birth date must agree. Select the verification checkbox and click **Check patient group**. Then click **Add checked patients**.
3. Select a patient. Scan the **Answers** list beside the source and correct any answer that is wrong.
   Click **Confirm N matched** to confirm every answer the reader matched to a source box.
   Then check each highlighted row (Blank, Unreadable, Inferred, Unsure, Scanned) and click **Confirm & next**.
   Click an answer's ✓ cell to confirm or unconfirm it. Right-click an answer to **Redraw answer area** or expand a long text answer.
4. Choose **Advanced > PACE fields and layouts > Save form layout…** to reuse corrected boxes on matching forms. Load that layout for the next batch.
5. Enter your name in **Reviewer**, then click **Approve patient**.
6. Open **Export**. Check the preview, click **Confirm column mapping**, then **Export XLSX…** or **Export CSV…**. Both use the same 512 PACE columns.
7. Use **File > Save project as…** to keep the documents, answers and unfinished review.

PACE is the only preset. The output has 512 columns and one row per approved patient.
The answer list covers the uploaded forms. Empty columns for other forms stay empty.
Right-click an answer and choose **Add PACE field…**, clear Search, and choose **All instruments** to browse the full field catalog.
A saved layout contains rules. A saved project also contains source documents and answers.
Reopened projects require fresh review and approval.
**Advanced > Show advanced controls** brings back the less-used buttons.

### Correction log

Each approval adds one line per answer to a log on this computer
(macOS: `~/Library/Application Support/QwikCap/review-log.jsonl`; Windows: `%LOCALAPPDATA%\QwikCap\review-log.jsonl`).
It records what the reader filled in, whether the answer was highlighted, and whether the reviewer kept, changed or redrew it.
MRN, names, birth dates and record IDs are never stored. Other answers are, so keep the log under the same rules as patient files.
Set `QWIKCAP_REVIEW_LOG=off` to turn it off, or to a file path to move it.
**Advanced > Review > Correction report…** shows how often reviewers changed unhighlighted answers.
Rely on **Confirm N matched** only once the report has enough answers and says it looks safe for your forms.

[Try one supplied patient](docs/SIH_CLINIC_WORKFLOW.md) · [Four original intake PDFs](datasets/sih-variants-synthetic/README.md) · [Find fields and understand blanks](docs/FIELD_COVERAGE.md) · [Correct and reuse a layout](docs/CUSTOM_FORMS.md)

## Read small fields

Use **＋** and **−** above the page, or double-click the area you want to read.
Shift-double-click zooms out. Hold Command on Mac or Ctrl on Windows while scrolling to zoom at the cursor.
Scroll normally to move down the page. Use **Fit width** to reset the view.
Click **Larger view…** for a separate, resizable source window.
Close that window to return to answer review or draw a correction.
Zoom does not confirm or change an answer.

## Know the v1 limits

Review every answer and use small batches. Some source fields remain blank or need correction.
New-record exports use temporary row IDs. Select automatic numbering for new records in REDCap; the app does not update existing REDCap records by MRN.
Projects and exports are not encrypted. Mac builds are not notarized, and Windows builds are unsigned.
Read [prototype status and remaining work](docs/V1_PROTOTYPE.md) before a research pilot with real records.

The original clinic packet matched 2,374 of 2,555 non-ID cells in train and 2,434 of 2,555 in test, including blanks.
Every exported cell matched the saved review. [Test results](docs/TESTING.md) explain the remaining gaps.

[Developer handoff](docs/HANDOFF.md) · [Sample patients](docs/TEST_PATIENTS.md) · [Data storage](SECURITY.md) · [Licensing](docs/LICENSING.md)

This repository is private and proprietary. No open-source license has been granted.
