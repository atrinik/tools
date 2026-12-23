"""Data models shared by farming analysis and presentation."""

import math
from dataclasses import dataclass, field

from .treasure import Loot


@dataclass
class MonsterProfile:
    archetype: str
    name: str
    level: int
    xp: float
    hp: float
    effective_hp: float
    player_hit_damage: float
    player_hit_chance: float
    player_attacks_second: float
    player_damage_second: float
    kill_seconds: float
    damage: float
    expected_hit_damage: float
    hit_chance: float
    attacks_second: float
    damage_second: float
    damage_taken: float
    danger: float
    aggro_radius: int
    loot: Loot
    flags: tuple[str, ...]
    attacks_to_kill: float = 0.0
    # Encounter-model inputs that do not depend on level: stats.Int, the
    # faction used for ally signals, movement in tiles per second while
    # fighting and while idle, the random_move limits (-1 = unbounded,
    # None = does not wander), melee attack types, and spells with the
    # attack types of what they cast.
    intelligence: int = 0
    faction: str = ""
    engaged_speed: float = 0.0
    idle_speed: float = 0.0
    wander: tuple[int, int] | None = None
    attack_types: tuple[str, ...] = ()
    spells: tuple[str, ...] = ()
    spell_types: tuple[str, ...] = ()
    # Spell and arrow damage per second it deals from range, the damage of
    # one volley (_ranged_threat), and the flat charge (HP) that stands for
    # them in ``danger``.
    ranged_damage_second: float = 0.0
    ranged_volley: float = 0.0
    ranged_charge: float = 0.0


@dataclass
class SpawnProfile:
    candidates: tuple[tuple[float, MonsterProfile], ...]
    respawn_seconds: float
    source: str
    x: int = 0
    y: int = 0
    aggressive_probability: float = 0.0
    attempt_seconds: float = math.inf
    attempt_probability: float = 0.0
    # Spawn points sharing a ``title`` always answer each other's signals.
    link_group: str = ""

    def weighted(self, attr: str) -> float:
        return sum(probability * getattr(profile, attr) for probability, profile in self.candidates)

    @property
    def loot(self) -> Loot:
        result = Loot()
        for probability, profile in self.candidates:
            result += probability * profile.loot
        return result


@dataclass(frozen=True)
class CompetitorProfile:
    x: int
    y: int
    aggro_radius: float
    probability: float


@dataclass
class MapResult:
    path: str
    name: str
    region: str
    difficulty: int
    spawns: float
    xp_clear: float
    avg_xp: float
    hp_clear: float
    effective_hp_clear: float
    avg_hp: float
    avg_damage: float
    danger: float
    respawn_seconds: float
    clear_seconds: float
    kills_hour: float
    xp_hour: float
    money_clear: float
    money_hour: float
    loot_clear: float
    loot_hour: float
    gear_clear: float
    consumables_clear: float
    max_monster_level: int
    avg_player_hit_damage: float
    avg_player_hit_chance: float
    avg_player_attacks_second: float
    avg_player_damage_second: float
    avg_kill_seconds: float
    avg_hit_damage: float
    avg_hit_chance: float
    avg_attacks_second: float
    avg_damage_second: float
    damage_clear: float
    avg_damage_taken: float
    aggressive_spawns: float = 0.0
    passive_spawns: float = 0.0
    max_aggro_pack: float = 0.0
    max_proximity_pack: float = 0.0
    score: float = 0.0
    monsters: tuple[str, ...] = ()
    danger_flags: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    map_paths: tuple[str, ...] = ()
    location: str = ""
    nearby_landmarks: tuple[str, ...] = ()
    active_clear_seconds: float = 0.0
    mana_spent_clear: float = 0.0
    mana_rest_seconds: float = 0.0
    burst_kills: float = 0.0
    effective_targets_per_attack: float = 1.0
    health_clear_fraction: float = 0.0
    survivable_kills: float = math.inf
    expected_kills_lap: float = 0.0
    expected_lap_seconds: float = 0.0
    spawn_availability: float = 0.0
    route_steps: int = 0
    route_seconds: float = 0.0
    spawn_points: tuple[tuple[str, int, int], ...] = ()
    safety_score: float = 0.0
    spawn_events: tuple[tuple[float, float], ...] = ()
    attacks_clear: float = 0.0
    reward_fraction: float = 1.0
    competitor_count: float = 0.0
    contested_spawns: float = 0.0
    maneuverability: float = 1.0
    walkable_fraction: float = 1.0
    open_tile_fraction: float = 1.0
    clearance_fraction: float = 1.0
    aoe_pullability: float = 1.0
    arena_quality: float = 1.0
    encounter_packs: float = 1.0
    average_pack_size: float = 1.0
    largest_pack_size: float = 1.0
    pack_target_capacity: float = 1.0
    min_monster_level: int = 0
    avg_monster_level: float = 0.0
    # Approach: the least dangerous authored path from an origin (surface
    # world tile, savebed map, or --approach-origin) to the spot's maps.
    spot_safety_score: float = 0.0
    approach_status: str = "disabled"
    approach_origin: str = ""
    approach_maps: tuple[str, ...] = ()
    approach_danger: float = 0.0
    approach_safety_score: float = 1.0
    approach_worst_map: str = ""
    approach_danger_flags: tuple[str, ...] = ()
    approach_unknown: bool = False
    # Encounter model (see encounter.py and the README). ``encounter_style``
    # names the combat style the fields describe; ``encounter_applied`` says
    # whether --combat-style made it part of safety_score.
    encounter_style: str = ""
    encounter_applied: bool = False
    expected_pack: float = 0.0
    mean_expected_pack: float = 0.0
    worst_pack: float = 0.0
    encounter_need: float = 0.0
    encounter_worst_need: float = 0.0
    encounter_safety: float = 1.0
    encounter_expected_safety: float = 1.0
    encounter_worst_safety: float = 1.0
    encounter_pull: tuple[str, int, int] = ("", 0, 0)
    encounter_reasons: tuple[str, ...] = ()
    wanderer_spawns: float = 0.0
    caster_spawns: float = 0.0
    ranged_spawns: float = 0.0
    linking_spawns: float = 0.0
    spawn_density: float = 0.0
    doorways: int = 0
    seam_spawns: int = 0


@dataclass(frozen=True)
class AnalysisOptions:
    player_level: int
    dps: float
    seconds_per_kill: float
    seconds_per_map: float
    shop_sell_fraction: float
    at_minute: int
    attack_type: str
    minimum_spawns: int
    minimum_xp_fraction: float
    max_level_gap: int
    circuit_size: int
    path_pattern: str | None
    include_static: bool
    character_level: int
    player_ac: int
    player_protections: tuple[tuple[str, int], ...]
    melee_damage: int | None
    weapon_class: int | None
    weapon_speed: float | None
    weapon_class_range: int
    player_attacks: tuple[tuple[str, int], ...]
    max_aggro_pack: int = 0
    targets_per_attack: int = 1
    mana_cost: float = 0.0
    attack_delay: float = 0.0
    mana_regen: float = 0.0
    max_mana: float = 0.0
    mana_crystal: float = 0.0
    excluded_regions: tuple[str, ...] = ()
    damage_per_attack: float = 0.0
    meditation: bool = False
    max_health: float = 0.0
    character_speed: float = 0.0
    aoe_radius: int = 0
    simulate_multiple_enemies: bool = False
    ranking: str = "balanced"
    meditation_delay: float = 0.0
    server_tick_seconds: float = 0.125
    model_npc_contention: bool = True
    model_maneuverability: bool = True
    minimum_maneuverability: float = 0.0
    passive_pull_efficiency: float = 0.20
    group_results: bool = True
    group_level_span: int = 10
    model_approach: bool = True
    approach_origins: tuple[str, ...] = ()
    max_approach_maps: int = 16
    approach_origins_only: bool = False
    unreachable_approach_safety: float | None = None
    # Encounter model: the character's combat style (empty keeps the
    # pre-encounter safety_score), healing per second while fighting, and
    # kiting distance in tiles.
    combat_style: str = ""
    healing_per_second: float = 0.0
    kite_distance: int = 4
    model_encounters: bool = True
    # Server spell model (spells.py, --spell): the spell, the mean damage of
    # one of its hits, the tiles to its target when cast, the hits a cast
    # lands there (damage_per_attack is damage_per_hit x hits_per_cast), and
    # the share of that damage an AoE pull's other monsters take.
    spell: str = ""
    damage_per_hit: float = 0.0
    cast_distance: int = 0
    hits_per_cast: int = 1
    extra_target_share: float = 1.0
    # Native mana that attacks never spend (kept for heals).
    mana_reserve: float = 0.0
    # Health share under which the character will not start a pull (it
    # rests first); 0 rests only when the next attack cannot be survived.
    rest_health: float = 0.0
    # Health: base regeneration per second as the client displays it (0
    # leaves health out of the rest cycle), and a heal spell: HP per cast,
    # mana per cast, seconds of the action timer per cast, and the mana a
    # pull may spend on heals.
    health_regen: float = 0.0
    heal_amount: float = 0.0
    heal_cost: float = 0.0
    heal_delay: float = 0.0
    heal_mana: float = 0.0
    # include/player.h regeneration constants (spells.RegenConstants).
    regen_hp_rate: float = 2000.0
    regen_sp_rate: float = 1200.0
    regen_modifier: float = 10.0
    regen_modifier_max: float = 10.0
    # A second combat skill that deals part of each kill's damage (for
    # example melee after mana runs out): its level and its average share of
    # the damage. The server splits kill XP between the skills by damage
    # share, each at its own level (attack.c award_kill_exp). A share of 0
    # leaves every kill to ``player_level``.
    secondary_skill_level: int = 0
    secondary_damage_share: float = 0.0

    # Pull downtime: rest to full mana (and health, when modelled) before
    # every pull instead of only when the next attack cannot be paid, so
    # Meditation's ramp restarts at each rest; and tiles walked per pull
    # beyond the spawn patrol (luring the pack and kiting it back), each
    # costing a move at ``character_speed``.
    rest_each_pull: bool = False
    pull_walk_tiles: int = 0

    @property
    def kill_xp_contributions(self) -> tuple[tuple[int, float], ...]:
        """``(skill level, damage share)`` of each skill that damages a kill."""
        if self.secondary_damage_share <= 0.0:
            return ((self.player_level, 1.0),)
        return ((self.player_level, 1.0 - self.secondary_damage_share),
                (self.secondary_skill_level, self.secondary_damage_share))

    @property
    def heal_casts(self) -> int:
        """Heal casts one pull can pay for from ``heal_mana``."""
        if self.heal_amount <= 0.0 or self.heal_cost <= 0.0:
            return 0
        return int(self.heal_mana // self.heal_cost)

    @property
    def simulate_health(self) -> bool:
        return self.health_regen > 0.0 and self.max_health > 0.0

    @property
    def simulate_melee(self) -> bool:
        return (self.melee_damage is not None and self.weapon_class is not None and
                self.weapon_speed is not None)

    @property
    def simulate_mana(self) -> bool:
        return self.mana_cost > 0.0

    @property
    def mana_use_second(self) -> float:
        return self.mana_cost * self.attack_rate

    @property
    def attack_rate(self) -> float:
        return 1.0 / self.attack_delay if self.attack_delay > 0.0 else 0.0

    @property
    def seconds_per_attack(self) -> float:
        """Seconds per paid attack: the cast or attack delay, else the swing."""
        if self.attack_delay > 0.0:
            return self.attack_delay
        if self.simulate_melee and self.weapon_speed:
            return float(self.weapon_speed)
        return 0.0

    @property
    def pull_walk_seconds(self) -> float:
        """Seconds of ``pull_walk_tiles`` moves per pull: a move takes one
        server tick at displayed speed 1, the route model's tile time."""
        if self.pull_walk_tiles <= 0 or self.character_speed <= 0.0:
            return 0.0
        return self.pull_walk_tiles * self.server_tick_seconds / self.character_speed

    @property
    def stored_mana(self) -> float:
        return self.max_mana + self.mana_crystal
