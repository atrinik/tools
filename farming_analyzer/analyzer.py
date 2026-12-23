"""Source-derived farming location analysis."""

import heapq
import math
import posixpath
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable

from .config import (
    ABILITY_TYPE,
    ARROW_TYPE,
    ATTACK_TYPES,
    BOW_TYPE,
    CONE_TYPE,
    CONSUMABLE_TYPES,
    EXIT_TYPE,
    GEAR_TYPES,
    MONEY_TYPE,
    MONSTER_TYPE,
    PHYSICAL_ATTACKS,
    RANDOM_DROP_TYPE,
    ROOT,
    SAVEBED_TYPE,
    SERVER_ATTACK_TYPES,
    SERVER_ROOT,
    SPAWN_POINT_MOB_TYPE,
    SPAWN_POINT_TYPE,
    STATUS_ATTACK_TYPES,
)
from . import encounter as enc
from .experience import ExperienceModel
from .spells import (
    SpellEntry,
    SpellModel,
    cone_hits,
    level_damage,
    read_regen_constants,
    read_skill_time,
    read_spell_entries,
    spell_model,
)
from .models import (
    AnalysisOptions,
    CompetitorProfile,
    MapResult,
    MonsterProfile,
    SpawnProfile,
)
from .sources import (
    LocationIndex,
    TerrainIndex,
    TerrainMap,
    _integer,
    _last,
    _number,
    fields,
    flatten,
    load_archetypes,
    merged_attrs,
    one,
    parse_blocks,
    source_map_files,
)
from .treasure import Loot, TreasureModel


@dataclass(frozen=True)
class ApproachThreat:
    """Danger of walking through one map on the way to a farming spot."""

    pack_danger: float
    spawn_danger: float
    max_level: int
    flags: tuple[str, ...]


# Server map_tiled_coords order (server/src/server/map.c); 8 and 9 are up/down.
TILE_DIRECTIONS = ((0, -1), (1, 0), (0, 1), (-1, 0), (1, -1), (1, 1), (-1, 1), (-1, -1))
TILE_INDEX = {direction: index for index, direction in enumerate(TILE_DIRECTIONS)}
TILED_UP, TILED_DOWN = 8, 9
# An AI action with an enemy in sight fires a readied bow one time in this
# many, after its one in ``Dex`` roll (types/monster.c process_func()).
BOW_ACTIONS = 4
# Spells that fire copies of another one, whose damage each copy does
# (spell_util.c cast_spell(), fire_swarm()). Only one copy flies straight at
# the target, so one is counted.
SWARM_SPELLS = {"bullet swarm": "magic bullet", "bullet storm": "magic bullet",
                "meteor swarm": "meteor", "frost nova": "asteroid"}
# Displayed speed assumed for the encounter model without --character-speed.
DEFAULT_CHARACTER_SPEED = 1.0


def read_signal_table(server_root: Path) -> tuple[int, ...]:
    """monster_signal_chance[] from ``server/living.c``, or () when absent."""
    path = server_root / "server" / "living.c"
    if not path.is_file():
        return ()
    match = re.search(r"monster_signal_chance\[[^\]]*\]\s*=\s*\{(.*?)\};",
                      path.read_text(errors="replace"), re.S)
    if not match:
        return ()
    body = re.sub(r"//[^\n]*|/\*.*?\*/", "", match.group(1), flags=re.S)
    return tuple(int(item) for item in re.findall(r"-?\d+", body))


def read_spell_table(server_root: Path) -> tuple[tuple[str, str], ...]:
    """(name, cast archetype) per spell index from ``include/spellist.h``."""
    path = server_root / "include" / "spellist.h"
    if not path.is_file():
        return ()
    source = path.read_text(errors="replace")
    start = source.find("spells[NROFREALSPELLS]")
    if start < 0:
        return ()
    end = source.find("};", start)
    body = source[source.find("{", start) + 1:end]
    table: list[tuple[str, str]] = []
    depth = 0
    entry = ""
    for character in body:
        if character == "{":
            depth += 1
            entry = ""
            continue
        if character == "}":
            depth -= 1
            tokens = re.findall(r'"[^"]*"|\bNULL\b', entry)
            if len(tokens) >= 4:
                # id, name, ..., sound, cast archetype, extra.
                arch = tokens[-2].strip('"')
                table.append((tokens[1].strip('"'), "" if arch == "NULL" else arch))
            continue
        if depth:
            entry += character
    return tuple(table)


class FarmingAnalyzer:
    def __init__(self, root: Path = ROOT, server_root: Path = SERVER_ROOT):
        self.root = root
        self.map_root = root / "maps"
        self.arch_root = root / "arch"
        self.server_root = server_root
        self.archetypes = load_archetypes(self.arch_root, self.root)
        self._load_artifacts()
        self.experience = ExperienceModel.load(self.server_root)
        self.treasure = TreasureModel.load(self.archetypes, root)
        self.locations = LocationIndex(root)
        self.tick_seconds = self._constant("MAX_TIME", 125000) / 1_000_000.0
        self.default_reset = self._constant("MAP_DEFAULTRESET", 7200)
        self._world_graph = None
        self._map_index_cache: tuple[dict[str, frozenset[str]], frozenset[str]] | None = None
        self._tile_cache: dict[str, dict[int, str]] = {}
        self._component_cache: dict[str, dict[tuple[int, int], int]] = {}
        self._edge_cache: dict[str, tuple[tuple[int, str, int, bool], ...]] = {}
        self._predecessor_cache: dict[tuple[str, int], tuple[tuple[str, int], ...]] = {}
        self._surface_groups: dict[tuple[str, int], tuple[str, int]] = {}
        self._town_groups: frozenset[tuple[str, int]] | None = None
        self._threat_options: AnalysisOptions | None = None
        self._threat_cache: dict[tuple[str, int | None], ApproachThreat] = {}
        self._spawn_cache: dict[str, list[SpawnProfile]] = {}
        self._npc_factions = self._load_npc_factions()
        self._signal_chances: tuple[int, ...] | None = None
        # Missing server sources that degrade the encounter model.
        self.source_warnings: set[str] = set()
        self._spell_table: tuple[tuple[str, str], ...] | None = None
        self._encounter_options: AnalysisOptions | None = None
        # Option-independent walkable tiles, seam crossings and terrain.
        self._terrain_cache: dict[str, tuple[
            set[tuple[int, int]], dict[int, set[tuple[int, int]]],
            enc.TerrainStructure]] = {}
        self._encounter_spawn_cache: dict[
            tuple[str, bool], tuple[list[SpawnProfile], list[CompetitorProfile]]] = {}
        self.rejections: list[tuple[str, str]] = []
        self._spell_entries: dict[str, SpellEntry] | None = None
        # include/player.h regeneration constants (server defaults if absent).
        self.regen_constants, complete = read_regen_constants(self.server_root)
        if not complete:
            self.source_warnings.add(
                "include/player.h PLAYER_REGEN_* constants not found: server "
                "defaults are used for regeneration and Meditation")

    def spell_entries(self) -> dict[str, SpellEntry]:
        """The server's spell table by case-folded name (spells.py)."""
        if self._spell_entries is None:
            self._spell_entries = read_spell_entries(self.server_root)
        return self._spell_entries

    def resolve_spell(self, name: str, cast_distance: int | None = None) -> SpellModel:
        """The hits one cast of ``name`` lands at ``cast_distance``.

        A spell whose archetype is a ``CONE`` (type 88) hits each ring
        several times (spells.cone_hits); any other spell hits once. Raises
        ValueError for an unknown spell, a missing table or a distance
        outside the cone.
        """
        entries = self.spell_entries()
        if not entries:
            raise ValueError("include/spellist.h spells[] not found")
        entry = entries.get(name.strip().casefold())
        if entry is None:
            raise ValueError(f"unknown spell: {name}")
        arch = self.archetypes.get(entry.archetype)
        if arch is None:
            self.source_warnings.add(
                f"{entry.name}: " + (f"cast archetype {entry.archetype} not found in content"
                                     if entry.archetype else "no cast archetype") +
                "; modelled as one hit per cast")
        attrs = (arch or {}).get("attrs", {})
        cone = _integer(attrs.get("type")) == CONE_TYPE
        if cone and attrs.get("race"):
            # attack_hit_map() lets a cone with a race hurt only that race.
            raise ValueError(
                f"{entry.name} hurts only {attrs['race']} monsters, which the "
                "spell model does not handle")
        burst = self.archetypes.get(attrs.get("other_arch", "") or "", {}).get("attrs", {})
        if not cone and _integer(burst.get("type")) == CONE_TYPE:
            # Meteor, asteroid and their swarms explode into a 360-degree
            # burst of that cone (spell_util.c, projectile.c).
            self.source_warnings.add(
                f"{entry.name}: its {attrs['other_arch']} burst is not modelled; "
                "modelled as one hit per cast")
        attacks: dict[str, int] = {}
        for name in SERVER_ATTACK_TYPES:
            # Weapon magic is modelled as magic, as for the CLI's attack types.
            key = "magic" if name == "weaponmagic" else name
            attacks[key] = max(attacks.get(key, 0), _integer(attrs.get(f"attack_{name}")))
        best = max(attacks, key=lambda name: attacks[name])
        skill = read_skill_time(self.server_root)
        if skill is None:
            skill = 1
            self.source_warnings.add(
                "include/skillist.h wizardry spells time not found: 1 tick assumed")
        return replace(spell_model(entry, cone, cast_distance),
                       attack=best if attacks[best] > 0 and best in ATTACK_TYPES else "",
                       cast_ticks=skill + max(0, entry.time))

    def _load_npc_factions(self) -> set[str]:
        """Resolve authored faction ancestry rooted at the global NPC faction."""
        parents: dict[str, set[str]] = defaultdict(set)
        for path in self.map_root.rglob("*.factions"):
            stack: list[str] = []
            for raw in path.read_text(errors="replace").splitlines():
                line = raw.split("#", 1)[0].strip()
                if line.startswith("faction "):
                    faction = line.split(None, 1)[1]
                    if stack:
                        parents[faction].add(stack[-1])
                    stack.append(faction)
                elif line.startswith("parent ") and stack:
                    parents[stack[-1]].add(line.split(None, 1)[1])
                elif line == "end" and stack:
                    stack.pop()
        npc_factions = {"npcs"}
        changed = True
        while changed:
            changed = False
            for faction, direct_parents in parents.items():
                if faction not in npc_factions and direct_parents & npc_factions:
                    npc_factions.add(faction)
                    changed = True
        return npc_factions

    def _load_artifacts(self) -> None:
        for path in sorted(set(self.arch_root.rglob("*.art")) |
                           set(self.map_root.rglob("*.art"))):
            lines = path.read_text(errors="replace").splitlines()
            index = 0
            while index < len(lines):
                if not lines[index].startswith("artifact "):
                    index += 1
                    continue
                artifact = lines[index].split(" ", 1)[1]
                index += 1
                definition = None
                object_lines = []
                while index < len(lines) and not lines[index].startswith("artifact "):
                    line = lines[index]
                    if line.startswith("def_arch "):
                        definition = line.split(" ", 1)[1]
                    if line == "Object":
                        index += 1
                        while index < len(lines) and lines[index] != "end":
                            object_lines.append(lines[index] + "\n")
                            index += 1
                        break
                    index += 1
                attrs = dict(self.archetypes.get(definition or "", {}).get("attrs", {}))
                parsed = fields(object_lines)
                attrs.update({key: values[-1] for key, values in parsed.items() if values})
                self.archetypes[artifact] = {
                    "path": str(path.relative_to(self.root)),
                    "attrs": attrs,
                    "def_arch": definition,
                }

    def _signal_table(self) -> tuple[int, ...]:
        """Read monster_signal_chance[] from classic server/living.c.

        Entry ``n`` for a monster's Int means a one in ``n`` chance per AI
        action to wake allies; zero means never (types/monster.c 363-366).
        A missing or unreadable table disables ally calls with a warning.
        """
        if self._signal_chances is None:
            self._signal_chances = read_signal_table(self.server_root)
            if not self._signal_chances:
                self.source_warnings.add(
                    "server/living.c monster_signal_chance[] not found: "
                    "ally calls are not modelled")
        return self._signal_chances

    def _spells(self) -> tuple[tuple[str, str], ...]:
        """Read (name, cast archetype) for each spell index from spellist.h.

        Monster ``ability`` objects (type 110) name a spell by its index in
        that table through ``sp``; the cast archetype's ``attack_*`` values
        give the damage types. A missing table leaves casters flagged without
        spells or damage types, with a warning.
        """
        if self._spell_table is None:
            self._spell_table = read_spell_table(self.server_root)
            if not self._spell_table:
                self.source_warnings.add(
                    "include/spellist.h spells[] not found: caster spells and "
                    "damage types are not reported")
        return self._spell_table

    def _constant(self, name: str, default: int) -> int:
        source = (self.server_root / "include" / "config.h").read_text(errors="replace")
        match = re.search(rf"^#define\s+{re.escape(name)}\s+(\d+)", source, re.MULTILINE)
        return int(match.group(1)) if match else default

    @staticmethod
    def _mana_cycle_timing(attacks: float, overhead_seconds: float,
                           options: AnalysisOptions,
                           damage_per_attack: float = 0.0,
                           pull: tuple[float, float] = (0.0, 0.0)) -> tuple[float, float, float]:
        """Simulate attacks, native mana, crystal transfers, health and regeneration.

        The state starts and ends with every pool full, making the returned
        duration sustainable across repeated patrols. Regeneration follows
        the server's eight-tick remainder mechanism
        (``player_do_some_living()`` and ``get_regen_amount()`` in
        ``types/player.c``). Crystal recharging is performed optimally during
        explicit rest only: native mana must be full and each application
        transfers at most half of it. Attacks never spend the last
        ``mana_reserve`` native mana.

        With ``--health-regen`` and ``--max-health``, each paid attack also
        costs ``damage_per_attack`` health (the clear's expected incoming
        damage spread over its attacks), health regenerates on the same ticks
        and Meditation clock as mana, and a rest lasts until health is full
        too. The character rests when the next attack cannot be paid: out of
        mana, or with too little health to survive its expected damage. With
        ``--rest-health`` it also rests before a pull (``pull``: paid attacks
        per pull and the spot's expected pull need) that would leave less
        health than that share of the bar or than the pull need, whichever
        is more; a full bar always starts a pull. Heal spells are a safety
        reserve for the encounter model and are not cast here.
        """
        attacks = max(0.0, attacks)
        unit_seconds = options.seconds_per_attack
        active_seconds = attacks * unit_seconds + overhead_seconds
        mana = options.simulate_mana
        health = (options.simulate_health and unit_seconds > 0.0 and
                  0.0 < damage_per_attack)
        if (not mana and not health) or attacks <= 0.0:
            return active_seconds, 0.0, attacks
        if mana and (options.mana_cost + options.mana_reserve > options.max_mana or
                     (options.mana_crystal > 0.0 and options.max_mana < 2.0)):
            return active_seconds, math.inf, 0.0
        if health and (not math.isfinite(damage_per_attack) or
                       damage_per_attack >= options.max_health):
            # One attack's expected exposure empties the health bar.
            return active_seconds, math.inf, 0.0

        tick = options.server_tick_seconds
        ticks_second = max(1, round(1.0 / tick))

        def base_speed(displayed: float, rate: float) -> float:
            # Invert get_regen_value(speed, rate) = MAX_TICKS * 10 *
            # (max(speed, 20) + 10) / rate for the displayed base value. This
            # lets the Meditation multiplier pass through the same conversion.
            value = max(1, round(displayed * 10.0))
            return max(20.0, rate / (ticks_second * 10.0) * value - 10.0)

        sp_scale = options.regen_sp_rate / (ticks_second * 10.0)
        hp_scale = options.regen_hp_rate / (ticks_second * 10.0)
        sp_speed = base_speed(options.mana_regen, options.regen_sp_rate) if mana else 0.0
        hp_speed = base_speed(options.health_regen, options.regen_hp_rate) if health else 0.0
        max_mana = options.max_mana if mana else 0.0
        max_crystal = options.mana_crystal if mana else 0.0
        max_health = options.max_health if health else 0.0
        native = max_mana
        crystal = max_crystal
        hp = max_health
        remainder = 0
        hp_remainder = 0
        tick_phase = 0
        tick_credit = 0.0
        since_combat = 0.0
        rest_seconds = 0.0
        attacks_done = 0.0
        first_burst = attacks
        refills = 0
        overhead_attack = overhead_seconds / attacks

        def recharge_crystal() -> None:
            nonlocal native, crystal
            if native + 1e-9 < max_mana or crystal >= max_crystal:
                return
            transfer = min(max_crystal - crystal, math.floor(native / 2.0))
            native -= transfer
            crystal += transfer

        def regenerated(pool_remainder: int) -> tuple[int, int]:
            add = 0
            if pool_remainder >= ticks_second * 10:
                add = int(pool_remainder / (ticks_second * 10))
            elif pool_remainder >= 10:
                add = int(pool_remainder / 10)
            return add, pool_remainder - add * 10

        def advance(duration: float, *, resting: bool) -> None:
            nonlocal native, crystal, hp, remainder, hp_remainder, tick_phase
            nonlocal tick_credit, since_combat, rest_seconds
            if resting and mana:
                recharge_crystal()
            tick_credit += duration
            steps = max(0, math.floor(tick_credit / tick + 1e-9))
            tick_credit -= steps * tick
            for _step in range(steps):
                since_combat += tick
                tick_phase = (tick_phase + 1) % ticks_second
                effective_out = max(0.0, since_combat - options.meditation_delay)
                modifier = (min(options.regen_modifier_max,
                                1.0 + effective_out / options.regen_modifier)
                            if options.meditation else 1.0)
                if mana:
                    if tick_phase == 0:
                        remainder += int((sp_speed * modifier + 10.0) / sp_scale)
                    add, remainder = regenerated(remainder)
                    if add:
                        native = min(max_mana, native + add)
                if health:
                    hp, hp_remainder = FarmingAnalyzer._health_tick(
                        hp, max_health, hp_remainder,
                        int((hp_speed * modifier + 10.0) / hp_scale) if tick_phase == 0 else 0,
                        ticks_second)
                if resting:
                    if mana:
                        recharge_crystal()
                    rest_seconds += tick

        def rested() -> bool:
            return not (native + 1e-9 < max_mana or crystal + 1e-9 < max_crystal or
                        hp + 1e-9 < max_health)

        pull_attacks, pull_need = pull
        pull_damage = damage_per_attack * pull_attacks if health else 0.0
        floor = 0.0
        if health and options.rest_health > 0.0 and pull_attacks > 0.0:
            floor = max(options.rest_health * max_health,
                        pull_need if math.isfinite(pull_need) else max_health)
            floor = min(floor, max(0.0, max_health - pull_damage))
        next_pull = 0.0
        # Pulls are counted for --rest-health's floor and --rest-each-pull.
        track_pulls = pull_attacks > 0.0 and (floor > 0.0 or options.rest_each_pull)

        remaining = attacks
        while remaining > 1e-9:
            unit = min(1.0, remaining)
            cost = options.mana_cost * unit if mana else 0.0
            damage = damage_per_attack * unit if health else 0.0
            starts_pull = track_pulls and attacks_done + 1e-9 >= next_pull
            if mana and native + 1e-9 < cost + options.mana_reserve and crystal > 0.0:
                transfer = min(max_mana - native, crystal)
                native += transfer
                crystal -= transfer
            if ((mana and native + 1e-9 < cost + options.mana_reserve) or
                    (health and hp - damage <= 0.0) or
                    (starts_pull and floor > 0.0 and hp - pull_damage + 1e-9 < floor) or
                    (starts_pull and options.rest_each_pull and not rested())):
                if refills == 0:
                    first_burst = attacks_done
                refills += 1
                while not rested():
                    advance(tick, resting=True)
                continue
            if starts_pull:
                # Keep the fractional schedule: pulls start every
                # pull_attacks attacks, checked at the first attack at or
                # after each start, so the pull count matches the
                # patrol's (kills / targets) instead of rounding up, at
                # most one per attack (pulls under one attack rest once).
                next_pull = (math.floor((attacks_done + 1e-9) / pull_attacks) + 1) * pull_attacks
            native -= cost
            hp -= damage
            attacks_done += unit
            remaining -= unit
            since_combat = 0.0
            advance((unit_seconds + overhead_attack) * unit, resting=False)

        # Restore the exact starting state before the next patrol cycle.
        if not rested():
            if refills == 0:
                first_burst = attacks_done
            while not rested():
                advance(tick, resting=True)
        return active_seconds, rest_seconds, first_burst

    def _note_rest_cap(self, path: str, options: AnalysisOptions,
                       damage_per_attack: float, pull_attacks: float) -> None:
        """Note a spot where one pull costs more health than --rest-health
        leaves above its share, so the cycle's floor is capped
        (_mana_cycle_timing) and the share cannot be honoured."""
        if (options.rest_health > 0.0 and options.simulate_health and
                math.isfinite(damage_per_attack) and
                options.max_health - damage_per_attack * pull_attacks <
                options.rest_health * options.max_health):
            getattr(self, "_rest_capped", set()).add(path)

    @staticmethod
    def _health_tick(hp: float, max_health: float, remainder: int, value: int,
                     ticks_second: int) -> tuple[float, int]:
        """One server tick of health regeneration (``player_do_some_living``):
        below the maximum the tick's regen ``value`` (non-zero once a
        second) joins the remainder, which pays whole points out
        (``get_regen_amount``); at full health the remainder is dropped."""
        if hp + 1e-9 >= max_health:
            return hp, 0
        remainder += value
        add = 0
        if remainder >= ticks_second * 10:
            add = int(remainder / (ticks_second * 10))
        elif remainder >= 10:
            add = int(remainder / 10)
        return min(max_health, hp + add), remainder - add * 10

    @staticmethod
    def _cycles(options: AnalysisOptions, damage_per_attack: float) -> bool:
        """Whether laps run through the mana and health rest cycle."""
        return options.simulate_mana or (
            options.simulate_health and options.seconds_per_attack > 0.0 and
            0.0 < damage_per_attack and math.isfinite(damage_per_attack))

    @staticmethod
    def _patrol_estimate(count: float, respawn_seconds: float,
                         single_target_combat_seconds: float,
                         fixed_overhead: float, options: AnalysisOptions,
                         initial_seconds: float,
                         effective_targets: float | None = None,
                         spawn_events: tuple[tuple[float, float], ...] = (),
                         damage_per_attack: float = 0.0,
                         pull: tuple[float, float] = (0.0, 0.0)) -> tuple[float, float]:
        """Solve the steady-state revisit interval for a farming patrol.

        A spawned monster remains available until the next visit. Mirror the
        discrete source-authored attempt cadence and grace probability for
        every spawn, including fractional phase averaged across independently
        scheduled points. The
        expected population changes the following lap's duration and mana
        and health rests, so solve those quantities together.
        ``damage_per_attack`` is the health one paid attack costs
        (_mana_cycle_timing).
        """
        if count <= 0.0 or not math.isfinite(respawn_seconds):
            return 0.0, max(initial_seconds, 0.001)
        if not math.isfinite(initial_seconds):
            return 0.0, math.inf

        seconds = max(initial_seconds, fixed_overhead, 0.001)
        combat_per_kill = single_target_combat_seconds / max(count, 0.001)
        effective_targets = (min(float(options.targets_per_attack), count)
                             if effective_targets is None else effective_targets)
        route_encounters = math.ceil(count / effective_targets)
        route_overhead = (fixed_overhead +
                          route_encounters * options.seconds_per_kill)

        def availability_after(duration: float) -> float:
            if not spawn_events:
                # Compatibility for synthetic callers which provide only a
                # mean renewal time: use a memoryless continuous estimate.
                return 1.0 - math.exp(-duration / respawn_seconds)
            ready = 0.0
            for attempt_seconds, probability in spawn_events:
                if not math.isfinite(attempt_seconds) or probability <= 0.0:
                    continue
                attempts = duration / attempt_seconds
                whole = math.floor(attempts)
                phase = attempts - whole
                failure = ((1.0 - phase) * math.pow(1.0 - probability, whole) +
                           phase * math.pow(1.0 - probability, whole + 1.0))
                ready += 1.0 - failure
            return ready / count

        for _iteration in range(100):
            availability = availability_after(seconds)
            expected_kills = count * availability
            combat = expected_kills * combat_per_kill / effective_targets
            # Luring and kiting is walked only for the packs actually there.
            walk = expected_kills / effective_targets * options.pull_walk_seconds
            # Every spawn location still needs to be reached and inspected
            # when empty. Keep the full route overhead while scaling only
            # combat and mana consumption by the population actually ready.
            if FarmingAnalyzer._cycles(options, damage_per_attack):
                attacks = combat / options.seconds_per_attack
                active, rest, _burst = FarmingAnalyzer._mana_cycle_timing(
                    attacks, route_overhead + walk, options, damage_per_attack, pull)
            else:
                active = route_overhead + combat + walk
                rest = 0.0
            updated = active + rest
            if not math.isfinite(updated):
                return 0.0, math.inf
            if abs(updated - seconds) < 0.001:
                seconds = updated
                break
            # Damping keeps steep Meditation/capacity transitions stable.
            seconds = (seconds + updated) / 2.0

        availability = availability_after(seconds)
        return count * availability, max(seconds, 0.001)

    def _world(self):
        if self._world_graph is None:
            graph = TerrainIndex()
            for path in source_map_files(self.map_root):
                parsed = parse_blocks(path)
                header = parsed["header"]
                if header is None:
                    continue
                node = TerrainMap(
                    _integer(one(header["attrs"], "width")),
                    _integer(one(header["attrs"], "height")),
                )
                key = "/" + path.relative_to(self.map_root).as_posix()
                graph.nodes[key] = node
                node.enter = (_integer(one(header["attrs"], "enter_x", 0)),
                              _integer(one(header["attrs"], "enter_y", 0)))
                for name, values in header["attrs"].items():
                    match = re.fullmatch(r"tile_path_(\d+)", name)
                    if match and values and 1 <= int(match.group(1)) <= len(TILE_DIRECTIONS) + 2:
                        target = self._resolve_map_path(key, values[-1])
                        if target is not None:
                            node.tile_paths[int(match.group(1)) - 1] = target
                for obj, parent in flatten(parsed["objects"]):
                    attrs = merged_attrs(obj, self.archetypes)
                    x = _integer(one(
                        obj["attrs"], "x",
                        one(parent["attrs"], "x", 0) if parent else 0,
                    ))
                    y = _integer(one(
                        obj["attrs"], "y",
                        one(parent["attrs"], "y", 0) if parent else 0,
                    ))
                    terrain = _integer(attrs.get("terrain_type"))
                    if terrain:
                        node.terrain[(x, y)] = node.terrain.get((x, y), 0) | terrain
                    obj_type = _integer(attrs.get("type"))
                    # Only exits placed on the map, not carried in an
                    # inventory or spawn template, lead the player elsewhere.
                    if parent is None and obj_type == EXIT_TYPE:
                        slaying = attrs.get("slaying", "")
                        node.exits.append((
                            x, y, self._resolve_map_path(key, slaying),
                            _integer(attrs.get("hp")), _integer(attrs.get("sp")),
                            _integer(attrs.get("last_heal")),
                            _integer(attrs.get("sub_type"))))
                    elif parent is None and obj_type == SAVEBED_TYPE:
                        node.savebeds.append((x, y))
                    # Doors, exits, and teleporters are traversable server-side.
                    if attrs.get("no_pass") == "1" and attrs.get("type") not in (
                            "20", "64", "66"):
                        node.blocked.add((x, y))
            self._world_graph = graph
        return self._world_graph

    @staticmethod
    def _resolve_map_path(source: str, target: str) -> str | None:
        """Resolve an authored exit or tile path the way map paths nest."""
        target = target.strip()
        if not target:
            return None
        if not target.startswith("/"):
            target = posixpath.join(posixpath.dirname(source), target)
        return posixpath.normpath(target)

    @staticmethod
    def _tile_coordinates(basename: str) -> tuple[str, int, int, int] | None:
        """Mirror derive_map_filename_tiles() in classic server/map.c.

        Underscore-separated words longer than three characters are ignored
        (old ``map_0101`` names); up to three numeric words, optionally
        negative, are coordinates. Two or more make the map tiled, and the
        server forms neighbour names by removing that many trailing
        characters and appending the shifted coordinates.
        """
        coordinates: list[int] = []
        length = 0
        for word in basename.split("_"):
            if not word or len(word) > 3:
                continue
            if re.fullmatch(r"-?\d+", word):
                coordinates.append(int(word))
                length += len(word) + 1
                if len(coordinates) >= 3:
                    break
        if len(coordinates) < 2:
            return None
        z = coordinates[2] if len(coordinates) > 2 else 0
        return basename[:max(0, len(basename) - length)], coordinates[0], coordinates[1], z

    def _tiles(self, key: str) -> dict[int, str]:
        """Return a map's tiled neighbours by server direction index.

        Header ``tile_path_N`` entries win; otherwise the neighbour is derived
        from the coordinate name, as derive_map_filename_tiles() does, when
        that map exists.
        """
        cached = self._tile_cache.get(key)
        if cached is not None:
            return cached
        nodes = self._world().nodes
        tiles = dict(nodes[key].tile_paths)
        coordinates = self._tile_coordinates(posixpath.basename(key))
        if coordinates is not None:
            prefix, x, y, z = coordinates
            parent = posixpath.dirname(key)

            def name(cx: int, cy: int, cz: int) -> str:
                return posixpath.join(
                    parent, f"{prefix}_{cx}_{cy}" + (f"_{cz}" if cz else ""))

            for index, (dx, dy) in enumerate(TILE_DIRECTIONS):
                tiles.setdefault(index, name(x + dx, y + dy, z))
            tiles.setdefault(TILED_UP, name(x, y, z + 1))
            tiles.setdefault(TILED_DOWN, name(x, y, z - 1))
        tiles = {index: target for index, target in tiles.items()
                 if target in nodes and target != key}
        self._tile_cache[key] = tiles
        return tiles

    def _components(self, key: str) -> dict[tuple[int, int], int]:
        """Label a map's walkable tiles by 8-neighbour connected component."""
        cached = self._component_cache.get(key)
        if cached is not None:
            return cached
        node = self._world().nodes[key]
        labels: dict[tuple[int, int], int] = {}
        label = -1
        for start_y in range(node.height):
            for start_x in range(node.width):
                if (start_x, start_y) in labels or not node.walkable(start_x, start_y):
                    continue
                label += 1
                labels[(start_x, start_y)] = label
                frontier = [(start_x, start_y)]
                while frontier:
                    x, y = frontier.pop()
                    for dx in (-1, 0, 1):
                        for dy in (-1, 0, 1):
                            tile = (x + dx, y + dy)
                            if tile not in labels and node.walkable(*tile):
                                labels[tile] = label
                                frontier.append(tile)
        self._component_cache[key] = labels
        return labels

    def _land(self, key: str, x: int, y: int) -> tuple[int, ...]:
        """Components a character occupies at (x, y), or next to it when blocked.

        Mirrors object_enter_map(): out-of-map coordinates fall back to the
        map's enter_x/enter_y, and a blocked tile uses the adjacent free spots.
        """
        node = self._world().nodes[key]
        if not (0 <= x < node.width and 0 <= y < node.height):
            x, y = node.enter
        labels = self._components(key)
        if (x, y) in labels:
            return (labels[(x, y)],)
        return tuple(sorted({
            labels[(x + dx, y + dy)] for dx in (-1, 0, 1) for dy in (-1, 0, 1)
            if (x + dx, y + dy) in labels}))

    def _exit_destination(self, key: str,
                          exit_object: tuple[int, int, str | None, int, int, int, int]
                          ) -> tuple[str, int, int] | None:
        """Resolve a placed exit like exit.c insert_map_func() and object_enter_map().

        Paired exits (no path, a non-zero ``sub_type``) have several possible
        destinations and are handled by _paired_exits().
        """
        nodes = self._world().nodes
        x, y, destination, hp, sp, last_heal, _sub_type = exit_object
        if destination is None:
            tiles = self._tiles(key)
            if 0 < last_heal <= len(TILE_DIRECTIONS) + 2 and last_heal - 1 in tiles:
                destination, hp, sp = tiles[last_heal - 1], x, y
            elif hp != -1 and sp != -1:
                destination = key
            else:
                return None
        if destination not in nodes:
            return None
        return destination, hp, sp

    def _paired_exits(self, key: str,
                      exit_object: tuple[int, int, str | None, int, int, int, int]
                      ) -> tuple[tuple[str, int, int], ...]:
        """Return the exits an auto-linked exit can teleport to.

        Mirrors exit_find() in classic types/exit.c: an exit without a path
        and with a non-zero ``sub_type`` picks a random exit of the same
        ``sub_type`` within five tiles, across tiled neighbours via
        get_map_from_coord(), and the character lands on that exit's tile.
        """
        x, y, destination, hp, sp, last_heal, sub_type = exit_object
        if destination is not None or not sub_type or (
                self._exit_destination(key, exit_object) is not None):
            return ()
        nodes = self._world().nodes
        node = nodes[key]
        tiles = self._tiles(key)
        found = []
        for dx in range(-5, 6):
            for dy in range(-5, 6):
                if not dx and not dy:
                    continue
                tx_, ty_ = x + dx, y + dy
                tx = (tx_ >= node.width) - (tx_ < 0)
                ty = (ty_ >= node.height) - (ty_ < 0)
                target_key = key
                if tx or ty:
                    target_key = tiles.get(TILE_INDEX[(tx, ty)])
                    if target_key is None:
                        continue
                    target = nodes[target_key]
                    tx_ = tx_ - node.width if tx > 0 else target.width + tx_ if tx < 0 else tx_
                    ty_ = ty_ - node.height if ty > 0 else target.height + ty_ if ty < 0 else ty_
                for other in nodes[target_key].exits:
                    if other[0] == tx_ and other[1] == ty_ and other[6] == sub_type:
                        found.append((target_key, tx_, ty_))
        return tuple(found)

    def _out_edges(self, key: str) -> tuple[tuple[int, str, int, bool], ...]:
        """Return (component, target map, target component, is_seam) moves.

        Exits are taken from their own tile, or an adjacent walkable tile when
        the exit tile is blocked, and land at their hp/sp destination (the
        target's enter_x/enter_y when out of range). Seams join edge tiles to
        the walkable tile across the edge or corner, 8-neighbour style.
        """
        cached = self._edge_cache.get(key)
        if cached is not None:
            return cached
        nodes = self._world().nodes
        node = nodes[key]
        labels = self._components(key)
        edges: set[tuple[int, str, int, bool]] = set()
        for exit_object in node.exits:
            resolved = self._exit_destination(key, exit_object)
            destinations = ((resolved,) if resolved is not None else
                            self._paired_exits(key, exit_object))
            for destination, hp, sp in destinations:
                for source in self._land(key, exit_object[0], exit_object[1]):
                    for arrival in self._land(destination, hp, sp):
                        if (destination, arrival) != (key, source):
                            edges.add((source, destination, arrival, False))
        tiles = self._tiles(key)
        for (x, y), label in labels.items():
            if 0 < x < node.width - 1 and 0 < y < node.height - 1:
                continue
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nx, ny = x + dx, y + dy
                    tx = (nx >= node.width) - (nx < 0)
                    ty = (ny >= node.height) - (ny < 0)
                    if not tx and not ty:
                        continue
                    other = tiles.get(TILE_INDEX[(tx, ty)])
                    if other is None:
                        continue
                    target = nodes[other]
                    mx = nx - node.width if tx > 0 else target.width + nx if tx < 0 else nx
                    my = ny - node.height if ty > 0 else target.height + ny if ty < 0 else ny
                    arrival = self._components(other).get((mx, my))
                    if arrival is not None:
                        edges.add((label, other, arrival, True))
        result = tuple(sorted(edges))
        self._edge_cache[key] = result
        return result

    def _map_index(self) -> tuple[dict[str, frozenset[str]], frozenset[str]]:
        """Return the maps that can lead into each map, and surface tiles."""
        if self._map_index_cache is None:
            nodes = self._world().nodes
            incoming: dict[str, set[str]] = defaultdict(set)
            surface = set()
            for key, node in nodes.items():
                for exit_object in node.exits:
                    resolved = self._exit_destination(key, exit_object)
                    if resolved is not None:
                        incoming[resolved[0]].add(key)
                    for target, _x, _y in self._paired_exits(key, exit_object):
                        incoming[target].add(key)
                for index, target in self._tiles(key).items():
                    if index < len(TILE_DIRECTIONS):
                        incoming[target].add(key)
                world = LocationIndex.world_coordinates(posixpath.basename(key))
                if world is not None and world[0] == "world" and world[3] == 0:
                    surface.add(key)
            self._map_index_cache = (
                {key: frozenset(values) for key, values in incoming.items()},
                frozenset(surface))
        return self._map_index_cache

    def _predecessors(self, node: tuple[str, int]) -> tuple[tuple[str, int], ...]:
        """Return the (map, component) nodes with a move into ``node``."""
        cached = self._predecessor_cache.get(node)
        if cached is not None:
            return cached
        incoming, _surface = self._map_index()
        key, label = node
        result = tuple(sorted({
            (source, source_label)
            for source in incoming.get(key, ())
            for source_label, target, target_label, _seam in self._out_edges(source)
            if target == key and target_label == label and (source, source_label) != node
        }))
        self._predecessor_cache[node] = result
        return result

    def _savebed_nodes(self) -> frozenset[tuple[str, int]]:
        return frozenset(
            (key, label)
            for key, node in self._world().nodes.items()
            for x, y in node.savebeds
            for label in self._land(key, x, y))

    def _surface_origin(self, node: tuple[str, int]) -> bool:
        """Whether a surface component can be walked to from a town.

        A town is a surface component that holds a savebed or is joined by an
        exit to or from a map that holds one, for example an inn door. Surface
        components are grouped once, with union-find over seams between
        surface tiles taken in either direction, so islets, ship-only islands,
        and surface pockets entered only from below do not count.
        """
        if self._town_groups is None:
            incoming, surface = self._map_index()
            savebed_maps = {key for key, value in self._world().nodes.items()
                            if value.savebeds}
            towns = set(self._savebed_nodes())
            for key in savebed_maps:
                for _label, target, target_label, _seam in self._out_edges(key):
                    towns.add((target, target_label))
                for source in incoming.get(key, ()):
                    for label, target, _target_label, _seam in self._out_edges(source):
                        if target == key:
                            towns.add((source, label))
            parent: dict[tuple[str, int], tuple[str, int]] = {}

            def find(item: tuple[str, int]) -> tuple[str, int]:
                parent.setdefault(item, item)
                while parent[item] != item:
                    parent[item] = parent[parent[item]]
                    item = parent[item]
                return item

            for key in sorted(surface):
                for label in set(self._components(key).values()):
                    find((key, label))
                for label, target, target_label, seam in self._out_edges(key):
                    if seam and target in surface:
                        left, right = find((key, label)), find((target, target_label))
                        if left != right:
                            parent[max(left, right)] = min(left, right)
            self._surface_groups = {item: find(item) for item in parent}
            self._town_groups = frozenset(
                self._surface_groups[item] for item in towns
                if item in self._surface_groups)
        group = self._surface_groups.get(node)
        return group is not None and group in self._town_groups

    def resolve_map_key(self, path: str) -> str | None:
        """Resolve a user-supplied map path to an authored map, or None.

        Accepts map-root paths (``/region/map``), content-relative paths
        (``maps/region/map``), and either form with a leading slash.
        """
        text = path.strip().lstrip("/")
        if not text:
            return None
        nodes = self._world().nodes
        for candidate in (text, text.removeprefix("maps/")):
            key = posixpath.normpath("/" + candidate)
            if key in nodes:
                return key
        return None

    @staticmethod
    def _sequential_exposure(fighters: list[tuple[float, float, float, float]]) -> float:
        """Expected damage while killing an engaged pack one at a time.

        Each fighter is (probability it is an aggressive monster, incoming DPS,
        kill seconds, expected secondary-risk bonus), DPS and kill time being
        conditional on that monster being present. Every living monster keeps
        attacking until it dies, so its DPS is charged until its own kill;
        killing in ascending kill-seconds/DPS order (Smith's rule) minimizes
        that total. Presence is independent, so each monster pays
        ``p * dps * (own kill + expected earlier kills)``.
        """
        total = 0.0
        elapsed = 0.0
        damaging = sorted(
            (item for item in fighters if item[1] > 0.0),
            key=lambda item: item[2] / item[1])
        for probability, dps, kill_seconds, bonus in damaging:
            total += probability * dps * (elapsed + kill_seconds) + bonus
            elapsed += probability * kill_seconds
        total += sum(item[3] for item in fighters if item[1] <= 0.0)
        return total

    def _approach_threat(self, key: str, options: AnalysisOptions,
                         component: int | None = None) -> ApproachThreat:
        """Measure the worst aggressive encounter met while crossing one map.

        With ``component``, a spawn is charged when it stands in (or, when
        blocked, next to) that walkable component, or when its own detection
        radius reaches a tile of the component by Chebyshev distance. Casters,
        archers, flyers and swimmers can engage across rock, tree or water
        lines that only block walking; components far apart stay distinct.

        Every hostile spawn point and directly placed monster is included,
        whatever --include-static says, because a traveller meets them when
        the map is loaded. Monster damage, hit chance and kill time reuse the
        spot model, including the character's AC and protections; passive
        monsters are not engaged. Spawns whose own detection radius reaches
        one pull point fight together, charged by sequential exposure.
        """
        if self._threat_options != options:
            self._threat_options = options
            self._threat_cache = {}
            self._spawn_cache = {}
        cached = self._threat_cache.get((key, component))
        if cached is not None:
            return cached
        threat = ApproachThreat(0.0, 0.0, 0, ())
        spawns = self._spawn_cache.get(key)
        if spawns is None:
            path = self.map_root / key.lstrip("/")
            parsed = parse_blocks(path) if path.is_file() else {"header": None}
            spawns = [] if parsed.get("header") is None else self._collect_spawns(
                parsed, options, include_static=True)[0]
            self._spawn_cache[key] = spawns
        if component is not None and key in self._world().nodes:
            tiles = [tile for tile, label in self._components(key).items()
                     if label == component]

            def reaches(spawn: SpawnProfile) -> bool:
                if component in self._land(key, spawn.x, spawn.y):
                    return True
                radius = spawn.weighted("aggro_radius")
                return any(max(abs(spawn.x - x), abs(spawn.y - y)) <= radius
                           for x, y in tiles)

            spawns = [spawn for spawn in spawns if reaches(spawn)]
        if spawns:
            fighters: list[tuple[float, float, float, float]] = []
            weights: list[float] = []
            for spawn in spawns:
                active = [(probability, profile)
                          for probability, profile in spawn.candidates
                          if "passive" not in profile.flags]
                weights.append(sum(probability * profile.danger
                                   for probability, profile in active))
                present = sum(probability for probability, _profile in active)
                if present <= 0.0:
                    fighters.append((0.0, 0.0, 0.0, 0.0))
                    continue
                dps = sum(probability * profile.damage_second
                          for probability, profile in active) / present
                kill = sum(probability * profile.kill_seconds
                           for probability, profile in active) / present
                # An unkillable monster with a damaging attack never stops.
                bonus = sum(
                    probability * (profile.danger - profile.damage_taken)
                    for probability, profile in active
                    if math.isfinite(profile.damage_taken))
                if not math.isfinite(kill) and dps > 0.0:
                    bonus = math.inf
                fighters.append((present, dps, kill if math.isfinite(kill) else 0.0, bonus))
            best_pack: list[int] = []
            pack_danger = 0.0
            for target in spawns:
                pack = [
                    index for index, spawn in enumerate(spawns)
                    if weights[index] > 0.0 and
                    max(abs(target.x - spawn.x), abs(target.y - spawn.y)) <=
                    spawn.weighted("aggro_radius")
                ]
                danger = self._sequential_exposure([fighters[i] for i in pack])
                if danger > pack_danger or not best_pack and pack:
                    pack_danger = danger
                    best_pack = pack
            flag_counts: Counter[str] = Counter()
            for index in best_pack:
                for probability, profile in spawns[index].candidates:
                    if "passive" in profile.flags:
                        continue
                    for flag in profile.flags:
                        flag_counts[flag] += probability
            levels = [
                profile.level for index, spawn in enumerate(spawns)
                if weights[index] > 0.0
                for _probability, profile in spawn.candidates
                if "passive" not in profile.flags
            ]
            threat = ApproachThreat(
                pack_danger, max(weights, default=0.0), max(levels, default=0),
                tuple(f"{flag}×{amount:g}" for flag, amount in sorted(
                    flag_counts.items(), key=lambda item: (-item[1], item[0]))))
        self._threat_cache[(key, component)] = threat
        return threat

    def _apply_approach(self, result: MapResult, options: AnalysisOptions) -> None:
        """Find the least dangerous authored approach from an origin.

        The search runs over (map, walkable component) nodes, so an exit only
        counts from tiles the character can actually stand next to. It walks
        backwards from the components holding the spot's spawns and minimizes
        the most dangerous map crossed, then the number of nodes, then the
        node names for determinism. Savebed and --approach-origin origins are
        where the character starts and are free; a town-connected surface
        component is charged its map's danger because the character must
        cross it to use its entrance.
        """
        if not options.model_approach:
            return
        nodes = self._world().nodes
        explicit = {
            (key, label)
            for key in map(self.resolve_map_key, options.approach_origins)
            if key is not None
            for label in set(self._components(key).values())
        }
        free = explicit if options.approach_origins_only else (
            self._savebed_nodes() | explicit)

        def is_origin(node: tuple[str, int]) -> bool:
            return node in free or (
                not options.approach_origins_only and self._surface_origin(node))

        map_prefix = self.map_root.relative_to(self.root).as_posix()

        def key_of(path: str) -> str:
            return "/" + path.removeprefix(map_prefix + "/")

        member_maps = {key_of(path) for path in result.map_paths} & set(nodes)
        targets = {
            (key_of(path), label)
            for path, x, y in result.spawn_points
            if key_of(path) in nodes
            for label in self._land(key_of(path), x, y)
        } or {
            (key, label) for key in member_maps
            for label in set(self._components(key).values())
        }
        if any(is_origin(node) for node in targets):
            result.approach_status = "origin"
            return
        use_packs = options.max_health > 0.0

        def metric(node: tuple[str, int]) -> float:
            threat = self._approach_threat(node[0], options, node[1])
            return threat.pack_danger if use_packs else threat.spawn_danger

        heap: list[tuple[float, int, tuple[tuple[str, int], ...], tuple[str, int]]] = [
            (0.0, 0, (), node) for node in sorted(targets)]
        # A node popped again with fewer hops may still reach an origin within
        # the limit, so prune by hops rather than settling nodes once.
        best_hops: dict[tuple[str, int], int] = {}
        found = None
        while heap:
            bottleneck, hops, path, node = heapq.heappop(heap)
            if is_origin(node):
                found = bottleneck, path, node
                break
            if hops >= best_hops.get(node, math.inf):
                continue
            best_hops[node] = hops
            for previous in self._predecessors(node):
                if previous in targets or previous in path:
                    continue
                if is_origin(previous):
                    cost = 0.0 if previous in free else metric(previous)
                    heapq.heappush(heap, (max(bottleneck, cost), hops, path, previous))
                elif hops < options.max_approach_maps:
                    # Other parts of the spot's own maps are the spot's danger.
                    cost = 0.0 if previous[0] in member_maps else metric(previous)
                    heapq.heappush(heap, (
                        max(bottleneck, cost), hops + 1, path + (previous,), previous))
        if found is None:
            result.approach_status = "unreachable"
            result.approach_unknown = True
            return
        bottleneck, path, origin = found
        ordered: list[str] = []
        for key, _label in reversed(path):
            if key not in member_maps and (not ordered or ordered[-1] != key):
                ordered.append(key)
        charged = ([origin] if origin not in free else []) + [
            node for node in dict.fromkeys(reversed(path)) if node[0] not in member_maps]
        result.approach_status = "path"
        result.approach_origin = map_prefix + origin[0]
        result.approach_maps = tuple(map_prefix + key for key in ordered)
        result.approach_danger = bottleneck
        survival_level = max(options.player_level, options.character_level)
        allowed = survival_level + options.max_level_gap
        flags: Counter[str] = Counter()
        worst = None
        level_flags: dict[str, None] = {}
        for node in charged:
            threat = self._approach_threat(node[0], options, node[1])
            if worst is None or metric(node) > metric(worst):
                worst = node
            for rendered in threat.flags:
                label, _separator, amount = rendered.rpartition("×")
                flags[label] += _number(amount, 1.0)
            if threat.max_level > allowed:
                level_flags[f"{Path(node[0]).name} L{threat.max_level} > allowed L{allowed}"] = None
        if worst is not None and metric(worst) > 0.0:
            result.approach_worst_map = map_prefix + worst[0]
        result.approach_danger_flags = tuple(
            f"{flag}×{amount:g}" for flag, amount in sorted(
                flags.items(), key=lambda item: (-item[1], item[0]))) + tuple(level_flags)

    def _maneuverability(
            self, relpath: str,
            spawn_points: list[tuple[int, int]],
    ) -> tuple[float, float, float, float, float, tuple[int, ...]]:
        """Score room-local arenas and partition spawns at narrow passages."""
        graph = self._world()
        node = graph.nodes.get("/" + relpath.removeprefix("maps/"))
        if node is None or node.width <= 0 or node.height <= 0:
            return 0.5, 0.0, 0.0, 0.0, 0.5, (len(spawn_points),)
        walkable = {
            (x, y) for y in range(node.height) for x in range(node.width)
            if node.walkable(x, y)
        }
        if not walkable:
            return 0.0, 0.0, 0.0, 0.0, 0.0, (len(spawn_points),)
        neighbors = (
            (-1, -1), (0, -1), (1, -1), (-1, 0),
            (1, 0), (-1, 1), (0, 1), (1, 1),
        )
        open_tiles = sum(
            all((x + dx, y + dy) in walkable for dx, dy in neighbors)
            for x, y in walkable)
        clearance_tiles = sum(
            all((x + dx, y + dy) in walkable
                for dx in range(-2, 3) for dy in range(-2, 3))
            for x, y in walkable)
        walkable_fraction = len(walkable) / (node.width * node.height)
        open_fraction = open_tiles / len(walkable)
        clearance_fraction = clearance_tiles / len(walkable)
        # A one-tile erosion leaves the centers of genuine rooms while
        # removing narrow doors and corridors. Its connected components are
        # therefore useful authored encounter arenas without map-name hints.
        room_core = {
            (x, y) for x, y in walkable
            if all((x + dx, y + dy) in walkable
                   for dx in (-1, 0, 1) for dy in (-1, 0, 1))
        }
        components: list[set[tuple[int, int]]] = []
        remaining = set(room_core)
        cardinal = ((1, 0), (-1, 0), (0, 1), (0, -1))
        while remaining:
            component = {remaining.pop()}
            frontier = list(component)
            while frontier:
                x, y = frontier.pop()
                for dx, dy in cardinal:
                    neighbor = x + dx, y + dy
                    if neighbor in remaining:
                        remaining.remove(neighbor)
                        component.add(neighbor)
                        frontier.append(neighbor)
            if len(component) >= 4:
                components.append(component)

        labels: dict[tuple[int, int], int] = {}
        frontier = deque()
        for index, component in enumerate(components):
            for point in component:
                labels[point] = index
                frontier.append(point)
        while frontier:
            x, y = frontier.popleft()
            for dx, dy in cardinal:
                neighbor = x + dx, y + dy
                if neighbor in walkable and neighbor not in labels:
                    labels[neighbor] = labels[(x, y)]
                    frontier.append(neighbor)

        pack_counts: Counter[int] = Counter()
        for x, y in spawn_points:
            label = labels.get((x, y))
            if label is None and components:
                label = min(
                    range(len(components)),
                    key=lambda index: min(
                        max(abs(x - cx), abs(y - cy))
                        for cx, cy in components[index]),
                )
            pack_counts[-1 if label is None else label] += 1
        pack_sizes = tuple(sorted(pack_counts.values(), reverse=True))
        if not pack_sizes:
            pack_sizes = (len(spawn_points),)

        if spawn_points and components:
            arena_quality = sum(
                amount * min(1.0, math.sqrt(len(components[index]) / 25.0))
                for index, amount in pack_counts.items() if index >= 0
            ) / len(spawn_points)
        else:
            arena_quality = min(1.0, math.sqrt(len(walkable) / 64.0))

        # Penalize obstacles embedded inside usable space (trees, furniture),
        # but not walls that form useful room boundaries.
        internal_obstacles = 0
        for x, y in node.blocked:
            adjacent = [
                (x + 1, y) in walkable, (x - 1, y) in walkable,
                (x, y + 1) in walkable, (x, y - 1) in walkable,
            ]
            diagonal = sum(
                (x + dx, y + dy) in walkable
                for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                if dx != 0 or dy != 0)
            if (sum(adjacent) >= 3 or (adjacent[0] and adjacent[1]) or
                    (adjacent[2] and adjacent[3]) or diagonal >= 6):
                internal_obstacles += 1
        clutter_fraction = internal_obstacles / len(walkable)
        score = max(0.0, min(
            1.0, arena_quality * max(0.35, 1.0 - 4.0 * clutter_fraction)))
        return (score, walkable_fraction, open_fraction, clearance_fraction,
                arena_quality, pack_sizes)

    def _route_steps(self, result: MapResult) -> int | None:
        """Approximate a closed spawn patrol over authored walkable tiles."""
        if len(result.spawn_points) <= 1:
            return 0
        graph = self._world()
        allowed = {"/" + path.removeprefix("maps/") for path in result.map_paths}
        points = [("/" + path.removeprefix("maps/"), x, y)
                  for path, x, y in result.spawn_points]
        coordinates = {}
        reverse = {}
        for path in allowed:
            parsed = LocationIndex.world_coordinates(Path(path).name)
            if parsed is not None:
                prefix, x, y, z = parsed
                coordinates[path] = (prefix, x, y, z)
                reverse[(str(Path(path).parent), prefix, x, y, z)] = path

        def neighbors(state):
            path, x, y = state
            node = graph.nodes[path]
            for dx, dy in (
                    (1, 0), (-1, 0), (0, 1), (0, -1),
                    (1, 1), (1, -1), (-1, 1), (-1, -1)):
                target_path = path
                nx, ny = x + dx, y + dy
                if not (0 <= nx < node.width and 0 <= ny < node.height):
                    coordinate = coordinates.get(path)
                    if coordinate is None:
                        continue
                    prefix, cx, cy, z = coordinate
                    target_path = reverse.get((
                        str(Path(path).parent), prefix,
                        cx + (-1 if nx < 0 else 1 if nx >= node.width else 0),
                        cy + (-1 if ny < 0 else 1 if ny >= node.height else 0), z))
                    if target_path is None:
                        continue
                    target = graph.nodes[target_path]
                    nx = target.width - 1 if nx < 0 else 0 if nx >= node.width else nx
                    ny = target.height - 1 if ny < 0 else 0 if ny >= node.height else ny
                if graph.nodes[target_path].walkable(nx, ny):
                    yield target_path, nx, ny

        matrix = [[0] * len(points) for _point in points]
        for index, source in enumerate(points):
            distances = {source: 0}
            frontier = deque((source,))
            while frontier:
                state = frontier.popleft()
                for neighbor in neighbors(state):
                    if neighbor not in distances:
                        distances[neighbor] = distances[state] + 1
                        frontier.append(neighbor)
            for target_index, target in enumerate(points):
                if target not in distances:
                    return None
                matrix[index][target_index] = distances[target]

        best = math.inf
        for start in range(len(points)):
            remaining = set(range(len(points))) - {start}
            current = start
            distance = 0
            route = [start]
            while remaining:
                nxt = min(remaining, key=lambda item: matrix[current][item])
                distance += matrix[current][nxt]
                remaining.remove(nxt)
                current = nxt
                route.append(nxt)
            improved = True
            while improved:
                improved = False
                for left in range(1, len(route) - 1):
                    for right in range(left + 1, len(route)):
                        before = route[left - 1]
                        after = route[(right + 1) % len(route)]
                        old = matrix[before][route[left]] + matrix[route[right]][after]
                        new = matrix[before][route[right]] + matrix[route[left]][after]
                        if new < old:
                            route[left:right + 1] = reversed(route[left:right + 1])
                            improved = True
            closed = sum(
                matrix[route[index]][route[(index + 1) % len(route)]]
                for index in range(len(route)))
            best = min(best, closed)
        return int(best)

    def _apply_route_timing(self, result: MapResult,
                            options: AnalysisOptions) -> None:
        if options.character_speed <= 0.0:
            return
        steps = self._route_steps(result)
        if steps is None:
            self.rejections.append((result.path, "spawn locations are not mutually reachable"))
            result.score = -math.inf
            return
        result.route_steps = steps
        result.route_seconds = steps * self.tick_seconds / options.character_speed
        combat = result.avg_kill_seconds * result.spawns / result.effective_targets_per_attack
        encounters = math.ceil(result.spawns / result.effective_targets_per_attack)
        overhead = (encounters * (options.seconds_per_kill + options.pull_walk_seconds) +
                    result.route_seconds)
        damage_per_attack = (result.damage_clear / result.attacks_clear
                             if result.attacks_clear > 0.0 else 0.0)
        pull = (result.attacks_clear / encounters, result.encounter_need)
        self._note_rest_cap(result.path, options, damage_per_attack, pull[0])
        if self._cycles(options, damage_per_attack):
            active, rest, burst_attacks = self._mana_cycle_timing(
                result.attacks_clear, overhead, options, damage_per_attack, pull)
            spent = result.attacks_clear * options.mana_cost if options.simulate_mana else 0.0
            average_attacks_kill = (result.attacks_clear *
                                    result.effective_targets_per_attack / result.spawns)
            result.burst_kills = min(
                result.spawns,
                math.floor(burst_attacks / max(average_attacks_kill, 0.001)) *
                result.effective_targets_per_attack)
        else:
            active = combat + overhead
            spent = 0.0
            rest = 0.0
        result.active_clear_seconds = active
        result.mana_spent_clear = spent
        result.mana_rest_seconds = rest
        result.clear_seconds = active + rest
        expected, lap = self._patrol_estimate(
            result.spawns, result.respawn_seconds,
            result.avg_kill_seconds * result.spawns, result.route_seconds,
            options, result.clear_seconds, result.effective_targets_per_attack,
            result.spawn_events, damage_per_attack, pull)
        result.expected_kills_lap = expected
        result.expected_lap_seconds = lap
        result.spawn_availability = expected / result.spawns
        result.kills_hour = expected * 3600.0 / lap
        clears = result.kills_hour / result.spawns
        result.xp_hour = result.xp_clear * clears * result.reward_fraction
        result.money_hour = result.money_clear * clears * result.reward_fraction
        result.loot_hour = result.loot_clear * clears * result.reward_fraction

    @staticmethod
    def _schedule_active(schedule: str, minute: int) -> bool:
        match = re.fullmatch(r"\s*(\d+):(\d+)\s*-\s*(\d+):(\d+)\s*", schedule)
        if match is None:
            return True
        start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
        start = start_hour * 60 + start_minute
        end = end_hour * 60 + end_minute
        if start <= end:
            return start <= minute <= end
        return minute >= start or minute <= end

    @staticmethod
    def _attack_hit_chance(wc: int, wc_range: int, target_ac: int) -> float:
        """Mirror attack_object()'s WC/AC roll with no situational modifier."""
        wc_range = wc_range or 20
        threshold = target_ac - wc
        if threshold <= 1:
            return 1.0
        if threshold >= wc_range:
            return 1.0 / wc_range
        return (wc_range - threshold + 1) / wc_range

    @staticmethod
    def _typed_damage(rolled_damage: float, attacks: Iterable[tuple[str, int]],
                      protections: dict[str, int]) -> float:
        """Mirror attack_hit_attacktype() for direct-damage attack types."""
        result = 0.0
        for attack, amount in attacks:
            if amount <= 0 or attack in STATUS_ATTACK_TYPES:
                continue
            component = rolled_damage * amount / 100.0
            if rolled_damage > 0.0 and component < 1.0:
                component = 1.0
            result += component * (100.0 - protections.get(attack, 0)) / 100.0
        return result

    def _player_melee(self, attrs: dict[str, str], level: int, hp: float,
                      effective_hp: float,
                      options: AnalysisOptions) -> tuple[float, float, float, float, float]:
        """Return player hit, hit chance, swings/s, DPS, and kill time."""
        if not options.simulate_melee:
            kill_seconds = effective_hp / options.dps
            return 0.0, 0.0, 0.0, options.dps, kill_seconds

        assert options.melee_damage is not None
        assert options.weapon_class is not None
        assert options.weapon_speed is not None
        low_roll = int(options.melee_damage * 0.8 + 1.0)
        rolled_damage = (min(low_roll, options.melee_damage) + options.melee_damage) / 2.0
        protections = {
            attack: _integer(attrs.get(f"protect_{attack}"))
            for attack in SERVER_ATTACK_TYPES
        }
        expected_hit = self._typed_damage(
            rolled_damage, options.player_attacks, protections)
        monster_ac = _integer(attrs.get("ac")) + level
        hit_chance = self._attack_hit_chance(
            options.weapon_class, options.weapon_class_range, monster_ac)

        # player.c schedules the next auto-attack after weapon_speed server
        # ticks; the client displays that value divided by MAX_TICKS, so the
        # supplied character-sheet value is already seconds per swing.
        attacks_second = 1.0 / options.weapon_speed
        damage_second = expected_hit * hit_chance * attacks_second
        kill_seconds = math.inf if damage_second <= 0.0 else hp / damage_second
        return expected_hit, hit_chance, attacks_second, damage_second, kill_seconds

    def _melee_threat(self, attrs: dict[str, str], level: int, damage: int,
                      fight_seconds: float,
                      options: AnalysisOptions) -> tuple[float, float, float, float, float]:
        """Return expected hit, hit chance, swings/s, DPS, and damage per kill."""
        if damage <= 0:
            return 0.0, 0.0, 0.0, 0.0, 0.0

        # attack_object(): rndm(dam * 0.8 + 1.0, dam), whose floating lower
        # bound is converted to int before the inclusive server RNG call.
        low_roll = int(damage * 0.8 + 1.0)
        rolled_damage = (min(low_roll, damage) + damage) / 2.0
        rolled_damage *= self._level_gap(level, options)

        attacks = tuple(
            (attack, max(0, _integer(attrs.get(f"attack_{attack}"))))
            for attack in SERVER_ATTACK_TYPES
        )
        expected_hit = self._typed_damage(
            rolled_damage, attacks, dict(options.player_protections))

        wc = _integer(attrs.get("wc")) + level + level // 3
        wc_range = _integer(attrs.get("wc_range"), 20) or 20
        hit_chance = self._attack_hit_chance(wc, wc_range, options.player_ac)

        # set_mobile_speed() uses 2x authored speed while idle and 4x with an
        # enemy (3x for FLAG_SLOW_MOVE). main.c advances weapon readiness once
        # per tick, while monster.c only swings on an available AI action.
        base_speed = abs(_number(attrs.get("speed")))
        combat_speed = base_speed * (3.0 if attrs.get("slow_move") == "1" else 4.0)
        weapon_speed = max(0.0, _number(attrs.get("weapon_speed")))
        attacks_second = min(combat_speed, weapon_speed) / self.tick_seconds
        damage_second = expected_hit * hit_chance * attacks_second
        if math.isinf(fight_seconds):
            damage_taken = math.inf if damage_second > 0.0 else 0.0
        else:
            damage_taken = damage_second * fight_seconds
        return expected_hit, hit_chance, attacks_second, damage_second, damage_taken

    @staticmethod
    def _level_gap(level: int, options: AnalysisOptions) -> float:
        """attack_hit_internal(): how much harder any hit of a monster (melee,
        spell or arrow) lands on a character below its level."""
        difference = max(0, level - options.character_level)
        return 1.0 + 0.5 * difference / min(20, options.character_level)

    def _ranged_threat(self, node: dict, attrs: dict[str, str], level: int,
                       options: AnalysisOptions) -> tuple[float, float]:
        """Damage per second a monster deals with spells and arrows, and the
        damage of one volley (one cast plus one arrow).

        ``types/monster.c`` ``process_func()``: on an AI action with an enemy
        in sight, one in ``Dex`` tries a spell and, failing that, one in
        ``Dex * 4`` fires a bow. After a cast the next waits for the
        ability's ``last_grace`` plus the monster's ``magic`` actions (the
        last of them may cast again), and the ability is picked at random,
        weighted by ``maxsp`` (``monster_choose_random_spell()``), so a heal
        among them takes its share of the casts. A spell does ``bdam`` times
        LEVEL_DAMAGE (``SP_level_dam_adjust()``, 80-100% rolled), and a cone
        hits several times (``cone_hits``; adjacent or one step off). An
        arrow does the bow's and its own ``dam + magic`` times LEVEL_DAMAGE
        (``arrow_get_damage()``; the item condition, which takes up to a
        fifth off, is not applied). None of them roll to hit. A spell pool
        grows with the level (``maxsp * (level + 1)``), so only a monster
        without one never casts.
        """
        dexterity = _integer(attrs.get("dex"))
        if dexterity <= 0:
            return 0.0, 0.0
        slow = attrs.get("slow_move") == "1"
        # stand_still stops the walk, not the attacks.
        actions = abs(_number(attrs.get("speed"))) * (3.0 if slow else 4.0) / self.tick_seconds
        protections = dict(options.player_protections)
        gap = self._level_gap(level, options)

        def rolled(damage: float, source: dict[str, str]) -> float:
            attacks = tuple((attack, _integer(source.get(f"attack_{attack}")))
                            for attack in SERVER_ATTACK_TYPES)
            return self._typed_damage(damage * 0.9 * gap, attacks, protections)

        children = [merged_attrs(child, self.archetypes)
                    for child in node.get("children", [])]
        total = volley = 0.0
        if attrs.get("can_cast_spell") == "1" and _integer(attrs.get("maxsp")) > 0:
            table, entries = self._spells(), self.spell_entries()
            weights = damage = grace = 0.0
            for child in children:
                index = _integer(child.get("sp"))
                if (_integer(child.get("type")) != ABILITY_TYPE or
                        not 0 <= index < len(table)):
                    continue
                weight = max(1, _integer(child.get("maxsp")))
                weights += weight
                grace += weight * max(0, _integer(child.get("last_grace")))
                name = table[index][0].casefold()
                name = SWARM_SPELLS.get(name, name)
                cast_arch = next((arch for spell, arch in table
                                  if spell.casefold() == name), "")
                entry = entries.get(name)
                cast = self.archetypes.get(cast_arch, {}).get("attrs", {})
                if entry is None or entry.bdam <= 0:
                    continue
                hits = (cone_hits(entry.bdur, 1)
                        if _integer(cast.get("type")) == CONE_TYPE else 1)
                damage += weight * hits * rolled(entry.bdam * level_damage(level), cast)
            if damage:
                delay = grace / weights + max(0, _integer(attrs.get("magic")))
                cycle = dexterity + max(0.0, delay - 1.0)
                volley += damage / weights
                total += actions / cycle * damage / weights
        if attrs.get("can_use_bow") == "1":
            bow = next((child for child in children
                        if _integer(child.get("type")) == BOW_TYPE), {})
            race = bow.get("race", "arrows")
            arrow = next((child for child in children
                          if _integer(child.get("type")) == ARROW_TYPE and
                          child.get("race") == race), None)
            if arrow is None:
                # Its ammunition comes from its treasure list.
                arrow = self.archetypes.get("arrow", {}).get("attrs", {})
            points = sum(_integer(item.get(key)) for item in (bow, arrow)
                         for key in ("dam", "magic"))
            shot = rolled(max(0, points) * level_damage(level), arrow)
            volley += shot
            total += actions / (dexterity * BOW_ACTIONS) * shot
        return total, volley

    def _levels(self, attrs: dict[str, str], map_difficulty: int) -> list[int]:
        base_level = max(1, min(200, _integer(attrs.get("level"), 1)))
        relative = _integer(attrs.get("item_condition"))
        if relative not in range(1, 7) or not (0 <= map_difficulty < len(self.experience.level_colors)):
            return [base_level]
        colors = self.experience.level_colors[map_difficulty]
        bounds = {
            1: (colors[0], colors[1] - 1),
            2: (colors[1], colors[2] - 1),
            3: (colors[2], colors[3] - 1),
            4: (colors[3], colors[4] - 1),
            5: (colors[4], colors[5] - 1),
            6: (colors[5], colors[5] + 1),
        }
        low, high = bounds[relative]
        low = max(base_level, min(low, 200))
        high = max(base_level, min(high, 200))
        return list(range(low, high + 1))

    def _monster_profile(self, node: dict, map_difficulty: int,
                         options: AnalysisOptions) -> MonsterProfile:
        attrs = merged_attrs(node, self.archetypes)
        levels = self._levels(attrs, map_difficulty)
        profiles = [self._monster_at_level(node, attrs, level, options) for level in levels]
        count = len(profiles)
        loot = Loot()
        for profile in profiles:
            loot += profile.loot * (1.0 / count)
        flags = tuple(sorted(set(flag for profile in profiles for flag in profile.flags)))
        profile = MonsterProfile(
            node["arch"], profiles[0].name, round(sum(p.level for p in profiles) / count),
            sum(p.xp for p in profiles) / count,
            sum(p.hp for p in profiles) / count,
            sum(p.effective_hp for p in profiles) / count,
            sum(p.player_hit_damage for p in profiles) / count,
            sum(p.player_hit_chance for p in profiles) / count,
            sum(p.player_attacks_second for p in profiles) / count,
            sum(p.player_damage_second for p in profiles) / count,
            sum(p.kill_seconds for p in profiles) / count,
            sum(p.damage for p in profiles) / count,
            sum(p.expected_hit_damage for p in profiles) / count,
            sum(p.hit_chance for p in profiles) / count,
            sum(p.attacks_second for p in profiles) / count,
            sum(p.damage_second for p in profiles) / count,
            sum(p.damage_taken for p in profiles) / count,
            sum(p.danger for p in profiles) / count,
            round(sum(p.aggro_radius for p in profiles) / count),
            loot, flags,
            sum(p.attacks_to_kill for p in profiles) / count,
            ranged_damage_second=sum(p.ranged_damage_second for p in profiles) / count,
            ranged_volley=sum(p.ranged_volley for p in profiles) / count,
            ranged_charge=sum(p.ranged_charge for p in profiles) / count,
        )
        self._encounter_traits(node, attrs, profile)
        return profile

    def _encounter_traits(self, node: dict, attrs: dict[str, str],
                          profile: MonsterProfile) -> None:
        """Fill the level-independent encounter inputs of a monster."""
        profile.intelligence = max(0, _integer(attrs.get("int")))
        profile.faction = attrs.get("faction", "") or ""
        # set_mobile_speed(): 2x authored speed idle (1x with slow_move) and
        # 4x (3x) with an enemy; one tile per action, MAX_TIME seconds per tick.
        base = abs(_number(attrs.get("speed")))
        if attrs.get("stand_still") == "1":
            profile.engaged_speed = 0.0
            profile.idle_speed = 0.0
        else:
            # living.c 1851-1875: slow_move drops the idle doubling only.
            slow = attrs.get("slow_move") == "1"
            profile.engaged_speed = base * (3.0 if slow else 4.0) / self.tick_seconds
            profile.idle_speed = base * (1.0 if slow else 2.0) / self.tick_seconds
        if attrs.get("random_move") == "1" and attrs.get("stand_still") != "1":
            limit_x = _integer(attrs.get("item_race"))
            limit_y = _integer(attrs.get("item_level"))
            # move_randomly() only limits the walk when either is set.
            profile.wander = ((-1, -1) if limit_x == 0 and limit_y == 0
                              else (max(0, limit_x), max(0, limit_y)))
        profile.attack_types = tuple(sorted(
            attack for attack in SERVER_ATTACK_TYPES
            if _integer(attrs.get(f"attack_{attack}")) > 0))
        if attrs.get("can_cast_spell") == "1":
            table = self._spells()
            names = []
            types: set[str] = set()
            for child in node.get("children", []):
                child_attrs = merged_attrs(child, self.archetypes)
                if _integer(child_attrs.get("type")) != ABILITY_TYPE:
                    continue
                index = _integer(child_attrs.get("sp"))
                if not 0 <= index < len(table):
                    continue
                name, cast_arch = table[index]
                names.append(name)
                cast_attrs = self.archetypes.get(cast_arch, {}).get("attrs", {})
                types.update(
                    attack for attack in SERVER_ATTACK_TYPES
                    if _integer(cast_attrs.get(f"attack_{attack}")) > 0)
            profile.spells = tuple(sorted(set(names)))
            profile.spell_types = tuple(sorted(types))

    def _monster_at_level(self, node: dict, attrs: dict[str, str], level: int,
                          options: AnalysisOptions) -> MonsterProfile:
        base_hp = max(1, _integer(attrs.get("maxhp"), 1))
        max_hp = (base_hp * (level + 3) + (level // 2) * base_hp) // 10
        authored_hp = _integer(attrs.get("hp"), -1)
        hp = max_hp if authored_hp < 0 else min(max_hp, authored_hp)
        base_damage = max(0, _integer(attrs.get("dam")))

        damage = int(base_damage * (
            level_damage(level) + max(level_damage(level / 3.0) - 0.75, 0.0)
        ) * (0.925 + 0.05 * (level / 10.0)) / 10.0)
        if level <= 5:
            reduction = 1.0 - (0.35 / 5.0) * (6 - level)
            hp = max(1, int(hp * reduction))
            damage = max(1, int(damage * reduction))

        protections = [_integer(attrs.get(f"protect_{attack}")) for attack in PHYSICAL_ATTACKS]
        if options.attack_type == "physical_average":
            protection = sum(protections) / len(protections)
        else:
            protection = _integer(attrs.get(f"protect_{options.attack_type}"))
        protection = min(95, protection)
        effective_hp = hp / max(0.05, 1.0 - protection / 100.0)

        (player_hit, player_hit_chance, player_attacks_second, player_damage_second,
         kill_seconds) = self._player_melee(attrs, level, hp, effective_hp, options)
        if options.simulate_melee:
            attacks_to_kill = kill_seconds * player_attacks_second
        elif options.damage_per_attack > 0.0 and options.attack_delay > 0.0:
            attacks_to_kill = math.ceil(
                effective_hp / max(options.damage_per_attack, 0.001))
            kill_seconds = attacks_to_kill * options.attack_delay
        else:
            attacks_to_kill = 0.0
        expected_hit, hit_chance, attacks_second, damage_second, damage_taken = (
            self._melee_threat(attrs, level, damage, kill_seconds, options))

        flags = []
        danger_bonus = 0.0
        if attrs.get("can_cast_spell") == "1":
            flags.append("caster")
            danger_bonus += 20.0
        if attrs.get("can_use_bow") == "1":
            flags.append("ranged")
            danger_bonus += 12.0
        ranged_charge = danger_bonus
        ranged_dps, volley = self._ranged_threat(node, attrs, level, options)
        # `is_neutral` is alignment metadata, not an aggression control. Only
        # the server's `unaggressive` flag proves that a monster will wait for
        # the player to initiate combat.
        if attrs.get("unaggressive") == "1":
            flags.append("passive")
            danger_bonus -= 4.0
        special_weights = {"drain": 0.50, "poison": 0.18, "acid": 0.08,
                           "magic": 0.05, "fire": 0.03, "cold": 0.03}
        for attack, weight in special_weights.items():
            amount = _integer(attrs.get(f"attack_{attack}"))
            if amount:
                flags.append(attack)
                danger_bonus += amount * weight
        danger = max(1.0, damage_taken + danger_bonus)

        monster_exp = _integer(attrs.get("exp"))
        if options.secondary_damage_share > 0.0:
            xp = self.experience.shared_kill_xp(
                options.kill_xp_contributions, level, monster_exp)
        else:
            xp = self.experience.kill_xp(options.player_level, level, monster_exp)
        loot = self.treasure.evaluate(attrs.get("randomitems"), level)
        loot += self._explicit_drops(node)
        return MonsterProfile(
            node["arch"], attrs.get("name", node["arch"].replace("_", " ")),
            level, xp, hp, effective_hp, player_hit, player_hit_chance,
            player_attacks_second, player_damage_second, kill_seconds, damage,
            expected_hit, hit_chance, attacks_second, damage_second, damage_taken, danger,
            max(0, _integer(attrs.get("item_power"))), loot,
            tuple(sorted(set(flags))), attacks_to_kill,
            ranged_damage_second=ranged_dps, ranged_volley=volley,
            ranged_charge=ranged_charge)

    def _explicit_drops(self, monster: dict) -> Loot:
        result = Loot()
        for child in monster.get("children", []):
            attrs = merged_attrs(child, self.archetypes)
            if _integer(attrs.get("type")) != RANDOM_DROP_TYPE and child["arch"] != "rand_drop":
                continue
            denominator = max(1, _integer(attrs.get("container"), 1))
            probability = 1.0 / denominator
            for item in child.get("children", []):
                item_attrs = merged_attrs(item, self.archetypes)
                item_type = _integer(item_attrs.get("type"))
                nrof = max(1, _integer(_last(item["attrs"], "nrof", item_attrs.get("nrof", 1)), 1))
                value = _number(item_attrs.get("value")) * nrof
                loot = Loot(packages=1.0)
                if item_type == MONEY_TYPE:
                    loot.direct_money = value
                else:
                    loot.base_item_value = value
                    if item_type in GEAR_TYPES:
                        loot.gear = 1.0
                    if item_type in CONSUMABLE_TYPES:
                        loot.consumables = 1.0
                result += probability * loot
        return result

    @staticmethod
    def _hostile(attrs: dict[str, str]) -> bool:
        if (attrs.get("friendly") == "1" or
                attrs.get("no_attack") == "1" or
                attrs.get("invulnerable") == "1"):
            return False
        faction = attrs.get("faction")
        return faction in {None, "", "monsters"} and (
            attrs.get("monster") == "1" or _integer(attrs.get("type")) in
            {MONSTER_TYPE, SPAWN_POINT_MOB_TYPE})

    def _spawn_point(self, node: dict, map_difficulty: int,
                     options: AnalysisOptions) -> SpawnProfile | None:
        attrs = merged_attrs(node, self.archetypes)
        candidates = []
        total_weight = 0
        active_weight = 0
        for child in node.get("children", []):
            child_attrs = merged_attrs(child, self.archetypes)
            if _integer(child_attrs.get("type")) != SPAWN_POINT_MOB_TYPE:
                continue
            weight = max(1, _integer(child_attrs.get("object_int1"), 1))
            total_weight += weight
            if not self._hostile(child_attrs):
                continue
            if not self._schedule_active(child_attrs.get("spawn_time", ""), options.at_minute):
                continue
            profile = self._monster_profile(child, map_difficulty, options)
            candidates.append((weight, profile))
            active_weight += weight
        if not candidates or total_weight <= 0 or active_weight <= 0:
            return None
        normalized = tuple((weight / active_weight, profile) for weight, profile in candidates)
        speed = abs(_number(attrs.get("speed")))
        grace = max(1, _integer(attrs.get("last_grace"), 1))
        availability = active_weight / total_weight
        attempt_seconds = math.inf if speed <= 0 else self.tick_seconds / speed
        attempt_probability = availability / grace
        respawn = (math.inf if attempt_probability <= 0.0 else
                   attempt_seconds / attempt_probability)
        aggressive = sum(
            probability for probability, profile in normalized
            if "passive" not in profile.flags)
        return SpawnProfile(
            normalized, respawn, "spawn",
            _integer(attrs.get("x")), _integer(attrs.get("y")), aggressive,
            attempt_seconds, attempt_probability,
            link_group=attrs.get("title", "") or "")

    def _static_monster(self, node: dict, map_difficulty: int,
                        reset_timeout: int, options: AnalysisOptions) -> SpawnProfile | None:
        attrs = merged_attrs(node, self.archetypes)
        if _integer(attrs.get("type")) != MONSTER_TYPE or not self._hostile(attrs):
            return None
        if not self._schedule_active(attrs.get("spawn_time", ""), options.at_minute):
            return None
        profile = self._monster_profile(node, map_difficulty, options)
        return SpawnProfile(
            ((1.0, profile),), float(reset_timeout), "map-reset",
            _integer(attrs.get("x")), _integer(attrs.get("y")),
            0.0 if "passive" in profile.flags else 1.0,
            float(reset_timeout), 1.0)

    def _competitor_spawn(self, node: dict,
                          options: AnalysisOptions) -> CompetitorProfile | None:
        """Return the expected NPC combatant occupying an authored spawn point."""
        attrs = merged_attrs(node, self.archetypes)
        total_weight = 0
        npc_weight = 0
        weighted_aggro = 0.0
        for child in node.get("children", []):
            child_attrs = merged_attrs(child, self.archetypes)
            if _integer(child_attrs.get("type")) != SPAWN_POINT_MOB_TYPE:
                continue
            weight = max(1, _integer(child_attrs.get("object_int1"), 1))
            total_weight += weight
            faction = child_attrs.get("faction", "")
            if (faction not in self._npc_factions or
                    child_attrs.get("no_attack") == "1" or
                    child_attrs.get("invulnerable") == "1" or
                    not self._schedule_active(
                        child_attrs.get("spawn_time", ""), options.at_minute)):
                continue
            npc_weight += weight
            weighted_aggro += weight * max(1, _integer(child_attrs.get("item_power"), 1))
        if total_weight <= 0 or npc_weight <= 0:
            return None
        return CompetitorProfile(
            _integer(attrs.get("x")), _integer(attrs.get("y")),
            weighted_aggro / npc_weight, npc_weight / total_weight)

    @staticmethod
    def _contention(spawns: list[SpawnProfile],
                    competitors: list[CompetitorProfile]) -> tuple[float, float]:
        """Estimate the player's reward share when NPCs can acquire the same mobs.

        Both actors use authored detection radii and can move after acquisition.
        Four extra tiles allow for movement between periodic enemy scans. Each
        NPC that can join a spawn's fight is treated as an equal reward claimant.
        """
        if not competitors:
            return 1.0, 0.0
        shares = []
        contested = 0.0
        for spawn in spawns:
            pressure = sum(
                competitor.probability
                for competitor in competitors
                if max(abs(spawn.x - competitor.x),
                       abs(spawn.y - competitor.y)) <=
                spawn.weighted("aggro_radius") + competitor.aggro_radius + 4.0
            )
            if pressure > 0.0:
                contested += 1.0
            shares.append(1.0 / (1.0 + pressure))
        return sum(shares) / len(shares), contested

    @staticmethod
    def _max_proximity_pack(spawns: list[SpawnProfile], radius: int = 8) -> float:
        """Measure the largest spawn-density component in one viewport."""
        if not spawns:
            return 0.0
        remaining = set(range(len(spawns)))
        maximum = 0.0
        while remaining:
            component = {remaining.pop()}
            frontier = list(component)
            while frontier:
                current = frontier.pop()
                source = spawns[current]
                joined = {
                    index for index in remaining
                    if max(abs(source.x - spawns[index].x),
                           abs(source.y - spawns[index].y)) <= radius
                }
                remaining.difference_update(joined)
                component.update(joined)
                frontier.extend(joined)
            maximum = max(maximum, float(len(component)))
        return maximum

    @staticmethod
    def _max_aggro_pack(spawns: list[SpawnProfile]) -> float:
        """Estimate direct simultaneous aggro at each authored pull point.

        The server checks each monster's own ``item_power`` detection radius.
        A chain of nearby spawn points does not itself propagate aggro across
        the whole chain, so the wider proximity component is reported
        separately instead of being treated as an encounter size.
        """
        maximum = 0.0
        for target in spawns:
            direct = sum(
                spawn.aggressive_probability
                for spawn in spawns
                if max(abs(target.x - spawn.x), abs(target.y - spawn.y)) <=
                spawn.weighted("aggro_radius"))
            if target.aggressive_probability < 1.0:
                direct += 1.0 - target.aggressive_probability
            maximum = max(maximum, direct)
        return maximum

    def _collect_spawns(
            self, parsed: dict, options: AnalysisOptions, *, include_static: bool,
    ) -> tuple[list[SpawnProfile], list[CompetitorProfile]]:
        """Return hostile spawn profiles and NPC competitors of a parsed map."""
        header_attrs = parsed["header"]["attrs"]
        difficulty = _integer(one(header_attrs, "difficulty", 1), 1)
        reset_timeout = _integer(one(header_attrs, "reset_timeout", self.default_reset),
                                 self.default_reset)
        spawns: list[SpawnProfile] = []
        competitors: list[CompetitorProfile] = []
        for node, parent in flatten(parsed["objects"]):
            attrs = merged_attrs(node, self.archetypes)
            obj_type = _integer(attrs.get("type"))
            if obj_type == SPAWN_POINT_TYPE:
                spawn = self._spawn_point(node, difficulty, options)
                if spawn is not None:
                    spawns.append(spawn)
                competitor = self._competitor_spawn(node, options)
                if competitor is not None:
                    competitors.append(competitor)
            elif include_static and parent is None and obj_type == MONSTER_TYPE:
                spawn = self._static_monster(node, difficulty, reset_timeout, options)
                if spawn is not None:
                    spawns.append(spawn)
        return spawns, competitors

    def _spawns_cached(
            self, key: str, options: AnalysisOptions, include_static: bool,
    ) -> tuple[list[SpawnProfile], list[CompetitorProfile]]:
        """Collect a map's spawns once per option set (own and neighbour maps)."""
        if self._encounter_options != options:
            self._encounter_options = options
            self._encounter_spawn_cache = {}
        cache_key = (key, include_static)
        cached = self._encounter_spawn_cache.get(cache_key)
        if cached is None:
            path = self.map_root / key.lstrip("/")
            parsed = parse_blocks(path) if path.is_file() else {"header": None}
            cached = (([], []) if parsed.get("header") is None else
                      self._collect_spawns(parsed, options, include_static=include_static))
            self._encounter_spawn_cache[cache_key] = cached
        return cached

    def _encounter_spawn(self, spawn: SpawnProfile, key: str,
                         offset: tuple[int, int], own_map: bool) -> enc.EncounterSpawn:
        """Convert one spawn into the encounter model's frame of reference."""
        candidates = spawn.candidates
        total = sum(probability for probability, _profile in candidates) or 1.0

        def average(attr: str) -> float:
            return sum(probability * getattr(profile, attr)
                       for probability, profile in candidates) / total

        dominant = max(candidates, key=lambda item: item[0])[1]
        kills = [profile.kill_seconds for _probability, profile in candidates]
        kill_seconds = average("kill_seconds") if all(map(math.isfinite, kills)) else math.inf
        # Spells and arrows are charged as damage over the fight plus one
        # volley, which lands before any healing can answer it, instead of
        # the ranking's flat ``ranged_charge``; that stays for a monster
        # whose ranged damage is unknown.
        bonus = sum(probability * (
                        max(0.0, profile.danger - profile.damage_taken - profile.ranged_charge) +
                        profile.ranged_volley if profile.ranged_damage_second > 0.0 else
                        max(0.0, profile.danger - profile.damage_taken))
                    for probability, profile in candidates
                    if math.isfinite(profile.damage_taken)) / total
        signals = self._signal_table()

        def link(profile: MonsterProfile) -> float:
            intelligence = min(profile.intelligence, len(signals) - 1)
            chance = signals[intelligence] if signals and intelligence >= 0 else 0
            return 1.0 / chance if chance > 0 else 0.0

        ox, oy = offset
        nodes = self._world().nodes
        node = nodes.get(key)
        wander_tiles: frozenset[tuple[int, int]] = frozenset()
        box = None
        if dominant.wander is not None and node is not None:
            limit_x, limit_y = dominant.wander
            x0, x1 = ((0, node.width - 1) if limit_x < 0 else
                      (max(0, spawn.x - limit_x), min(node.width - 1, spawn.x + limit_x)))
            y0, y1 = ((0, node.height - 1) if limit_y < 0 else
                      (max(0, spawn.y - limit_y), min(node.height - 1, spawn.y + limit_y)))
            labels = self._components(key)
            home = set(self._land(key, spawn.x, spawn.y)) if (
                0 <= spawn.x < node.width and 0 <= spawn.y < node.height) else set()
            wander_tiles = frozenset(
                (x + ox, y + oy) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)
                if labels.get((x, y)) in home)
            box = (x0 + ox, y0 + oy, x1 + ox, y1 + oy) if wander_tiles else None
        caster = any("caster" in profile.flags for _p, profile in candidates)
        ranged = any("ranged" in profile.flags for _p, profile in candidates)
        damage_types = set(dominant.spell_types) if caster else set()
        if ranged:
            damage_types.add("missile")
        return enc.EncounterSpawn(
            x=spawn.x + ox, y=spawn.y + oy, name=dominant.name,
            level=round(average("level")), aggressive=spawn.aggressive_probability,
            radius=round(average("aggro_radius")), dps=average("damage_second"),
            ranged_dps=average("ranged_damage_second"),
            kill_seconds=kill_seconds, bonus=bonus,
            map_path=self.map_root.relative_to(self.root).as_posix() + key,
            local_x=spawn.x, local_y=spawn.y, own_map=own_map,
            # Directly placed monsters have no spawn-point record to signal.
            link_chance=(sum(probability * link(profile)
                             for probability, profile in candidates) / total
                         if spawn.source == "spawn" else 0.0),
            link_group=spawn.link_group, spawn_point=spawn.source == "spawn",
            faction=dominant.faction,
            engaged_speed=average("engaged_speed"), idle_speed=average("idle_speed"),
            wander_box=box, wander_tiles=wander_tiles,
            caster=caster, ranged=ranged, damage_types=tuple(sorted(damage_types)),
            spells=dominant.spells, melee_types=dominant.attack_types)

    # Neighbour spawns this many tiles beyond the map edge can still reach it.
    ENCOUNTER_MARGIN = 12

    def _encounter_frame(
            self, key: str, own_spawns: list[SpawnProfile], options: AnalysisOptions,
    ) -> tuple[list[enc.EncounterSpawn], set[tuple[int, int]],
               dict[int, set[tuple[int, int]]]]:
        """Own spawns plus tiled neighbours' spawns shifted into this map's frame."""
        nodes = self._world().nodes
        node = nodes[key]
        walkable, seams, _terrain = self._encounter_terrain(key)
        spawns = [self._encounter_spawn(spawn, key, (0, 0), True) for spawn in own_spawns]
        margin = self.ENCOUNTER_MARGIN

        def outside(x: int, y: int) -> int:
            return max(max(0, -x, x - (node.width - 1)), max(0, -y, y - (node.height - 1)))

        for direction, neighbour in sorted(self._tiles(key).items()):
            if direction >= len(TILE_DIRECTIONS):
                continue
            other = nodes[neighbour]
            dx, dy = TILE_DIRECTIONS[direction]
            ox = node.width if dx > 0 else (-other.width if dx < 0 else 0)
            oy = node.height if dy > 0 else (-other.height if dy < 0 else 0)
            neighbour_spawns, _competitors = self._spawns_cached(
                neighbour, options, options.include_static)
            for spawn in neighbour_spawns:
                converted = self._encounter_spawn(spawn, neighbour, (ox, oy), False)
                near = outside(converted.x, converted.y) <= margin or any(
                    outside(x, y) <= margin for x, y in converted.wander_tiles)
                if near:
                    spawns.append(converted)
        return spawns, walkable, seams

    def _encounter_terrain(self, key: str) -> tuple[
            set[tuple[int, int]], dict[int, set[tuple[int, int]]], enc.TerrainStructure]:
        """Walkable tiles, crossable seam tiles by direction, and terrain of a map."""
        cached = self._terrain_cache.get(key)
        if cached is not None:
            return cached
        nodes = self._world().nodes
        node = nodes[key]
        walkable = {(x, y) for y in range(node.height) for x in range(node.width)
                    if node.walkable(x, y)}
        seams: dict[int, set[tuple[int, int]]] = {}
        for direction, neighbour in sorted(self._tiles(key).items()):
            if direction >= 4:
                continue
            other = nodes[neighbour]
            dx, dy = TILE_DIRECTIONS[direction]
            crossing = set()
            if dy:
                own_y = 0 if dy < 0 else node.height - 1
                far_y = other.height - 1 if dy < 0 else 0
                for x in range(min(node.width, other.width)):
                    if node.walkable(x, own_y) and other.walkable(x, far_y):
                        crossing.add((x, own_y))
            else:
                own_x = 0 if dx < 0 else node.width - 1
                far_x = other.width - 1 if dx < 0 else 0
                for y in range(min(node.height, other.height)):
                    if node.walkable(own_x, y) and other.walkable(far_x, y):
                        crossing.add((own_x, y))
            seams[direction] = crossing
        terrain = enc.analyze_terrain(node.width, node.height, walkable, seams)
        self._terrain_cache[key] = (walkable, seams, terrain)
        return self._terrain_cache[key]

    def map_encounter(self, key: str, own_spawns: list[SpawnProfile],
                      options: AnalysisOptions, style: str | None = None,
                      aoe_targets: float | None = None) -> enc.EncounterModel | None:
        """Build the encounter model of one map for a combat style."""
        nodes = self._world().nodes
        if key not in nodes or not own_spawns:
            return None
        spawns, walkable, _seams = self._encounter_frame(key, own_spawns, options)
        terrain = self._encounter_terrain(key)[2]
        return enc.estimate(spawns, walkable, terrain,
                            self.encounter_options(options, style, aoe_targets))

    def encounter_options(self, options: AnalysisOptions, style: str | None = None,
                          aoe_targets: float | None = None) -> enc.EncounterOptions:
        """Encounter inputs for a style.

        Player tiles per second use the same conversion as route timing:
        the displayed speed is added every server tick and one move costs one
        unit (socket/request.c CS_STAT_SPEED, server/main.c speed_left), so
        tiles/s = speed / MAX_TIME seconds. Without --character-speed the
        documented assumption is ``DEFAULT_CHARACTER_SPEED`` (8 tiles/s at
        the default 125 ms tick).
        """
        profile = enc.style_profiles(options.kite_distance)[
            style or options.combat_style or "melee"]
        # In a fight the character regenerates at the base rate (every hit
        # and cast resets the Meditation clock) and can cast its heal spell
        # from the mana it keeps for heals.
        return enc.EncounterOptions(
            profile, options.healing_per_second + options.health_regen,
            (options.character_speed or DEFAULT_CHARACTER_SPEED) / self.tick_seconds,
            max(1.0, aoe_targets if aoe_targets is not None else options.targets_per_attack),
            heal_amount=options.heal_amount, heal_delay=options.heal_delay,
            heal_casts=options.heal_casts)

    def _apply_encounter(self, result: MapResult, key: str, spawns: list[SpawnProfile],
                         options: AnalysisOptions,
                         model: enc.EncounterModel | None = None) -> None:
        if not options.model_encounters:
            return
        if model is None:
            model = self.map_encounter(
                key, spawns, options, aoe_targets=result.effective_targets_per_attack)
        if model is None:
            return
        encounter_options = self.encounter_options(
            options, aoe_targets=result.effective_targets_per_attack)
        own = [model.spawns[index] for index in model.own]
        result.encounter_style = model.style
        result.encounter_applied = bool(options.combat_style)
        result.expected_pack = model.expected_pack
        result.mean_expected_pack = model.mean_expected_pack
        result.worst_pack = model.worst_pack
        result.encounter_need = model.need
        result.encounter_worst_need = model.worst_need
        hardest = model.hardest()
        if hardest is not None:
            result.encounter_pull = (result.path, hardest.x, hardest.y)
        result.encounter_reasons = tuple(
            enc.reasons(model, encounter_options, options.max_health))
        result.wanderer_spawns = sum(
            spawn.aggressive for spawn in own if spawn.wander_tiles)
        result.caster_spawns = float(sum(1 for spawn in own if spawn.caster))
        result.ranged_spawns = float(sum(1 for spawn in own if spawn.ranged))
        result.linking_spawns = float(sum(1 for spawn in own if spawn.link_chance > 0.0))
        result.spawn_density = 100.0 * len(own) / max(1, model.terrain.walkable_tiles)
        result.doorways = len(model.terrain.doorways)
        result.seam_spawns = len(enc.seam_reachers(model))
        if options.max_health > 0.0:
            result.encounter_expected_safety = enc.safety_from_need(
                model.need, options.max_health)
            result.encounter_worst_safety = enc.bad_pull_safety(
                model.worst_need, options.max_health)
            result.encounter_safety = enc.blended_safety(
                result.encounter_expected_safety, result.encounter_worst_safety)

    def analyze_map(self, path: Path, options: AnalysisOptions) -> MapResult | None:
        relpath = str(path.relative_to(self.root))
        parsed = parse_blocks(path)
        header = parsed.get("header")
        if header is None:
            return None
        header_attrs = header["attrs"]
        difficulty = _integer(one(header_attrs, "difficulty", 1), 1)
        spawns, competitors = self._collect_spawns(
            parsed, options, include_static=options.include_static)
        map_key = "/" + path.relative_to(self.map_root).as_posix()
        if self._encounter_options != options:
            self._encounter_options = options
            self._encounter_spawn_cache = {}
        self._encounter_spawn_cache[(map_key, options.include_static)] = (spawns, competitors)
        if len(spawns) < options.minimum_spawns:
            self.rejections.append((relpath,
                                    f"{len(spawns)} spawns < minimum {options.minimum_spawns}"))
            return None
        max_aggro_pack = self._max_aggro_pack(spawns)
        max_proximity_pack = self._max_proximity_pack(spawns)
        if (options.max_aggro_pack and
                max_aggro_pack > options.max_aggro_pack):
            self.rejections.append((
                relpath, f"aggro pack {max_aggro_pack:g} > maximum {options.max_aggro_pack}"))
            return None
        max_monster_level = max(
            profile.level for spawn in spawns for _probability, profile in spawn.candidates)
        min_monster_level = min(
            profile.level for spawn in spawns for _probability, profile in spawn.candidates)
        survival_level = max(options.player_level, options.character_level)
        if max_monster_level > survival_level + options.max_level_gap:
            self.rejections.append((
                relpath, f"monster L{max_monster_level} > allowed L"
                f"{survival_level + options.max_level_gap}"))
            return None

        count = float(len(spawns))
        aggressive_spawns = sum(
            spawn.aggressive_probability for spawn in spawns)
        passive_spawns = count - aggressive_spawns
        aoe_pullability = (
            aggressive_spawns + passive_spawns * options.passive_pull_efficiency
        ) / count
        xp = sum(spawn.weighted("xp") for spawn in spawns)
        kill_cap = (self.experience.shared_kill_cap(options.kill_xp_contributions)
                    if options.secondary_damage_share > 0.0 else
                    self.experience.kill_cap(options.player_level))
        if xp / count < kill_cap * options.minimum_xp_fraction:
            self.rejections.append((
                relpath, f"average XP {xp / count:.0f} below "
                f"{options.minimum_xp_fraction:.0%} of kill cap"))
            return None
        hp = sum(spawn.weighted("hp") for spawn in spawns)
        effective_hp = sum(spawn.weighted("effective_hp") for spawn in spawns)
        player_hit = sum(spawn.weighted("player_hit_damage") for spawn in spawns)
        player_hit_chance = sum(spawn.weighted("player_hit_chance") for spawn in spawns)
        player_attacks_second = sum(
            spawn.weighted("player_attacks_second") for spawn in spawns)
        player_damage_second = sum(
            spawn.weighted("player_damage_second") for spawn in spawns)
        single_target_combat_seconds = sum(
            spawn.weighted("kill_seconds") for spawn in spawns)
        single_target_attacks = sum(
            spawn.weighted("attacks_to_kill") for spawn in spawns)
        damage = sum(spawn.weighted("damage") for spawn in spawns)
        expected_hit = sum(spawn.weighted("expected_hit_damage") for spawn in spawns)
        hit_chance = sum(spawn.weighted("hit_chance") for spawn in spawns)
        attacks_second = sum(spawn.weighted("attacks_second") for spawn in spawns)
        damage_second = sum(spawn.weighted("damage_second") for spawn in spawns)
        damage_clear = sum(spawn.weighted("damage_taken") for spawn in spawns)
        danger = sum(spawn.weighted("danger") for spawn in spawns) / count
        avg_monster_level = sum(
            spawn.weighted("level") for spawn in spawns) / count
        loot = Loot()
        for spawn in spawns:
            loot += spawn.loot
        money = loot.direct_money + options.shop_sell_fraction * loot.base_item_value
        (maneuverability, walkable_fraction, open_tile_fraction,
         clearance_fraction, arena_quality, pack_sizes) = self._maneuverability(
             relpath, [(spawn.x, spawn.y) for spawn in spawns])
        if maneuverability < options.minimum_maneuverability:
            self.rejections.append((
                relpath,
                f"maneuverability {maneuverability * 100.0:.0f}% < minimum "
                f"{options.minimum_maneuverability * 100.0:.0f}%"))
            return None
        effective_targets = min(float(options.targets_per_attack), count)
        if options.aoe_radius > 0:
            effective_targets = min(
                count,
                sum(sum(
                    max(abs(source.x - target.x), abs(source.y - target.y)) <=
                    options.aoe_radius
                    for target in spawns)
                    for source in spawns) / count,
            )
        pack_target_capacity = sum(
            size * min(effective_targets, size) for size in pack_sizes
        ) / count
        effective_targets = min(effective_targets, pack_target_capacity)
        if options.model_maneuverability and effective_targets > 1.0:
            # One target does not require a pull. Additional simultaneous
            # targets depend on having enough open ground to gather and kite.
            effective_targets = 1.0 + (effective_targets - 1.0) * maneuverability
        if effective_targets > 1.0:
            # Aggressive monsters acquire and follow the player on their own.
            # Unaggressive monsters must be individually provoked, so only a
            # configurable fraction of their contribution to a large pull is
            # considered sustainable.
            effective_targets = 1.0 + (
                effective_targets - 1.0) * aoe_pullability
        if effective_targets > 1.0 and options.extra_target_share < 1.0:
            # A cone hits the pull's other monsters fewer times than its
            # target: they stand one ring further back on average
            # (spells.spell_model).
            effective_targets = 1.0 + (
                effective_targets - 1.0) * options.extra_target_share
        detected_reward_fraction, contested_spawns = self._contention(
            spawns, competitors)
        reward_fraction = (detected_reward_fraction
                           if options.model_npc_contention else 1.0)
        if options.simulate_multiple_enemies:
            # One-at-a-time damage already charges each mob for its own kill
            # time. Add only the extra concurrent exposure from mobs still
            # alive after each attack group; AoE removes a group together.
            remaining = min(max(max_aggro_pack, effective_targets), count)
            exposure = 0.0
            while remaining > 0.0:
                exposure += remaining
                remaining -= effective_targets
            overlap = exposure / max(min(max_aggro_pack, count), 1.0)
            damage_clear *= overlap
            danger *= overlap
        attacks_clear = single_target_attacks / effective_targets
        # Paid attacks times their seconds (a swing for melee, which has no
        # attack delay), or fixed DPS time.
        combat_seconds = (attacks_clear * options.seconds_per_attack
                          if attacks_clear > 0.0 and options.seconds_per_attack > 0.0 else
                          single_target_combat_seconds / effective_targets)
        encounters = math.ceil(count / effective_targets)
        overhead_seconds = (encounters * (options.seconds_per_kill + options.pull_walk_seconds) +
                            options.seconds_per_map)
        active_clear_seconds = combat_seconds + overhead_seconds
        mana_spent = attacks_clear * options.mana_cost if options.simulate_mana else 0.0
        mana_rest_seconds = 0.0
        burst_kills = count
        # The clear's incoming damage is the same whether its monsters die
        # one at a time or together (an AoE pack hits for a shorter, shared
        # fight), so spread it over the paid attacks.
        damage_per_attack = (damage_clear / attacks_clear
                             if attacks_clear > 0.0 else 0.0)
        # The spot's expected pull need, for --rest-health: the encounter
        # model is built once here and reused below.
        encounter = (self.map_encounter(map_key, spawns, options,
                                        aoe_targets=effective_targets)
                     if options.model_encounters else None)
        pull = (attacks_clear / encounters,
                encounter.need if encounter is not None else 0.0)
        self._note_rest_cap(relpath, options, damage_per_attack, pull[0])
        if self._cycles(options, damage_per_attack):
            active_clear_seconds, mana_rest_seconds, burst_attacks = (
                self._mana_cycle_timing(attacks_clear, overhead_seconds, options,
                                        damage_per_attack, pull))
            average_attacks_kill = single_target_attacks / count
            completed_groups = math.floor(
                burst_attacks / max(average_attacks_kill, 0.001))
            burst_kills = min(count, completed_groups * effective_targets)
        clear_seconds = active_clear_seconds + mana_rest_seconds
        respawn_rate = sum(
            0.0 if not math.isfinite(spawn.respawn_seconds) else 1.0 / spawn.respawn_seconds
            for spawn in spawns)
        respawn_seconds = math.inf if respawn_rate <= 0 else count / respawn_rate
        expected_kills_lap, expected_lap_seconds = self._patrol_estimate(
            count, respawn_seconds, single_target_combat_seconds,
            options.seconds_per_map, options, clear_seconds, effective_targets,
            tuple((spawn.attempt_seconds, spawn.attempt_probability) for spawn in spawns),
            damage_per_attack, pull)
        kills_hour = expected_kills_lap * 3600.0 / expected_lap_seconds
        clears_hour = kills_hour / count
        monster_counts: Counter[str] = Counter()
        flag_counts: Counter[str] = Counter()
        for spawn in spawns:
            for probability, profile in spawn.candidates:
                monster_counts[f"{profile.name} L{profile.level}"] += probability
                for flag in profile.flags:
                    flag_counts[flag] += probability
        result = MapResult(
            relpath, one(header_attrs, "name", path.name) or path.name,
            one(header_attrs, "region", "") or "", difficulty, count, xp, xp / count,
            hp, effective_hp, hp / count, damage / count, danger, respawn_seconds,
            clear_seconds, kills_hour, xp * clears_hour * reward_fraction,
            money, money * clears_hour * reward_fraction,
            loot.packages, loot.packages * clears_hour * reward_fraction,
            loot.gear, loot.consumables,
            max_monster_level, player_hit / count, player_hit_chance / count,
            player_attacks_second / count, player_damage_second / count,
            single_target_combat_seconds / count, expected_hit / count, hit_chance / count,
            attacks_second / count, damage_second / count, damage_clear,
            damage_clear / count,
            aggressive_spawns=aggressive_spawns,
            passive_spawns=passive_spawns,
            max_aggro_pack=max_aggro_pack,
            max_proximity_pack=max_proximity_pack,
            monsters=tuple(f"{name}×{amount:g}" for name, amount in monster_counts.most_common(8)),
            danger_flags=tuple(f"{flag}×{amount:g}" for flag, amount in flag_counts.most_common()),
            sources=tuple(sorted({spawn.source for spawn in spawns})),
            map_paths=(relpath,),
            active_clear_seconds=active_clear_seconds,
            mana_spent_clear=mana_spent,
            mana_rest_seconds=mana_rest_seconds,
            burst_kills=burst_kills,
            effective_targets_per_attack=effective_targets,
            expected_kills_lap=expected_kills_lap,
            expected_lap_seconds=expected_lap_seconds,
            spawn_availability=expected_kills_lap / count,
            spawn_points=tuple((relpath, spawn.x, spawn.y) for spawn in spawns),
            spawn_events=tuple((spawn.attempt_seconds, spawn.attempt_probability)
                               for spawn in spawns),
            attacks_clear=attacks_clear,
            reward_fraction=reward_fraction,
            competitor_count=sum(item.probability for item in competitors),
            contested_spawns=contested_spawns,
            maneuverability=maneuverability,
            walkable_fraction=walkable_fraction,
            open_tile_fraction=open_tile_fraction,
            clearance_fraction=clearance_fraction,
            aoe_pullability=aoe_pullability,
            arena_quality=arena_quality,
            encounter_packs=float(len(pack_sizes)),
            average_pack_size=count / len(pack_sizes),
            largest_pack_size=float(max(pack_sizes)),
            pack_target_capacity=pack_target_capacity,
            min_monster_level=min_monster_level,
            avg_monster_level=avg_monster_level,
        )
        self._apply_encounter(result, map_key, spawns, options, encounter)
        return result

    @staticmethod
    def _coordinate_key(result: MapResult) -> tuple[str, str, int, int, int] | None:
        path = Path(result.path)
        coordinates = LocationIndex.world_coordinates(path.name)
        if coordinates is None:
            return None
        prefix, x, y, z = coordinates
        return str(path.parent), prefix, x, y, z

    @staticmethod
    def _combine_circuit(members: list[MapResult], options: AnalysisOptions) -> MapResult:
        count = sum(member.spawns for member in members)
        effective_targets = sum(
            member.effective_targets_per_attack * member.spawns
            for member in members) / count
        xp = sum(member.xp_clear for member in members)
        hp = sum(member.hp_clear for member in members)
        effective_hp = sum(member.effective_hp_clear for member in members)
        damage_total = sum(member.avg_damage * member.spawns for member in members)
        player_hit_total = sum(
            member.avg_player_hit_damage * member.spawns for member in members)
        player_hit_chance_total = sum(
            member.avg_player_hit_chance * member.spawns for member in members)
        player_attacks_total = sum(
            member.avg_player_attacks_second * member.spawns for member in members)
        player_damage_second_total = sum(
            member.avg_player_damage_second * member.spawns for member in members)
        kill_seconds_total = sum(
            member.avg_kill_seconds * member.spawns for member in members)
        hit_damage_total = sum(member.avg_hit_damage * member.spawns for member in members)
        hit_chance_total = sum(member.avg_hit_chance * member.spawns for member in members)
        attacks_total = sum(member.avg_attacks_second * member.spawns for member in members)
        damage_second_total = sum(
            member.avg_damage_second * member.spawns for member in members)
        damage_clear = sum(member.damage_clear for member in members)
        danger_total = sum(member.danger * member.spawns for member in members)
        active_clear_seconds = sum(member.active_clear_seconds for member in members)
        attacks_clear = sum(member.attacks_clear for member in members)
        mana_spent = attacks_clear * options.mana_cost if options.simulate_mana else 0.0
        mana_rest_seconds = 0.0
        burst_kills = count
        damage_per_attack = damage_clear / attacks_clear if attacks_clear > 0.0 else 0.0
        pull = (attacks_clear / math.ceil(count / effective_targets),
                max(member.encounter_need for member in members))
        if FarmingAnalyzer._cycles(options, damage_per_attack):
            combat_seconds = attacks_clear * options.seconds_per_attack
            overhead_seconds = max(0.0, active_clear_seconds - combat_seconds)
            active_clear_seconds, mana_rest_seconds, burst_attacks = (
                FarmingAnalyzer._mana_cycle_timing(
                    attacks_clear, overhead_seconds, options, damage_per_attack, pull))
            average_attacks_kill = attacks_clear * effective_targets / count
            burst_kills = min(
                count,
                math.floor(burst_attacks / max(average_attacks_kill, 0.001)) *
                effective_targets)
        clear_seconds = active_clear_seconds + mana_rest_seconds
        respawn_rate = sum(
            member.spawns / member.respawn_seconds
            for member in members if math.isfinite(member.respawn_seconds)
        )
        respawn_seconds = math.inf if respawn_rate <= 0 else count / respawn_rate
        expected_kills_lap, expected_lap_seconds = FarmingAnalyzer._patrol_estimate(
            count, respawn_seconds, kill_seconds_total,
            len(members) * options.seconds_per_map, options, clear_seconds,
            effective_targets,
            tuple(event for member in members for event in member.spawn_events),
            damage_per_attack, pull)
        kills_hour = expected_kills_lap * 3600.0 / expected_lap_seconds
        clears_hour = kills_hour / count
        money = sum(member.money_clear for member in members)
        loot = sum(member.loot_clear for member in members)
        rewarded_xp = sum(
            member.xp_clear * member.reward_fraction for member in members)
        rewarded_money = sum(
            member.money_clear * member.reward_fraction for member in members)
        rewarded_loot = sum(
            member.loot_clear * member.reward_fraction for member in members)
        reward_fraction = rewarded_xp / xp if xp > 0.0 else 1.0
        paths = tuple(member.path for member in members)
        names = {member.name for member in members}
        regions = {member.region for member in members}
        monster_counts: Counter[str] = Counter()
        flag_counts: Counter[str] = Counter()
        for member in members:
            for rendered in member.monsters:
                label, separator, amount = rendered.rpartition("×")
                monster_counts[label if separator else rendered] += (
                    _number(amount, 1.0) if separator else 1.0)
            for rendered in member.danger_flags:
                label, separator, amount = rendered.rpartition("×")
                flag_counts[label if separator else rendered] += (
                    _number(amount, 1.0) if separator else 1.0)
        return MapResult(
            path="circuit[" + " + ".join(Path(path).name for path in paths) + "]",
            name=(members[0].name if len(names) == 1 else "Adjacent-map") + " circuit",
            region=members[0].region if len(regions) == 1 else "mixed",
            difficulty=max(member.difficulty for member in members),
            spawns=count, xp_clear=xp, avg_xp=xp / count,
            hp_clear=hp, effective_hp_clear=effective_hp, avg_hp=hp / count,
            avg_damage=damage_total / count, danger=danger_total / count,
            respawn_seconds=respawn_seconds, clear_seconds=clear_seconds,
            kills_hour=kills_hour, xp_hour=rewarded_xp * clears_hour,
            money_clear=money, money_hour=rewarded_money * clears_hour,
            loot_clear=loot, loot_hour=rewarded_loot * clears_hour,
            gear_clear=sum(member.gear_clear for member in members),
            consumables_clear=sum(member.consumables_clear for member in members),
            max_monster_level=max(member.max_monster_level for member in members),
            avg_player_hit_damage=player_hit_total / count,
            avg_player_hit_chance=player_hit_chance_total / count,
            avg_player_attacks_second=player_attacks_total / count,
            avg_player_damage_second=player_damage_second_total / count,
            avg_kill_seconds=kill_seconds_total / count,
            avg_hit_damage=hit_damage_total / count,
            avg_hit_chance=hit_chance_total / count,
            avg_attacks_second=attacks_total / count,
            avg_damage_second=damage_second_total / count,
            damage_clear=damage_clear,
            avg_damage_taken=damage_clear / count,
            aggressive_spawns=sum(
                member.aggressive_spawns for member in members),
            passive_spawns=sum(member.passive_spawns for member in members),
            max_aggro_pack=max(member.max_aggro_pack for member in members),
            max_proximity_pack=max(
                member.max_proximity_pack for member in members),
            monsters=tuple(
                f"{name}×{amount:g}" for name, amount in monster_counts.most_common(12)),
            danger_flags=tuple(
                f"{name}×{amount:g}" for name, amount in flag_counts.most_common()),
            sources=tuple(sorted(set(
                item for member in members for item in member.sources))),
            map_paths=tuple(
                path for member in members for path in member.map_paths),
            active_clear_seconds=active_clear_seconds,
            mana_spent_clear=mana_spent,
            mana_rest_seconds=mana_rest_seconds,
            burst_kills=burst_kills,
            effective_targets_per_attack=effective_targets,
            expected_kills_lap=expected_kills_lap,
            expected_lap_seconds=expected_lap_seconds,
            spawn_availability=expected_kills_lap / count,
            spawn_points=tuple(
                point for member in members for point in member.spawn_points),
            spawn_events=tuple(
                event for member in members for event in member.spawn_events),
            attacks_clear=attacks_clear,
            reward_fraction=reward_fraction,
            competitor_count=sum(member.competitor_count for member in members),
            contested_spawns=sum(member.contested_spawns for member in members),
            maneuverability=sum(
                member.maneuverability * member.spawns for member in members) / count,
            walkable_fraction=sum(
                member.walkable_fraction * member.spawns for member in members) / count,
            open_tile_fraction=sum(
                member.open_tile_fraction * member.spawns for member in members) / count,
            clearance_fraction=sum(
                member.clearance_fraction * member.spawns for member in members) / count,
            aoe_pullability=sum(
                member.aoe_pullability * member.spawns for member in members) / count,
            arena_quality=sum(
                member.arena_quality * member.spawns for member in members) / count,
            encounter_packs=sum(member.encounter_packs for member in members),
            average_pack_size=count / sum(
                member.encounter_packs for member in members),
            largest_pack_size=max(member.largest_pack_size for member in members),
            pack_target_capacity=sum(
                member.pack_target_capacity * member.spawns for member in members) / count,
            min_monster_level=min(member.min_monster_level for member in members),
            avg_monster_level=sum(
                member.avg_monster_level * member.spawns for member in members) / count,
            **FarmingAnalyzer._combine_encounters(members, count),
        )

    @staticmethod
    def _combine_encounters(members: list[MapResult], count: float) -> dict:
        """A circuit is rated by its hardest member map.

        Every pull, pack, need, safety and reason field comes from that one
        member (lowest encounter safety, then highest need), so they describe
        the same map. Spawn counts, density, doorways and seam spawns are
        circuit-wide totals or averages.
        """
        hardest = min(members, key=lambda member: (
            member.encounter_safety, -member.encounter_need,
            -member.encounter_worst_need, member.path))
        return {
            "encounter_style": members[0].encounter_style,
            "encounter_applied": members[0].encounter_applied,
            "expected_pack": hardest.expected_pack,
            "mean_expected_pack": sum(
                member.mean_expected_pack * member.spawns for member in members) / count,
            "worst_pack": hardest.worst_pack,
            "encounter_need": hardest.encounter_need,
            "encounter_worst_need": hardest.encounter_worst_need,
            "encounter_safety": hardest.encounter_safety,
            "encounter_expected_safety": hardest.encounter_expected_safety,
            "encounter_worst_safety": hardest.encounter_worst_safety,
            "encounter_pull": hardest.encounter_pull,
            "encounter_reasons": tuple(
                f"{Path(hardest.path).name}: {line}" for line in hardest.encounter_reasons),
            "wanderer_spawns": sum(member.wanderer_spawns for member in members),
            "caster_spawns": sum(member.caster_spawns for member in members),
            "ranged_spawns": sum(member.ranged_spawns for member in members),
            "linking_spawns": sum(member.linking_spawns for member in members),
            "spawn_density": sum(
                member.spawn_density * member.spawns for member in members) / count,
            "doorways": sum(member.doorways for member in members),
            "seam_spawns": sum(member.seam_spawns for member in members),
        }

    def _circuits(self, maps: list[MapResult], options: AnalysisOptions) -> list[MapResult]:
        if options.circuit_size < 2:
            return []
        by_grid: dict[tuple[str, str, int, int, int], MapResult] = {}
        for result in maps:
            key = self._coordinate_key(result)
            if key is not None:
                by_grid[key] = result
        neighbors: dict[str, set[str]] = {result.path: set() for result in maps}
        by_path = {result.path: result for result in maps}
        for key, result in by_grid.items():
            parent, prefix, x, y, z = key
            for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                other = by_grid.get((parent, prefix, x + dx, y + dy, z))
                if other is None or other.name != result.name or other.region != result.region:
                    continue
                neighbors[result.path].add(other.path)
        seen: set[frozenset[str]] = set()
        generated: dict[frozenset[str], MapResult] = {}
        frontier = {frozenset((path,)) for path, linked in neighbors.items() if linked}
        for _size in range(2, options.circuit_size + 1):
            next_frontier: set[frozenset[str]] = set()
            for group in frontier:
                candidates = set().union(*(neighbors[path] for path in group)) - set(group)
                for candidate in candidates:
                    expanded = group | {candidate}
                    if len(expanded) != _size or expanded in seen:
                        continue
                    seen.add(expanded)
                    next_frontier.add(expanded)
                    members = sorted((by_path[path] for path in expanded), key=lambda item: item.path)
                    generated[expanded] = self._combine_circuit(members, options)
            frontier = next_frontier
        maximal = []
        for group, result in generated.items():
            can_expand = set().union(*(neighbors[path] for path in group)) - set(group)
            if len(group) == options.circuit_size or not can_expand:
                maximal.append(result)
        return maximal

    @staticmethod
    def _score(results: list[MapResult], options: AnalysisOptions) -> list[MapResult]:
        if not results:
            return []
        maxima = {
            "xp": max(result.xp_hour for result in results) or 1.0,
            "money": max(result.money_hour for result in results) or 1.0,
            "loot": max(result.loot_hour for result in results) or 1.0,
        }
        finite_dangers = [result.danger for result in results if math.isfinite(result.danger)]
        safest = min(finite_dangers) if finite_dangers else 1.0
        if options.max_health <= 0.0:
            # Without a health bar, encounter safety is relative to the
            # cheapest pull of the scan, like the per-monster danger.
            def reference(attr: str) -> float:
                needs = [getattr(result, attr) for result in results
                         if math.isfinite(getattr(result, attr)) and getattr(result, attr) > 0.0]
                return min(needs) if needs else 1.0

            least, least_worst = reference("encounter_need"), reference("encounter_worst_need")
            for result in results:
                result.encounter_expected_safety = (
                    min(1.0, least / result.encounter_need) if result.encounter_need > 0.0
                    else 1.0)
                result.encounter_worst_safety = (
                    min(1.0, least_worst / result.encounter_worst_need)
                    if result.encounter_worst_need > 0.0 else 1.0)
                result.encounter_safety = enc.blended_safety(
                    result.encounter_expected_safety, result.encounter_worst_safety)
        for result in results:
            if options.max_health > 0.0:
                result.health_clear_fraction = result.damage_clear / options.max_health
                result.survivable_kills = (
                    options.max_health / result.avg_damage_taken
                    if result.avg_damage_taken > 0.0 else math.inf)
                # Survivability is governed by the largest simultaneous room
                # pull, not every monster along a route that offers safe space
                # between encounters. The optional overlap simulation has
                # already folded pack exposure into danger.
                encounter_multiplier = (
                    1.0 if options.simulate_multiple_enemies else
                    max(result.max_aggro_pack,
                        result.effective_targets_per_attack, 1.0))
                encounter_danger = result.danger * encounter_multiplier
                safety = (min(1.0, options.max_health /
                              max(encounter_danger, 0.001))
                          if math.isfinite(encounter_danger) else 0.0)
            else:
                safety = (min(1.0, safest / max(result.danger, 0.001))
                          if math.isfinite(result.danger) else 0.0)
            if options.combat_style and options.model_encounters:
                # The style-aware encounter replaces the saturated
                # danger x pack estimate when it is the stricter of the two.
                safety = min(safety, result.encounter_safety)
            result.spot_safety_score = safety
            if result.approach_status == "path":
                # Approach maps use the same health budget, or the same
                # least-dangerous-spot reference, as the spot itself.
                reference = (options.max_health if options.max_health > 0.0
                             else safest)
                result.approach_safety_score = (
                    min(1.0, reference / max(result.approach_danger, 0.001))
                    if math.isfinite(result.approach_danger) else 0.0)
                safety = min(safety, result.approach_safety_score)
            elif (result.approach_status == "unreachable" and
                  options.unreachable_approach_safety is not None):
                result.approach_safety_score = options.unreachable_approach_safety
                safety = min(safety, result.approach_safety_score)
            result.safety_score = safety
            components = {
                "xp": result.xp_hour / maxima["xp"],
                "money": result.money_hour / maxima["money"],
                "loot": result.loot_hour / maxima["loot"],
                "safety": safety,
                "maneuverability": result.maneuverability,
            }
            if options.ranking in components:
                result.score = 100.0 * components[options.ranking]
            else:
                result.score = 100.0 * (
                    0.40 * components["xp"] + 0.15 * components["money"] +
                    0.10 * components["loot"] + 0.25 * safety +
                    0.10 * components["maneuverability"])
        return sorted(results, key=lambda result: result.score, reverse=True)

    def scan(self, options: AnalysisOptions) -> list[MapResult]:
        self.rejections = []
        self._rest_capped: set[str] = set()
        matcher = re.compile(options.path_pattern, re.IGNORECASE) if options.path_pattern else None
        results = []
        for path in source_map_files(self.map_root):
            relative = str(path.relative_to(self.root))
            if matcher and matcher.search(relative) is None:
                continue
            location = self.locations.maps.get(relative)
            if (location is not None and
                    self.locations.region_is_excluded(
                        location.region, options.excluded_regions)):
                self.rejections.append((relative, f"excluded region {location.region}"))
                continue
            result = self.analyze_map(path, options)
            if result is not None:
                results.append(result)
        circuits = self._circuits(results, options)
        combined = results + circuits
        for result in combined:
            self._apply_route_timing(result, options)
        combined = [result for result in combined if math.isfinite(result.score)]
        for result in combined:
            result.location, result.nearby_landmarks = self.locations.describe(
                result.map_paths, result.region, result.name)
            self._apply_approach(result, options)
        if self._rest_capped:
            self.source_warnings.add(
                f"--rest-health {options.rest_health:g} cannot be honoured on "
                f"{len(self._rest_capped)} spot(s): one pull costs more than the bar "
                "allows above it, so she rests to full before each pull instead")
        return self._score(combined, options)
