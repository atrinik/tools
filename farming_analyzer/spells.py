"""Server spell table, cone hits and regeneration constants.

The analyzer reads these from the classic server source on every run and
mirrors the code that uses them; nothing here is copied from the server.

- ``include/spellist.h`` ``spells[]`` gives each spell's base cost
  (``sp``), cast time (``time``), base damage (``bdam``), base duration or
  range (``bdur``) and the archetype it creates.
- A spell whose archetype has ``type 88`` (``CONE``, ``include/define.h``)
  is cast by ``cast_cone()`` (``server/spell_util.c``) with strength
  ``bdur``. ``propagation_cone()`` gives the caster's own tile that
  strength, and ``expand()`` (``server/propagation.c``) creates each ring's
  fire tiles with the parent's hp. Each tile's ``process_func()``
  (``types/cone.c``) hits everything on its tile every tick, then loses
  2 hp and is destroyed below zero; on its first tick it expands with
  ``hp + 1`` (``propagation_expand()``). Ring ``k`` therefore starts at
  ``strength + 1 - k`` hp and hits a monster standing in it
  ``hp // 2 + 1`` times. At strength 5 that is 3, 3, 2, 2 and 1 hits in
  rings 1 to 5; ring 5 dies before it can expand.
- ``player_do_some_living()`` (``types/player.c``) regenerates HP and mana
  through ``get_regen_value(speed, rate)`` with ``PLAYER_REGEN_HP_RATE``
  and ``PLAYER_REGEN_SP_RATE``, and multiplies both speeds by the
  Meditation modifier ``1 + seconds out of combat / PLAYER_REGEN_MODIFIER``
  up to ``PLAYER_REGEN_MODIFIER_MAX`` (``include/player.h``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SpellEntry:
    """One row of the server's ``spells[]`` table."""

    name: str
    sp: int
    time: int
    bdam: int
    bdur: int
    ldam: int
    ldur: int
    spl: int
    archetype: str


# Field positions in a spells[] initializer: id, name, sp, time, scrolls,
# charges, range, value_mul, bdam, bdur, ldam, ldur, spl, sound, spell_use,
# flags, path, archname, ... (struct spell_struct, include/spells.h).
_NAME, _SP, _TIME, _BDAM, _BDUR, _LDAM, _LDUR, _SPL, _ARCH = 1, 2, 3, 8, 9, 10, 11, 12, 17


def _split_fields(entry: str) -> list[str]:
    """Top-level comma-separated fields of one C initializer."""
    fields: list[str] = []
    current = ""
    quoted = False
    for character in entry:
        if character == '"':
            quoted = not quoted
        if character == "," and not quoted:
            fields.append(current.strip())
            current = ""
            continue
        current += character
    if current.strip():
        fields.append(current.strip())
    return fields


def _integer(text: str) -> int:
    match = re.fullmatch(r"\s*(-?\d+)\s*", text)
    return int(match.group(1)) if match else 0


def read_spell_entries(server_root: Path) -> dict[str, SpellEntry]:
    """Every spell of ``include/spellist.h`` by case-folded name; {} when absent."""
    path = server_root / "include" / "spellist.h"
    if not path.is_file():
        return {}
    source = re.sub(r"/\*.*?\*/|//[^\n]*", "", path.read_text(errors="replace"), flags=re.S)
    start = source.find("spells[NROFREALSPELLS]")
    if start < 0:
        return {}
    body = source[source.find("{", start) + 1:source.find("};", start)]
    entries: dict[str, SpellEntry] = {}
    for match in re.finditer(r"\{([^{}]*)\}", body):
        fields = _split_fields(match.group(1))
        if len(fields) <= _ARCH:
            continue
        name = fields[_NAME].strip('"')
        archetype = fields[_ARCH]
        entries[name.casefold()] = SpellEntry(
            name=name, sp=_integer(fields[_SP]), time=_integer(fields[_TIME]),
            bdam=_integer(fields[_BDAM]), bdur=_integer(fields[_BDUR]),
            ldam=_integer(fields[_LDAM]), ldur=_integer(fields[_LDUR]),
            spl=_integer(fields[_SPL]),
            archetype="" if archetype == "NULL" else archetype.strip('"'))
    return entries


def cone_hits(strength: int, ring: int) -> int:
    """Hits a cone of ``strength`` lands on a monster standing in ``ring``.

    Ring ``k`` (Chebyshev distance from the caster, 1 for adjacent) is
    created with ``strength + 1 - k`` hp and hits on every tick until its hp
    drops below zero, losing 2 per tick (``types/cone.c`` ``process_func``,
    ``server/propagation.c`` ``propagation_cone`` and ``expand``). The
    caster's own tile carries no fire. Ring 1 always exists (the caster's
    tile expands once, the radius being ``strength + 1``); a later ring only
    while its parent survives its first tick, so none beyond ``strength``.
    A negative strength casts nothing (``propagation_cone``).
    """
    if strength < 0 or not 1 <= ring <= max(1, strength):
        return 0
    return (strength + 1 - ring) // 2 + 1


def level_damage(level: float) -> float:
    """``LEVEL_DAMAGE()`` (``include/living.h``): spell and arrow damage
    by the attacker's level."""
    return 0.75 + level * 0.25 if level > 0 else 1.0


def full_hit_reach(strength: int) -> int:
    """The farthest ring that still takes a cone's most hits (its first ring's)."""
    most = cone_hits(strength, 1)
    reach = 0
    for ring in range(1, max(1, strength) + 1):
        if cone_hits(strength, ring) == most:
            reach = ring
    return reach


@dataclass(frozen=True)
class SpellModel:
    """How one cast of the character's spell damages a monster."""

    name: str
    cone: bool
    strength: int
    cast_distance: int
    hits_per_cast: int
    # Share of a cast's damage that the other monsters of an AoE pull take
    # relative to the target: they stand one ring further back on average.
    extra_target_share: float
    # The effect archetype's attack type (the analyzer's names; "" when it
    # has none it models) and the server ticks a cast holds the action
    # timer: the casting skill's time plus the spell's (request.c).
    attack: str = ""
    cast_ticks: int = 0


def spell_model(entry: SpellEntry, cone: bool, cast_distance: int | None) -> SpellModel:
    """Resolve the hits a cast lands on its target at ``cast_distance``.

    A cone's default distance is its full-hit reach (ring 2 at strength 5):
    the farthest ring that still takes the most hits, which keeps a slower
    melee monster a step away. Other spells hit their target once.
    Raises ValueError for a cone distance outside its rings.
    """
    if not cone:
        return SpellModel(entry.name, False, 0, 0, 1, 1.0)
    strength = entry.bdur
    distance = full_hit_reach(strength) if cast_distance is None else cast_distance
    hits = cone_hits(strength, distance)
    if hits <= 0:
        raise ValueError(
            f"{entry.name} reaches rings 1 to {max(1, strength)}; cast distance "
            f"{distance} is outside it")
    behind = cone_hits(strength, distance + 1)
    return SpellModel(entry.name, True, strength, distance, hits, behind / hits)


@dataclass(frozen=True)
class RegenConstants:
    """``include/player.h`` regeneration constants (server defaults if absent)."""

    hp_rate: float = 2000.0
    sp_rate: float = 1200.0
    modifier: float = 10.0
    modifier_max: float = 10.0


def read_skill_time(server_root: Path, skill: str = "wizardry spells") -> int | None:
    """A skill's action time in ticks from ``include/skillist.h``, or None."""
    path = server_root / "include" / "skillist.h"
    if not path.is_file():
        return None
    match = re.search(rf'"{re.escape(skill)}"\s*,\s*[^,]+,\s*(\d+)\s*\}}',
                      path.read_text(errors="replace"))
    return int(match.group(1)) if match else None


def read_regen_constants(server_root: Path) -> tuple[RegenConstants, bool]:
    """The regeneration constants and whether all four were read."""
    path = server_root / "include" / "player.h"
    defaults = RegenConstants()
    if not path.is_file():
        return defaults, False
    source = path.read_text(errors="replace")
    values = {}
    for name, attribute in (("PLAYER_REGEN_HP_RATE", "hp_rate"),
                            ("PLAYER_REGEN_SP_RATE", "sp_rate"),
                            ("PLAYER_REGEN_MODIFIER", "modifier"),
                            ("PLAYER_REGEN_MODIFIER_MAX", "modifier_max")):
        match = re.search(rf"^#define\s+{name}\s+([\d.]+)", source, re.MULTILINE)
        if match:
            values[attribute] = float(match.group(1))
    return RegenConstants(**values), len(values) == 4
