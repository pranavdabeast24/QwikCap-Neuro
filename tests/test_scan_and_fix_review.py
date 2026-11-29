"""Scan-and-fix review: confirm matched answers in bulk, check only highlighted ones."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desktop import ANSWER_FILTERS, DesktopApp
import review_log

FORMS = ROOT / "datasets" / "sih-clinic-synthetic" / "train" / "forms"
PATIENT = [FORMS / f"doc_{number}.pdf" for number in (11, 12, 13, 18, 24)]


class AttentionReasonTests(unittest.TestCase):
    def reason(self, name, value, evidence=None, saved=None, errors=(), issues=()):
        app = DesktopApp.__new__(DesktopApp)
        app.snapshot = {"schema": [{"name": "record_id"}, {"name": name}]}
        app.review_values = {name: value}
        record = {"values": {name: value if saved is None else saved}, "evidence": {name: evidence} if evidence else {}, "issues": list(issues)}
        return app._attention_reason(record, {"name": name}, {key: "bad" for key in errors})

    def test_clean_source_match_needs_no_look(self):
        self.assertEqual(self.reason("age", "41", {"mapping": "clinic-checkbox"}), "")

    def test_exceptions_are_highlighted_in_priority_order(self):
        self.assertEqual(self.reason("age", "x", {"mapping": "clinic-checkbox"}, errors=["age"]), "Invalid")
        self.assertEqual(self.reason("age", "", issues=["age: The answer region could not be read"]), "Unreadable")
        self.assertEqual(self.reason("age", ""), "Blank")
        self.assertEqual(self.reason("age", "1", {"mapping": "clinic-narrative-assertion"}), "Inferred")
        self.assertEqual(self.reason("age", "1", {"mapping": "clinic-answer-region-review"}), "Unsure")
        self.assertEqual(self.reason("age", "41"), "No box")
        self.assertEqual(self.reason("age", "42", {"mapping": "clinic-checkbox"}, saved="41"), "Edited")

    def test_scanned_answers_are_never_bulk_confirmed(self):
        self.assertEqual(self.reason("prov_other", "1", {"mapping": "clinic-procedure-literal", "method": "apple-vision"}), "Scanned")
        self.assertEqual(self.reason("days", "14", {"mapping": "clinic-table-column", "text": "14", "method": "tesseract"}), "Scanned")
        self.assertEqual(self.reason("age", "41", {"mapping": "clinic-answer-region", "method": "pdf-text"}), "")

    def test_scanned_ticks_and_circles_are_confirmable(self):
        self.assertEqual(self.reason("race", "1", {"mapping": "clinic-checkbox", "text": "X", "method": "apple-vision"}), "")
        self.assertEqual(self.reason("sex", "2", {"mapping": "clinic-circled-choice", "text": "Male", "method": "apple-vision"}), "")
        self.assertEqual(self.reason("cough", "3", {"mapping": "clinic-table-column", "text": "X", "method": "apple-vision"}), "")


@unittest.skipUnless(all(path.exists() for path in PATIENT), "supplied clinic packet not present")
class ScanAndFixFlowInFreshProcess(unittest.TestCase):
    """macOS Tk can block update() in a second interpreter, so the real-window flow runs in its own process."""

    def test_flow(self):
        if os.environ.get("QWIKCAP_FLOW_CHILD"):
            self.skipTest("running inside the child process")
        result = subprocess.run([sys.executable, "-m", "unittest", "-q", "test_scan_and_fix_review.ScanAndFixFlowTests"],
                                cwd=Path(__file__).parent, env={**os.environ, "QWIKCAP_FLOW_CHILD": "1"},
                                capture_output=True, text=True, timeout=240)
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        if "skipped" in (result.stderr.strip().splitlines() or [""])[-1]:
            self.skipTest("Tk display unavailable in the child process")


@unittest.skipUnless(os.environ.get("QWIKCAP_FLOW_CHILD") and all(path.exists() for path in PATIENT), "runs in a fresh child process")
class ScanAndFixFlowTests(unittest.TestCase):
    """The supplied patient goes from PDFs to an approved Excel row without per-field clicking."""

    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.root.withdraw()
        # A hidden window cannot dismiss a modal dialog; record dialogs instead of blocking.
        self.dialogs = []
        for name in ("showerror", "showwarning", "showinfo"):
            patcher = patch(f"desktop.messagebox.{name}", side_effect=lambda *args, _name=name, **_kw: self.dialogs.append((_name, args)))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = DesktopApp(self.root)
        self.log_folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.log_folder.cleanup)
        self.app.session.review_log_path = Path(self.log_folder.name) / "review-log.jsonl"

    def tearDown(self):
        self.app.commands.put(None)
        self.app.thread.join(timeout=5)
        self.app.session.close()
        self.root.destroy()

    def wait(self):
        for _ in range(6000):
            self.root.update()
            if not self.app.busy:
                return
            time.sleep(.01)
        self.fail("desktop operation did not finish")

    def test_bulk_confirm_leaves_only_highlighted_answers_then_exports_xlsx(self):
        app = self.app
        app._submit("Import", lambda: app.session.import_pace_documents([str(path) for path in PATIENT]))
        self.wait()
        groups = app.snapshot["pendingPatientGroups"]
        self.assertEqual([group["mrn"] for group in groups], ["02521199"])
        app._submit("Add", lambda: app.session.confirm_pace_groups([groups[0]["id"]], confirmed_identity=True))
        self.wait()

        triage, _ = app._triage()
        flagged = {field["name"] for field, reason in triage if reason}
        self.assertTrue(flagged, "the packet has blank and unreadable answers to check")
        app.confirm_matched()
        self.wait()
        record = app._record()
        confirmed = set(record["confirmed"])
        self.assertEqual(confirmed, {field["name"] for field, reason in triage if not reason})
        self.assertFalse(confirmed & flagged, "highlighted answers must be confirmed individually")
        self.assertEqual(app.answer_filter.get(), ANSWER_FILTERS[2])
        self.assertEqual(set(app.field_tree.get_children()), flagged)

        # Approval stays blocked until each highlighted answer is checked.
        app.reviewer_var.set("Fictional Reviewer")
        app.approve_record()
        self.wait()
        self.assertEqual([name for name, _ in self.dialogs], ["showerror"])
        self.dialogs.clear()
        app._select_field(app.field_tree.get_children()[0])
        for _ in flagged:
            app.confirm_and_next()
            self.wait()
        self.assertTrue(set(app._record()["applicableFields"]) <= set(app._record()["confirmed"]))
        app.approve_record()
        self.wait()
        self.assertEqual(app._record()["status"], "approved", self.dialogs)
        self.assertEqual(app.reviewer_var.get(), "Fictional Reviewer")

        # Approval logged every answer locally, with the highlight the reviewer saw and nothing changed.
        logged = review_log.load(app.session.review_log_path)
        self.assertEqual({entry["field"] for entry in logged}, set(app._record()["applicableFields"]))
        self.assertEqual({entry["field"] for entry in logged if entry["highlight"]}, flagged)
        self.assertEqual({entry["outcome"] for entry in logged}, {"kept"})
        self.assertNotIn("02521199", app.session.review_log_path.read_text())

        # The default PACE template is CSV; Excel export reuses the same confirmed 512 columns.
        self.assertTrue(app._xlsx_convertible())
        app.confirm_mapping()
        self.wait()
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "patients.xlsx"
            with patch("desktop.filedialog.asksaveasfilename", return_value=str(output)):
                app.export("xlsx")
                self.wait()
            rows = list(load_workbook(output).active.values)
        self.assertEqual(self.dialogs, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[0]), 512)
        exported = dict(zip(rows[0], rows[1]))
        self.assertEqual(exported["mrn"], "02521199")
        self.assertEqual(exported["patient_first"], "Kwame")


if __name__ == "__main__":
    unittest.main()
