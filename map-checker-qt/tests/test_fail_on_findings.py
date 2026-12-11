import contextlib
import importlib.util
import io
from pathlib import Path
import queue
import sys
import tempfile
import unittest


APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

SPEC = importlib.util.spec_from_file_location(
    "map_checker_application_fail_on_findings", APP_ROOT / "map-checker.py"
)
APPLICATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(APPLICATION)


def finding(path, description, severity="warning", loc=(3, 4)):
    if loc is not None:
        description += "&nbsp;<br><b>X</b>: {}&nbsp;<br><b>Y</b>: {}".format(
            *loc)
    return {
        "file": {"name": "map", "path": path, "is_map": True},
        "severity": severity,
        "description": description,
        "explanation": "",
        "loc": list(loc) if loc is not None else None,
    }


class Config:
    def __init__(self, root):
        self.root = root

    def load(self, appdir):
        pass

    def save(self):
        raise AssertionError("headless runs must not save config")

    def set(self, section, option, value):
        pass


class FakeDatabase:
    def __init__(self):
        self.purged = False

    def purge(self, path=None):
        self.purged = True


class FakeMapChecker:
    definitionFilesData = {"archetype": {}, "artifact": {}, "region": {}}

    def __init__(self, config, errors):
        self.path = str(config.root)
        self.queue = queue.Queue()
        self.db = FakeDatabase()
        self.errors = errors

    def scan(self, **kwargs):
        for error in self.errors:
            self.queue.put(error)
        return True

    def exit(self):
        pass


class FailOnFindingsTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.maps = self.root / "maps"
        self.maps.mkdir()
        self.map_path = str(self.maps / "town" / "inn")

    def tearDown(self):
        self.temporary_directory.cleanup()

    def _run(self, args, errors):
        checker = {}

        def factory(cfg):
            checker["instance"] = FakeMapChecker(cfg, errors)
            return checker["instance"]

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = APPLICATION.main(
                args + ["--directory", str(self.maps)],
                config_factory=lambda: Config(self.root),
                map_checker_factory=factory,
            )
        self.assertTrue(checker["instance"].db.purged)
        return result, output.getvalue()

    def test_clean_scan_passes(self):
        result, output = self._run(
            ["--fail-on-findings"],
            [finding(self.map_path, "Ignored.", severity="fixed")])
        self.assertEqual(0, result)
        self.assertIn("No map checker findings.", output)

    def test_any_finding_fails(self):
        result, output = self._run(
            ["--fail-on-findings"],
            [finding(self.map_path, "Monster has no loot."),
             finding(self.map_path, "Monster has no race set."),
             finding(self.map_path, "Ignored.", severity="fixed")])
        self.assertEqual(1, result)
        self.assertIn("Monster has no loot.", output)
        self.assertIn("Monster has no race set.", output)
        self.assertIn("2 map checker findings.", output)

    def test_catalog_diagnostics_fail(self):
        error = finding(self.map_path, "x", severity="error", loc=None)
        error["source"] = {"line": 1, "column": 1}
        error["code"] = "catalog-error"
        result, output = self._run(["--fail-on-findings"], [error])
        self.assertEqual(1, result)
        self.assertIn("1 map checker findings.", output)

    def test_baseline_options_are_gone(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = APPLICATION.main(
                ["--baseline", "x.json"],
                config_factory=lambda: Config(self.root),
                map_checker_factory=lambda cfg: FakeMapChecker(cfg, []),
            )
        self.assertEqual(2, result)


if __name__ == "__main__":
    unittest.main()
