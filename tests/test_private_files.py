"""Private camera folders: owner-only, never follow links, and swept after a crash."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import private_files


@unittest.skipIf(os.name == "nt", "camera capture is Mac-only; permissions are POSIX")
class PrivateFilesTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="qc-private-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, True)
        patcher = patch.object(private_files.tempfile, "gettempdir", return_value=str(self.base))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_folder_and_files_are_owner_only_with_an_owner_marker(self):
        folder = private_files.make_private_dir("qwikcap-capture-")
        self.assertEqual(folder.parent, self.base)
        self.assertEqual(oct(folder.stat().st_mode & 0o777), "0o700")
        self.assertEqual((folder / private_files.MARKER).read_text(), str(os.getpid()))
        path = private_files.write_private_file(folder, "page.png", b"data")
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        with self.assertRaises(FileExistsError):
            private_files.write_private_file(folder, "page.png", b"again")
        for name in ("", ".", "..", "a/b", "../x"):
            with self.assertRaises(ValueError):
                private_files.write_private_file(folder, name, b"x")
        with self.assertRaises(ValueError):
            private_files.make_private_dir("other-")
        private_files.remove_private_dir(folder)
        self.assertFalse(folder.exists())

    def test_writing_never_follows_a_planted_link(self):
        folder = private_files.make_private_dir("qwikcap-capture-")
        target = self.base / "elsewhere.txt"
        target.write_text("keep")
        (folder / "page.png").symlink_to(target)
        with self.assertRaises(OSError):
            private_files.write_private_file(folder, "page.png", b"overwrite")
        self.assertEqual(target.read_text(), "keep")

    def test_remove_refuses_links_other_names_and_other_places(self):
        outside = self.base / "nested" / "qwikcap-capture-deeper"   # not directly in the temporary folder
        outside.mkdir(parents=True)
        private_files.remove_private_dir(outside)
        self.assertTrue(outside.exists())
        other = self.base / "keep-me"
        other.mkdir()
        private_files.remove_private_dir(other)
        self.assertTrue(other.exists())
        link = self.base / "qwikcap-capture-link"
        link.symlink_to(other)
        private_files.remove_private_dir(link)
        self.assertTrue(other.exists())

    def test_sweep_removes_only_folders_of_runs_that_are_gone(self):
        mine = private_files.make_private_dir("qwikcap-phone-")
        dead = Path(tempfile.mkdtemp(prefix="qwikcap-camera-", dir=self.base))
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        (dead / private_files.MARKER).write_text(str(process.pid))
        (dead / "frame.jpg").write_bytes(b"x")
        alive = Path(tempfile.mkdtemp(prefix="qwikcap-capture-", dir=self.base))
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        (alive / private_files.MARKER).write_text(str(sleeper.pid))
        young = Path(tempfile.mkdtemp(prefix="qwikcap-capture-", dir=self.base))
        old = Path(tempfile.mkdtemp(prefix="qwikcap-capture-", dir=self.base))
        past = time.time() - private_files.UNMARKED_GRACE_SECONDS - 60
        os.utime(old, (past, past))
        unrelated = Path(tempfile.mkdtemp(prefix="something-else-", dir=self.base))
        os.utime(unrelated, (past, past))
        decoy_target = Path(tempfile.mkdtemp(prefix="decoy-", dir=self.base))
        (self.base / "qwikcap-camera-link").symlink_to(decoy_target)
        (self.base / "qwikcap-capture-file").write_text("not a folder")

        removed = private_files.sweep_stale_private_dirs()
        self.assertEqual(removed, 2)
        self.assertFalse(dead.exists())
        self.assertFalse(old.exists())
        for kept in (mine, alive, young, unrelated, decoy_target, self.base / "qwikcap-camera-link", self.base / "qwikcap-capture-file"):
            self.assertTrue(os.path.lexists(kept), kept)
        private_files.remove_private_dir(mine)

    def test_folders_left_open_are_removed_at_exit(self):
        folder = private_files.make_private_dir("qwikcap-capture-")
        private_files._remove_all()
        self.assertFalse(folder.exists())


if __name__ == "__main__":
    unittest.main()
