"""Pull downtime: --rest-each-pull and --pull-walk-tiles."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from farming_analyzer import FarmingAnalyzer, SERVER_ROOT, main
from farming_analyzer.tests.test_encounter import _map, spell_archetypes
from farming_analyzer.tests.test_spells import options


def caster(**changes):
    """A Sera-like caster: 210 SP plus a 100 SP crystal, 32 SP casts."""
    values = dict(damage_per_attack=34.5, dps=34.5 / 1.474, attack_delay=1.474,
                  mana_cost=32.0, mana_regen=2.3, max_mana=210.0, mana_crystal=100.0,
                  meditation=True, max_health=514.0, character_speed=0.1)
    values.update(changes)
    return options(**values)


class RestEachPullTest(unittest.TestCase):
    cycle = staticmethod(FarmingAnalyzer._mana_cycle_timing)

    def test_default_ignores_the_pull_size(self):
        # Without --rest-each-pull (or --rest-health) the pull is unused.
        plain = caster()
        self.assertEqual(self.cycle(30.0, 0.0, plain),
                         self.cycle(30.0, 0.0, plain, 0.0, (3.0, 0.0)))

    def test_resting_before_every_pull_restarts_meditation(self):
        plain = caster()
        each = replace(plain, rest_each_pull=True)
        # 30 casts: 960 SP against 310 stored, so both rest.
        active, rest, burst = self.cycle(30.0, 0.0, plain, 0.0, (3.0, 0.0))
        each_active, each_rest, each_burst = self.cycle(30.0, 0.0, each, 0.0, (3.0, 0.0))
        self.assertEqual(active, each_active)
        # One long rest ramps Meditation further than ten short ones.
        self.assertGreater(each_rest, rest)
        # The first rest comes after the first pull, not when mana runs out.
        self.assertEqual(3.0, each_burst)
        self.assertGreater(burst, each_burst)

    def test_resting_before_each_pull_without_meditation_costs_little(self):
        # Without Meditation regeneration is linear, so resting more often
        # costs only the server ticks' rounding.
        plain = caster(meditation=False, mana_crystal=0.0)
        _active, rest, _burst = self.cycle(30.0, 0.0, plain, 0.0, (3.0, 0.0))
        _active, each_rest, _burst = self.cycle(
            30.0, 0.0, replace(plain, rest_each_pull=True), 0.0, (3.0, 0.0))
        self.assertAlmostEqual(rest, each_rest, delta=0.05 * rest)

    def test_a_pull_bigger_than_the_health_bar_still_ends(self):
        # A pull whose damage exceeds the bar never meets a floor; resting
        # to full once is all --rest-each-pull asks.
        each = caster(rest_each_pull=True, health_regen=1.0)
        active, rest, _burst = self.cycle(6.0, 0.0, each, 100.0, (6.0, 0.0))
        self.assertGreater(rest, 0.0)
        self.assertEqual(6.0 * 1.474, active)

    def test_fractional_pulls_rest_once_a_pull(self):
        # Pulls start every pull_attacks attacks on a fractional schedule,
        # so a 30-cast lap of 1.2-cast pulls rests 25 times, not 15.
        each = caster(rest_each_pull=True, mana_crystal=0.0)

        def rest(size: float) -> float:
            return self.cycle(30.0, 0.0, each, 0.0, (size, 0.0))[1]

        # Whole-cast pulls give each rest's cost by the casts before it.
        one, two, three = rest(1.0) / 30, rest(2.0) / 15, rest(3.0) / 10
        # 1.2: pulls at 0, 1.2, 2.4, 3.6, 4.8 rest after 2, 1, 1, 1, 1 casts.
        self.assertAlmostEqual(5 * two + 20 * one, rest(1.2), delta=0.13)
        # 1.5: alternately 2 and 1 casts; 2.5: alternately 3 and 2.
        self.assertAlmostEqual(10 * two + 10 * one, rest(1.5), delta=0.13)
        self.assertAlmostEqual(6 * three + 6 * two, rest(2.5), delta=0.13)
        # More, smaller pulls rest longer at every size.
        sizes = (1.0, 1.01, 1.2, 1.5, 2.0, 2.5, 3.0)
        rests = [rest(size) for size in sizes]
        self.assertEqual(rests, sorted(rests, reverse=True))
        self.assertEqual(len(set(rests)), len(rests))

    def test_rest_health_checks_each_fractional_pull(self):
        # 10 HP an attack less a little regeneration, 1.2-attack pulls
        # (12 HP), floor 70: the pull starting at 2.4 is checked at attack 3
        # with about 70 HP and would end under the floor, so she rests
        # there; rounded-up pulls (0, 2, 4) skipped it and rested at 4.
        melee = options(melee_damage=50, weapon_class=40, weapon_speed=2.0,
                        player_attacks=(("slash", 100),), max_health=100.0,
                        health_regen=1.2, meditation=True, rest_health=0.7)
        _active, _rest, burst = self.cycle(8.0, 0.0, melee, 10.0, (1.2, 0.0))
        self.assertEqual(3.0, burst)


class PullWalkTest(unittest.TestCase):
    def test_walk_seconds_follow_the_route_tile_time(self):
        self.assertEqual(0.0, caster().pull_walk_seconds)
        self.assertEqual(0.0, caster(pull_walk_tiles=8, character_speed=0.0).pull_walk_seconds)
        # A move is one 125 ms tick at displayed speed 1.
        self.assertAlmostEqual(10.0, caster(pull_walk_tiles=8).pull_walk_seconds)

    def test_patrol_walks_only_for_the_packs_that_are_there(self):
        estimate = FarmingAnalyzer._patrol_estimate
        plain = options(damage_per_attack=30.0, attack_delay=1.0, dps=30.0)
        walking = replace(plain, pull_walk_tiles=8, character_speed=1.0)
        kills, lap = estimate(10.0, 300.0, 100.0, 30.0, plain, 200.0, 2.0)
        walk_kills, walk_lap = estimate(10.0, 300.0, 100.0, 30.0, walking, 200.0, 2.0)
        self.assertGreater(walk_lap, lap)
        self.assertGreater(walk_kills, kills)
        self.assertLess(walk_kills / walk_lap, kills / lap)
        # Each expected pull (kills / targets) walks 8 tiles of 0.125 s.
        combat = walk_kills * 10.0 / 2.0
        overhead = 30.0 + 5 * 2.0
        self.assertAlmostEqual(walk_lap, overhead + combat + walk_kills / 2.0, places=2)


class PullDowntimeCliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        root = Path(cls.directory.name)
        (root / "arch").mkdir()
        (root / "arch" / "test.arc").write_text(spell_archetypes())
        maps = root / "maps" / "forest"
        maps.mkdir(parents=True)
        (root / "maps" / "regions.reg").write_text("region forest\nlongname Forest\nend\n")
        (maps / "world_5_5").write_text(_map(
            "Glade", (("brute", 2, 2), ("brute", 12, 12), ("brute", 21, 21))))

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def run_cli(self, *extra: str) -> str:
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            self.assertEqual(0, main([
                "10", "--damage-per-attack", "6", "--attack-delay", "1",
                "--mana-cost", "5", "--mana-regen", "1", "--max-mana", "200",
                "--meditation", "--max-health", "400", "--character-speed", "0.5",
                "--min-spawns", "1", "--min-xp-fraction", "0", "--path", "forest",
                "--circuit-size", "1", "--show-all-routes", "--ignore-approach",
                "--content-root", self.directory.name,
                "--server-root", str(SERVER_ROOT), *extra]))
        return stdout.getvalue()

    def test_without_the_options_output_keeps_its_earlier_shape(self):
        payload = json.loads(self.run_cli("--json"))
        self.assertNotIn("rest_each_pull", payload["assumptions"])
        self.assertNotIn("pull_walk_tiles", payload["assumptions"])
        text = self.run_cli()
        self.assertNotIn("pull walk", text)
        self.assertNotIn("before each pull", text)

    def test_downtime_lowers_the_kill_rate(self):
        plain = json.loads(self.run_cli("--json"))["results"][0]
        rested = json.loads(self.run_cli("--json", "--rest-each-pull"))
        walked = json.loads(self.run_cli("--json", "--pull-walk-tiles", "8"))
        self.assertTrue(rested["assumptions"]["rest_each_pull"])
        self.assertEqual(8, walked["assumptions"]["pull_walk_tiles"])
        self.assertLess(rested["results"][0]["kills_hour"], plain["kills_hour"])
        self.assertLess(walked["results"][0]["kills_hour"], plain["kills_hour"])
        # 8 tiles at 0.25 s per pull on top of the 2 s spawn check.
        self.assertAlmostEqual(
            walked["results"][0]["active_clear_seconds"] - plain["active_clear_seconds"],
            3 * 8 * 0.25, places=6)
        text = self.run_cli("--rest-each-pull", "--pull-walk-tiles", "8")
        self.assertIn("pull walk 8 tiles (2.0s); rest to full before each pull;", text)

    def test_validation(self):
        with patch("sys.stderr", io.StringIO()):
            with self.assertRaisesRegex(SystemExit, "^pull walk tiles cannot be negative$"):
                self.run_cli("--pull-walk-tiles", "-1")
        base = ["10", "--damage-per-attack", "6", "--attack-delay", "1",
                "--path", "forest", "--content-root", self.directory.name,
                "--server-root", str(SERVER_ROOT)]
        for extra, message in (
                (["--rest-each-pull"], "^--rest-each-pull requires mana simulation, "
                                       "or --health-regen with --max-health$"),
                (["--pull-walk-tiles", "4"], "^--pull-walk-tiles requires --character-speed$")):
            with self.subTest(extra=extra), patch("sys.stdout", io.StringIO()):
                with self.assertRaisesRegex(SystemExit, message):
                    main(base + extra)

    def test_no_rest_each_pull_overrides_a_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "each.json"
            self.run_cli("--save-profile", str(profile), "--rest-each-pull")
            self.assertTrue(json.loads(profile.read_text())["rest_each_pull"])
            loaded = json.loads(self.run_cli("--json", "--profile", str(profile)))
            self.assertTrue(loaded["assumptions"]["rest_each_pull"])
            off = json.loads(self.run_cli("--json", "--profile", str(profile),
                                          "--no-rest-each-pull"))
            self.assertNotIn("rest_each_pull", off["assumptions"])
            plain = json.loads(self.run_cli("--json"))
            self.assertEqual(plain["results"], off["results"])

    def test_saved_profiles_keep_their_keys_unless_downtime_is_given(self):
        with tempfile.TemporaryDirectory() as directory:
            plain = Path(directory) / "plain.json"
            downtime = Path(directory) / "downtime.json"
            self.run_cli("--save-profile", str(plain))
            self.run_cli("--save-profile", str(downtime), "--rest-each-pull",
                         "--pull-walk-tiles", "8")
            saved = json.loads(plain.read_text())
            self.assertNotIn("rest_each_pull", saved)
            self.assertNotIn("pull_walk_tiles", saved)
            saved = json.loads(downtime.read_text())
            self.assertEqual((True, 8), (saved["rest_each_pull"], saved["pull_walk_tiles"]))


if __name__ == "__main__":
    unittest.main()
