"""Kill XP split across the skills that damaged a monster (--secondary-*)."""

from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from farming_analyzer import (
    AnalysisOptions,
    ExperienceModel,
    FarmingAnalyzer,
    SERVER_ROOT,
    main,
)
from farming_analyzer.tests.test_encounter import _map, spell_archetypes


class SharedKillXpTest(unittest.TestCase):
    """ExperienceModel.shared_kill_xp mirrors attack.c award_kill_exp()."""

    @classmethod
    def setUpClass(cls):
        cls.experience = ExperienceModel.load(SERVER_ROOT)

    def test_one_skill_with_all_damage_matches_kill_xp(self):
        for player_level in (1, 5, 18, 45, 50, 90):
            for monster_level in (1, 10, 40, 54, 70):
                for monster_exp in (1, 103, 5000):
                    self.assertEqual(
                        self.experience.kill_xp(player_level, monster_level, monster_exp),
                        self.experience.shared_kill_xp(
                            ((player_level, 1.0),), monster_level, monster_exp))

    def test_each_skill_gets_its_own_level_xp_weighted_and_rounded_half_up(self):
        primary = self.experience.kill_xp(50, 54, 103)
        secondary = self.experience.kill_xp(45, 54, 103)
        # A lower skill is further below the monster, so its full XP is larger.
        self.assertGreater(secondary, primary)
        expected = int(primary * 0.7 + 0.5) + int(secondary * 0.3 + 0.5)
        self.assertEqual(expected, self.experience.shared_kill_xp(
            ((50, 0.7), (45, 0.3)), 54, 103))

    def test_each_share_is_capped_at_its_own_skill_level(self):
        # Enough monster XP that calc_skill_exp() caps both skills.
        self.assertEqual(self.experience.kill_cap(50),
                         self.experience.kill_xp(50, 60, 10 ** 6))
        self.assertEqual(self.experience.kill_cap(20),
                         self.experience.kill_xp(20, 60, 10 ** 6))
        expected = (int(self.experience.kill_cap(50) * 0.75 + 0.5) +
                    int(self.experience.kill_cap(20) * 0.25 + 0.5))
        self.assertEqual(expected, self.experience.shared_kill_xp(
            ((50, 0.75), (20, 0.25)), 60, 10 ** 6))
        self.assertAlmostEqual(
            self.experience.kill_cap(50) * 0.75 + self.experience.kill_cap(20) * 0.25,
            self.experience.shared_kill_cap(((50, 0.75), (20, 0.25))))

    def test_a_share_that_rounds_to_zero_awards_nothing(self):
        full = self.experience.kill_xp(10, 10, 20)
        self.assertGreater(full, 0)
        tiny = 0.4 / full
        self.assertEqual(int(full * (1.0 - tiny) + 0.5), self.experience.shared_kill_xp(
            ((10, 1.0 - tiny), (10, tiny)), 10, 20))
        self.assertEqual(0, self.experience.shared_kill_xp(((10, 0.0),), 10, 20))

    def test_options_default_to_the_primary_skill_alone(self):
        options = AnalysisOptions(
            player_level=50, dps=1.0, seconds_per_kill=2.0, seconds_per_map=10.0,
            shop_sell_fraction=0.2, at_minute=720, attack_type="fire", minimum_spawns=1,
            minimum_xp_fraction=0.0, max_level_gap=5, circuit_size=1, path_pattern=None,
            include_static=False, character_level=60, player_ac=60, player_protections=(),
            melee_damage=None, weapon_class=None, weapon_speed=None, weapon_class_range=20,
            player_attacks=(("fire", 100),))
        self.assertEqual(((50, 1.0),), options.kill_xp_contributions)
        self.assertEqual(
            ((50, 0.6), (45, 0.4)),
            replace(options, secondary_skill_level=45,
                    secondary_damage_share=0.4).kill_xp_contributions)


class SecondarySkillScanTest(unittest.TestCase):
    """The scan and CLI apply the split only when it is requested."""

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
        cls.analyzer = FarmingAnalyzer(root, SERVER_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def run_cli(self, *extra: str) -> str:
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            self.assertEqual(0, main([
                "10", "--damage-per-attack", "6", "--attack-delay", "1",
                "--max-health", "400", "--min-spawns", "1", "--path", "forest",
                "--circuit-size", "1", "--show-all-routes", "--ignore-approach",
                "--content-root", self.directory.name,
                "--server-root", str(SERVER_ROOT), *extra]))
        return stdout.getvalue()

    def test_without_the_options_output_keeps_its_earlier_shape(self):
        payload = json.loads(self.run_cli("--json"))
        self.assertNotIn("secondary_skill_level", payload["assumptions"])
        self.assertNotIn("secondary_damage_share", payload["assumptions"])
        self.assertNotIn("shared_kill_xp_cap", payload)
        result = payload["results"][0]
        expected = self.analyzer.experience.kill_xp(10, 10, 200)
        self.assertEqual(expected, result["avg_xp"])
        self.assertNotIn("Kill XP split", self.run_cli())

    def test_secondary_skill_splits_each_kill(self):
        plain = json.loads(self.run_cli("--json"))
        split = json.loads(self.run_cli(
            "--json", "--secondary-skill-level", "5", "--secondary-damage-share", "0.25"))
        self.assertEqual(5, split["assumptions"]["secondary_skill_level"])
        self.assertEqual(0.25, split["assumptions"]["secondary_damage_share"])
        experience = self.analyzer.experience
        expected = experience.shared_kill_xp(((10, 0.75), (5, 0.25)), 10, 200)
        self.assertNotEqual(experience.kill_xp(10, 10, 200), expected)
        self.assertEqual(expected, split["results"][0]["avg_xp"])
        self.assertAlmostEqual(experience.shared_kill_cap(((10, 0.75), (5, 0.25))),
                               split["shared_kill_xp_cap"])
        self.assertEqual(plain["kill_xp_cap"], split["kill_xp_cap"])
        # Timing is unchanged; only the XP per kill moves.
        before, after = plain["results"][0], split["results"][0]
        self.assertAlmostEqual(before["kills_hour"], after["kills_hour"])
        self.assertAlmostEqual(after["xp_hour"] / before["xp_hour"],
                               expected / before["avg_xp"])
        self.assertIn("Kill XP split: 75% of damage at skill L10, 25% at skill L5",
                      self.run_cli("--secondary-skill-level", "5",
                                   "--secondary-damage-share", "0.25"))

    def test_scan_results_are_unchanged_with_a_zero_share(self):
        options = AnalysisOptions(
            player_level=10, dps=6.0, seconds_per_kill=2.0, seconds_per_map=10.0,
            shop_sell_fraction=0.20, at_minute=12 * 60, attack_type="physical_average",
            minimum_spawns=1, minimum_xp_fraction=0.0, max_level_gap=5, circuit_size=1,
            path_pattern="forest", include_static=False, character_level=10,
            player_ac=10, player_protections=(), melee_damage=None, weapon_class=None,
            weapon_speed=None, weapon_class_range=20,
            player_attacks=(("impact", 25), ("cleave", 25), ("slash", 25), ("pierce", 25)),
            damage_per_attack=6.0, attack_delay=1.0, max_health=400.0, model_approach=False)
        plain = [asdict(item) for item in self.analyzer.scan(options)]
        level_only = [asdict(item) for item in self.analyzer.scan(
            replace(options, secondary_skill_level=5))]
        self.assertEqual(plain, level_only)

    def test_default_min_xp_fraction_keeps_a_spot_worth_a_thirtieth_of_the_cap(self):
        full = self.analyzer.experience.kill_xp(10, 10, 200)
        for cap, passes in ((full / 0.036, True), (full / 0.034, False)):
            with patch.object(ExperienceModel, "kill_cap", lambda model, level: cap):
                payload = json.loads(self.run_cli("--json", "--explain-rejected"))
            self.assertEqual(passes, bool(payload["results"]), cap)

    def test_min_xp_fraction_uses_the_split_cap(self):
        experience = self.analyzer.experience
        contributions = ((10, 0.5), (5, 0.5))
        # The brutes cap the secondary skill only, so the halves together
        # earn far less than the primary skill's cap.
        average = experience.shared_kill_xp(contributions, 10, 200)
        self.assertEqual(int(experience.kill_xp(10, 10, 200) * 0.5 + 0.5) +
                         int(experience.kill_cap(5) * 0.5 + 0.5), average)
        self.assertLess(average, 0.25 * experience.kill_cap(10))
        args = ("--json", "--explain-rejected", "--min-xp-fraction", "0.25")
        # Measured against the primary cap alone, the split map is rejected...
        with patch.object(ExperienceModel, "shared_kill_cap",
                          lambda model, _contributions: model.kill_cap(10)):
            primary_cap = json.loads(self.run_cli(
                *args, "--secondary-skill-level", "5", "--secondary-damage-share", "0.5"))
        self.assertEqual([], primary_cap["results"])
        self.assertIn("of kill cap", primary_cap["rejections"][0]["reason"])
        # ...but against the split cap it passes.
        split = json.loads(self.run_cli(
            *args, "--secondary-skill-level", "5", "--secondary-damage-share", "0.5"))
        self.assertEqual(1, len(split["results"]))
        self.assertEqual(average, split["results"][0]["avg_xp"])
        # Without the split the brutes earn the full primary XP and pass too.
        plain = json.loads(self.run_cli(*args))
        self.assertEqual(experience.kill_xp(10, 10, 200), plain["results"][0]["avg_xp"])

    def test_validation(self):
        for extra, message in (
                (("--secondary-skill-level", "5"), "must be given together"),
                (("--secondary-damage-share", "0.5"), "must be given together"),
                (("--secondary-skill-level", "5", "--secondary-damage-share", "0"),
                 "greater than 0 and at most 1"),
                (("--secondary-skill-level", "5", "--secondary-damage-share", "1.5"),
                 "greater than 0 and at most 1"),
                (("--secondary-skill-level", "0", "--secondary-damage-share", "0.5"),
                 "secondary skill level must be between 1 and"),
                (("--secondary-skill-level", "5", "--secondary-damage-share", "0.5",
                  "--simulate-hours", "1"), "--simulate-hours trains one skill")):
            with self.subTest(extra=extra), patch("sys.stderr", io.StringIO()):
                with self.assertRaisesRegex(SystemExit, re.escape(message)):
                    self.run_cli(*extra)

    def test_saved_profiles_never_keep_the_split(self):
        with tempfile.TemporaryDirectory() as directory:
            split = Path(directory) / "split.json"
            self.run_cli("--save-profile", str(split), "--secondary-skill-level", "5",
                         "--secondary-damage-share", "0.25")
            saved = json.loads(split.read_text())
            # Like the primary level, skill levels are given on each run.
            self.assertNotIn("level", saved)
            self.assertNotIn("secondary_skill_level", saved)
            self.assertNotIn("secondary_damage_share", saved)
            payload = json.loads(self.run_cli("--json", "--profile", str(split)))
            self.assertNotIn("secondary_damage_share", payload["assumptions"])
            # The profile still trains the one skill.
            self.run_cli("--profile", str(split), "--simulate-hours", "0.1")
            payload = json.loads(self.run_cli(
                "--json", "--profile", str(split), "--secondary-skill-level", "5",
                "--secondary-damage-share", "0.25"))
            self.assertEqual(0.25, payload["assumptions"]["secondary_damage_share"])

if __name__ == "__main__":
    unittest.main()
