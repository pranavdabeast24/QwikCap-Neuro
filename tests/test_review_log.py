"""Correction log: what the reader filled, what the screen highlighted, what the reviewer kept."""
from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review_log
from server import project_record

SCHEMA = [{"name": "record_id", "type": "text"}, {"name": "mrn", "type": "text"}, {"name": "age", "type": "integer"},
          {"name": "race", "type": "choice"}, {"name": "other_text", "type": "text"}, {"name": "days", "type": "integer"}]


def no_errors(_schema, _values, _record):
    return {}


def record(**overrides):
    base = {"values": {"record_id": "NEW000001", "mrn": "02521199", "age": "41", "race": "1", "other_text": "migraine", "days": "15"},
            "machineValues": {"record_id": "NEW000001", "mrn": "02521199", "age": "41", "race": "1", "other_text": "", "days": "14"},
            "evidence": {"mrn": {"mapping": "clinic-identity", "method": "pdf-text", "text": "02521199", "page": 2},
                         "age": {"mapping": "clinic-answer-region", "method": "pdf-text", "text": "41", "page": 2},
                         "race": {"mapping": "clinic-checkbox", "method": "apple-vision", "text": "X", "page": 3},
                         "days": {"mapping": "clinic-table-column", "method": "apple-vision", "text": "14", "page": 4}},
            "issues": [], "bundleSources": [{"sha256": "b" * 64}, {"sha256": "a" * 64}], "paceCorrections": []}
    base.update(overrides)
    return base


class EntryTests(unittest.TestCase):
    def entries(self, rec=None):
        rec = rec or record()
        return {entry["field"]: entry for entry in review_log.approval_entries(SCHEMA, rec, no_errors, [f["name"] for f in SCHEMA], "Fictional Reviewer")}

    def test_outcome_and_highlight_use_what_the_reader_filled(self):
        entries = self.entries()
        self.assertEqual((entries["age"]["highlight"], entries["age"]["outcome"]), ("", "kept"))
        self.assertEqual((entries["race"]["highlight"], entries["race"]["outcome"]), ("", "kept"))
        self.assertEqual((entries["other_text"]["highlight"], entries["other_text"]["outcome"]), ("Blank", "changed"))
        self.assertEqual((entries["days"]["highlight"], entries["days"]["outcome"]), ("Scanned", "changed"))
        self.assertEqual((entries["days"]["machine"], entries["days"]["final"], entries["days"]["read"]), ("14", "15", "14"))

    def test_identity_values_are_never_written(self):
        entries = self.entries()
        for name in ("record_id", "mrn"):
            self.assertNotIn("machine", entries[name])
            self.assertNotIn("final", entries[name])
            self.assertNotIn("read", entries[name])
        self.assertNotIn("02521199", json.dumps(list(entries.values())))

    def test_redrawn_answer_area_counts_as_a_correction(self):
        rec = record(paceCorrections=[{"field": "age"}])
        self.assertEqual(self.entries(rec)["age"]["outcome"], "redrawn")

    def test_packet_key_ignores_source_order_and_hides_hashes(self):
        first = self.entries()["age"]["source"]
        second = self.entries(record(bundleSources=[{"sha256": "a" * 64}, {"sha256": "b" * 64}]))["age"]["source"]
        self.assertEqual(first, second)
        self.assertNotIn("a" * 24, first)

    def test_records_without_reader_values_are_not_logged(self):
        self.assertEqual(review_log.approval_entries(SCHEMA, record(machineValues=None), no_errors, ["age"]), [])

    def test_machine_values_are_saved_with_the_project(self):
        rec = {"filename": "f.pdf", "sourceData": "", "sourceHash": "0", "values": {"age": "41"}, "machineValues": {"age": "40"}}
        self.assertEqual(project_record(rec)["machineValues"], {"age": "40"})


class LogFileTests(unittest.TestCase):
    def test_append_load_keeps_latest_approval_per_answer(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sub" / "review-log.jsonl"
            first = review_log.approval_entries(SCHEMA, record(), no_errors, ["age", "days"])
            review_log.append(first, path)
            again = record()
            again["values"] = {**again["values"], "age": "42"}
            review_log.append(review_log.approval_entries(SCHEMA, again, no_errors, ["age", "days"]), path)
            with open(path, "a") as handle:
                handle.write("not json\n")
            loaded = {entry["field"]: entry for entry in review_log.load(path)}
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded["age"]["outcome"], "changed")
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_no_path_means_no_logging(self):
        self.assertIsNone(review_log.append([{"field": "age"}], None))
        self.assertEqual(review_log.load(None), [])
        with patch.dict(os.environ, {"QWIKCAP_REVIEW_LOG": "off"}):
            self.assertIsNone(review_log.log_path())

    def test_session_logs_only_when_given_a_path(self):
        from desktop_model import DesktopSession
        session = DesktopSession()
        try:
            self.assertIsNone(session.review_log_path)
        finally:
            session.close()


class SummaryTests(unittest.TestCase):
    def make(self, plain, plain_changed, flagged=0, flagged_changed=0):
        entries = []
        for index in range(plain):
            entries.append({"source": f"p{index % 7}", "field": f"f{index}", "instrument": "hit6", "highlight": "",
                            "outcome": "changed" if index < plain_changed else "kept"})
        for index in range(flagged):
            entries.append({"source": "p0", "field": f"g{index}", "instrument": "clinic", "highlight": "Scanned",
                            "outcome": "changed" if index < flagged_changed else "kept"})
        return review_log.summarize(entries)

    def test_too_few_answers_gives_no_verdict(self):
        summary = self.make(50, 0)
        self.assertIsNone(summary["safe"])
        self.assertIn("Too few", summary["verdict"])

    def test_rare_changes_without_highlight_look_safe(self):
        summary = self.make(1000, 1, 40, 10)
        self.assertTrue(summary["safe"])
        rows = {row["highlight"]: row for row in summary["byHighlight"]}
        self.assertEqual((rows["Scanned"]["answers"], rows["Scanned"]["changed"]), (40, 10))
        self.assertEqual(summary["byHighlight"][0]["highlight"], "Not highlighted")

    def test_frequent_changes_without_highlight_are_listed(self):
        summary = self.make(400, 12)
        self.assertFalse(summary["safe"])
        self.assertEqual(len(summary["missed"]), 12)
        self.assertIn("changed_without_highlight", review_log.report_csv(summary))

    def test_upper_bound(self):
        self.assertAlmostEqual(review_log.upper_bound(0, 300), .0126, places=3)
        self.assertEqual(review_log.upper_bound(0, 0), 1.0)
        self.assertLess(review_log.upper_bound(1, 1000), .01)


if __name__ == "__main__":
    unittest.main()
