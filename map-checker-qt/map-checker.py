#!/usr/bin/python3
"""
Main file of the map checker program.
"""

from collections import OrderedDict
import getopt
import os
import queue
import sys
from threading import Thread
import logging
import logging.handlers

from system.checker import CheckerMap, CheckerObject, CheckerArchetype, \
    AbstractChecker
from system import baseline
from system.catalog import CatalogValidator
from system.config import Config
import system.constants
from system.database import Database
from system.game_object import AbstractObjectCollection, ArchObjectCollection, \
    ArtifactObjectCollection, RegionObjectCollection
from system.parser import ParserMap, ParserArchetype, ParserArtifact, \
    ParserRegion
from system.saver import SaverMap
from system.scanner import ScannerMap


class MapChecker:
    """
    Implements the map checker class, which handles things such as
    calling the map parser, actually checking for errors, etc.
    """

    definitionFilesData = OrderedDict([
        [
            "archetype",
            {
                "filename": "archetypes",
                "option": "path_dir_arch"
            }
        ],
        [
            "artifact",
            {
                "filename": "artifacts",
                "option": "path_dir_arch"
            }
        ],
        [
            "region",
            {
                "filename": "regions.reg",
                "option": "path_dir_maps"
            }
        ],
    ])

    def __init__(self, config):
        self.config = config

        self.path = os.path.dirname(os.path.realpath(__file__))

        # Create scanners, datasets, parsers, etc.
        self.scanner = ScannerMap(config)
        self.archetypes = ArchObjectCollection("archetype")
        self.artifacts = ArtifactObjectCollection("artifact")
        self.regions = RegionObjectCollection("region")
        self.saver_map = SaverMap(config)
        self.checker_map = CheckerMap(config)
        self.checker_object = CheckerObject(config)
        self.checker_archetype = CheckerArchetype(config)
        self.checker_artifact = self.checker_archetype
        self.parser_map = ParserMap(config)
        self.parser_archetype = ParserArchetype(config)
        self.parser_artifact = ParserArtifact(config)
        self.parser_region = ParserRegion(config)
        self.db = Database(config, self.get_db_path())
        self.catalog_validator = CatalogValidator(self.path)

        for collection in self.collections:
            self.collection_parser(collection).setCollection(collection)

        self.archetypes.addLinkedCollection(self.artifacts)

        for name in dir(self):
            if hasattr(getattr(self, name), "set_map_checker"):
                getattr(self, name).set_map_checker(self)

        self.checker_map.set_map_checker(self)

        self.info_add_fnc = None
        self._thread = None

        self.queue = queue.Queue()

        self._thread_running = False
        self._scan_status = ""
        self._scan_progress = 0
        self._scan_succeeded = None

    @property
    def collections(self):
        """Returns all the available object collections."""
        return sorted([self.__dict__[obj] for obj in self.__dict__ if
                       isinstance(self.__dict__[obj],
                                  AbstractObjectCollection)],
                      key=lambda x: list(self.definitionFilesData.keys()).index(
                          x.name))

    @property
    def checkers(self):
        """Returns all the available checkers."""
        return [self.__dict__[obj] for obj in self.__dict__ if
                isinstance(self.__dict__[obj], AbstractChecker)]

    def collection_parser(self, collection):
        """Returns a parser object for the specified collection."""
        return self.__dict__["parser_" + collection.name]

    def collection_checker(self, collection):
        """Returns a checker object for the specified collection."""

        try:
            return self.__dict__["checker_" + collection.name]
        except KeyError:
            return None

    def get_definitions_path(self, name):
        """Returns absolute path to the specified definitions file."""

        try:
            path = self.definitionFilesData[name]["path"]
        except KeyError:
            path = self.config.get("General",
                                   self.definitionFilesData[name]["option"])

        return os.path.join(path, self.definitionFilesData[name]["filename"])

    def get_maps_path(self):
        """Returns absolute path to the maps directory."""
        return self.config.get("General", "path_dir_maps")

    def get_content_root(self):
        """Returns the root of the authored content repository."""
        return self.config.get("General", "path_dir_content")

    def get_server_path(self):
        """Returns absolute path to the server directory."""
        return self.config.get("General", "path_dir_server")

    def get_db_path(self):
        """Returns absolute path to the map checker's DB."""
        return os.path.join(self.path, "map-checker.db")

    def checkers_set_fix(self, fix):
        """Set the fix attribute for all checkers."""
        for checker in self.checkers:
            checker.fix = fix

    def _scan(self, path, files, rec, fix, real_map_path, catalog_only,
              exclude=None):
        """
        Internal function for actually performing the scan. Used by scan,
        in both threading and non-threading mode. Changes things such as
        _scan_status, _scan_progress, etc. Puts info about errors into
        the queue object. Files under any directory in exclude (relative to
        the scanned path, or absolute) are skipped.
        """

        self._scan_succeeded = False
        self._scan_status = "Validating content identities..."
        diagnostics, valid = self.catalog_validator.validate(
            self.get_content_root())
        for diagnostic in diagnostics:
            self.queue.put(diagnostic)
        if not valid:
            self._thread_running = False
            return False
        if catalog_only:
            self._scan_progress = 1
            self._scan_status = "Content identities valid."
            self._scan_succeeded = True
            self._thread_running = False
            return True

        self.checkers_set_fix(fix)

        if not path:
            path = self.get_maps_path()

        self._scan_progress = 0

        if not files:
            # First scan for possible map files.
            self._scan_status = "Gathering files..."
            files = self.scanner.scan(path, rec)
            had_files = False
        else:
            had_files = True

        if exclude:
            files, excluded = self.scanner.exclude_files(files, path, exclude)
            # Drop cached findings too, so the database can't replay them.
            for file in excluded:
                self.db.purge(file)

        if not real_map_path:
            self._scan_status = "Gathering modified files..."
            files = self.scanner.filter_modified_files(files, self.db)

        # Now filter out non-map files by reading the header of all
        # found files.
        self._scan_status = "Gathering map files..."
        maps = self.scanner.filter_map_files(files)

        # Parse file definitions.
        for collection in self.collections:
            if not self._thread_running:
                return False

            path = self.get_definitions_path(collection.name)
            checker = self.collection_checker(collection)

            if collection.needReload(path):
                self._scan_status = "Parsing {} definitions...".format(
                    collection.name)

                with open(path) as f:
                    self.collection_parser(collection).parse(f)
                    collection.setLastRead(path)

                for error in self.collection_parser(collection).errors:
                    self.queue.put(error)

                if checker:
                    self._scan_status = "Checking {} definitions...".format(
                        collection.name)
                    checker.setPath(path)

                    for obj in collection:
                        checker.check(collection[obj])

                        for error in checker.errors:
                            self.queue.put(error)
                            self.collection_parser(collection).errors.append(
                                error)
            else:
                for error in self.collection_parser(collection).errors:
                    self.queue.put(error)

        for file in maps:
            self.db.file_set_modified(file)

        if not had_files:
            for error in self.db.get_errors():
                self.queue.put(error)

        i = 0

        # Now loop through the maps.
        for j, file in enumerate(maps):
            if not self._thread_running:
                break

            # Update scan progress.
            self._scan_progress = (j + 1) / len(maps)

            self._scan_status = "Parsing {}...".format(file)

            # Parse the map file.
            with open(file) as f:
                m = self.parser_map.parse(f)

                if real_map_path:
                    m.name = os.path.join(self.get_maps_path(),
                                          real_map_path[1:])

            self._scan_status = "Checking {}...".format(file)

            self.checker_map.check(m)

            if m.isModified():
                with open(file + ".tmp", "w", newline="\n") as f:
                    self.saver_map.save(m, f)

                os.unlink(file)
                os.rename(file + ".tmp", file)

            for error in self.checker_map.errors:
                self.queue.put(error)
                self.db.add_error(error)

            i += 1

        # If the scan was canceled prematurely, we need to purge the files that
        # were not actually scanned.
        while i < len(maps):
            self.db.purge(maps[i])
            i += 1

        self.db.save()
        self._scan_succeeded = self._thread_running
        self._thread_running = False
        return self._scan_succeeded

    def scan(self, path=None, files=None, rec=True, fix=False,
             real_map_path=None, threading=True, catalog_only=False,
             exclude=None):
        """Perform a new scan for errors."""
        if self._thread and self._thread.is_alive():
            return False

        self._thread_running = True

        if threading:
            self._thread = Thread(target=self._scan,
                                  args=(path, files, rec, fix, real_map_path,
                                        catalog_only, exclude))
            self._thread.start()
            return True
        else:
            return self._scan(path, files, rec, fix, real_map_path,
                              catalog_only, exclude)

    def scan_stop(self):
        """Stop current scan, if any."""
        if self._thread and self._thread.is_alive():
            self._thread_running = False
            self._scan_status = "Stopping..."

    def scan_is_running(self):
        """Check if there is currently a scan running."""
        if self._thread:
            return self._thread.is_alive()

        return False

    def scan_get_progress(self):
        """Get progress of the current scan."""
        return self._scan_progress

    def scan_get_status(self):
        """Get status of the current scan."""
        return self._scan_status

    def exit(self):
        """Called when the application exits. Stops the scan, if any."""
        self.scan_stop()


def excepthook(exc_type, exc_value, exc_tback):
    logger = logging.getLogger("interface-editor")
    logger.error("Logging an uncaught exception",
                 exc_info=(exc_type, exc_value, exc_tback))
    sys.__excepthook__(exc_type, exc_value, exc_tback)


def _print_cli_error(error, show_filenames=False):
    source = error.get("source")
    if source is not None:
        print("{}:{}:{}: {} {}: {}".format(
            error["file"]["path"],
            source["line"],
            source["column"],
            error["severity"],
            error.get("code", "catalog-error"),
            error.get("message", error["description"]),
        ))
        return

    severity = "<b>{}</b>".format(error["severity"].upper())
    desc = error["description"]
    if error["explanation"]:
        desc += "<br>"
        desc += format(error["explanation"])
    fields = [severity, desc]
    if error["loc"]:
        fields.insert(0, " ".join(str(item) for item in error["loc"]))
    if show_filenames:
        fields.insert(0, error["file"]["path"])
    print(" ".join(fields))


def main(argv=None, config_factory=Config, map_checker_factory=MapChecker):
    sys.excepthook = excepthook

    argv = sys.argv[1:] if argv is None else argv

    logger = logging.getLogger('interface-editor')
    logger.setLevel(logging.DEBUG)
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    application_path = os.path.dirname(os.path.realpath(__file__))
    log_path = os.path.realpath(os.path.join(application_path, 'map-checker.log'))
    if not any(
        isinstance(existing, logging.handlers.RotatingFileHandler)
        and existing.baseFilename == log_path
        for existing in logger.handlers
    ):
        handler = logging.handlers.RotatingFileHandler(
            filename=log_path,
            maxBytes=1000 * 1000 * 10,
            backupCount=5)
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    config = config_factory()

    # Create a MapChecker class.
    map_checker = map_checker_factory(config)
    # Load the program's configuration.
    config.load(map_checker.path)

    # Try to parse our command line options.
    try:
        opts, args = getopt.getopt(argv, "hcfd:m:a:r:",
                                   ["help", "cli", "fix", "directory=",
                                    "map=", "arch=", "regions=", "text-only",
                                    "real-map-path=", "show-filenames",
                                    "content-root=", "catalog-only",
                                    "baseline=", "write-baseline=",
                                    "baseline-root=", "exclude="])
    except getopt.GetoptError as err:
        # Invalid option, show the error and exit.
        print(err)
        return 2

    cli = False
    fix = False
    files = []
    path = None
    real_map_path = None
    show_filenames = False
    catalog_only = False
    baseline_path = None
    write_baseline_path = None
    baseline_root = None
    exclude = []

    # Parse options.
    for o, a in opts:
        if o in ("-h", "--help"):
            # usage()
            return 0
        elif o in ("-c", "--cli"):
            cli = True
        elif o in ("-f", "--fix"):
            fix = True
        elif o in ("-d", "--directory"):
            path = a
        elif o in ("-m", "--map"):
            files.append(a)
        elif o == "--real-map-path":
            real_map_path = a
        elif o == "--show-filenames":
            show_filenames = True
        elif o == "--content-root":
            config.set("General", "path_dir_content", a)
        elif o == "--baseline":
            baseline_path = a
            cli = True
        elif o == "--write-baseline":
            write_baseline_path = a
            cli = True
        elif o == "--baseline-root":
            baseline_root = a
        elif o == "--exclude":
            exclude.append(a)
        elif o == "--catalog-only":
            catalog_only = True
            cli = True
        elif o in ("-a", "--arch"):
            # TODO: make this more robust?
            map_checker.definitionFilesData["archetype"]["path"] = a
            map_checker.definitionFilesData["artifact"]["path"] = a
        elif o in ("-r", "--regions"):
            # TODO: maps directory option instead?
            a = os.path.dirname(a)
            map_checker.definitionFilesData["region"]["path"] = a

    if not cli:
        from PyQt5.QtWidgets import QApplication
        from PyQt5.QtGui import QIcon
        from ui.window_main import WindowMain

        # Create a GUI window using Qt.
        app = QApplication(sys.argv)
        app.setWindowIcon(QIcon('../../client/textures/icon.png'))
        window = WindowMain()
        window.setMapChecker(map_checker)
        window.set_config(config)
        window.setExitFunction(map_checker.exit)
        window.show()

        ret = app.exec_()
    else:
        if baseline_path is not None or write_baseline_path is not None:
            # Baseline comparisons need a complete, repeatable scan, not
            # findings replayed from (or accumulated in) the scan cache.
            map_checker.db.purge()

        succeeded = map_checker.scan(path=path, files=files, fix=fix,
                                     threading=False,
                                     real_map_path=real_map_path,
                                     catalog_only=catalog_only,
                                     exclude=exclude)
        ret = 0 if succeeded else 1

        errors = []
        while map_checker.queue.qsize():
            try:
                errors.append(map_checker.queue.get(0))
            except queue.Empty:
                pass

        if baseline_root is None:
            baseline_root = path

        if write_baseline_path is not None:
            total = baseline.write_baseline(write_baseline_path, errors,
                                            baseline_root)
            print("Wrote {} findings to {}.".format(total,
                                                    write_baseline_path))
        elif baseline_path is not None:
            try:
                known = baseline.load_baseline(baseline_path)
            except (OSError, ValueError, KeyError) as err:
                print("Cannot load baseline: {}".format(err))
                return 2

            errors = baseline.new_findings(errors, known, baseline_root)
            for error in errors:
                _print_cli_error(error, show_filenames)

            if errors:
                print("{} new map checker findings not in baseline "
                      "{}.".format(len(errors), baseline_path))
                ret = 1
            else:
                print("No new map checker findings.")
        else:
            for error in errors:
                _print_cli_error(error, show_filenames)

    # Headless checks must not mutate a user's GUI preferences.
    if not cli:
        config.save()
    return ret


if __name__ == "__main__":
    sys.exit(main())
