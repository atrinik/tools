"""Command-line parsing, validation, profiles, and JSON output."""

import argparse
import json
import math
import sys
from dataclasses import asdict, replace
from pathlib import Path

from .analyzer import FarmingAnalyzer
from .config import ATTACK_TYPES, PHYSICAL_ATTACKS, ROOT, SERVER_ROOT
from .encounter import STYLE_NAMES
from .models import AnalysisOptions
from .presentation import (
    group_farming_results,
    parse_melee_attack,
    parse_player_protection,
    parse_time,
    render_text,
)


SCHEMA_VERSION = 2


def finite_float(text: str) -> float:
    """A float argument that is a finite number (no nan or inf)."""
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from exc
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"must be a finite number: {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("level", type=int, help="combat skill level used by calc_skill_exp")
    parser.add_argument("--secondary-skill-level", type=int, metavar="LEVEL",
                        help="level of a second combat skill that deals part of each kill's "
                             "damage, for example melee once mana runs out; requires "
                             "--secondary-damage-share")
    parser.add_argument("--secondary-damage-share", type=finite_float, metavar="SHARE",
                        help="average share (0-1] of each kill's damage dealt with "
                             "--secondary-skill-level; the server splits kill XP by damage "
                             "share, each skill at its own level and cap")
    parser.add_argument("--content-root", type=Path, default=ROOT,
                        help="authored-content checkout (default: sibling content)")
    parser.add_argument("--server-root", type=Path, default=SERVER_ROOT,
                        help="classic server src directory (default: sibling classic/server/src)")
    parser.add_argument("--top", type=int, default=20, help="number of ranked maps to print")
    parser.add_argument("--time", type=parse_time, default=parse_time("12:00"), metavar="HH:MM",
                        help="in-game time used for scheduled spawns (default: 12:00)")
    parser.add_argument("--damage-per-attack", type=finite_float,
                        help="effective damage per attack/cast after accuracy; requires --attack-delay")
    parser.add_argument("--spell", metavar="NAME",
                        help="server spell cast every --attack-delay (include/spellist.h name, "
                             "for example firestorm); a cone hits each monster several times "
                             "per cast by its ring; requires --damage-per-hit")
    parser.add_argument("--damage-per-hit", type=finite_float,
                        help="mean damage of one hit of --spell, before monster protection")
    parser.add_argument("--cast-distance", type=int,
                        help="tiles from the caster to the target when a cone --spell is cast "
                             "(default: the farthest ring that still takes the most hits)")
    parser.add_argument("--targets-per-attack", type=int, default=1,
                        help="average monsters damaged by each attack (default: 1)")
    parser.add_argument("--mana-cost", type=finite_float,
                        help="mana spent per attack; enables the mana/rest model")
    parser.add_argument("--attack-delay", type=finite_float,
                        help="seconds between attacks or spell casts while fighting")
    parser.add_argument("--mana-regen", type=finite_float,
                        help="mana regenerated per second, including while resting")
    parser.add_argument("--max-mana", type=finite_float,
                        help="character mana available at the start of a burst")
    parser.add_argument("--mana-crystal", type=finite_float, default=0.0,
                        help="extra mana stored in a full mana crystal (default: 0)")
    parser.add_argument("--mana-reserve", type=finite_float, default=0.0,
                        help="native mana attacks never spend, kept for heals (default: 0)")
    parser.add_argument("--rest-health", type=finite_float, default=0.0,
                        help="with --health-regen, rest before a pull that would leave less "
                             "than this share of health or the spot's pull need (default: 0)")
    parser.add_argument("--meditation", action="store_true",
                        help="apply the server's Meditation regen ramp while resting")
    parser.add_argument("--meditation-delay", type=finite_float, default=0.0,
                        help="seconds after the last cast during which combat keeps Meditation at 1x")
    parser.add_argument("--melee-damage", type=int,
                        help="final character-sheet melee DAM; enables melee simulation")
    parser.add_argument("--weapon-class", type=int,
                        help="final character-sheet melee WC; enables melee simulation")
    parser.add_argument("--weapon-speed", type=finite_float,
                        help="character-sheet melee weapon speed in seconds per swing")
    parser.add_argument("--weapon-class-range", type=int, default=20,
                        help="server melee WC roll range (default: 20)")
    parser.add_argument("--melee-attack", action="append", type=parse_melee_attack,
                        default=[], metavar="TYPE=PERCENT",
                        help="outgoing attack-type percentage; may be repeated")
    parser.add_argument("--character-level", type=int,
                        help="character level used for incoming monster damage (default: level)")
    parser.add_argument("--max-health", type=finite_float,
                        help="full character HP used for route-survival scoring")
    parser.add_argument("--character-speed", type=finite_float,
                        help="movement speed displayed by the client (for example 1.03)")
    parser.add_argument("--player-ac", type=int,
                        help="player AC used for monster hit chance (default: character level)")
    parser.add_argument("--player-protection", action="append", type=parse_player_protection,
                        default=[], metavar="TYPE=PERCENT",
                        help="player protection used for incoming damage; may be repeated")
    parser.add_argument("--attack-type", choices=("physical_average",) + ATTACK_TYPES,
                        default=None,
                        help="fixed-damage protection or default simulated melee attack type")
    parser.add_argument("--seconds-per-kill", type=finite_float, default=2.0,
                        help="movement/targeting/looting allowance per spawn location")
    parser.add_argument("--seconds-per-map", type=finite_float, default=10.0,
                        help="fixed traversal overhead for each clear")
    parser.add_argument("--shop-sell-fraction", type=finite_float, default=0.20)
    parser.add_argument("--min-spawns", type=int, default=3)
    parser.add_argument("--min-xp-fraction", type=finite_float, default=0.035,
                        help="minimum average XP/kill as a fraction of the kill cap")
    parser.add_argument("--max-level-gap", type=int, default=5,
                        help="exclude if a monster exceeds max(skill, character level)+gap")
    parser.add_argument("--max-aggro-pack", type=int, default=0,
                        help="exclude maps whose likely direct simultaneous aggro exceeds this size; 0 disables")
    parser.add_argument("--aoe-radius", type=int, default=0,
                        help="derive average targets per attack from spawn proximity within this tile radius")
    parser.add_argument("--simulate-multiple-enemies", action="store_true",
                        help="model overlapping incoming damage from likely aggro packs")
    parser.add_argument("--ignore-npc-contention", dest="model_npc_contention",
                        action="store_false",
                        help="do not reduce rewards where NPC factions compete for monsters")
    parser.add_argument("--ignore-maneuverability", dest="model_maneuverability",
                        action="store_false",
                        help="report terrain spaciousness but do not reduce achievable AoE targets")
    parser.add_argument("--min-maneuverability", type=finite_float, default=0.0,
                        help="exclude locations below this terrain score from 0 to 1")
    parser.add_argument("--passive-pull-efficiency", type=finite_float, default=0.20,
                        help="relative AoE-pull contribution of unaggressive mobs from 0 to 1 (default: 0.20)")
    parser.add_argument("--ranking", choices=("balanced", "xp", "money", "loot", "safety",
                                               "maneuverability", "all"),
                        default="balanced", help="ranking view to display (default: balanced)")
    parser.add_argument("--show-all-routes", dest="group_results", action="store_false",
                        help="show every overlapping map/circuit instead of one representative per zone tier")
    parser.add_argument("--group-level-span", type=int, default=10,
                        help="monster-level tier width used to group candidates (default: 10)")
    parser.add_argument("--explain-rejected", action="store_true",
                        help="report why candidate maps were excluded")
    parser.add_argument("--simulate-hours", type=finite_float, default=0.0,
                        help="simulate training and rerank whenever the skill levels")
    parser.add_argument("--skill-xp", type=int,
                        help="current absolute skill XP for training simulation")
    parser.add_argument("--profile", type=Path,
                        help="load analyzer arguments from a JSON character profile")
    parser.add_argument("--save-profile", type=Path,
                        help="save the validated character arguments as JSON")
    parser.add_argument("--circuit-size", type=int, default=4,
                        help="also rank connected coordinate-map circuits up to this size; 1 disables")
    parser.add_argument("--path", dest="path_pattern", help="case-insensitive map-path regex")
    parser.add_argument("--exclude-region", action="append", default=[], metavar="NAME",
                        help="exclude a region/island ID or name; may be repeated")
    parser.add_argument("--approach-origin", action="append", default=[], metavar="MAP",
                        help="extra map the character starts from, such as its savebed map; any of "
                             "its walkable parts counts; may be repeated (savebeds and town-connected "
                             "surface tiles are also origins unless --approach-origins-only)")
    parser.add_argument("--max-approach-maps", type=int, default=16,
                        help="longest approach, in walkable map components between origin "
                             "and spot (default: 16)")
    parser.add_argument("--approach-origins-only", action="store_true",
                        help="use only --approach-origin maps as origins, not surface tiles or savebeds")
    parser.add_argument("--unreachable-approach-safety", type=finite_float, metavar="SAFETY",
                        help="cap safety (0..1) of spots with no authored approach; default: no cap")
    parser.add_argument("--ignore-approach", dest="model_approach", action="store_false",
                        help="score only the spot's own maps, not the maps crossed to reach it")
    parser.add_argument("--combat-style", choices=STYLE_NAMES, default="",
                        help="character's combat style; makes the encounter model part of "
                             "safety_score (default: report it without changing safety)")
    parser.add_argument("--healing-per-second", type=finite_float, default=0.0,
                        help="HP healed per second while fighting, for encounter safety (default: 0)")
    parser.add_argument("--health-regen", type=finite_float, default=0.0,
                        help="base HP regenerated per second as the client shows it; heals in "
                             "fights and, with --max-health, adds health to the rest cycle "
                             "(default: 0)")
    parser.add_argument("--heal-amount", type=finite_float,
                        help="mean HP one cast of the character's heal spell restores")
    parser.add_argument("--heal-cost", type=finite_float,
                        help="mana one heal cast costs")
    parser.add_argument("--heal-delay", type=finite_float,
                        help="seconds of the shared action timer one heal cast takes")
    parser.add_argument("--heal-mana", type=finite_float,
                        help="mana one pull may spend on heals (default: --mana-reserve)")
    parser.add_argument("--kite-distance", type=int, default=4,
                        help="tiles a kiting style moves around its pull square (default: 4)")
    parser.add_argument("--rest-each-pull", action=argparse.BooleanOptionalAction,
                        default=False,
                        help="rest to full mana (and health with --health-regen) before every "
                             "pull, restarting Meditation's ramp, instead of only when the "
                             "next attack cannot be paid; --no-rest-each-pull turns a "
                             "profile's off")
    parser.add_argument("--pull-walk-tiles", type=int, default=0, metavar="TILES",
                        help="tiles walked per pull beyond the spawn patrol, such as luring "
                             "a pack and kiting it back; each costs a move at "
                             "--character-speed (default: 0)")
    parser.add_argument("--ignore-encounters", dest="model_encounters", action="store_false",
                        help="skip the encounter model and its fields")
    parser.add_argument("--include-static", action="store_true",
                        help="include monsters that only return after map reset/unload")
    parser.add_argument("--json", action="store_true", help="emit machine-readable results")
    return parser


def simulate_training(analyzer: FarmingAnalyzer, options: AnalysisOptions,
                      hours: float, initial_xp: int | None) -> list[dict]:
    remaining = hours * 3600.0
    level = options.player_level
    xp = float(initial_xp if initial_xp is not None
               else analyzer.experience.new_levels[level])
    stages = []
    while remaining > 0.001 and level + 1 < len(analyzer.experience.new_levels):
        stage_options = replace(options, player_level=level)
        results = analyzer.scan(stage_options)
        if not results or results[0].xp_hour <= 0.0:
            stages.append({"level": level, "status": "no eligible route"})
            break
        route = results[0]
        target = analyzer.experience.new_levels[level + 1]
        needed = max(0.0, target - xp)
        seconds = needed / route.xp_hour * 3600.0
        used = min(remaining, seconds)
        gained = route.xp_hour * used / 3600.0
        stages.append({
            "level": level, "hours": used / 3600.0, "xp_gained": gained,
            "xp_hour": route.xp_hour, "route": route.location,
            "path": route.path,
        })
        xp += gained
        remaining -= used
        if used + 0.001 < seconds:
            break
        level += 1
        xp = max(xp, float(target))
    return stages


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv[:1] == ["report"]:
        from .report import main as report_main
        return report_main(raw_argv[1:])
    profile_parser = argparse.ArgumentParser(add_help=False)
    profile_parser.add_argument("--profile", type=Path)
    profile_args, _unknown = profile_parser.parse_known_args(raw_argv)
    parser = build_parser()
    if profile_args.profile is not None:
        try:
            profile_defaults = json.loads(profile_args.profile.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"cannot load profile: {exc}") from exc
        if not isinstance(profile_defaults, dict):
            raise SystemExit("profile must contain a JSON object")
        parser.set_defaults(**profile_defaults)
    args = parser.parse_args(raw_argv)
    given_flags = {argument.split("=", 1)[0] for argument in raw_argv}
    if (profile_args.profile is not None and args.spell and
            "--attack-type" not in given_flags and args.attack_type == "physical_average"):
        # A fixed-damage profile's fallback attack type never blocks the
        # spell's own (older profiles saved the fallback).
        args.attack_type = None
    # What --save-profile keeps: the attack type as given, not its fallback.
    given_attack_type = args.attack_type
    if profile_args.profile is not None:
        # A flag on the command line replaces its profile counterpart: a
        # saved --spell profile can rank a fixed-damage attack and back.
        given = {argument.split("=", 1)[0] for argument in raw_argv}
        if given & {"--spell", "--damage-per-hit"} and "--damage-per-attack" not in given:
            args.damage_per_attack = None
        if "--damage-per-attack" in given and not given & {"--spell", "--damage-per-hit"}:
            args.spell = args.damage_per_hit = args.cast_distance = None
    analyzer = FarmingAnalyzer(args.content_root, args.server_root)
    maximum_level = min(len(analyzer.experience.level_exp) - 1,
                        len(analyzer.experience.new_levels) - 2)
    if not (1 <= args.level <= maximum_level):
        raise SystemExit(f"level must be between 1 and {maximum_level}")
    character_level = args.character_level if args.character_level is not None else args.level
    player_ac = args.player_ac if args.player_ac is not None else character_level
    melee_values = (args.melee_damage, args.weapon_class, args.weapon_speed)
    simulate_melee = all(value is not None for value in melee_values)
    if any(value is not None for value in melee_values) and not simulate_melee:
        raise SystemExit("melee simulation requires --melee-damage, --weapon-class, and --weapon-speed")
    spell = None
    # With --spell, a cast's damage is its hits at the cast distance.
    damage_per_attack = args.damage_per_attack
    if args.spell is None:
        if args.damage_per_hit is not None or args.cast_distance is not None:
            raise SystemExit("--damage-per-hit and --cast-distance require --spell")
    else:
        if simulate_melee or args.damage_per_attack is not None:
            raise SystemExit(
                "--spell replaces --damage-per-attack and cannot be combined with melee "
                "simulation stats")
        if args.damage_per_hit is None or args.damage_per_hit <= 0.0:
            raise SystemExit("--spell requires a positive --damage-per-hit")
        if args.cast_distance is not None and args.cast_distance < 1:
            raise SystemExit("cast distance must be at least 1")
        try:
            spell = analyzer.resolve_spell(args.spell, args.cast_distance)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        if args.cast_distance is not None and not spell.cone:
            raise SystemExit(
                f"--cast-distance applies to cone spells; {spell.name} is not modelled as one")
        if args.attack_type is None:
            args.attack_type = spell.attack or "physical_average"
        elif spell.attack and args.attack_type != spell.attack:
            analyzer.source_warnings.add(
                f"--attack-type {args.attack_type} differs from {spell.name}'s "
                f"{spell.attack} attack")
        minimum = spell.cast_ticks * analyzer.tick_seconds
        if args.attack_delay is not None and args.attack_delay + 1e-9 < minimum:
            analyzer.source_warnings.add(
                f"--attack-delay {args.attack_delay:g}s is shorter than the server's "
                f"{minimum:g}s between {spell.name} casts")
        damage_per_attack = args.damage_per_hit * spell.hits_per_cast
    if args.attack_type is None:
        args.attack_type = "physical_average"
    if simulate_melee and damage_per_attack is not None:
        raise SystemExit("fixed damage inputs cannot be combined with melee simulation stats")
    if not simulate_melee and (damage_per_attack is None or args.attack_delay is None):
        raise SystemExit(
            "fixed damage simulation requires --damage-per-attack (or --spell with "
            "--damage-per-hit) and --attack-delay")
    if damage_per_attack is not None and damage_per_attack <= 0.0:
        raise SystemExit("damage per attack must be positive")
    if args.attack_delay is not None and args.attack_delay <= 0.0:
        raise SystemExit("attack delay must be positive")
    dps = (damage_per_attack / args.attack_delay
           if damage_per_attack is not None else 0.0)
    if args.melee_attack and not simulate_melee:
        raise SystemExit("--melee-attack requires melee simulation stats")
    if ((not simulate_melee and dps <= 0.0) or args.seconds_per_kill < 0 or
            args.seconds_per_map < 0):
        raise SystemExit(
            "derived DPS must be positive and time overheads cannot be negative")
    mana_specific_values = (args.mana_cost, args.mana_regen, args.max_mana)
    simulate_mana = (all(value is not None for value in mana_specific_values) and
                     args.attack_delay is not None)
    if (any(value is not None for value in mana_specific_values) or
            args.mana_crystal != 0.0) and not simulate_mana:
        raise SystemExit(
            "mana simulation requires --mana-cost, --attack-delay, --mana-regen, and --max-mana")
    if (args.attack_delay is not None and damage_per_attack is None and
            args.mana_cost is None):
        raise SystemExit("--attack-delay requires --damage-per-attack or mana simulation")
    if args.meditation and not (simulate_mana or (args.health_regen > 0.0 and
                                                  args.max_health is not None)):
        raise SystemExit(
            "--meditation requires mana simulation, or --health-regen with --max-health")
    if args.meditation_delay < 0.0:
        raise SystemExit("meditation delay cannot be negative")
    if args.meditation_delay and not args.meditation:
        raise SystemExit("--meditation-delay requires --meditation")
    if simulate_mana and (args.mana_cost <= 0.0 or args.mana_regen <= 0.0 or
                          args.max_mana < 0.0):
        raise SystemExit(
            "mana cost and mana regen must be positive; max mana cannot be negative")
    if simulate_mana and args.mana_cost > args.max_mana:
        raise SystemExit("mana cost cannot exceed native max mana; crystals only refill that pool")
    if args.mana_reserve < 0.0:
        raise SystemExit("mana reserve cannot be negative")
    if args.mana_reserve and not simulate_mana:
        raise SystemExit("--mana-reserve requires mana simulation")
    if simulate_mana and args.mana_cost + args.mana_reserve > args.max_mana:
        raise SystemExit("mana cost plus mana reserve cannot exceed native max mana")
    if args.health_regen < 0.0:
        raise SystemExit("health regeneration cannot be negative")
    if not 0.0 <= args.rest_health <= 1.0:
        raise SystemExit("rest health must be between 0 and 1")
    if args.rest_health and not (args.health_regen > 0.0 and args.max_health is not None):
        raise SystemExit("--rest-health requires --health-regen and --max-health")
    heal_values = (args.heal_amount, args.heal_cost, args.heal_delay)
    if any(value is not None for value in heal_values) and not all(
            value is not None for value in heal_values):
        raise SystemExit("a heal spell requires --heal-amount, --heal-cost, and --heal-delay")
    if args.heal_amount is not None and min(heal_values) <= 0.0:
        raise SystemExit("heal amount, cost, and delay must be positive")
    if args.heal_mana is not None and args.heal_amount is None:
        raise SystemExit("--heal-mana requires a heal spell")
    if args.heal_mana is not None and args.heal_mana < 0.0:
        raise SystemExit("heal mana cannot be negative")
    if args.heal_amount is not None:
        heal_mana = args.heal_mana if args.heal_mana is not None else args.mana_reserve
        if heal_mana < args.heal_cost:
            raise SystemExit(
                "a heal spell needs --heal-mana (or --mana-reserve) of at least --heal-cost")
        if simulate_mana and heal_mana > args.max_mana:
            raise SystemExit("heal mana cannot exceed native max mana")
    if args.mana_crystal > 0.0 and args.max_mana < 2.0:
        raise SystemExit("native max mana must be at least 2 to recharge a crystal")
    if args.mana_crystal < 0.0:
        raise SystemExit("mana crystal capacity cannot be negative")
    if args.max_health is not None and args.max_health <= 0.0:
        raise SystemExit("max health must be positive")
    if args.character_speed is not None and args.character_speed <= 0.0:
        raise SystemExit("character speed must be positive")
    if args.aoe_radius < 0:
        raise SystemExit("AoE radius cannot be negative")
    if args.simulate_hours < 0.0:
        raise SystemExit("simulate-hours cannot be negative")
    if args.skill_xp is not None and args.skill_xp < 0:
        raise SystemExit("skill XP cannot be negative")
    if args.skill_xp is not None and args.simulate_hours <= 0.0:
        raise SystemExit("--skill-xp requires --simulate-hours")
    if (args.secondary_skill_level is None) != (args.secondary_damage_share is None):
        raise SystemExit(
            "--secondary-skill-level and --secondary-damage-share must be given together")
    if args.secondary_damage_share is not None:
        if not 0.0 < args.secondary_damage_share <= 1.0:
            raise SystemExit("secondary damage share must be greater than 0 and at most 1")
        if args.simulate_hours:
            raise SystemExit(
                "--simulate-hours trains one skill; it cannot be combined with a secondary skill")
    if not (0.0 <= args.shop_sell_fraction <= 1.0):
        raise SystemExit("shop sell fraction must be between 0 and 1")
    if (args.top < 1 or args.min_spawns < 1 or args.max_level_gap < 0 or
            args.max_aggro_pack < 0):
        raise SystemExit("top/min-spawns must be positive and max-level-gap cannot be negative")
    if args.targets_per_attack < 1:
        raise SystemExit("targets-per-attack must be positive")
    if not (0.0 <= args.min_xp_fraction <= 1.0):
        raise SystemExit("min-xp-fraction must be between 0 and 1")
    if not (0.0 <= args.min_maneuverability <= 1.0):
        raise SystemExit("min-maneuverability must be between 0 and 1")
    if not (0.0 <= args.passive_pull_efficiency <= 1.0):
        raise SystemExit("passive-pull-efficiency must be between 0 and 1")
    if not (1 <= args.circuit_size <= 8):
        raise SystemExit("circuit-size must be between 1 and 8")
    if not (1 <= args.max_approach_maps <= 64):
        raise SystemExit("max-approach-maps must be between 1 and 64")
    if (args.unreachable_approach_safety is not None and
            not (0.0 <= args.unreachable_approach_safety <= 1.0)):
        raise SystemExit("unreachable-approach-safety must be between 0 and 1")
    if args.healing_per_second < 0.0:
        raise SystemExit("healing per second cannot be negative")
    if not (1 <= args.kite_distance <= 12):
        raise SystemExit("kite-distance must be between 1 and 12")
    if args.rest_each_pull and not (simulate_mana or (args.health_regen > 0.0 and
                                                      args.max_health is not None)):
        raise SystemExit(
            "--rest-each-pull requires mana simulation, or --health-regen with --max-health")
    if args.pull_walk_tiles < 0:
        raise SystemExit("pull walk tiles cannot be negative")
    if args.pull_walk_tiles and args.character_speed is None:
        raise SystemExit("--pull-walk-tiles requires --character-speed")
    if args.combat_style and not args.model_encounters:
        raise SystemExit("--combat-style requires the encounter model; drop --ignore-encounters")
    if args.approach_origins_only and not args.approach_origin:
        raise SystemExit("--approach-origins-only requires at least one --approach-origin")
    unknown_origins = [
        origin for origin in args.approach_origin
        if analyzer.resolve_map_key(origin) is None]
    if unknown_origins:
        raise SystemExit("unknown approach origin map: " + ", ".join(unknown_origins))
    if not (1 <= args.group_level_span <= 50):
        raise SystemExit("group-level-span must be between 1 and 50")
    if not (1 <= character_level <= maximum_level):
        raise SystemExit(f"character level must be between 1 and {maximum_level}")
    if (args.secondary_skill_level is not None and
            not (1 <= args.secondary_skill_level <= maximum_level)):
        raise SystemExit(f"secondary skill level must be between 1 and {maximum_level}")
    if (args.skill_xp is not None and
            not (analyzer.experience.new_levels[args.level] <= args.skill_xp <
                 analyzer.experience.new_levels[args.level + 1])):
        raise SystemExit("skill XP must fall within the supplied skill level")
    if simulate_melee and (args.melee_damage <= 0 or args.weapon_class < 0 or
                           args.weapon_speed <= 0.0):
        raise SystemExit("melee damage/weapon speed must be positive and weapon class non-negative")
    if args.weapon_class_range < 1:
        raise SystemExit("weapon class range must be positive")
    player_protections = tuple(sorted(dict(args.player_protection).items()))
    if args.melee_attack:
        player_attacks = tuple(sorted(dict(args.melee_attack).items()))
    elif args.attack_type == "physical_average":
        player_attacks = tuple((attack, 25) for attack in PHYSICAL_ATTACKS)
    else:
        player_attacks = ((args.attack_type, 100),)
    options = AnalysisOptions(
        args.level, dps, args.seconds_per_kill, args.seconds_per_map,
        args.shop_sell_fraction, args.time, args.attack_type, args.min_spawns,
        args.min_xp_fraction, args.max_level_gap, args.circuit_size,
        args.path_pattern, args.include_static, character_level, player_ac,
        player_protections, args.melee_damage, args.weapon_class,
        args.weapon_speed, args.weapon_class_range, player_attacks,
        args.max_aggro_pack,
        args.targets_per_attack,
        args.mana_cost or 0.0,
        args.attack_delay or 0.0,
        args.mana_regen or 0.0,
        args.max_mana or 0.0,
        args.mana_crystal,
        tuple(args.exclude_region),
        damage_per_attack or 0.0,
        args.meditation,
        args.max_health or 0.0,
        args.character_speed or 0.0,
        args.aoe_radius,
        args.simulate_multiple_enemies,
        args.ranking,
        args.meditation_delay,
        analyzer.tick_seconds,
        args.model_npc_contention,
        args.model_maneuverability,
        args.min_maneuverability,
        args.passive_pull_efficiency,
        args.group_results,
        args.group_level_span,
        model_approach=args.model_approach,
        approach_origins=tuple(args.approach_origin),
        max_approach_maps=args.max_approach_maps,
        approach_origins_only=args.approach_origins_only,
        unreachable_approach_safety=args.unreachable_approach_safety,
        combat_style=args.combat_style,
        healing_per_second=args.healing_per_second,
        kite_distance=args.kite_distance,
        model_encounters=args.model_encounters,
        spell=spell.name if spell is not None else "",
        damage_per_hit=args.damage_per_hit or 0.0,
        cast_distance=spell.cast_distance if spell is not None else 0,
        hits_per_cast=spell.hits_per_cast if spell is not None else 1,
        extra_target_share=spell.extra_target_share if spell is not None else 1.0,
        mana_reserve=args.mana_reserve,
        rest_health=args.rest_health,
        health_regen=args.health_regen,
        heal_amount=args.heal_amount or 0.0,
        heal_cost=args.heal_cost or 0.0,
        heal_delay=args.heal_delay or 0.0,
        heal_mana=(args.heal_mana if args.heal_mana is not None else args.mana_reserve)
        if args.heal_amount is not None else 0.0,
        regen_hp_rate=analyzer.regen_constants.hp_rate,
        regen_sp_rate=analyzer.regen_constants.sp_rate,
        regen_modifier=analyzer.regen_constants.modifier,
        regen_modifier_max=analyzer.regen_constants.modifier_max,
        secondary_skill_level=args.secondary_skill_level or 0,
        secondary_damage_share=args.secondary_damage_share or 0.0,
        rest_each_pull=args.rest_each_pull,
        pull_walk_tiles=args.pull_walk_tiles,
    )
    results = analyzer.scan(options)
    initial_rejections = list(analyzer.rejections)
    training = simulate_training(
        analyzer, options, args.simulate_hours, args.skill_xp) if args.simulate_hours else []
    if args.save_profile is not None:
        excluded = {
            "top", "json", "path_pattern", "include_static", "profile",
            "save_profile", "explain_rejected", "simulate_hours", "skill_xp",
            "level", "group_results", "group_level_span", "content_root",
            "server_root",
            # Skill levels are per run, like the primary level: a saved split
            # would block --simulate-hours with no flag to turn it off.
            "secondary_skill_level", "secondary_damage_share",
        }
        # Profiles without pull downtime keep their earlier keys.
        if not args.rest_each_pull:
            excluded.add("rest_each_pull")
        if not args.pull_walk_tiles:
            excluded.add("pull_walk_tiles")
        profile = {
            key: value for key, value in vars(args).items()
            if key not in excluded
        }
        profile["attack_type"] = given_attack_type
        try:
            args.save_profile.write_text(json.dumps(profile, indent=2) + "\n")
        except OSError as exc:
            raise SystemExit(f"cannot save profile: {exc}") from exc
    if args.json:
        assumptions = asdict(options)
        if options.secondary_damage_share <= 0.0:
            # Single-skill output keeps its earlier assumption keys.
            del assumptions["secondary_skill_level"], assumptions["secondary_damage_share"]
        # Without pull downtime the assumptions keep their earlier keys.
        if not options.rest_each_pull:
            del assumptions["rest_each_pull"]
        if not options.pull_walk_tiles:
            del assumptions["pull_walk_tiles"]
        assumptions["combat_model"] = (
            "melee_simulation" if options.simulate_melee else
            "spell_hits_divided_by_attack_delay" if options.spell else
            "damage_divided_by_attack_delay")
        assumptions["mana_model"] = "burst_and_regeneration" if options.simulate_mana else "disabled"
        if options.simulate_melee:
            assumptions["dps"] = None
        payload = {
            # 2 adds the encounter-model fields; every version-1 field keeps
            # its name, type and meaning unless --combat-style is supplied.
            "schema_version": SCHEMA_VERSION,
            "assumptions": assumptions,
            "kill_xp_cap": analyzer.experience.kill_cap(args.level),
            "score_weights": {"xp_hour": 0.40, "money_hour": 0.15,
                              "loot_hour": 0.10, "safety": 0.25,
                              "maneuverability": 0.10},
            "results": [asdict(result) for result in results[:args.top]],
            "warnings": sorted(analyzer.treasure.warnings | analyzer.source_warnings),
            "training": training,
        }
        if options.group_results:
            payload["groups"] = [
                {
                    "region": group.region,
                    "label": group.label,
                    "level_band": group.level_band,
                    "level_min": group.level_min,
                    "level_max": group.level_max,
                    "candidate_count": len(group.candidates),
                    "xp_hour_min": min(item.xp_hour for item in group.candidates),
                    "xp_hour_max": max(item.xp_hour for item in group.candidates),
                    "representative": asdict(group.representative),
                }
                for group in group_farming_results(
                    results, options.group_level_span)[:args.top]
            ]
        if options.secondary_damage_share > 0.0:
            payload["shared_kill_xp_cap"] = analyzer.experience.shared_kill_cap(
                options.kill_xp_contributions)
        if options.ranking == "all":
            payload["rankings"] = {
                label: [asdict(result) for result in sorted(
                    results, key=key, reverse=True)[:args.top]]
                for label, key in {
                    "balanced": lambda item: item.score,
                    "xp": lambda item: item.xp_hour,
                    "money": lambda item: item.money_hour,
                    "loot": lambda item: item.loot_hour,
                    "safety": lambda item: item.safety_score,
                    "maneuverability": lambda item: item.maneuverability,
                }.items()
            }
        if args.explain_rejected:
            payload["rejections"] = [
                {"path": path, "reason": reason}
                for path, reason in initial_rejections]
        print(json.dumps(payload, indent=2))
    else:
        rendered = render_text(
            results, options, args.top, analyzer.experience,
            analyzer.treasure.warnings,
            initial_rejections if args.explain_rejected else None)
        for warning in sorted(analyzer.source_warnings):
            rendered += f"\nWarning: {warning}"
        if training:
            rendered += "\n\nTraining simulation:"
            for stage in training:
                if "hours" not in stage:
                    rendered += f"\n  L{stage['level']}: {stage['status']}"
                    continue
                rendered += (
                    f"\n  L{stage['level']}: {stage['hours']:.2f}h at "
                    f"{stage['route']} ({stage['xp_hour']:,.0f} XP/hr, "
                    f"+{stage['xp_gained']:,.0f} XP)")
        print(rendered)
    return 0
