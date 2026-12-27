"""Sorting captured pages into patients: MRN changes, repeats, retakes and form order."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import capture_session
from capture_session import PageInfo, PatientBatch, UNKNOWN, info_from_lines, masked_mrn

Q = "duke_neuroradiology_headache_questionnaire_patient"


def page(name):
    """Stands in for a prepared page; only its identity matters here."""
    return type("Page", (), {"name": name, "issues": []})()


def q(number, mrn="00001234"):
    return PageInfo(Q, number == 1, number, 4, mrn)


def hit6(mrn="00001234", name=("ada", "example"), dob="1980-02-03"):
    return PageInfo("hit6", True, 1, 1, mrn, name, dob)


class PageInfoTests(unittest.TestCase):
    def test_labels_and_keys(self):
        self.assertEqual(q(2).label, "Headache questionnaire (patient), page 2 of 4")
        self.assertEqual(hit6().label, "HIT-6")
        self.assertEqual(UNKNOWN.label, "Form not recognized")
        self.assertEqual(q(2).key, (Q, 2))
        self.assertEqual(hit6().key, ("hit6", 1))
        self.assertEqual(PageInfo("image_information_brain_scan", True).key, ("image_information_brain_scan", 1))
        self.assertIsNone(PageInfo("image_information_brain_scan", False).key)   # continuation without page number
        self.assertIsNone(UNKNOWN.key)

    def test_masked_mrn_shows_only_the_last_four(self):
        self.assertEqual(masked_mrn("00123456"), "MRN ••3456")
        self.assertEqual(masked_mrn("123"), "MRN 123")
        self.assertEqual(masked_mrn(""), "")

    def test_reads_form_page_and_sticker_from_ocr_lines(self):
        def line(text, y):
            words = [{"text": word, "x": .1 + i * .05, "y": y, "width": .04, "height": .01} for i, word in enumerate(text.split())]
            return {"text": text, "words": words, "x": .1, "y": y, "width": .5, "height": .01}
        lines = [line("EXAMPLE, ADA", .05), line("DOB 02/03/1980 Sex F", .07), line("MRN 00001234", .09),
                 line("HIT-6 Headache Impact Test", .2), line("HA-230 Rev 02/2026 Page 1 of 1", .95)]
        info = info_from_lines(lines)
        self.assertEqual((info.form, info.first, info.number, info.count, info.mrn), ("hit6", True, 1, 1, "00001234"))
        self.assertEqual(info.dob, "1980-02-03")
        self.assertEqual(info_from_lines([]), PageInfo(None, False, None, None, "", ("", ""), ""))

    def test_reads_clinic_registration_form_identity(self):
        def line(text, y):
            words = [{"text": word, "x": .1 + i * .05, "y": y, "width": .04, "height": .01} for i, word in enumerate(text.split())]
            return {"text": text, "words": words, "x": .1, "y": y, "width": .8, "height": .01}
        lines = [
            line("PATIENT REGISTRATION", .05),
            line("Last name EXAMPLE First name ADA M.I.", .15),
            line("Date of birth (mm/dd/yyyy) 02/03/1980", .20),
            line("OFFICE USE ONLY MRN 00001234", .85),
            line("REG-100 Rev 02/2026 Page 1 of 1", .95),
        ]
        info = info_from_lines(lines)
        self.assertEqual((info.form, info.first, info.number, info.count), ("patient_records", True, 1, 1))
        self.assertEqual(info.mrn, "00001234")
        self.assertEqual(info.name, ("ada", "example"))
        self.assertEqual(info.dob, "1980-02-03")


class PatientBatchTests(unittest.TestCase):
    def test_pages_of_one_patient_in_any_order_come_out_in_form_order(self):
        batch = PatientBatch()
        captured = [("hit6", hit6()), ("q3", q(3)), ("q1", q(1)), ("unknown", UNKNOWN), ("q4", q(4)), ("q2", q(2)),
                    ("reg", PageInfo("patient_records", True, 1, 1, "00001234"))]
        for name, info in captured:
            self.assertEqual(batch.add(page(name), info, manual=False).kind, "added")
        order = [entry.page.name for entry in batch.current.ordered()]
        # The unrecognized page stays right after the page captured before it (q1).
        self.assertEqual(order, ["hit6", "q1", "unknown", "q2", "q3", "q4", "reg"])
        self.assertEqual(batch.current.mrn, "00001234")

    def test_a_new_mrn_finishes_the_patient_and_starts_the_next(self):
        batch = PatientBatch()
        batch.add(page("a1"), q(1), manual=False)
        batch.add(page("a2"), q(2, mrn=""), manual=False)          # sticker not read: stays with the patient
        outcome = batch.add(page("b1"), hit6(mrn="00005678"), manual=False)
        self.assertEqual(outcome.kind, "new-patient")
        self.assertEqual([entry.page.name for entry in outcome.finished.entries], ["a1", "a2"])
        self.assertEqual(outcome.finished.number, 1)
        self.assertEqual(batch.current.number, 2)
        self.assertEqual(batch.current.mrn, "00005678")

    def test_mrn_read_differently_but_same_name_and_birth_date_does_not_split(self):
        batch = PatientBatch()
        batch.add(page("a1"), hit6(), manual=False)
        outcome = batch.add(page("a2"), PageInfo(Q, True, 1, 4, "00001284", ("ada", "example"), "1980-02-03"), manual=False)
        self.assertEqual(outcome.kind, "added")
        self.assertEqual(batch.current.notes(batch.current.entries[1]), ["MRN differs from this patient"])

    def test_first_pages_without_a_readable_mrn_take_the_first_mrn_read(self):
        batch = PatientBatch()
        batch.add(page("a1"), q(1, mrn=""), manual=False)
        self.assertEqual(batch.add(page("a2"), q(2), manual=False).kind, "added")
        self.assertEqual(batch.current.mrn, "00001234")
        self.assertEqual(batch.current.notes(batch.current.entries[0]), ["MRN not read"])

    def test_an_automatic_repeat_is_refused_and_a_manual_one_is_a_retake(self):
        batch = PatientBatch()
        batch.add(page("first"), hit6(), manual=False)
        outcome = batch.add(page("again"), hit6(), manual=False)
        self.assertEqual(outcome.kind, "repeat")
        self.assertEqual([entry.page.name for entry in batch.current.entries], ["first"])
        outcome = batch.add(page("retake"), hit6(), manual=True)
        self.assertEqual(outcome.kind, "replaced")
        self.assertEqual([entry.page.name for entry in batch.current.entries], ["retake"])

    def test_a_repeat_without_a_readable_mrn_is_still_a_repeat(self):
        batch = PatientBatch()
        batch.add(page("first"), hit6(), manual=False)
        self.assertEqual(batch.add(page("again"), hit6(mrn=""), manual=False).kind, "repeat")

    def test_next_patient_after_a_refused_repeat_starts_with_that_page(self):
        batch = PatientBatch()
        batch.add(page("a"), hit6(mrn=""), manual=False)
        batch.add(page("b"), hit6(mrn="", name=("", ""), dob=""), manual=False)   # next patient's HIT-6, sticker unreadable
        finished = batch.next_patient()
        self.assertEqual([entry.page.name for entry in finished.entries], ["a"])
        self.assertEqual([entry.page.name for entry in batch.current.entries], ["b"])
        self.assertEqual(batch.current.number, 2)

    def test_next_patient_without_a_refused_page_starts_empty(self):
        batch = PatientBatch()
        self.assertIsNone(batch.next_patient())
        self.assertEqual(batch.current.number, 1)
        batch.add(page("a"), hit6(), manual=False)
        batch.add(page("x"), UNKNOWN, manual=False)             # a later page clears any refused repeat
        finished = batch.next_patient()
        self.assertEqual(len(finished.entries), 2)
        self.assertEqual(batch.current.entries, [])
        self.assertEqual(batch.current.number, 2)

    def test_a_different_patient_with_the_same_form_is_not_a_repeat(self):
        batch = PatientBatch()
        batch.add(page("a"), hit6(), manual=False)
        outcome = batch.add(page("b"), hit6(mrn="00005678", name=("grace", "sample"), dob="1975-01-01"), manual=False)
        self.assertEqual(outcome.kind, "new-patient")

    def test_remove(self):
        batch = PatientBatch()
        batch.add(page("a"), hit6(), manual=False)
        batch.add(page("b"), q(1), manual=False)
        batch.remove(batch.current.entries[0])
        self.assertEqual([entry.page.name for entry in batch.current.entries], ["b"])

    def test_next_patient_drops_refused_repeat_of_same_patient_and_remove_clears_skipped(self):
        # Same MRN: refused repeat belongs to the patient being finished, so drop it.
        batch = PatientBatch()
        batch.add(page("a"), hit6(mrn="00001234"), manual=False)
        self.assertEqual(batch.add(page("a_dup"), hit6(mrn="00001234"), manual=False).kind, "repeat")
        self.assertIsNotNone(batch.skipped)
        finished = batch.next_patient()
        self.assertEqual([entry.page.name for entry in finished.entries], ["a"])
        self.assertEqual(batch.current.entries, [])
        self.assertIsNone(batch.skipped)

        # Same person (matching name + DOB) even when MRN is unread or misread: drop it.
        batch2 = PatientBatch()
        batch2.add(page("a"), hit6(mrn="00001234", name=("ada", "example"), dob="1980-02-03"), manual=False)
        self.assertEqual(batch2.add(page("a_dup"), hit6(mrn="00001284", name=("ada", "example"), dob="1980-02-03"), manual=False).kind, "repeat")
        finished2 = batch2.next_patient()
        self.assertEqual([entry.page.name for entry in finished2.entries], ["a"])
        self.assertEqual(batch2.current.entries, [])
        self.assertIsNone(batch2.skipped)

        # remove() clears batch.skipped so a previously refused repeat is not carried over.
        batch3 = PatientBatch()
        batch3.add(page("a"), hit6(mrn="", name=("", ""), dob=""), manual=False)
        self.assertEqual(batch3.add(page("b"), hit6(mrn="", name=("", ""), dob=""), manual=False).kind, "repeat")
        self.assertIsNotNone(batch3.skipped)
        batch3.remove(batch3.current.entries[0])
        self.assertIsNone(batch3.skipped)
        self.assertIsNone(batch3.next_patient())
        self.assertEqual(batch3.current.entries, [])

    def test_repeat_and_retake_with_misread_mrn_and_retake_keeps_order(self):
        batch = PatientBatch()
        batch.add(page("q1"), PageInfo(Q, True, 1, 4, "00001234", ("ada", "example"), "1980-02-03"), manual=False)
        batch.add(page("unrecognized"), UNKNOWN, manual=False)
        batch.add(page("q2"), PageInfo(Q, False, 2, 4, "00001234", ("ada", "example"), "1980-02-03"), manual=False)
        misread_q1 = PageInfo(Q, True, 1, 4, "00001284", ("ada", "example"), "1980-02-03")
        # Automatic repeat with one-digit MRN misread for the same person is refused as repeat.
        self.assertEqual(batch.add(page("q1_auto"), misread_q1, manual=False).kind, "repeat")
        self.assertEqual(len(batch.current.entries), 3)
        # Manual retake replaces in place and keeps original order so follow-on UNKNOWN stays attached.
        outcome = batch.add(page("q1_retake"), misread_q1, manual=True)
        self.assertEqual(outcome.kind, "replaced")
        self.assertEqual(batch.current.entries[0].order, 1)
        self.assertEqual([entry.page.name for entry in batch.current.ordered()], ["q1_retake", "unrecognized", "q2"])


class ScannedFormTests(unittest.TestCase):
    PATIENT = "duke_neuroradiology_headache_questionnaire_patient"

    @staticmethod
    def lines(*texts):
        return [{"text": text, "words": [{"text": text, "x": .1, "y": .1 + i * .03, "width": .5, "height": .01}],
                 "x": .1, "y": .1 + i * .03, "width": .5, "height": .01} for i, text in enumerate(texts)]

    def test_a_title_identifies_a_page_whose_form_code_was_not_read(self):
        info = capture_session.info_from_lines(self.lines("Headache Questionnaire - Patient Self-Report", "Section 1 Onset of Headaches"))
        self.assertEqual((info.form, info.first, info.number, info.count), (self.PATIENT, True, 1, 4))

    def test_an_untitled_page_takes_the_form_of_the_patients_questionnaire_only(self):
        later = capture_session.info_from_lines(self.lines("Section 4 Position & Activity", "Section 5 Associated Symptoms & Prior Evaluation"))
        self.assertIsNone(later.form)
        self.assertEqual(later.later_page, 3)
        batch = capture_session.PatientBatch()
        batch.add(object(), later, manual=True)
        self.assertIsNone(batch.current.entries[0].info.form)
        batch = capture_session.PatientBatch()
        batch.add(object(), capture_session.PageInfo(self.PATIENT, True, 1, 4, "00123456"), manual=True)
        batch.add(object(), later, manual=True)
        self.assertEqual(batch.current.entries[1].info.key, (self.PATIENT, 3))

    def test_a_copy_with_an_unread_mrn_never_replaces_a_page_taken_by_hand(self):
        batch = capture_session.PatientBatch()
        first = object()
        batch.add(first, capture_session.PageInfo("hit6", True, 1, 1, "00123456"), manual=True)
        outcome = batch.add(object(), capture_session.PageInfo("hit6", True, 1, 1, ""), manual=True)
        self.assertEqual(outcome.kind, "repeat")
        self.assertIs(batch.current.entries[0].page, first)
        batch.next_patient()
        self.assertEqual(len(batch.current.entries), 1)   # the refused page starts the next patient

    def test_the_turn_that_puts_a_page_upright_follows_its_reading_direction(self):
        def line(*centers):
            return {"words": [{"text": "w", "x": x - .01, "y": y - .01, "width": .02, "height": .02} for x, y in centers]}
        right, left = line((.2, .5), (.5, .5), (.8, .5)), line((.8, .5), (.5, .5), (.2, .5))
        down, up = line((.5, .2), (.5, .5), (.5, .8)), line((.5, .8), (.5, .5), (.5, .2))
        for lines, turn in (([right], 0), ([left], 180), ([down], 270), ([up], 90), ([right, down], 0), ([], 0)):
            self.assertEqual(capture_session.page_turn(lines, 1000, 1000), turn)

if __name__ == "__main__":
    unittest.main()


class WindowsReadingTests(unittest.TestCase):
    """Tesseract (the Windows reader) reads each page twice; ``combine`` merges the reads."""

    def test_form_comes_from_whichever_read_recognized_it(self):
        from capture_session import combine
        merged = combine([PageInfo(mrn="00001234"), q(2)])
        self.assertEqual((merged.form, merged.number, merged.mrn), (q(2).form, 2, "00001234"))

    def test_an_mrn_counts_only_when_the_reads_agree(self):
        from capture_session import combine
        self.assertEqual(combine([hit6("00001234"), hit6("00001234")]).mrn, "00001234")
        self.assertEqual(combine([hit6("00001234"), hit6("")]).mrn, "00001234")
        self.assertEqual(combine([hit6("00001234"), hit6("00001284")]).mrn, "")
        self.assertEqual(combine([hit6(dob="1980-02-03"), hit6(dob="1980-02-08")]).dob, "")
        self.assertEqual(combine([hit6(name=("ada", "example")), hit6(name=("ada", "exarnple"))]).name, ("", ""))
        self.assertEqual(combine([]), UNKNOWN)

    def test_identify_page_reads_twice_with_tesseract(self):
        import tempfile
        from unittest.mock import patch
        from PIL import Image
        import capture_session
        import pipeline
        calls = []

        def fake_lines(path, width, height, executable, *, layout):
            calls.append((width, layout))
            return [{"text": "unused"}]
        reads = iter([hit6("00001234"), hit6("00001234")])
        with tempfile.TemporaryDirectory(prefix="qwikcap-capture-") as folder, \
                patch.object(pipeline, "_ocr_engine", lambda: ("tesseract", "tesseract")), \
                patch.object(pipeline, "_tesseract_lines", fake_lines), \
                patch.object(capture_session, "info_from_lines", lambda lines, module=None: next(reads)):
            info = capture_session.identify_page(Image.new("L", (100, 130), 255), Path(folder))
            self.assertEqual(list(Path(folder).iterdir()), [])     # page images are deleted at once
        self.assertEqual(info.mrn, "00001234")
        self.assertEqual(sorted(width for width, _ in calls), [100, 150])
        self.assertTrue(all(layout is pipeline._OCRLayout.AUTO for _, layout in calls))


class MrnShapeTests(unittest.TestCase):
    def test_shape(self):
        from capture_session import mrn_shape
        self.assertEqual(mrn_shape("02521199"), "99999999")
        self.assertEqual(mrn_shape(" AB-1234 "), "AA-9999")

    def test_an_mrn_with_another_pattern_is_flagged_not_a_new_patient(self):
        batch = PatientBatch()
        batch.add(page("a"), q(1, "00001234"), manual=False)
        outcome = batch.add(page("b"), q(2, "000012345"), manual=False)     # one digit too many: a misread
        self.assertEqual(outcome.kind, "added")
        self.assertIn("MRN differs from this patient", batch.current.notes(batch.current.entries[-1]))
        self.assertEqual(batch.add(page("c"), q(3, "00005678"), manual=False).kind, "new-patient")
