import os
from pathlib import Path
import sys
import tempfile
import unittest


APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

from system.scanner import ScannerMap  # noqa: E402


class ExcludeFilesTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        for name in ("town/inn", "fixtures/cave", "fixtures/deep/street",
                     "fixtures-other/map"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("arch map\nend\n")
        self.files = sorted(str(path) for path in self.root.rglob("*")
                            if path.is_file())

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_relative_directory_is_resolved_against_scan_root(self):
        kept, excluded = ScannerMap.exclude_files(
            self.files, str(self.root), ["fixtures"])

        self.assertEqual(
            sorted(str(self.root / name) for name in
                   ("fixtures/cave", "fixtures/deep/street")),
            sorted(excluded))
        # A sibling that only shares the name prefix stays in the scan.
        self.assertIn(str(self.root / "fixtures-other/map"), kept)
        self.assertIn(str(self.root / "town/inn"), kept)

    def test_absolute_directory(self):
        kept, excluded = ScannerMap.exclude_files(
            self.files, "/elsewhere", [str(self.root / "town")])

        self.assertEqual([str(self.root / "town/inn")], excluded)
        self.assertEqual(3, len(kept))

    def test_no_exclusions_keeps_everything(self):
        kept, excluded = ScannerMap.exclude_files(
            self.files, str(self.root), [])

        self.assertEqual(self.files, kept)
        self.assertEqual([], excluded)


if __name__ == "__main__":
    unittest.main()
