"""Server spell model: cone hits, mana reserve, health rest and heal spells."""

from __future__ import annotations

import io
import json
import math
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from farming_analyzer import encounter as enc
from farming_analyzer import AnalysisOptions, FarmingAnalyzer, ROOT, SERVER_ROOT, main
from farming_analyzer.spells import (
    RegenConstants,
    cone_hits,
    full_hit_reach,
    read_regen_constants,
    read_spell_entries,
)

OLD_OUTPOST = ROOT / "maps" / "shattered_islands" / "strakewood_island" / "old_outpost"


def options(**changes) -> AnalysisOptions:
    """A wizardry 16 caster at character level 42, without spell inputs."""
    base = AnalysisOptions(
        player_level=16, dps=10.0, seconds_per_kill=2.0, seconds_per_map=10.0,
        shop_sell_fraction=0.20, at_minute=12 * 60, attack_type="fire",
        minimum_spawns=1, minimum_xp_fraction=0.0, max_level_gap=100,
        circuit_size=1, path_pattern=None, include_static=False,
        character_level=42, player_ac=67,
        player_protections=(("cleave", 41), ("impact", 40), ("pierce", 39),
                            ("slash", 52)),
        melee_damage=None, weapon_class=None, weapon_speed=None,
        weapon_class_range=20, player_attacks=(("fire", 100),))
    return replace(base, **changes)


def firestorm(**changes) -> AnalysisOptions:
    """Sera's Firestorm build: 12.5 a hit, three hits at two tiles, 1.36 s casts."""
    values = dict(
        spell="firestorm", damage_per_hit=12.5, cast_distance=2, hits_per_cast=3,
        extra_target_share=2.0 / 3.0, damage_per_attack=37.5, dps=37.5 / 1.36,
        attack_delay=1.36, mana_cost=13.0, mana_regen=1.4, max_mana=86.0,
        mana_reserve=12.0, mana_crystal=100.0, meditation=True, max_health=370.0)
    values.update(changes)
    return options(**values)


class SpellTableTest(unittest.TestCase):
    def test_spell_table_rows_come_from_spellist_h(self):
        entries = read_spell_entries(SERVER_ROOT)
        storm = entries["firestorm"]
        self.assertEqual((5, 8, 3, 5, 9, "firebreath"),
                         (storm.sp, storm.time, storm.bdam, storm.bdur, storm.spl,
                          storm.archetype))
        heal = entries["minor healing"]
        self.assertEqual((4, 8, 0), (heal.sp, heal.time, heal.bdam))
        self.assertEqual("icestorm", entries["icestorm"].archetype)
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual({}, read_spell_entries(Path(directory)))

    def test_cone_rings_lose_two_hp_a_tick(self):
        # Ring k starts at strength + 1 - k hp and hits until it drops below 0.
        self.assertEqual([0, 3, 3, 2, 2, 1, 0], [cone_hits(5, ring) for ring in range(7)])
        self.assertEqual([3, 2, 2, 1, 0], [cone_hits(4, ring) for ring in range(1, 6)])
        # Strength 0 still expands ring 1 (radius 1) with 0 hp: one hit.
        self.assertEqual([1, 0], [cone_hits(0, 1), cone_hits(0, 2)])
        self.assertEqual(0, cone_hits(-1, 1))
        self.assertEqual(2, full_hit_reach(5))
        self.assertEqual(1, full_hit_reach(4))
        self.assertEqual(1, full_hit_reach(0))

    def test_resolve_spell_uses_the_cast_archetype(self):
        analyzer = FarmingAnalyzer()
        storm = analyzer.resolve_spell("Firestorm")
        self.assertTrue(storm.cone)
        self.assertEqual((5, 2, 3), (storm.strength, storm.cast_distance, storm.hits_per_cast))
        self.assertAlmostEqual(2.0 / 3.0, storm.extra_target_share)
        far = analyzer.resolve_spell("icestorm", 4)
        self.assertEqual((2, 0.5), (far.hits_per_cast, far.extra_target_share))
        edge = analyzer.resolve_spell("firestorm", 5)
        self.assertEqual((1, 0.0), (edge.hits_per_cast, edge.extra_target_share))
        bullet = analyzer.resolve_spell("magic bullet", 3)
        self.assertFalse(bullet.cone)
        self.assertEqual((1, 0, 1.0), (bullet.hits_per_cast, bullet.cast_distance,
                                       bullet.extra_target_share))
        with self.assertRaises(ValueError):
            analyzer.resolve_spell("firestorm", 6)
        with self.assertRaises(ValueError):
            analyzer.resolve_spell("no such spell")
        # Holy word's cone hurts only undead (attack_hit_map): not modelled.
        with self.assertRaises(ValueError):
            analyzer.resolve_spell("holy word")

    def test_regen_constants_come_from_player_h(self):
        constants, complete = read_regen_constants(SERVER_ROOT)
        self.assertTrue(complete)
        self.assertEqual(RegenConstants(2000.0, 1200.0, 10.0, 10.0), constants)
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual((RegenConstants(), False),
                             read_regen_constants(Path(directory)))


class SpellCliTest(unittest.TestCase):
    def run_cli(self, *extra: str) -> dict:
        output = io.StringIO()
        with patch("sys.stdout", output):
            self.assertEqual(0, main([
                "16", "--attack-delay", "1.125", "--path", r"world_1_70_-2$",
                "--top", "1", "--json", "--min-xp-fraction", "0", *extra]))
        return json.loads(output.getvalue())

    def rejects(self, message: str, *arguments: str) -> None:
        """The CLI refuses ``arguments`` with ``message`` (its own check, or
        argparse's on stderr)."""
        errors = io.StringIO()
        with patch("sys.stderr", errors), patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                main(["16", "--attack-delay", "1.125", "--path", r"world_1_70_-2$",
                      "--json", *arguments])
        self.assertIn(message, f"{raised.exception.code} {errors.getvalue()}", arguments)

    def test_spell_hits_set_the_damage_per_cast(self):
        assumptions = self.run_cli(
            "--spell", "firestorm", "--damage-per-hit", "12.5")["assumptions"]
        self.assertEqual("firestorm", assumptions["spell"])
        self.assertEqual((2, 3), (assumptions["cast_distance"], assumptions["hits_per_cast"]))
        self.assertEqual(37.5, assumptions["damage_per_attack"])
        self.assertAlmostEqual(37.5 / 1.125, assumptions["dps"])
        self.assertEqual("spell_hits_divided_by_attack_delay", assumptions["combat_model"])

        farther = self.run_cli("--spell", "firestorm", "--damage-per-hit", "12.5",
                               "--cast-distance", "3")["assumptions"]
        self.assertEqual(25.0, farther["damage_per_attack"])
        bullet = self.run_cli("--spell", "magic bullet", "--damage-per-hit", "30")["assumptions"]
        self.assertEqual((1, 30.0), (bullet["hits_per_cast"], bullet["damage_per_attack"]))

    def test_mana_reserve_health_and_heal_inputs(self):
        assumptions = self.run_cli(
            "--spell", "firestorm", "--damage-per-hit", "12.5", "--mana-cost", "13",
            "--mana-regen", "1.4", "--max-mana", "86", "--mana-reserve", "12",
            "--mana-crystal", "100", "--meditation", "--max-health", "370",
            "--health-regen", "1.2", "--heal-amount", "17.5", "--heal-cost", "4",
            "--heal-delay", "1.125")["assumptions"]
        self.assertEqual((12.0, 1.2), (assumptions["mana_reserve"], assumptions["health_regen"]))
        # Heal mana defaults to the reserve: three heals a pull.
        self.assertEqual((17.5, 4.0, 1.125, 12.0), (
            assumptions["heal_amount"], assumptions["heal_cost"],
            assumptions["heal_delay"], assumptions["heal_mana"]))
        self.assertEqual((2000.0, 1200.0), (assumptions["regen_hp_rate"],
                                            assumptions["regen_sp_rate"]))

    def test_invalid_spell_inputs_are_rejected(self):
        hit = ("--damage-per-hit", "12.5")
        self.rejects("cast distance 6 is outside it",
                     "--spell", "firestorm", *hit, "--cast-distance", "6")
        self.rejects("cast distance must be at least 1",
                     "--spell", "firestorm", *hit, "--cast-distance", "0")
        self.rejects("unknown spell: no such spell", "--spell", "no such spell", *hit)
        self.rejects("--spell requires a positive --damage-per-hit", "--spell", "firestorm")
        self.rejects("--damage-per-hit and --cast-distance require --spell", *hit)
        self.rejects("--damage-per-hit and --cast-distance require --spell",
                     "--damage-per-attack", "21", "--cast-distance", "2")
        self.rejects("--spell replaces --damage-per-attack",
                     "--spell", "firestorm", *hit, "--damage-per-attack", "21")
        self.rejects("--mana-reserve requires mana simulation",
                     "--damage-per-attack", "21", "--mana-reserve", "12")
        self.rejects("mana cost plus mana reserve cannot exceed native max mana",
                     "--spell", "firestorm", *hit, "--mana-cost", "13",
                     "--mana-regen", "1.4", "--max-mana", "20", "--mana-reserve", "12")
        self.rejects("a heal spell requires --heal-amount, --heal-cost, and --heal-delay",
                     "--damage-per-attack", "21", "--heal-amount", "17.5")
        self.rejects("--heal-mana requires a heal spell",
                     "--damage-per-attack", "21", "--heal-mana", "12")
        self.rejects("heal amount, cost, and delay must be positive",
                     "--damage-per-attack", "21", "--heal-amount", "17.5",
                     "--heal-cost", "0", "--heal-delay", "1")
        self.rejects("health regeneration cannot be negative",
                     "--damage-per-attack", "21", "--health-regen", "-1")
        self.rejects("magic bullet is not modelled as one",
                     "--spell", "magic bullet", "--damage-per-hit", "30",
                     "--cast-distance", "2")
        # A heal spell needs mana for at least one cast, within the pool.
        self.rejects("of at least --heal-cost",
                     "--damage-per-attack", "21", "--heal-amount", "17.5",
                     "--heal-cost", "4", "--heal-delay", "1")
        self.rejects("heal mana cannot exceed native max mana",
                     "--damage-per-attack", "21", "--mana-cost", "13", "--mana-regen", "1.4",
                     "--max-mana", "86", "--heal-amount", "17.5", "--heal-cost", "4",
                     "--heal-delay", "1", "--heal-mana", "100")
        self.rejects("--meditation requires mana simulation, or --health-regen with --max-health",
                     "--damage-per-attack", "21", "--health-regen", "1.2", "--meditation")
        self.rejects("--rest-health requires --health-regen and --max-health",
                     "--damage-per-attack", "21", "--rest-health", "0.9")
        self.rejects("rest health must be between 0 and 1",
                     "--damage-per-attack", "21", "--max-health", "370",
                     "--health-regen", "1.2", "--rest-health", "1.5")
        # Numbers are finite.
        for flag in ("--damage-per-hit", "--health-regen", "--rest-health", "--mana-reserve"):
            self.rejects("must be a finite number", "--spell", "firestorm", *hit, flag, "nan")
        self.rejects("must be a finite number", "--damage-per-attack", "inf")

    def test_spell_attack_type_and_server_cast_time(self):
        # Without --attack-type the effect archetype's attack (fire); with
        # another, or a delay the server never allows, a warning.
        payload = self.run_cli("--spell", "firestorm", "--damage-per-hit", "12.5")
        self.assertEqual("fire", payload["assumptions"]["attack_type"])
        self.assertFalse([w for w in payload["warnings"] if "firestorm" in w])
        mismatch = self.run_cli("--spell", "firestorm", "--damage-per-hit", "12.5",
                                "--attack-type", "cold")["warnings"]
        self.assertIn("--attack-type cold differs from firestorm's fire attack", mismatch)
        bullet = self.run_cli("--spell", "magic bullet", "--damage-per-hit", "30")
        self.assertEqual("magic", bullet["assumptions"]["attack_type"])
        output = io.StringIO()
        with patch("sys.stdout", output):
            main(["16", "--attack-delay", "1.0", "--path", r"world_1_70_-2$", "--top", "1",
                  "--json", "--min-xp-fraction", "0", "--spell", "firestorm",
                  "--damage-per-hit", "12.5"])
        self.assertIn("--attack-delay 1s is shorter than the server's 1.125s between "
                      "firestorm casts", json.loads(output.getvalue())["warnings"])
        # A projectile that bursts into a cone: the burst is not modelled.
        meteor = self.run_cli("--spell", "meteor", "--damage-per-hit", "30")
        self.assertEqual(1, meteor["assumptions"]["hits_per_cast"])
        self.assertIn("meteor: its firebreath burst is not modelled; modelled as one hit "
                      "per cast", meteor["warnings"])

    def test_spell_profile_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "storm.json"
            self.run_cli("--spell", "firestorm", "--damage-per-hit", "12.5",
                         "--save-profile", str(profile))
            saved = json.loads(profile.read_text())
            self.assertIsNone(saved["damage_per_attack"])
            loaded = self.run_cli("--profile", str(profile))["assumptions"]
            self.assertEqual(37.5, loaded["damage_per_attack"])
            # The command line's attack replaces the profile's, either way.
            fixed = self.run_cli("--profile", str(profile), "--damage-per-attack", "21")
            self.assertEqual(("", 21.0), (fixed["assumptions"]["spell"],
                                          fixed["assumptions"]["damage_per_attack"]))
            plain = Path(directory) / "plain.json"
            self.run_cli("--damage-per-attack", "21", "--save-profile", str(plain))
            storm = self.run_cli("--profile", str(plain), "--spell", "firestorm",
                                 "--damage-per-hit", "12.5")["assumptions"]
            self.assertEqual(("firestorm", 37.5, "fire"), (
                storm["spell"], storm["damage_per_attack"], storm["attack_type"]))
            self.assertIsNone(json.loads(plain.read_text())["attack_type"])
            # An older profile that saved the fallback does not block it either.
            legacy = Path(directory) / "legacy.json"
            legacy.write_text(json.dumps({**json.loads(plain.read_text()),
                                          "attack_type": "physical_average"}))
            self.assertEqual("fire", self.run_cli(
                "--profile", str(legacy), "--spell", "firestorm",
                "--damage-per-hit", "12.5")["assumptions"]["attack_type"])


class ManaAndHealthCycleTest(unittest.TestCase):
    analyzer = FarmingAnalyzer

    def cycle(self, attacks: float, options: AnalysisOptions, damage: float = 0.0,
              pull: tuple[float, float] = (0.0, 0.0)):
        return self.analyzer._mana_cycle_timing(attacks, 0.0, options, damage, pull)

    def test_without_health_inputs_the_mana_cycle_is_unchanged(self):
        mana = options(damage_per_attack=26.0, attack_delay=1.2, mana_cost=9.0,
                       mana_regen=1.7, max_mana=70.0, mana_crystal=100.0, meditation=True)
        # The figures of test_discrete_crystal_cycle_and_combat_delay_match_server_behavior.
        self.assertEqual((28.8, 36.25, 24.0), tuple(
            round(value, 4) for value in self.cycle(24.0, mana, damage=5.0)))
        self.assertEqual(self.cycle(24.0, mana), self.cycle(
            24.0, replace(mana, max_health=300.0), damage=5.0))

    def test_reserve_is_never_spent_on_attacks(self):
        # Almost no regeneration (0.2 SP/s): 86 SP less the 12 kept for heals
        # pays five 13 SP casts, the whole bar six.
        mana = firestorm(mana_crystal=0.0, mana_regen=0.1)
        _active, rest, burst = self.cycle(12.0, mana)
        self.assertEqual(5.0, burst)
        _active, open_rest, open_burst = self.cycle(12.0, replace(mana, mana_reserve=0.0))
        self.assertEqual(6.0, open_burst)
        self.assertGreaterEqual(rest, open_rest)
        self.assertTrue(math.isinf(self.cycle(
            12.0, replace(mana, mana_reserve=80.0))[1]))

    def test_health_regenerates_by_server_ticks_and_meditation(self):
        # 1.2 HP/s displayed is 290 regen speed at PLAYER_REGEN_HP_RATE 2000;
        # a 60 HP loss takes about 50 s at the base rate, much less with
        # Meditation's ramp, and a whole bar per attack never rests full.
        melee = options(melee_damage=50, weapon_class=40, weapon_speed=2.0,
                        player_attacks=(("slash", 100),), max_health=370.0,
                        health_regen=1.2)
        # Exact ticks: 12 a second joins the remainder, which pays 1, 1, 1,
        # 1, 2 points over five seconds (get_regen_amount). One 2 s swing
        # for 12 HP regains 2 while fighting; the other 10 take 8 s.
        self.assertEqual((2.0, 8.0, 1.0), self.cycle(1.0, melee, damage=12.0))
        active, rest, burst = self.cycle(6.0, melee, damage=10.0)
        self.assertEqual(12.0, active)
        self.assertEqual(6.0, burst)
        # 60 HP lost less what 12 s of fighting regenerated, at ~1.2 HP/s.
        self.assertGreater(rest, 30.0)
        self.assertLess(rest, 45.0)
        meditating = self.cycle(6.0, replace(melee, meditation=True), damage=10.0)[1]
        self.assertLess(meditating, rest / 2.0)
        self.assertEqual((12.0, 0.0, 6.0), self.cycle(6.0, melee))
        self.assertTrue(math.isinf(self.cycle(6.0, melee, damage=370.0)[1]))

    def test_health_tick_pays_whole_points_and_drops_the_remainder_at_full(self):
        tick = self.analyzer._health_tick
        self.assertEqual((369.0, 2), tick(368.0, 370.0, 0, 12, 8))
        self.assertEqual((370.0, 0), tick(368.0, 370.0, 8, 12, 8))
        # At full health nothing accrues and the remainder is dropped.
        self.assertEqual((370.0, 0), tick(370.0, 370.0, 8, 12, 8))
        # From MAX_TICKS x 10 up, a point a tick spreads the second's regen.
        self.assertEqual((301.0, 100), tick(300.0, 370.0, 0, 110, 8))
        self.assertEqual((302.0, 90), tick(301.0, 370.0, 100, 0, 8))

    def test_a_mana_rest_waits_for_full_health(self):
        # 10 SP/s refills the 13 SP cast in about a second, but the 12 HP
        # each cast costs takes about 10 s at 1.2 HP/s: the rest lasts that.
        fast = options(damage_per_attack=20.0, attack_delay=1.0, mana_cost=13.0,
                       mana_regen=10.0, max_mana=13.0, max_health=370.0, health_regen=1.2)
        self.assertEqual((2.0, 18.0, 1.0), self.cycle(2.0, fast, damage=12.0))
        self.assertEqual((2.0, 1.375, 1.0),
                         self.cycle(2.0, replace(fast, health_regen=0.0), damage=12.0))

    def test_rest_health_rests_before_a_pull_that_would_go_below_it(self):
        melee = options(melee_damage=50, weapon_class=40, weapon_speed=2.0,
                        player_attacks=(("slash", 100),), max_health=100.0,
                        health_regen=1.2, meditation=True)
        # Two attacks a pull, 10 HP each: by default she pulls down to 20 HP.
        _active, base_rest, base_burst = self.cycle(8.0, melee, damage=10.0)
        self.assertEqual(8.0, base_burst)
        floored = replace(melee, rest_health=0.75)
        _active, rest, burst = self.cycle(8.0, floored, damage=10.0, pull=(2.0, 0.0))
        # 100 -> 80 -> 60 would end under 75: she rests after one pull.
        self.assertEqual(2.0, burst)
        self.assertGreater(rest, base_rest)
        # A pull need above the share sets the floor (85: rest after every pull
        # that ends under it), and a full bar always starts a pull.
        self.assertEqual(2.0, self.cycle(8.0, floored, damage=10.0, pull=(2.0, 85.0))[2])
        self.assertEqual(2.0, self.cycle(8.0, floored, damage=10.0, pull=(2.0, 500.0))[2])
        self.assertEqual(self.cycle(8.0, melee, damage=10.0),
                         self.cycle(8.0, melee, damage=10.0, pull=(2.0, 85.0)))

    def test_health_rests_mid_clear_when_the_bar_runs_out(self):
        melee = options(melee_damage=50, weapon_class=40, weapon_speed=2.0,
                        player_attacks=(("slash", 100),), max_health=100.0,
                        health_regen=1.2, meditation=True)
        _active, rest, burst = self.cycle(10.0, melee, damage=30.0)
        self.assertEqual(3.0, burst)
        self.assertGreater(rest, 0.0)


class HealSpellTest(unittest.TestCase):
    def test_heals_gain_their_amount_less_the_pack_damage_while_casting(self):
        # 17.5 HP for 1.125 s at 5 DPS: 11.875 each, three affordable.
        self.assertAlmostEqual(100.0 - 3 * 11.875, enc.healed_trough(100.0, 5.0, 17.5, 1.125, 3))
        self.assertEqual(100.0, enc.healed_trough(100.0, 20.0, 17.5, 1.125, 3))
        self.assertEqual(0.0, enc.healed_trough(10.0, 0.0, 17.5, 1.0, 3))
        self.assertEqual(100.0, enc.healed_trough(100.0, 5.0, 17.5, 1.125, 0))

    def test_pull_need_casts_heals_at_the_trough(self):
        fighter = [enc.Fighter(1.0, 10.0, 20.0)]
        self.assertAlmostEqual(200.0, enc.pull_need(fighter))
        # 17.5 - 10 x 1.125 = 6.25 per heal, three heals.
        self.assertAlmostEqual(181.25, enc.pull_need(fighter, 0.0, 1.0, 17.5, 1.125, 3))
        # Regeneration lowers both the rate and the trough.
        self.assertAlmostEqual(100.0 - 3 * (17.5 - 5.0 * 1.125),
                               enc.pull_need(fighter, 5.0, 1.0, 17.5, 1.125, 3))

    def test_heal_and_regeneration_reach_the_encounter_model(self):
        analyzer = FarmingAnalyzer()
        styled = analyzer.encounter_options(firestorm(
            healing_per_second=0.5, health_regen=1.2, heal_amount=17.5,
            heal_cost=4.0, heal_delay=1.36, heal_mana=12.0), "aoe-kite")
        self.assertAlmostEqual(1.7, styled.healing)
        self.assertEqual((17.5, 1.36, 3), (styled.heal_amount, styled.heal_delay,
                                           styled.heal_casts))
        plain = analyzer.encounter_options(options(healing_per_second=2.0), "melee")
        self.assertEqual((2.0, 0), (plain.healing, plain.heal_casts))


class FirestormSpotTest(unittest.TestCase):
    """Sera's level 42 Firestorm build (wizardry 16) on authored maps."""

    @classmethod
    def setUpClass(cls):
        cls.analyzer = FarmingAnalyzer()

    def analyze(self, path: Path, options: AnalysisOptions):
        result = self.analyzer.analyze_map(path, options)
        self.assertIsNotNone(result)
        assert result is not None
        return result

    def test_three_hits_a_cast_kill_the_fire_weak_trolls_three_times_faster(self):
        path = OLD_OUTPOST / "old_outpost_a_0202"
        cone = self.analyze(path, firestorm())
        one_hit = self.analyze(path, firestorm(
            spell="", hits_per_cast=1, damage_per_attack=12.5, extra_target_share=1.0))
        # The same creatures are worth the same, and less than the cap.
        self.assertAlmostEqual(65_485.53, cone.avg_xp, places=2)
        self.assertEqual(one_hit.avg_xp, cone.avg_xp)
        self.assertLess(cone.avg_xp, self.analyzer.experience.kill_cap(16))
        # Trolls take 30% more fire: effective HP below raw HP.
        self.assertLess(cone.effective_hp_clear, cone.hp_clear)
        self.assertLess(cone.avg_kill_seconds, one_hit.avg_kill_seconds * 0.4)
        self.assertGreater(cone.xp_hour, one_hit.xp_hour * 2.0)

    def test_cone_extra_targets_take_the_next_ring_share(self):
        path = OLD_OUTPOST / "old_outpost_a_0202"
        full = self.analyze(path, firestorm(aoe_radius=3, extra_target_share=1.0))
        cone = self.analyze(path, firestorm(aoe_radius=3))
        self.assertGreater(full.effective_targets_per_attack, 1.0)
        self.assertAlmostEqual(
            1.0 + (full.effective_targets_per_attack - 1.0) * 2.0 / 3.0,
            cone.effective_targets_per_attack)

    def test_health_rest_costs_time_only_where_damage_outlasts_the_mana_rest(self):
        # At wizardry 16 her mana rest is long enough to regenerate the
        # little damage Old Outpost's trolls deal; a fragile character with
        # the same spell rests longer for health.
        path = OLD_OUTPOST / "old_outpost_a_0202"
        mana_only = self.analyze(path, firestorm())
        with_health = self.analyze(path, firestorm(health_regen=1.2))
        self.assertAlmostEqual(mana_only.xp_hour, with_health.xp_hour)
        fragile = firestorm(player_ac=20, player_protections=(), max_health=200.0)
        hurt = self.analyze(path, replace(fragile, health_regen=1.2))
        unhurt = self.analyze(path, fragile)
        self.assertGreater(hurt.mana_rest_seconds, unhurt.mana_rest_seconds)
        self.assertLess(hurt.xp_hour, unhurt.xp_hour)

    def test_rest_health_uses_the_spots_pull_need(self):
        path = OLD_OUTPOST / "old_outpost_a_0202"
        # Melee with a weak AC: health binds the rests.
        fragile = options(melee_damage=90, weapon_class=48, weapon_speed=3.0,
                          player_attacks=(("slash", 100),), attack_type="slash",
                          max_health=370.0, player_ac=40, health_regen=1.2,
                          meditation=True)
        plain = self.analyze(path, fragile)
        careful = self.analyze(path, replace(fragile, rest_health=0.95))
        self.assertGreater(plain.encounter_need, 0.0)
        self.assertGreater(careful.mana_rest_seconds, plain.mana_rest_seconds)
        self.assertLess(careful.xp_hour, plain.xp_hour)
        # The encounter fields are the same model's, built once.
        self.assertEqual(plain.encounter_need, careful.encounter_need)

    def test_a_rest_health_no_pull_can_keep_is_reported(self):
        fragile = firestorm(player_ac=20, player_protections=(), max_health=60.0,
                            health_regen=1.2, rest_health=0.95,
                            path_pattern=r"old_outpost/old_outpost_a_0202$")
        self.analyzer.source_warnings.clear()
        self.analyzer.scan(fragile)
        self.assertTrue(any("--rest-health 0.95 cannot be honoured on 1 spot(s)" in warning
                            for warning in self.analyzer.source_warnings),
                        self.analyzer.source_warnings)

    def test_route_timing_keeps_the_health_rest(self):
        # With --character-speed, route timing recomputes every lap: the
        # health cycle must survive it, for maps and circuits alike.
        fragile = firestorm(player_ac=20, player_protections=(), max_health=200.0,
                            character_speed=0.875, circuit_size=2,
                            path_pattern=r"underground_city_0_[01]$")
        hurt = {result.path: result for result in self.analyzer.scan(
            replace(fragile, health_regen=1.2))}
        unhurt = {result.path: result for result in self.analyzer.scan(fragile)}
        self.assertEqual(set(hurt), set(unhurt))
        self.assertTrue(any(path.startswith("circuit[") for path in hurt))
        for path, result in hurt.items():
            self.assertGreater(result.route_steps, 0, path)
            self.assertGreater(result.mana_rest_seconds, unhurt[path].mana_rest_seconds, path)
            self.assertLess(result.xp_hour, unhurt[path].xp_hour, path)

    def test_melee_health_rest_keeps_the_combat_time(self):
        melee = options(player_level=22, character_level=42, melee_damage=90,
                        weapon_class=48, weapon_speed=3.0, player_attacks=(("slash", 100),),
                        attack_type="slash", max_health=120.0, player_ac=20,
                        player_protections=())
        path = OLD_OUTPOST / "old_outpost_a_0202"
        plain = self.analyze(path, melee)
        resting = self.analyze(path, replace(melee, health_regen=1.2))
        # A swing per weapon delay: the clear's combat time, rests on top.
        self.assertAlmostEqual(plain.active_clear_seconds, resting.active_clear_seconds)
        self.assertGreater(resting.mana_rest_seconds, 0.0)
        self.assertLess(resting.xp_hour, plain.xp_hour)


if __name__ == "__main__":
    unittest.main()
