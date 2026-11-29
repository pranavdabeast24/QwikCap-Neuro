"""First-run setup from a REDCap Data Import Template and Data Dictionary."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(Path(__file__).parent)]
import redcap_setup
from redcap_fixtures import pace_dictionary_csv
from desktop_model import DesktopSession, InputError

PACE_TEMPLATE = ROOT / "spreadsheets" / "pace-import-template.csv"
SAMPLE_TEMPLATE = ROOT / "samples" / "redcap-import-template.csv"
SAMPLE_DICTIONARY = ROOT / "samples" / "sample-data-dictionary.csv"


class FilesTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.dir = Path(self.folder.name)
        self.pace_dictionary = self.dir / "PACE_DataDictionary.csv"
        self.pace_dictionary.write_text(pace_dictionary_csv())

    def write(self, name, text):
        path = self.dir / name
        path.write_text(text)
        return path

    def test_dictionary_types_choices_and_checkbox_expansion(self):
        path = self.write("dd.csv", "Variable / Field Name,Form Name,Field Type,Field Label,\"Choices, Calculations, OR Slider Labels\","
                          "Text Validation Type OR Show Slider Number,Required Field?,Branching Logic (Show field only if...)\n"
                          "record_id,intake,text,Record ID,,,y,\n"
                          "dob,intake,text,<b>Date of birth</b>,,date_mdy,y,\n"
                          "sex,intake,radio,Sex,\"1, Female | 2, Male\",,y,[age] > 1\n"
                          "race,intake,checkbox,Race,\"1, Asian | 2, White\",,,\n"
                          "bmi,intake,calc,BMI,[w]/[h],,,\n")
        fields, forms, skipped = redcap_setup.read_dictionary(path)
        by = {field["name"]: field for field in fields}
        self.assertEqual(list(by), ["record_id", "dob", "sex", "race___1", "race___2"])
        self.assertEqual((by["dob"]["type"], by["dob"]["label"], by["dob"]["sourceDateFormat"]), ("date", "Date of birth", "mdy"))
        self.assertEqual(by["sex"]["choices"], {"1": "Female", "2": "Male"})
        self.assertFalse(by["sex"]["required"], "branching fields are never required")
        self.assertEqual(by["race___2"]["label"], "Race (White)")
        self.assertEqual([item["name"] for item in skipped], ["bmi"])
        self.assertEqual(forms["intake"]["questions"], 4)

    def test_pace_files_use_the_automatic_pace_reader(self):
        columns = redcap_setup.template_columns(PACE_TEMPLATE)
        plan = redcap_setup.plan(columns, *redcap_setup.read_dictionary(self.pace_dictionary), pace_columns=columns)
        self.assertEqual((plan["reader"], plan["columns"], plan["missing"]), ("pace", 512, []))
        self.assertEqual(len(plan["bookkeeping"]), 12)
        self.assertEqual(len(plan["forms"]), 9)

    def test_other_projects_read_by_label_in_template_order(self):
        columns = redcap_setup.template_columns(SAMPLE_TEMPLATE)
        plan = redcap_setup.plan(columns, *redcap_setup.read_dictionary(SAMPLE_DICTIONARY), pace_columns=["record_id"])
        self.assertEqual(plan["reader"], "labels")
        self.assertEqual([field["name"] for field in plan["schema"]], columns)

    def test_wrong_files_explain_what_to_download(self):
        with self.assertRaisesRegex(redcap_setup.SetupError, "Data Dictionary. Choose it as the second"):
            redcap_setup.template_columns(SAMPLE_DICTIONARY)
        with self.assertRaisesRegex(redcap_setup.SetupError, "could not be opened"):
            redcap_setup.read_dictionary(self.write("codebook.pdf", "%PDF-1.4"))
        with self.assertRaisesRegex(redcap_setup.SetupError, "Data Import Template. Choose it as the first"):
            redcap_setup.read_dictionary(SAMPLE_TEMPLATE)
        with self.assertRaisesRegex(redcap_setup.SetupError, "same REDCap project"):
            redcap_setup.plan(redcap_setup.template_columns(PACE_TEMPLATE), *redcap_setup.read_dictionary(SAMPLE_DICTIONARY))

    def test_each_step_accepts_only_its_file_types(self):
        redcap_setup.check_template_type("Study_ImportTemplate.csv")
        redcap_setup.check_template_type("Study_ImportTemplate.xlsx")
        redcap_setup.check_specification_type("Study_Codebook.pdf")
        redcap_setup.check_specification_type("Study_DataDictionary.csv")
        with self.assertRaisesRegex(redcap_setup.SetupError, "codebook. Choose it as the second"):
            redcap_setup.check_template_type("Study_Codebook.pdf")
        for wrong in ("notes.docx", "Study_ImportTemplate.xlsx"):
            with self.assertRaises(redcap_setup.SetupError):
                redcap_setup.check_specification_type(wrong)

    def test_form_titles_read_naturally(self):
        self.assertEqual(redcap_setup.form_title("image_information_ct_dsm_or_fluroscopic_guided"), "Image Information CT DSM or Fluroscopic Guided")
        self.assertEqual(redcap_setup.form_title("hit6"), "HIT6")

    def test_saved_files_are_reused_and_can_be_forgotten(self):
        settings = self.dir / "settings"
        self.assertIsNone(redcap_setup.saved(settings))
        info = redcap_setup.save(SAMPLE_TEMPLATE, SAMPLE_DICTIONARY, settings)
        template, dictionary, loaded = redcap_setup.saved(settings)
        self.assertEqual((template.read_bytes(), dictionary.read_bytes()), (SAMPLE_TEMPLATE.read_bytes(), SAMPLE_DICTIONARY.read_bytes()))
        self.assertEqual(loaded["templateName"], info["templateName"])
        redcap_setup.forget(settings)
        self.assertIsNone(redcap_setup.saved(settings))


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.session = DesktopSession()
        self.addCleanup(self.session.close)

    def test_generic_project_configures_fields_template_and_mapping(self):
        summary = self.session.setup_redcap_project(SAMPLE_TEMPLATE, SAMPLE_DICTIONARY)
        state = self.session.snapshot()
        self.assertEqual(summary["reader"], "labels")
        self.assertEqual([field["name"] for field in state["schema"]], ["record_id", "visit_date", "age", "consent", "symptom_score", "notes"])
        self.assertEqual(state["template"]["name"], SAMPLE_TEMPLATE.name)
        self.assertEqual(set(state["template"]["mappings"]), {field["name"] for field in state["schema"]})
        self.assertFalse(self.session.dirty)

    def test_pace_project_uses_pace_automatic_review(self):
        with tempfile.TemporaryDirectory() as folder:
            dictionary = Path(folder) / "dd.csv"
            dictionary.write_text(pace_dictionary_csv())
            summary = self.session.setup_redcap_project(PACE_TEMPLATE, dictionary)
        self.assertEqual(summary["reader"], "pace")
        self.assertEqual(self.session.snapshot()["profile"], "pace-auto-v1")

    def test_bad_pair_leaves_the_project_unchanged(self):
        self.session.use_pace_auto_profile()
        before = self.session.snapshot()["schema"]
        with self.assertRaises(InputError):
            self.session.setup_redcap_project(PACE_TEMPLATE, SAMPLE_DICTIONARY)
        self.assertEqual(self.session.snapshot()["schema"], before)


if __name__ == "__main__":
    unittest.main()
