"""Reading REDCap's Data Dictionary Codebook PDF."""
import os
from pathlib import Path
import json
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import redcap_codebook
import redcap_setup

# The study's own codebook is not stored in the repository. Point this at it to run the full check.
CODEBOOK = os.environ.get("QWIKCAP_TEST_CODEBOOK", "")


class LabelAndChoiceTests(unittest.TestCase):
    def test_wrapped_labels_join_and_field_notes_are_dropped(self):
        join = redcap_codebook._join_label
        self.assertEqual(join(["Please provide a brief description of your current", "headache"]),
                         "Please provide a brief description of your current headache")
        self.assertEqual(join(["Date of CT scan", "enter most recent if multiple"]), "Date of CT scan")
        self.assertEqual(join(["When did you first start having your current headaches?", "If you do not know the exact date, use"]),
                         "When did you first start having your current headaches?")
        self.assertEqual(join(["Section Header: Section 3: In the past 28 days, how many", "Days",
                               "In the past 28 days, how many days was your headache:", "Severe (could not function)"]),
                         "In the past 28 days, how many days was your headache: Severe (could not function)")

    def test_choices_for_radio_and_wrapped_checkbox_options(self):
        self.assertEqual(redcap_codebook._choices("radio", "sex", ["1   Female", "2   Male"]), "1, Female | 2, Male")
        self.assertEqual(redcap_codebook._choices("checkbox", "loc", ["1    loc___1     Temporal", "(Around", "Temples)", "2    loc___2   Neck"]),
                         "1, Temporal (Around Temples) | 2, Neck")


@unittest.skipUnless(CODEBOOK and Path(CODEBOOK).is_file(), "set QWIKCAP_TEST_CODEBOOK to the PACE codebook PDF")
class PaceCodebookTests(unittest.TestCase):
    def test_codebook_matches_the_verified_pace_catalog(self):
        catalog = json.loads((ROOT / "study_profiles" / "pace.json").read_text())
        reference = {field["name"]: field for field in catalog["fields"]}
        fields, forms, skipped = redcap_setup.read_dictionary(CODEBOOK)
        self.assertEqual(len(forms), 9)
        for field in fields:
            self.assertIn(field["name"], reference)
            self.assertEqual(field["type"], reference[field["name"]]["type"], field["name"])
            self.assertEqual(field.get("choices"), reference[field["name"]].get("choices"), field["name"])
        plan = redcap_setup.plan(catalog["columns"], fields, forms, skipped, catalog["columns"])
        self.assertEqual((plan["reader"], plan["missing"]), ("pace", []))


if __name__ == "__main__":
    unittest.main()
