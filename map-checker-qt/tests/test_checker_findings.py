import configparser
import io
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest


APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

from system.catalog import CatalogValidator  # noqa: E402
from system.checker import CheckerMap, CheckerObject  # noqa: E402
from system.constants import Game  # noqa: E402
from system.game_object import ArchObject, GameObject, MapObject  # noqa: E402
from system.parser import ParserMap  # noqa: E402


def make_config():
    config = configparser.ConfigParser()
    config.read(APP_ROOT / "defaults.cfg")
    return config


class NamedStringIO(io.StringIO):
    name = "/maps/test_map"


def catalog_module(metadata=("sky_exposure", "ambient_light_zone")):
    loaders = SimpleNamespace(CELESTIAL_METADATA_ARCHES=frozenset(metadata))
    return SimpleNamespace(
        loaders=loaders,
        load_catalog=lambda root: SimpleNamespace(diagnostics=(),
                                                  has_errors=False),
    )


class FakeMapChecker:
    def __init__(self, config, validator):
        floor = ArchObject("floor")
        floor.setAttribute("layer", "1", modified=False)
        floor.setAttribute("type", str(Game.Types.floor), modified=False)
        floor.setAttribute("is_floor", "1", modified=False)
        self.archetypes = {"floor": floor}
        self.artifacts = {}
        self.regions = {"world": object()}
        self.catalog_validator = validator
        self.checker_object = CheckerObject(config)
        self.checker_object.set_map_checker(self)


MAP_TEXT = """arch map
celestial_schema 1
name Fixture
width 2
height 2
region world
end
arch sky_exposure
x 1
y 1
sky_state open
end
arch floor
x 1
y 1
end
"""


class CelestialMetadataTests(unittest.TestCase):
    def _parse(self, validator):
        config = make_config()
        parser = ParserMap(config)
        parser.set_map_checker(FakeMapChecker(config, validator))
        parser.setCollection(None)
        game_map = parser.parse(NamedStringIO(MAP_TEXT))
        return parser, game_map

    def test_validator_reads_reserved_names_from_pinned_catalog(self):
        validator = CatalogValidator(APP_ROOT, importer=catalog_module)
        self.assertEqual(frozenset(), validator.map_metadata_arches)
        validator.validate(APP_ROOT)
        self.assertEqual({"sky_exposure", "ambient_light_zone"},
                         validator.map_metadata_arches)

    def test_metadata_marker_is_not_an_unknown_archetype(self):
        validator = CatalogValidator(APP_ROOT, importer=catalog_module)
        validator.validate(APP_ROOT)
        parser, game_map = self._parse(validator)

        self.assertEqual([], parser.errors)
        marker, floor = game_map.tiles[1][1]
        self.assertTrue(marker.map_metadata)
        self.assertFalse(floor.map_metadata)
        self.assertEqual("open", marker.getAttribute("sky_state"))

    def test_metadata_marker_is_unknown_without_a_loaded_catalog(self):
        validator = CatalogValidator(APP_ROOT, importer=catalog_module)
        parser, _ = self._parse(validator)

        self.assertEqual(1, len(parser.errors))
        self.assertIn("Unknown archetype: <b>sky_exposure</b>",
                      parser.errors[0]["explanation"])

    def test_map_checks_skip_metadata_markers(self):
        validator = CatalogValidator(APP_ROOT, importer=catalog_module)
        validator.validate(APP_ROOT)
        config = make_config()
        map_checker = FakeMapChecker(config, validator)
        parser = ParserMap(config)
        parser.set_map_checker(map_checker)
        parser.setCollection(None)
        game_map = parser.parse(NamedStringIO(MAP_TEXT))

        checker = CheckerMap(config)
        checker.set_map_checker(map_checker)
        checker.setPath(game_map.name)
        checker.setName("Fixture")
        map_checker.checker_object.setPath(game_map.name)
        map_checker.checker_object.setName("Fixture")
        checker.checker_tiles(game_map)

        self.assertEqual([], [error["description"] for error in checker.errors])


class WorldMapRegionTests(unittest.TestCase):
    def _region_errors(self, celestial, fix=False):
        config = make_config()
        game_map = MapObject("world_map")
        game_map.setAttribute("name", Game.world_map_name, modified=False)
        game_map.setAttribute("region", "world", modified=False)
        if celestial:
            game_map.setAttribute("celestial_schema", "1", modified=False)

        checker = CheckerMap(config)
        checker.set_map_checker(SimpleNamespace(regions={"world": object()}))
        checker.setPath("/maps/world_map")
        checker.setName("world_map")
        checker.fix = fix
        checker.checker_region(game_map)
        return game_map, checker.errors

    def test_celestial_world_map_region_is_intentional(self):
        game_map, errors = self._region_errors(celestial=True, fix=True)
        self.assertEqual([], errors)
        self.assertEqual("world", game_map.getAttribute("region"))

    def test_legacy_world_map_region_is_still_flagged(self):
        _, errors = self._region_errors(celestial=False)
        self.assertEqual(["Empty world map has a region."],
                         [error["description"] for error in errors])


class MixedCaseAttributeTests(unittest.TestCase):
    def _errors(self, fix):
        game_map = MapObject("test map")
        obj = GameObject("orc")
        obj.map = game_map
        obj.setAttribute("Wis", "5", modified=False)

        checker = CheckerObject(make_config())
        checker.set_map_checker(SimpleNamespace(artifacts={}))
        checker.setPath("/maps/test")
        checker.setName("test")
        checker.fix = fix
        checker.checker_attributes(obj)
        return obj, [error for error in checker.errors
                     if "lowercase" in error["description"]]

    def test_mixed_case_attribute_is_not_fixed_without_fix(self):
        obj, errors = self._errors(fix=False)
        self.assertEqual(["medium"], [error["severity"] for error in errors])
        self.assertEqual(["Wis"], list(obj.getAttributes()))

    def test_mixed_case_attribute_is_fixed_with_fix(self):
        obj, errors = self._errors(fix=True)
        self.assertEqual(["fixed"], [error["severity"] for error in errors])
        self.assertEqual(["wis"], list(obj.getAttributes()))


if __name__ == "__main__":
    unittest.main()
