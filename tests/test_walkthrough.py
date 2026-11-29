"""Welcome prompt preference for the guided walkthrough."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import walkthrough


class PreferenceTests(unittest.TestCase):
    def test_welcome_shows_until_dont_show_again_is_ticked(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = Path(folder) / "QwikCap" / "redcap-project"
            self.assertTrue(walkthrough.show_welcome(settings))
            walkthrough.set_hide_welcome(settings, True)
            self.assertFalse(walkthrough.show_welcome(settings))
            walkthrough.set_hide_welcome(settings, False)
            self.assertTrue(walkthrough.show_welcome(settings))

    def test_tests_and_verification_runs_never_show_it(self):
        self.assertFalse(walkthrough.show_welcome(None))

    def test_every_step_names_something_to_point_at(self):
        for title, text, targets, tab in walkthrough.steps(None):
            self.assertTrue(title and text and targets)
            self.assertIn(tab, (0, 1))


if __name__ == "__main__":
    unittest.main()
