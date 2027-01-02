"""Conquerors of Wraeclast battle simulator and optimal 2x4 placement solver.

Grid indexing (same for both Player and Enemy):
  Frontline (row 0, adjacent to canal): slots 0, 1, 2, 3  (col 0..3, top-left -> bottom-right)
  Backline  (row 1, behind frontline):  slots 4, 5, 6, 7  (col 0..3, directly behind 0..3)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import permutations
import math
import os
import time
from typing import Iterable, Sequence

import numpy as np

from vb_troops import Troop

NUM_SLOTS = 8
NUM_COLS = 4

SLOT_LABELS: tuple[str, ...] = (
    "Front 1", "Front 2", "Front 3", "Front 4",
    "Back 1", "Back 2", "Back 3", "Back 4",
)
SHORT_SLOT_LABELS: tuple[str, ...] = ("F1", "F2", "F3", "F4", "B1", "B2", "B3", "B4")

# Precomputed orthogonal neighbors on a side's own 2x4 grid.
ADJACENT_SLOTS: tuple[tuple[int, ...], ...] = tuple(
    tuple(
        nr * NUM_COLS + nc
        for nr, nc in ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1))
        if 0 <= nr < 2 and 0 <= nc < NUM_COLS
    )
    for r in range(2) for c in range(NUM_COLS)
)

# Precomputed aligned ally slots (same column / lane, excluding self).
# Verified from live PoE2 battlefield chevrons: Wardrum Kin inspires its own column (front & back, including itself).
ALIGNED_SLOTS: tuple[tuple[int, ...], ...] = tuple(
    ((1 - r) * NUM_COLS + c,)
    for r in range(2) for c in range(NUM_COLS)
)


@lru_cache(maxsize=128)
def _calibrated_base_stats(tr: Troop) -> tuple[float, float]:
    """Calibrate raw poe2db per-hit life/damage toward GGG's balanced Power rating.

    poe2db lists single-hit stats without attack speed, AoE cleave, or melee crowding, which
    previously inflated melee swarms 4x-8x per Power over ranged casters and Gargantuan beasts.
    Blending 85% Power-calibrated strength with 15% raw stats preserves each unit's tankiness
    ratio (HP/DMG) while making close-Power battles match real PoE2 attrition.
    """
    raw_hp = max(1.0, float(tr.life))
    raw_dmg = max(1.0, float(tr.damage))
    raw_cs = math.sqrt(raw_hp * raw_dmg)
    has_aura = (
        tr.aura_endurance
        or tr.aura_inspired
        or tr.aura_invigorated
        or tr.aura_intangible
        or tr.empower_fire
        or tr.empower_lightning
        or tr.aura_no_block
        or tr.aura_siphon
        or tr.daze_close
        or tr.daze_distant
    )
    budget = 1.20 if tr.always_removed else (0.82 if has_aura else 1.0)
    target_cs = 22.0 * max(1.0, float(tr.power)) * budget
    cal_cs = (target_cs ** 0.85) * (raw_cs ** 0.15)
    scale = cal_cs / max(1e-6, raw_cs)
    return raw_hp * scale, raw_dmg * scale

# Column order of targets sorted by horizontal distance from each column.
COL_DISTANCE_ORDER: tuple[tuple[int, ...], ...] = tuple(
    tuple(sorted(range(NUM_COLS), key=lambda c2: (abs(c2 - c), c2)))
    for c in range(NUM_COLS)
)

OBJECTIVE_PRESERVE = "preserve"
OBJECTIVE_MAX_WIN = "max_win"

MIN_MC_SIMULATIONS = 10_000
MAX_MC_SIMULATIONS = 1_000_000
DEFAULT_MC_SIMULATIONS = 50_000

TIER_NAMES: tuple[str, ...] = ("Regular", "Veteran", "Elite")
TIER_MULTIPLIERS: tuple[float, ...] = (1.0, 1.5, 2.0)


@dataclass(frozen=True)
class Squad:
    """One deployable stack of identical troops."""

    troop: Troop
    count: int
    roster_index: int = -1   # 0..7 slot in active YOUR ARMY / Battlefield roster
    tier: int = 0            # 0 = Regular (1.0x), 1 = Veteran (+50%), 2 = Elite (+100%)
    source: str = "army"     # "army" or "reserve"
    reserve_index: int = -1  # 0..31 slot index in RESERVE TROOPS grid when source == "reserve"
    tier_mult: float = field(init=False, repr=False, compare=False, hash=False)
    unit_power: float = field(init=False, repr=False, compare=False, hash=False)
    total_power: int = field(init=False, repr=False, compare=False, hash=False)
    total_gold: int = field(init=False, repr=False, compare=False, hash=False)
    _base_hp_tot: float = field(init=False, repr=False, compare=False, hash=False)
    _base_dps_tot: float = field(init=False, repr=False, compare=False, hash=False)

    def __post_init__(self):
        tm = TIER_MULTIPLIERS[self.tier] if 0 <= self.tier < len(TIER_MULTIPLIERS) else 1.0
        cnt = max(0, self.count)
        tr = self.troop
        up = tr.power * tm
        base_hp, base_dmg = _calibrated_base_stats(tr)
        object.__setattr__(self, "tier_mult", tm)
        object.__setattr__(self, "unit_power", up)
        object.__setattr__(self, "total_power", int(round(up * cnt)))
        object.__setattr__(self, "total_gold", tr.effective_gold_cost * cnt)
        object.__setattr__(self, "_base_hp_tot", base_hp * tm * cnt)
        object.__setattr__(self, "_base_dps_tot", base_dmg * tm * (2.0 if tr.hits_twice else 1.0) * cnt)

    @property
    def display_name(self) -> str:
        if self.tier == 1:
            return f"Veteran {self.troop.name}"
        if self.tier == 2:
            return f"Elite {self.troop.name}"
        return self.troop.name

    @property
    def tier_short(self) -> str:
        return "" if self.tier <= 0 else ("V" if self.tier == 1 else "E")


@dataclass
class EffectiveSquad:
    """Resolved pre-battle stats and active modifiers for one placed squad."""

    slot: int
    squad: Squad
    unit_hp: float
    unit_dps: float
    elements: tuple[str, ...]
    intangible: bool
    block_broken: bool
    buff_notes: list[str] = field(default_factory=list)
    debuff_notes: list[str] = field(default_factory=list)


@dataclass
class SlotOutcome:
    """Post-battle outcome and tactical notes for one slot."""

    slot: int
    squad: Squad
    initial_count: int
    surviving_count: int
    permanent_losses: int
    lost_power: int
    lost_gold: int
    damage_dealt: float
    buff_notes: tuple[str, ...]
    debuff_notes: tuple[str, ...]
    matchup_notes: tuple[str, ...]


@dataclass
class BattleResult:
    """Complete result of simulating one placement against an enemy layout."""

    player_grid: tuple[Squad | None, ...]
    enemy_grid: tuple[Squad | None, ...]
    victory: bool
    ticks: int
    player_initial_power: int
    player_surviving_power: int
    player_lost_power: int
    player_lost_gold: int
    player_initial_count: int
    player_surviving_count: int
    player_permanent_losses: int
    enemy_initial_power: int
    enemy_surviving_power: int
    enemy_killed_power: int
    player_hp_ratio: float
    enemy_hp_ratio: float
    player_outcomes: dict[int, SlotOutcome]
    enemy_outcomes: dict[int, SlotOutcome]
    score: float
    siege_slot: int = -1  # Backline slot 4..7 reserved for Siege Weapon when active, else -1


def compute_side_effective(
    side_grid: Sequence[Squad | None],
    opp_grid: Sequence[Squad | None],
) -> dict[int, EffectiveSquad]:
    """Resolve all static positional buffs and debuffs for every squad on `side_grid`."""
    vamp_count = sum(1 for sq in side_grid if sq is not None and sq.troop.vampiric)
    result: dict[int, EffectiveSquad] = {}

    for slot, sq in enumerate(side_grid):
        if sq is None or sq.count <= 0:
            continue
        tr = sq.troop
        row, col = divmod(slot, NUM_COLS)
        hp_mult = 1.0
        dmg_mult = 1.0
        intangible = tr.intangible
        block_broken = False
        buffs: list[str] = []
        debuffs: list[str] = []

        # 1. Vampiric synergy (+20% DMG & Life per other Vampiric placement)
        if tr.vampiric and vamp_count > 1:
            bonus = 0.20 * (vamp_count - 1)
            hp_mult *= 1.0 + bonus
            dmg_mult *= 1.0 + bonus
            buffs.append(f"Vampiric +{int(round(bonus * 100))}%")

        # 2. Unleashed (+100% DMG & Life if no adjacent allies)
        adj_allies = [side_grid[nb] for nb in ADJACENT_SLOTS[slot] if side_grid[nb] is not None]
        if tr.unleashed and not adj_allies:
            hp_mult *= 2.0
            dmg_mult *= 2.0
            buffs.append("Unleashed 2x")

        # 3. Adjacent allied auras: Endurance (+50% Life), Fire/Lightning Melee Empowerment
        has_endurance = any(nb.troop.aura_endurance for nb in adj_allies)
        if has_endurance:
            hp_mult *= 1.5
            buffs.append("Endurance +50% HP")

        elements: list[str] = []
        if tr.dmg_fire:
            elements.append("fire")
        if tr.dmg_cold:
            elements.append("cold")
        if tr.dmg_lightning:
            elements.append("lightning")

        if tr.is_melee:
            if any(nb.troop.empower_fire for nb in adj_allies):
                if "fire" not in elements:
                    elements.append("fire")
                buffs.append("Fire Empowered")
            if any(nb.troop.empower_lightning for nb in adj_allies):
                if "lightning" not in elements:
                    elements.append("lightning")
                buffs.append("Lightning Empowered")

        if not elements:
            elements.append("physical")

        # 4. Aligned allied aura: Inspired (+50% Damage in same column, including self)
        if tr.aura_inspired or any(
            side_grid[al] is not None and side_grid[al].troop.aura_inspired for al in ALIGNED_SLOTS[slot]
        ):
            dmg_mult *= 1.5
            buffs.append("Inspired +50% DMG")

        # 5. Backline-to-frontline directional auras ("Allied Troops in front are ...")
        if row == 0:
            behind = side_grid[NUM_COLS + col]
            if behind is not None:
                if behind.troop.aura_invigorated:
                    dmg_mult *= 2.0
                    buffs.append("Invigorated +100% DMG")
                if behind.troop.aura_intangible:
                    intangible = True
                    buffs.append("Intangible (-90% Phys)")

        # 6. Enemy positional debuffs
        # Aligned enemy Siphon (-50% Life) from enemy Front or Back in same column
        opp_front = opp_grid[col]
        opp_back = opp_grid[NUM_COLS + col]
        if (opp_front is not None and opp_front.troop.aura_siphon) or (
            opp_back is not None and opp_back.troop.aura_siphon
        ):
            hp_mult *= 0.5
            debuffs.append("Siphoned -50% HP")

        # Adjacent enemy Armour Breaking (Frontline directly across canal)
        if row == 0 and opp_front is not None and opp_front.troop.aura_no_block:
            if tr.blocks_ranged:
                block_broken = True
                debuffs.append("Block Broken")

        # Daze preview note (actual suppression is dynamic while dazer lives)
        if not tr.unstoppable:
            if row == 0 and opp_front is not None and opp_front.troop.daze_close:
                debuffs.append("Dazed (Close)")
            if row == 1 and (
                (opp_front is not None and opp_front.troop.daze_distant)
                or (opp_back is not None and opp_back.troop.daze_distant)
            ):
                debuffs.append("Dazed (Distant)")

        tier_m = sq.tier_mult
        if sq.tier == 1:
            buffs.append("Veteran (+50%)")
        elif sq.tier == 2:
            buffs.append("Elite (+100%)")

        base_hp, base_dmg = _calibrated_base_stats(tr)
        unit_dps = base_dmg * tier_m * dmg_mult * (2.0 if tr.hits_twice else 1.0)
        result[slot] = EffectiveSquad(
            slot=slot,
            squad=sq,
            unit_hp=max(1.0, base_hp * tier_m * hp_mult),
            unit_dps=max(0.0, unit_dps),
            elements=tuple(elements),
            intangible=intangible,
            block_broken=block_broken,
            buff_notes=buffs,
            debuff_notes=debuffs,
        )

    return result


def damage_multiplier(attacker: EffectiveSquad, defender: EffectiveSquad) -> float:
    """Return the exact outgoing damage multiplier from attacker against defender."""
    att = attacker.squad.troop
    dfd = defender.squad.troop

    if att.uses_unholy_magic and dfd.immune_unholy_magic:
        return 0.0

    # Elemental / Physical multiplier (if empowered with multiple elements, take best effective channel)
    best_elem = 0.0
    for elem in attacker.elements:
        if elem == "physical":
            em = 1.0
            if dfd.sturdy:
                em *= 0.5
            if defender.intangible:
                em *= 0.1
        elif elem == "fire":
            em = 2.0 if dfd.vuln_fire else (0.5 if dfd.res_fire else 1.0)
        elif elem == "cold":
            em = 2.0 if dfd.vuln_cold else (0.5 if dfd.res_cold else 1.0)
        elif elem == "lightning":
            em = 2.0 if dfd.vuln_lightning else (0.5 if dfd.res_lightning else 1.0)
        else:
            em = 1.0
        if em > best_elem:
            best_elem = em

    mult = best_elem

    # Tag counters (multiplicative 100% more damage)
    if att.vs_beasts and dfd.is_beast:
        mult *= 2.0
    if att.vs_humans and dfd.is_human:
        mult *= 2.0
    if att.vs_undead and dfd.is_undead:
        mult *= 2.0
    if att.vs_gargantuan and dfd.is_gargantuan:
        mult *= 2.0
    if att.vs_lightweight and dfd.is_lightweight:
        mult *= 2.0

    # Ranged block (75% less damage from ranged attacks unless broken)
    if att.counts_as_ranged_attack and dfd.blocks_ranged and not defender.block_broken:
        mult *= 0.25

    return mult


def _pick_target(slot: int, troop: Troop, opp_alive_hp: list[float]) -> int:
    """Choose the opposing slot index this squad currently attacks, or -1 if none alive."""
    col = slot % NUM_COLS
    order = COL_DISTANCE_ORDER[col]
    if troop.targets_backline:
        # Backline snipers prioritize opposing backline (same column first, then nearest backline), then frontline.
        for c in order:
            if opp_alive_hp[NUM_COLS + c] > 0.0:
                return NUM_COLS + c
        for c in order:
            if opp_alive_hp[c] > 0.0:
                return c
        return -1

    # Standard melee & ranged: clear opposing column front -> back, then flank nearest front -> back.
    if opp_alive_hp[col] > 0.0:
        return col
    if opp_alive_hp[NUM_COLS + col] > 0.0:
        return NUM_COLS + col
    for c in order[1:]:
        if opp_alive_hp[c] > 0.0:
            return c
    for c in order[1:]:
        if opp_alive_hp[NUM_COLS + c] > 0.0:
            return NUM_COLS + c
    return -1


def _daze_factor(
    slot: int,
    eff: EffectiveSquad,
    opp_eff: dict[int, EffectiveSquad],
    opp_hp: list[float],
    own_hp_now: float,
) -> float:
    """Return outgoing action factor in [0, 1] after live enemy Daze sources.

    Full suppression requires a live dazer at >=55% of target power; smaller stacks
    scale suppression smoothly so undersized dazers cannot permanently stun-lock huge stacks.
    """
    tr = eff.squad.troop
    if tr.unstoppable:
        return 1.0
    row, col = divmod(slot, NUM_COLS)
    dazer_power = 0.0

    if row == 0:
        of = opp_eff.get(col)
        if of is not None and opp_hp[col] > 0.0 and of.squad.troop.daze_close:
            alive_frac = opp_hp[col] / (of.squad.count * of.unit_hp)
            dazer_power += of.squad.total_power * alive_frac
    else:
        for os_idx in (col, NUM_COLS + col):
            oe = opp_eff.get(os_idx)
            if oe is not None and opp_hp[os_idx] > 0.0 and oe.squad.troop.daze_distant:
                alive_frac = opp_hp[os_idx] / (oe.squad.count * oe.unit_hp)
                dazer_power += oe.squad.total_power * alive_frac

    if dazer_power <= 0.0:
        return 1.0
    own_frac = own_hp_now / (eff.squad.count * eff.unit_hp)
    own_power = max(1.0, eff.squad.total_power * own_frac)
    suppression = min(1.0, (dazer_power / own_power) / 0.55)
    return max(0.0, 1.0 - suppression)


def _objective_score(
    *,
    victory: bool,
    player_initial_power: int,
    player_surviving_power: int,
    player_lost_power: int,
    player_lost_gold: int,
    enemy_initial_power: int,
    enemy_surviving_power: int,
    player_hp_ratio: float,
    enemy_hp_ratio: float,
    ticks: int,
    objective: str,
) -> float:
    if objective == OBJECTIVE_MAX_WIN:
        win_bonus = 1_000_000.0 if victory else 0.0
        power_margin = (player_surviving_power - enemy_surviving_power) * 100.0
        hp_bonus = (player_hp_ratio - enemy_hp_ratio) * 5_000.0
        speed_bonus = max(0.0, 120.0 - ticks) * 2.0 if victory else 0.0
        return win_bonus + power_margin + hp_bonus + speed_bonus

    # Default: OBJECTIVE_PRESERVE (prioritize winning, then minimize permanent gold & power losses).
    win_bonus = 10_000_000.0 if victory else 0.0
    if victory:
        return (
            win_bonus
            - player_lost_gold * 10.0
            - player_lost_power * 120.0
            + player_hp_ratio * 2_000.0
            - ticks * 1.5
        )
    # If all placements lose, maximize enemy power eliminated while minimizing own losses.
    enemy_killed = enemy_initial_power - enemy_surviving_power
    return (
        enemy_killed * 150.0
        - enemy_hp_ratio * 5_000.0
        - player_lost_gold * 2.0
        - player_lost_power * 40.0
        + player_hp_ratio * 1_000.0
    )


def _matchup_summary_for_slot(
    slot: int,
    eff: EffectiveSquad,
    opp_eff: dict[int, EffectiveSquad],
) -> tuple[str, ...]:
    """Generate concise human-readable matchup callouts for this slot's primary opponent."""
    col = slot % NUM_COLS
    tr = eff.squad.troop
    notes: list[str] = []

    # Primary opposing target
    if tr.targets_backline:
        prim = opp_eff.get(NUM_COLS + col) or opp_eff.get(col)
    else:
        prim = opp_eff.get(col) or opp_eff.get(NUM_COLS + col)

    if prim is not None:
        m_out = damage_multiplier(eff, prim)
        m_in = damage_multiplier(prim, eff)
        opp_name = prim.squad.troop.name
        if m_out >= 1.9:
            notes.append(f"{m_out:.1f}x DMG vs {opp_name}")
        elif m_out == 0.0:
            notes.append(f"0x DMG vs {opp_name} (Immune)")
        elif m_out <= 0.55:
            notes.append(f"{m_out:.2f}x DMG vs {opp_name}")
        if m_in == 0.0:
            notes.append(f"Immune to {opp_name}")
        elif m_in <= 0.30:
            notes.append(f"Tanks {opp_name} ({int(round((1 - m_in) * 100))}% DR)")
        elif m_in >= 1.9:
            notes.append(f"Weak to {opp_name} ({m_in:.1f}x)")

    # Offensive auras affecting opposing lane
    opp_front = opp_eff.get(col)
    opp_back = opp_eff.get(NUM_COLS + col)
    row = slot // NUM_COLS
    if row == 0 and tr.aura_no_block and opp_front is not None and opp_front.squad.troop.blocks_ranged:
        notes.append(f"Breaks {opp_front.squad.troop.name} Block")
    if row == 0 and tr.daze_close and opp_front is not None and not opp_front.squad.troop.unstoppable:
        notes.append(f"Dazes {opp_front.squad.troop.name}")
    if tr.daze_distant and opp_back is not None and not opp_back.squad.troop.unstoppable:
        notes.append(f"Dazes {opp_back.squad.troop.name}")
    if tr.aura_siphon and (opp_front is not None or opp_back is not None):
        notes.append("Siphons Col (-50% Enemy HP)")

    return tuple(notes)


def simulate_battle(
    player_grid: Sequence[Squad | None],
    enemy_grid: Sequence[Squad | None],
    *,
    objective: str = OBJECTIVE_PRESERVE,
    dt: float = 0.5,
    max_ticks: int = 120,
    build_details: bool = True,
) -> BattleResult:
    """Simulate a full 2x4 vs 2x4 Conquerors battle with Lanchester attrition."""
    p_grid = tuple(player_grid)
    e_grid = tuple(enemy_grid)
    p_eff = compute_side_effective(p_grid, e_grid)
    e_eff = compute_side_effective(e_grid, p_grid)

    p_hp = [0.0] * NUM_SLOTS
    e_hp = [0.0] * NUM_SLOTS
    p_max_hp = [0.0] * NUM_SLOTS
    e_max_hp = [0.0] * NUM_SLOTS
    p_dmg_done = [0.0] * NUM_SLOTS
    e_dmg_done = [0.0] * NUM_SLOTS

    # Melee units placed in backline have an approach delay before swinging.
    p_delay = [0.0] * NUM_SLOTS
    e_delay = [0.0] * NUM_SLOTS

    for s, ef in p_eff.items():
        total = ef.unit_hp * ef.squad.count
        p_hp[s] = total
        p_max_hp[s] = total
        if s >= NUM_COLS:
            if not ef.squad.troop.can_attack_from_backline:
                p_delay[s] = 2.0 if p_grid[s - NUM_COLS] is not None else 1.0
            elif ef.squad.troop.is_thrown_melee:
                p_delay[s] = 1.0

    for s, ef in e_eff.items():
        total = ef.unit_hp * ef.squad.count
        e_hp[s] = total
        e_max_hp[s] = total
        if s >= NUM_COLS:
            if not ef.squad.troop.can_attack_from_backline:
                e_delay[s] = 2.0 if e_grid[s - NUM_COLS] is not None else 1.0
            elif ef.squad.troop.is_thrown_melee:
                e_delay[s] = 1.0

    # Precompute pairwise multipliers once for the battle
    p_mult = [[0.0] * NUM_SLOTS for _ in range(NUM_SLOTS)]
    e_mult = [[0.0] * NUM_SLOTS for _ in range(NUM_SLOTS)]
    for ps, pef in p_eff.items():
        for es, eef in e_eff.items():
            p_mult[ps][es] = damage_multiplier(pef, eef)
            e_mult[es][ps] = damage_multiplier(eef, pef)

    ticks = 0
    sim_time = 0.0
    for tick in range(1, max_ticks + 1):
        if not any(h > 0.0 for h in p_hp) or not any(h > 0.0 for h in e_hp):
            break
        ticks = tick
        sim_time += dt
        dmg_to_e = [0.0] * NUM_SLOTS
        dmg_to_p = [0.0] * NUM_SLOTS
        any_damage = False

        # Player attacks
        for s, ef in p_eff.items():
            hp_now = p_hp[s]
            if hp_now <= 0.0 or sim_time <= p_delay[s]:
                continue
            target = _pick_target(s, ef.squad.troop, e_hp)
            if target < 0:
                continue
            mult = p_mult[s][target]
            if mult <= 0.0:
                continue
            daze_f = _daze_factor(s, ef, e_eff, e_hp, hp_now)
            if daze_f <= 0.0:
                continue
            alive_units = math.ceil(hp_now / ef.unit_hp)
            dealt = alive_units * ef.unit_dps * mult * daze_f * dt
            if dealt > 0.0:
                dmg_to_e[target] += dealt
                p_dmg_done[s] += dealt
                any_damage = True

        # Enemy attacks
        for s, ef in e_eff.items():
            hp_now = e_hp[s]
            if hp_now <= 0.0 or sim_time <= e_delay[s]:
                continue
            target = _pick_target(s, ef.squad.troop, p_hp)
            if target < 0:
                continue
            mult = e_mult[s][target]
            if mult <= 0.0:
                continue
            daze_f = _daze_factor(s, ef, p_eff, p_hp, hp_now)
            if daze_f <= 0.0:
                continue
            alive_units = math.ceil(hp_now / ef.unit_hp)
            dealt = alive_units * ef.unit_dps * mult * daze_f * dt
            if dealt > 0.0:
                dmg_to_p[target] += dealt
                e_dmg_done[s] += dealt
                any_damage = True

        # Apply simultaneous round damage
        for i in range(NUM_SLOTS):
            if dmg_to_e[i] > 0.0:
                e_hp[i] = max(0.0, e_hp[i] - dmg_to_e[i])
            if dmg_to_p[i] > 0.0:
                p_hp[i] = max(0.0, p_hp[i] - dmg_to_p[i])

        if not any_damage and sim_time > 2.5:
            break

    # Tally outcomes
    p_init_pow = p_surv_pow = p_lost_pow = p_lost_gold = 0
    p_init_cnt = p_surv_cnt = p_perm_loss = 0
    p_outcomes: dict[int, SlotOutcome] = {}
    for s, ef in p_eff.items():
        sq = ef.squad
        tr = sq.troop
        surv = int(math.ceil(p_hp[s] / ef.unit_hp)) if p_hp[s] > 1e-6 else 0
        surv = min(sq.count, max(0, surv))
        if tr.never_removed:
            perm_loss = 0
        elif tr.always_removed:
            perm_loss = sq.count
        else:
            perm_loss = sq.count - surv
        lost_p = int(round(perm_loss * sq.unit_power))
        lost_g = perm_loss * tr.effective_gold_cost
        p_init_pow += sq.total_power
        p_surv_pow += int(round((sq.count - perm_loss) * sq.unit_power))
        p_lost_pow += lost_p
        p_lost_gold += lost_g
        p_init_cnt += sq.count
        p_surv_cnt += surv
        p_perm_loss += perm_loss
        if build_details:
            p_outcomes[s] = SlotOutcome(
                slot=s,
                squad=sq,
                initial_count=sq.count,
                surviving_count=surv,
                permanent_losses=perm_loss,
                lost_power=lost_p,
                lost_gold=lost_g,
                damage_dealt=p_dmg_done[s],
                buff_notes=tuple(ef.buff_notes),
                debuff_notes=tuple(ef.debuff_notes),
                matchup_notes=_matchup_summary_for_slot(s, ef, e_eff),
            )

    e_init_pow = e_surv_pow = 0
    e_outcomes: dict[int, SlotOutcome] = {}
    for s, ef in e_eff.items():
        sq = ef.squad
        tr = sq.troop
        surv = int(math.ceil(e_hp[s] / ef.unit_hp)) if e_hp[s] > 1e-6 else 0
        surv = min(sq.count, max(0, surv))
        e_init_pow += sq.total_power
        e_surv_pow += int(round(surv * sq.unit_power))
        if build_details:
            e_outcomes[s] = SlotOutcome(
                slot=s,
                squad=sq,
                initial_count=sq.count,
                surviving_count=surv,
                permanent_losses=sq.count - surv,
                lost_power=int(round((sq.count - surv) * sq.unit_power)),
                lost_gold=(sq.count - surv) * tr.effective_gold_cost,
                damage_dealt=e_dmg_done[s],
                buff_notes=tuple(ef.buff_notes),
                debuff_notes=tuple(ef.debuff_notes),
                matchup_notes=_matchup_summary_for_slot(s, ef, p_eff),
            )

    p_hp_tot = sum(p_max_hp)
    e_hp_tot = sum(e_max_hp)
    p_hp_ratio = (sum(p_hp) / p_hp_tot) if p_hp_tot > 0 else 0.0
    e_hp_ratio = (sum(e_hp) / e_hp_tot) if e_hp_tot > 0 else 0.0
    victory = e_surv_pow == 0 and (p_surv_cnt > 0 or e_init_pow == 0)

    score = _objective_score(
        victory=victory,
        player_initial_power=p_init_pow,
        player_surviving_power=p_surv_pow,
        player_lost_power=p_lost_pow,
        player_lost_gold=p_lost_gold,
        enemy_initial_power=e_init_pow,
        enemy_surviving_power=e_surv_pow,
        player_hp_ratio=p_hp_ratio,
        enemy_hp_ratio=e_hp_ratio,
        ticks=ticks,
        objective=objective,
    )

    return BattleResult(
        player_grid=p_grid,
        enemy_grid=e_grid,
        victory=victory,
        ticks=ticks,
        player_initial_power=p_init_pow,
        player_surviving_power=p_surv_pow,
        player_lost_power=p_lost_pow,
        player_lost_gold=p_lost_gold,
        player_initial_count=p_init_cnt,
        player_surviving_count=p_surv_cnt,
        player_permanent_losses=p_perm_loss,
        enemy_initial_power=e_init_pow,
        enemy_surviving_power=e_surv_pow,
        enemy_killed_power=e_init_pow - e_surv_pow,
        player_hp_ratio=p_hp_ratio,
        enemy_hp_ratio=e_hp_ratio,
        player_outcomes=p_outcomes,
        enemy_outcomes=e_outcomes,
        score=score,
    )


def _fast_static_prescore(
    p_grid: tuple[Squad | None, ...],
    e_eff: dict[int, EffectiveSquad],
    objective: str,
) -> float:
    """Fast numeric exact-buff + lane-engagement prescore for screening all <=40,320 layouts."""
    vamp_count = 0
    for sq in p_grid:
        if sq is not None and sq.troop.vampiric:
            vamp_count += 1
    vamp_bonus = 1.0 + 0.20 * (vamp_count - 1) if vamp_count > 1 else 1.0

    # Pre-check per-column Inspired auras in O(8)
    col_inspired = [False, False, False, False]
    for s, sq in enumerate(p_grid):
        if sq is not None and sq.troop.aura_inspired:
            col_inspired[s & 3] = True

    score = 0.0
    max_win = objective == OBJECTIVE_MAX_WIN

    for col in range(NUM_COLS):
        ef = e_eff.get(col)
        eb = e_eff.get(NUM_COLS + col)
        pf_sq = p_grid[col]
        pb_sq = p_grid[NUM_COLS + col]

        e_siphon = (ef is not None and ef.squad.troop.aura_siphon) or (eb is not None and eb.squad.troop.aura_siphon)
        e_no_block = ef is not None and ef.squad.troop.aura_no_block
        e_daze_close = ef is not None and ef.squad.troop.daze_close
        e_daze_dist = (ef is not None and ef.squad.troop.daze_distant) or (eb is not None and eb.squad.troop.daze_distant)

        for row, sq in ((0, pf_sq), (1, pb_sq)):
            if sq is None:
                continue
            slot = (row << 2) + col
            tr = sq.troop
            hp_mult = vamp_bonus if tr.vampiric else 1.0
            dmg_mult = vamp_bonus if tr.vampiric else 1.0
            buff_cnt = 1 if (tr.vampiric and vamp_count > 1) else 0

            # Orthogonal neighbors
            has_adj = False
            adj_end = False
            adj_fire = False
            adj_ltng = False
            for nb in ADJACENT_SLOTS[slot]:
                nsq = p_grid[nb]
                if nsq is not None:
                    has_adj = True
                    ntr = nsq.troop
                    if ntr.aura_endurance:
                        adj_end = True
                    if ntr.empower_fire:
                        adj_fire = True
                    if ntr.empower_lightning:
                        adj_ltng = True

            if tr.unleashed and not has_adj:
                hp_mult *= 2.0
                dmg_mult *= 2.0
                buff_cnt += 1
            if adj_end:
                hp_mult *= 1.5
                buff_cnt += 1

            # Aligned Inspired (same column, including self)
            if col_inspired[col]:
                dmg_mult *= 1.5
                buff_cnt += 1

            intangible = tr.intangible
            if row == 0 and pb_sq is not None:
                if pb_sq.troop.aura_invigorated:
                    dmg_mult *= 2.0
                    buff_cnt += 1
                if pb_sq.troop.aura_intangible:
                    intangible = True
                    buff_cnt += 1

            if e_siphon:
                hp_mult *= 0.5
            block_broken = (row == 0 and e_no_block and tr.blocks_ranged)

            has_fire = tr.dmg_fire or (tr.is_melee and adj_fire)
            has_cold = tr.dmg_cold
            has_ltng = tr.dmg_lightning or (tr.is_melee and adj_ltng)
            if tr.is_melee and adj_fire:
                buff_cnt += 1
            if tr.is_melee and adj_ltng:
                buff_cnt += 1

            p_hp_tot = sq._base_hp_tot * hp_mult
            p_dps_tot = sq._base_dps_tot * dmg_mult
            if row == 1 and not tr.can_attack_from_backline:
                p_dps_tot *= 0.65
            elif row == 1 and tr.is_thrown_melee:
                p_dps_tot *= 0.85
            if row == 0 and tr.is_ranged and ef is not None:
                score -= sq.total_power * 4.0

            prim = (eb or ef) if tr.targets_backline else (ef or eb)
            if prim is not None:
                dfd = prim.squad.troop
                # Outgoing multiplier
                if tr.uses_unholy_magic and dfd.immune_unholy_magic:
                    m_out = 0.0
                else:
                    best_em = 0.0
                    if has_fire:
                        best_em = max(best_em, 2.0 if dfd.vuln_fire else (0.5 if dfd.res_fire else 1.0))
                    if has_cold:
                        best_em = max(best_em, 2.0 if dfd.vuln_cold else (0.5 if dfd.res_cold else 1.0))
                    if has_ltng:
                        best_em = max(best_em, 2.0 if dfd.vuln_lightning else (0.5 if dfd.res_lightning else 1.0))
                    if not (has_fire or has_cold or has_ltng):
                        best_em = (0.5 if dfd.sturdy else 1.0) * (0.1 if prim.intangible else 1.0)
                    m_out = best_em
                    if tr.vs_beasts and dfd.is_beast:
                        m_out *= 2.0
                    if tr.vs_humans and dfd.is_human:
                        m_out *= 2.0
                    if tr.vs_undead and dfd.is_undead:
                        m_out *= 2.0
                    if tr.vs_gargantuan and dfd.is_gargantuan:
                        m_out *= 2.0
                    if tr.vs_lightweight and dfd.is_lightweight:
                        m_out *= 2.0
                    if tr.counts_as_ranged_attack and dfd.blocks_ranged and not (
                        prim.slot < NUM_COLS and pf_sq is not None and pf_sq.troop.aura_no_block
                    ):
                        m_out *= 0.25

                eff_dps = p_dps_tot * m_out
                if not tr.unstoppable and ((row == 0 and e_daze_close) or (row == 1 and e_daze_dist)):
                    eff_dps *= 0.15
                score += eff_dps * 0.25

                # Incoming multiplier from primary lane enemy
                if dfd.uses_unholy_magic and tr.immune_unholy_magic:
                    m_in = 0.0
                else:
                    em_in = 0.0
                    for el in prim.elements:
                        if el == "physical":
                            v = (0.5 if tr.sturdy else 1.0) * (0.1 if intangible else 1.0)
                        elif el == "fire":
                            v = 2.0 if tr.vuln_fire else (0.5 if tr.res_fire else 1.0)
                        elif el == "cold":
                            v = 2.0 if tr.vuln_cold else (0.5 if tr.res_cold else 1.0)
                        else:
                            v = 2.0 if tr.vuln_lightning else (0.5 if tr.res_lightning else 1.0)
                        if v > em_in:
                            em_in = v
                    m_in = em_in
                    if dfd.vs_beasts and tr.is_beast:
                        m_in *= 2.0
                    if dfd.vs_humans and tr.is_human:
                        m_in *= 2.0
                    if dfd.vs_undead and tr.is_undead:
                        m_in *= 2.0
                    if dfd.vs_gargantuan and tr.is_gargantuan:
                        m_in *= 2.0
                    if dfd.vs_lightweight and tr.is_lightweight:
                        m_in *= 2.0
                    if dfd.counts_as_ranged_attack and tr.blocks_ranged and not block_broken:
                        m_in *= 0.25

                inc_dps = prim.unit_dps * prim.squad.count * m_in
                if row == 1 and pf_sq is not None and not dfd.targets_backline:
                    inc_dps *= 0.15
                ttk_self = p_hp_tot / (inc_dps if inc_dps > 1.0 else 1.0)
                cost_w = 1.0 if max_win else (0.15 if tr.never_removed else (tr.effective_gold_cost / 150.0))
                score += (30.0 if ttk_self > 30.0 else ttk_self) * sq.total_power * 0.6
                score -= inc_dps * 0.12 * cost_w
            else:
                score += p_dps_tot * 0.18 + p_hp_tot * 0.01

            if buff_cnt:
                score += sq.total_power * 1.2 * buff_cnt

        # Value our Siphon / Daze / Block-Break against live enemies in this lane
        p_siphon = (pf_sq is not None and pf_sq.troop.aura_siphon) or (pb_sq is not None and pb_sq.troop.aura_siphon)
        p_daze_close = pf_sq is not None and pf_sq.troop.daze_close
        p_daze_dist = (pf_sq is not None and pf_sq.troop.daze_distant) or (pb_sq is not None and pb_sq.troop.daze_distant)
        for e_unit, e_row in ((ef, 0), (eb, 1)):
            if e_unit is None:
                continue
            etr = e_unit.squad.troop
            e_dps = e_unit.unit_dps * e_unit.squad.count
            e_hp = e_unit.unit_hp * e_unit.squad.count * (0.5 if p_siphon else 1.0)
            if not etr.unstoppable and ((e_row == 0 and p_daze_close) or (e_row == 1 and p_daze_dist)):
                e_dps *= 0.12
            score -= e_dps * 0.22 + e_hp * 0.015

    return score


def _unique_grid_permutations(squads: Sequence[Squad]) -> Iterable[tuple[Squad | None, ...]]:
    """Yield every distinct placement of up to 8 squads on 8 slots (deduplicating identical squads/empties)."""
    items: list[Squad | None] = list(squads[:NUM_SLOTS])
    while len(items) < NUM_SLOTS:
        items.append(None)

    # Canonical key for symmetry pruning
    keys = [
        None if sq is None else (sq.troop.id, sq.count, sq.tier)
        for sq in items
    ]
    seen: set[tuple] = set()
    for perm_idx in permutations(range(NUM_SLOTS)):
        sig = tuple(keys[i] for i in perm_idx)
        if sig in seen:
            continue
        seen.add(sig)
        yield tuple(items[i] for i in perm_idx)


def _local_polish(
    start_grid: tuple[Squad | None, ...],
    enemy_grid: tuple[Squad | None, ...],
    objective: str,
    sim_cache: dict[tuple, BattleResult],
    *,
    locked_empty_slot: int | None = None,
) -> BattleResult:
    """Run full 2-opt swap + 3-cycle local search in the exact simulator until convergence."""
    active_slots = tuple(s for s in range(NUM_SLOTS) if s != locked_empty_slot)

    def eval_grid(g: tuple[Squad | None, ...]) -> BattleResult:
        sig = tuple(None if sq is None else (sq.troop.id, sq.count, sq.tier) for sq in g)
        cached = sim_cache.get(sig)
        if cached is not None:
            return cached
        res = simulate_battle(g, enemy_grid, objective=objective, build_details=False)
        sim_cache[sig] = res
        return res

    best = eval_grid(start_grid)
    improved = True
    while improved:
        improved = False
        cur = list(best.player_grid)
        # All pairwise swaps across unlocked slots
        for idx_i, i in enumerate(active_slots):
            for j in active_slots[idx_i + 1:]:
                if cur[i] is None and cur[j] is None:
                    continue
                if (
                    cur[i] is not None
                    and cur[j] is not None
                    and cur[i].troop.id == cur[j].troop.id
                    and cur[i].count == cur[j].count
                    and cur[i].tier == cur[j].tier
                ):
                    continue
                cur[i], cur[j] = cur[j], cur[i]
                cand = eval_grid(tuple(cur))
                cur[i], cur[j] = cur[j], cur[i]
                if cand.score > best.score + 1e-6:
                    best = cand
                    improved = True
        if improved:
            continue
        # 3-cycles across unlocked slots (handles simultaneous triangle rotations like Shaman + Melee + Sniper)
        cur = list(best.player_grid)
        for idx_i, i in enumerate(active_slots):
            for idx_j, j in enumerate(active_slots[idx_i + 1:], start=idx_i + 1):
                for k in active_slots[idx_j + 1:]:
                    if cur[i] is None and cur[j] is None and cur[k] is None:
                        continue
                    for a, b, c in ((j, k, i), (k, i, j)):
                        cand_list = list(cur)
                        cand_list[i], cand_list[j], cand_list[k] = cur[a], cur[b], cur[c]
                        cand = eval_grid(tuple(cand_list))
                        if cand.score > best.score + 1e-6:
                            best = cand
                            improved = True
                            break
                    if improved:
                        break
                if improved:
                    break
            if improved:
                break
    return best


@dataclass
class MonteCarloSummary:
    """Distribution of outcomes across N randomized Magic (blue) / Rare (yellow) enemy modifier battles."""

    simulations: int
    win_rate: float          # 0.0 .. 1.0
    siege_safe_rate: float   # 0.0 .. 1.0 (1.0 when no siege weapon)
    ci99_half_width: float   # 99% confidence half-width on win_rate
    expected_losses: float
    losses_p10: int
    losses_p50: int
    losses_p90: int
    lost_power_p50: int
    lost_power_p90: int
    lost_gold_p50: int
    lost_gold_p90: int
    elapsed_ms: float
    # Priority player focus target: enemy squad most likely to kill your troops / threaten your Siege shield
    focus_slot: int = -1
    focus_troop_name: str = ""
    focus_kill_share: float = 0.0          # Fraction (0..1) of total player Power losses caused by focus_slot
    focus_top_killer_prob: float = 0.0     # Probability (0..1) focus_slot is the #1 killer in a battle
    focus_expected_troops_killed: float = 0.0
    focus_reason: str = ""
    enemy_kill_shares: tuple[float, ...] = (0.0,) * NUM_SLOTS


@dataclass
class LiveBattleUpdate:
    """Live in-battle win probability estimate as player & enemy armies deplete during combat."""

    player_power_now: int
    player_power_init: int
    enemy_power_now: int
    enemy_power_init: int
    player_pct: float        # 0.0 .. 1.0
    enemy_pct: float         # 0.0 .. 1.0
    win_rate: float          # 0.0 .. 1.0
    ci99_half_width: float
    focus_slot: int = -1
    focus_troop_name: str = ""
    focus_kill_share: float = 0.0
    status: str = "fighting"  # "fighting" | "victory" | "defeat"
    simulations: int = 0
    elapsed_ms: float = 0.0


# Precomputed target priority orders for vectorized NumPy Monte Carlo simulation
_MC_STD_ORDERS = np.array(
    [
        [c, NUM_COLS + c]
        + [oc for oc in COL_DISTANCE_ORDER[c][1:]]
        + [NUM_COLS + oc for oc in COL_DISTANCE_ORDER[c][1:]]
        for c in range(NUM_COLS)
    ] * 2,
    dtype=np.int64,
)
_MC_BACK_ORDERS = np.array(
    [
        [NUM_COLS + oc for oc in COL_DISTANCE_ORDER[c]]
        + [oc for oc in COL_DISTANCE_ORDER[c]]
        for c in range(NUM_COLS)
    ] * 2,
    dtype=np.int64,
)


_MC_POOL: ThreadPoolExecutor | None = None


def _mc_pool_init():
    try:
        from vb_win32 import lower_current_thread_priority
        lower_current_thread_priority()
    except Exception:
        pass


def _get_mc_pool() -> ThreadPoolExecutor:
    global _MC_POOL
    if _MC_POOL is None:
        n_workers = max(1, min(4, (os.cpu_count() or 4) // 2))
        _MC_POOL = ThreadPoolExecutor(max_workers=n_workers, thread_name_prefix="vb-mc", initializer=_mc_pool_init)
    return _MC_POOL


def _mc_chunk_worker(
    m: int,
    seed: int,
    p_cnt: np.ndarray,
    p_uhp: np.ndarray,
    p_udps: np.ndarray,
    p_pwr: np.ndarray,
    p_gold: np.ndarray,
    p_delay: np.ndarray,
    p_orders: np.ndarray,
    p_mult: np.ndarray,
    p_unstop: np.ndarray,
    p_daze_close: np.ndarray,
    p_daze_dist: np.ndarray,
    p_never_rem: np.ndarray,
    p_always_rem: np.ndarray,
    e_cnt: np.ndarray,
    e_uhp: np.ndarray,
    e_udps: np.ndarray,
    e_pwr: np.ndarray,
    e_delay: np.ndarray,
    e_orders: np.ndarray,
    e_mult: np.ndarray,
    e_unstop: np.ndarray,
    e_daze_close: np.ndarray,
    e_daze_dist: np.ndarray,
    siege_slot: int,
    p_active_slots: tuple[int, ...],
    e_active_slots: tuple[int, ...],
) -> tuple[int, int, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Run one vectorized chunk of `m` randomized PoE2 battles (Magic blue / Rare yellow enemy modifiers)."""
    rng = np.random.default_rng(seed)
    rows = np.arange(m, dtype=np.int64)

    # Roll enemy rarity per slot: ~55% Normal, ~30% Magic (blue: 1 mod), ~15% Rare (yellow: 2-4 mods)
    rarity = rng.random((m, NUM_SLOTS), dtype=np.float32)
    is_magic = ((rarity >= 0.55) & (rarity < 0.85)).astype(np.float32)
    is_rare = (rarity >= 0.85).astype(np.float32)

    u_hp = rng.random((m, NUM_SLOTS), dtype=np.float32)
    u_dps = rng.random((m, NUM_SLOTS), dtype=np.float32)
    u_def = rng.random((m, NUM_SLOTS), dtype=np.float32)
    u_unstop = rng.random((m, NUM_SLOTS), dtype=np.float32)

    # Magic (blue): +12..38% HP or DPS / light resist; Rare (yellow): +32..82% HP, +22..62% DPS, resist, ~20% Unstoppable
    e_hp_scale = 1.0 + is_magic * (0.10 + 0.28 * u_hp) + is_rare * (0.32 + 0.50 * u_hp)
    e_dps_scale = 1.0 + is_magic * (0.08 + 0.26 * u_dps) + is_rare * (0.22 + 0.40 * u_dps)
    # Defensive/Armored/Resistant roll on ~25% of Magic and ~40% of Rare enemy stacks
    e_dr = np.ones((m, NUM_SLOTS), dtype=np.float32)
    e_dr -= is_magic * (u_def < 0.25) * (0.10 + 0.14 * rng.random((m, NUM_SLOTS), dtype=np.float32))
    e_dr -= is_rare * (u_def < 0.40) * (0.14 + 0.16 * rng.random((m, NUM_SLOTS), dtype=np.float32))
    # ~20% of Rare (yellow) stacks roll Unstoppable / Stun-Immune
    e_unstop_run = e_unstop[None, :] | ((is_rare > 0.5) & (u_unstop < 0.20))

    # Mild battlefield focus/crit variance on player attacks (+-7%)
    p_jit = 0.93 + 0.14 * rng.random((m, NUM_SLOTS), dtype=np.float32)

    p_init_hp = (p_cnt * p_uhp).astype(np.float32)
    e_init_hp = (e_cnt * e_uhp)[None, :] * e_hp_scale

    p_hp = np.broadcast_to(p_init_hp, (m, NUM_SLOTS)).copy()
    e_hp = e_init_hp.copy()

    # Pre-scale DPS per HP so alive_units * unit_dps ≈ hp * (unit_dps / unit_hp) cleanly in float32
    p_dps_rate = (p_udps / np.maximum(1.0, p_uhp))[None, :] * p_jit
    e_dps_rate = (e_udps / np.maximum(1.0, e_uhp))[None, :] * (e_dps_scale / np.maximum(0.5, e_hp_scale))

    p_init_pwr = (p_cnt * p_pwr).astype(np.float32)
    e_init_pwr = (e_cnt * e_pwr).astype(np.float32)
    # Per-HP permanent Army Power & troop mortality weights (Undying units never suffer permanent loss)
    p_pwr_per_hp = np.where(p_never_rem, 0.0, p_pwr / np.maximum(1.0, p_uhp)).astype(np.float32)
    p_cnt_per_hp = np.where(p_never_rem, 0.0, 1.0 / np.maximum(1.0, p_uhp)).astype(np.float32)
    # Weight damage against the Siege Weapon's frontline shield extra so Siege-breakers rank as top focus target!
    siege_shield_slot = (siege_slot - NUM_COLS) if (NUM_COLS <= siege_slot < NUM_SLOTS) else -1
    if 0 <= siege_shield_slot < NUM_COLS:
        p_pwr_per_hp[siege_shield_slot] *= np.float32(1.45)

    e_kill_pwr = np.zeros((m, NUM_SLOTS), dtype=np.float32)
    e_kill_cnt = np.zeros((m, NUM_SLOTS), dtype=np.float32)
    has_any_daze = bool(p_daze_close.any() or p_daze_dist.any() or e_daze_close.any() or e_daze_dist.any())

    # Pre-allocate per-tick scratch buffers once per chunk to eliminate hundreds of temporary arrays
    dmg_e = np.empty((m, NUM_SLOTS), dtype=np.float32)
    dmg_p = np.empty((m, NUM_SLOTS), dtype=np.float32)
    p_alive = np.empty((m, NUM_SLOTS), dtype=bool)
    e_alive = np.empty((m, NUM_SLOTS), dtype=bool)
    dazer_p = np.empty(m, dtype=np.float32) if has_any_daze else None
    inv_p_init_hp = (1.0 / np.maximum(1.0, p_init_hp)).astype(np.float32) if has_any_daze else None
    inv_e_init_hp = (1.0 / np.maximum(1.0, e_init_hp)).astype(np.float32) if has_any_daze else None

    dt = np.float32(1.0)
    max_ticks = 52
    for tick in range(1, max_ticks + 1):
        sim_t = float(tick)
        np.greater(p_hp, 0.0, out=p_alive)
        np.greater(e_hp, 0.0, out=e_alive)
        if not (p_alive.any(axis=1) & e_alive.any(axis=1)).any():
            break

        dmg_e.fill(0.0)
        dmg_p.fill(0.0)

        # Player attacks
        for s in p_active_slots:
            if sim_t <= p_delay[s]:
                continue
            order = p_orders[s]
            e_ord = e_alive[:, order]
            has_t = p_alive[:, s] & e_ord.any(axis=1)
            if not has_t.any():
                continue
            t_slot = order[np.argmax(e_ord, axis=1)]
            d_factor = np.float32(1.0)
            if has_any_daze and not p_unstop[s]:
                col = s & 3
                dazer_p.fill(0.0)
                if s < NUM_COLS:
                    if e_daze_close[col]:
                        dazer_p += np.where(e_alive[:, col], e_hp[:, col] * inv_e_init_hp[:, col] * e_init_pwr[col], 0.0)
                else:
                    for os_i in (col, NUM_COLS + col):
                        if e_daze_dist[os_i]:
                            dazer_p += np.where(e_alive[:, os_i], e_hp[:, os_i] * inv_e_init_hp[:, os_i] * e_init_pwr[os_i], 0.0)
                if dazer_p.any():
                    own_p = np.maximum(1.0, p_hp[:, s] * inv_p_init_hp[s] * p_init_pwr[s])
                    d_factor = np.maximum(0.0, 1.0 - np.minimum(1.0, (dazer_p / own_p) / np.float32(0.55)))
            dealt = np.where(has_t, p_hp[:, s] * p_dps_rate[:, s] * p_mult[s, t_slot] * e_dr[rows, t_slot] * d_factor * dt, 0.0)
            dmg_e[rows, t_slot] += dealt

        # Enemy attacks (and attribute actual player losses to each enemy slot!)
        for s in e_active_slots:
            if sim_t <= e_delay[s]:
                continue
            order = e_orders[s]
            p_ord = p_alive[:, order]
            has_t = e_alive[:, s] & p_ord.any(axis=1)
            if not has_t.any():
                continue
            t_slot = order[np.argmax(p_ord, axis=1)]
            d_factor = np.float32(1.0)
            if has_any_daze:
                col = s & 3
                dazer_p.fill(0.0)
                if s < NUM_COLS:
                    if p_daze_close[col]:
                        dazer_p += np.where(p_alive[:, col], p_hp[:, col] * inv_p_init_hp[col] * p_init_pwr[col], 0.0)
                else:
                    for os_i in (col, NUM_COLS + col):
                        if p_daze_dist[os_i]:
                            dazer_p += np.where(p_alive[:, os_i], p_hp[:, os_i] * inv_p_init_hp[os_i] * p_init_pwr[os_i], 0.0)
                if dazer_p.any():
                    own_p = np.maximum(1.0, e_hp[:, s] * inv_e_init_hp[:, s] * e_init_pwr[s])
                    raw_df = np.maximum(0.0, 1.0 - np.minimum(1.0, (dazer_p / own_p) / np.float32(0.55)))
                    d_factor = np.where(e_unstop_run[:, s], 1.0, raw_df)
            dealt = np.where(has_t, e_hp[:, s] * e_dps_rate[:, s] * e_mult[s, t_slot] * d_factor * dt, 0.0)
            # Cap effective attributed kill damage by target's remaining HP so overkill never inflates threat
            eff_dealt = np.minimum(dealt, p_hp[rows, t_slot])
            e_kill_pwr[:, s] += eff_dealt * p_pwr_per_hp[t_slot]
            e_kill_cnt[:, s] += eff_dealt * p_cnt_per_hp[t_slot]
            dmg_p[rows, t_slot] += dealt

        np.subtract(e_hp, dmg_e, out=e_hp)
        np.maximum(e_hp, 0.0, out=e_hp)
        np.subtract(p_hp, dmg_p, out=p_hp)
        np.maximum(p_hp, 0.0, out=p_hp)

    # Victory & Siege Weapon safety tally
    e_dead = (e_hp <= 0.0).all(axis=1)
    p_any = (p_hp > 0.0).any(axis=1)
    if NUM_COLS <= siege_slot < NUM_SLOTS:
        front_col = siege_slot - NUM_COLS
        siege_safe = p_hp[:, front_col] > 0.0
    else:
        siege_safe = np.ones(m, dtype=bool)
    wins = int((e_dead & p_any & siege_safe).sum())
    siege_ok = int(siege_safe.sum())

    # Permanent losses (honoring Undying never_removed & Consumable always_removed!)
    surv = np.ceil(p_hp / np.maximum(1.0, p_uhp)[None, :]).clip(0.0, p_cnt[None, :])
    perm = p_cnt[None, :] - surv
    if p_never_rem.any():
        perm[:, p_never_rem] = 0.0
    if p_always_rem.any():
        perm[:, p_always_rem] = p_cnt[p_always_rem]

    lost_troops = perm.sum(axis=1).astype(np.float32)
    lost_power = (perm * p_pwr[None, :]).sum(axis=1).astype(np.float32)
    lost_gold = (perm * p_gold[None, :]).sum(axis=1).astype(np.float32)

    # Aggregate per-enemy kill attribution across this chunk (sums + how often each slot was the #1 killer!)
    e_kill_pwr_sum = e_kill_pwr.sum(axis=0, dtype=np.float64)
    e_kill_cnt_sum = e_kill_cnt.sum(axis=0, dtype=np.float64)
    any_killed = e_kill_pwr.max(axis=1) > 1e-3
    top_killer_counts = np.zeros(NUM_SLOTS, dtype=np.int64)
    if any_killed.any():
        winners_k = np.argmax(e_kill_pwr[any_killed], axis=1)
        top_killer_counts = np.bincount(winners_k, minlength=NUM_SLOTS).astype(np.int64)

    return wins, siege_ok, lost_troops, lost_power, lost_gold, e_kill_pwr_sum, e_kill_cnt_sum, top_killer_counts


def simulate_battle_monte_carlo(
    player_grid: Sequence[Squad | None],
    enemy_grid: Sequence[Squad | None],
    *,
    n_simulations: int = DEFAULT_MC_SIMULATIONS,
    siege_slot: int = -1,
    seed: int = 1337,
) -> MonteCarloSummary:
    """Run N vectorized Monte Carlo simulations (10k..1M) modeling Magic (blue) & Rare (yellow) enemy modifiers."""
    t0 = time.perf_counter()
    n_sims = max(1_000, min(MAX_MC_SIMULATIONS, int(n_simulations)))
    p_grid = tuple(player_grid[:NUM_SLOTS]) + (None,) * max(0, NUM_SLOTS - len(player_grid))
    e_grid = tuple(enemy_grid[:NUM_SLOTS]) + (None,) * max(0, NUM_SLOTS - len(enemy_grid))

    p_eff = compute_side_effective(p_grid, e_grid)
    e_eff = compute_side_effective(e_grid, p_grid)

    if not e_eff:
        return MonteCarloSummary(
            simulations=n_sims, win_rate=(1.0 if p_eff else 0.0), siege_safe_rate=1.0,
            ci99_half_width=0.0, expected_losses=0.0,
            losses_p10=0, losses_p50=0, losses_p90=0,
            lost_power_p50=0, lost_power_p90=0, lost_gold_p50=0, lost_gold_p90=0,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
    if not p_eff:
        return MonteCarloSummary(
            simulations=n_sims, win_rate=0.0, siege_safe_rate=0.0,
            ci99_half_width=0.0, expected_losses=0.0,
            losses_p10=0, losses_p50=0, losses_p90=0,
            lost_power_p50=0, lost_power_p90=0, lost_gold_p50=0, lost_gold_p90=0,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    p_cnt = np.zeros(NUM_SLOTS, dtype=np.float32)
    p_uhp = np.ones(NUM_SLOTS, dtype=np.float32)
    p_udps = np.zeros(NUM_SLOTS, dtype=np.float32)
    p_pwr = np.zeros(NUM_SLOTS, dtype=np.float32)
    p_gold = np.zeros(NUM_SLOTS, dtype=np.float32)
    p_delay = np.zeros(NUM_SLOTS, dtype=np.float32)
    p_orders = _MC_STD_ORDERS.copy()
    p_unstop = np.zeros(NUM_SLOTS, dtype=bool)
    p_daze_close = np.zeros(NUM_SLOTS, dtype=bool)
    p_daze_dist = np.zeros(NUM_SLOTS, dtype=bool)
    p_never_rem = np.zeros(NUM_SLOTS, dtype=bool)
    p_always_rem = np.zeros(NUM_SLOTS, dtype=bool)

    for s, ef in p_eff.items():
        tr = ef.squad.troop
        p_cnt[s] = float(ef.squad.count)
        p_uhp[s] = float(ef.unit_hp)
        p_udps[s] = float(ef.unit_dps)
        p_pwr[s] = float(ef.squad.unit_power)
        p_gold[s] = float(tr.effective_gold_cost)
        if s >= NUM_COLS:
            if not tr.can_attack_from_backline:
                p_delay[s] = 2.0 if p_grid[s - NUM_COLS] is not None else 1.0
            elif tr.is_thrown_melee:
                p_delay[s] = 1.0
        if tr.targets_backline:
            p_orders[s] = _MC_BACK_ORDERS[s]
        p_unstop[s] = tr.unstoppable
        p_daze_close[s] = tr.daze_close
        p_daze_dist[s] = tr.daze_distant
        p_never_rem[s] = tr.never_removed
        p_always_rem[s] = tr.always_removed

    e_cnt = np.zeros(NUM_SLOTS, dtype=np.float32)
    e_uhp = np.ones(NUM_SLOTS, dtype=np.float32)
    e_udps = np.zeros(NUM_SLOTS, dtype=np.float32)
    e_pwr = np.zeros(NUM_SLOTS, dtype=np.float32)
    e_delay = np.zeros(NUM_SLOTS, dtype=np.float32)
    e_orders = _MC_STD_ORDERS.copy()
    e_unstop = np.zeros(NUM_SLOTS, dtype=bool)
    e_daze_close = np.zeros(NUM_SLOTS, dtype=bool)
    e_daze_dist = np.zeros(NUM_SLOTS, dtype=bool)

    for s, ef in e_eff.items():
        tr = ef.squad.troop
        e_cnt[s] = float(ef.squad.count)
        e_uhp[s] = float(ef.unit_hp)
        e_udps[s] = float(ef.unit_dps)
        e_pwr[s] = float(ef.squad.unit_power)
        if s >= NUM_COLS:
            if not tr.can_attack_from_backline:
                e_delay[s] = 2.0 if e_grid[s - NUM_COLS] is not None else 1.0
            elif tr.is_thrown_melee:
                e_delay[s] = 1.0
        if tr.targets_backline:
            e_orders[s] = _MC_BACK_ORDERS[s]
        e_unstop[s] = tr.unstoppable
        e_daze_close[s] = tr.daze_close
        e_daze_dist[s] = tr.daze_distant

    p_mult = np.zeros((NUM_SLOTS, NUM_SLOTS), dtype=np.float32)
    e_mult = np.zeros((NUM_SLOTS, NUM_SLOTS), dtype=np.float32)
    for ps, pef in p_eff.items():
        for es, eef in e_eff.items():
            p_mult[ps, es] = float(damage_multiplier(pef, eef))
            e_mult[es, ps] = float(damage_multiplier(eef, pef))

    p_active_slots = tuple(sorted(p_eff.keys()))
    e_active_slots = tuple(sorted(e_eff.keys()))

    # Split across L3-cache-friendly 25k chunks (multi-threaded across CPU cores for large N >= 50k!)
    chunk_sz = 25_000
    chunk_sizes: list[int] = []
    rem = n_sims
    while rem > 0:
        c = min(chunk_sz, rem)
        chunk_sizes.append(c)
        rem -= c

    shared_args = (
        p_cnt, p_uhp, p_udps, p_pwr, p_gold, p_delay, p_orders, p_mult,
        p_unstop, p_daze_close, p_daze_dist, p_never_rem, p_always_rem,
        e_cnt, e_uhp, e_udps, e_pwr, e_delay, e_orders, e_mult,
        e_unstop, e_daze_close, e_daze_dist,
        siege_slot, p_active_slots, e_active_slots,
    )

    if len(chunk_sizes) >= 2:
        pool = _get_mc_pool()
        futs = [
            pool.submit(_mc_chunk_worker, sz, seed + i * 7919, *shared_args)
            for i, sz in enumerate(chunk_sizes)
        ]
        chunk_out = [f.result() for f in futs]
    else:
        chunk_out = [_mc_chunk_worker(chunk_sizes[0], seed, *shared_args)]

    tot_wins = sum(r[0] for r in chunk_out)
    tot_siege_ok = sum(r[1] for r in chunk_out)
    all_troops = np.concatenate([r[2] for r in chunk_out])
    all_pwr = np.concatenate([r[3] for r in chunk_out])
    all_gold = np.concatenate([r[4] for r in chunk_out])
    tot_ek_pwr = sum(r[5] for r in chunk_out)
    tot_ek_cnt = sum(r[6] for r in chunk_out)
    tot_top_k = sum(r[7] for r in chunk_out)

    win_rate = tot_wins / float(n_sims)
    siege_rate = tot_siege_ok / float(n_sims)
    # 99% confidence half-width (Wilson / normal conservative bound)
    ci99 = 2.576 * math.sqrt(max(0.0, win_rate * (1.0 - win_rate)) / float(n_sims))
    if win_rate in (0.0, 1.0):
        # Rule of three / 99% bound when 0 failures observed: ~4.6 / N
        ci99 = min(0.05, 4.605 / float(n_sims))

    t10, t50, t90 = np.percentile(all_troops, (10, 50, 90))
    p50, p90 = np.percentile(all_pwr, (50, 90))
    g50, g90 = np.percentile(all_gold, (50, 90))

    # Identify #1 Priority Focus Target: enemy squad most likely to kill your troops / break Siege shield!
    sum_ek = float(tot_ek_pwr.sum())
    if sum_ek > 1e-6:
        shares = tuple(float(tot_ek_pwr[i] / sum_ek) for i in range(NUM_SLOTS))
        focus_slot = int(np.argmax(tot_ek_pwr))
    elif e_active_slots:
        # Fallback if player took literally 0 losses (e.g. Royal Knight immunity): pick highest raw enemy DPS
        shares = (0.0,) * NUM_SLOTS
        focus_slot = max(e_active_slots, key=lambda s: float(e_cnt[s] * e_udps[s]))
    else:
        shares = (0.0,) * NUM_SLOTS
        focus_slot = -1

    focus_name = ""
    focus_share = 0.0
    focus_top_prob = 0.0
    focus_exp_troops = 0.0
    focus_reason = ""
    if 0 <= focus_slot < NUM_SLOTS and e_grid[focus_slot] is not None:
        fsq = e_grid[focus_slot]
        focus_name = fsq.display_name
        focus_share = shares[focus_slot]
        focus_top_prob = float(tot_top_k[focus_slot]) / float(n_sims)
        focus_exp_troops = float(tot_ek_cnt[focus_slot]) / float(n_sims)
        siege_col = (siege_slot - NUM_COLS) if (NUM_COLS <= siege_slot < NUM_SLOTS) else -1
        if focus_share > 0.01:
            if siege_col >= 0 and (focus_slot % NUM_COLS) == siege_col:
                focus_reason = f"Threatens Siege shield \u2022 {focus_share * 100:.0f}% of your losses (#1 killer in {focus_top_prob * 100:.0f}% of sims)"
            else:
                focus_reason = f"Causes {focus_share * 100:.0f}% of your losses (#1 killer in {focus_top_prob * 100:.0f}% of sims)"
        else:
            focus_reason = "Highest-DPS enemy squad on the field"

    return MonteCarloSummary(
        simulations=n_sims,
        win_rate=win_rate,
        siege_safe_rate=siege_rate,
        ci99_half_width=ci99,
        expected_losses=float(all_troops.mean()),
        losses_p10=int(round(float(t10))),
        losses_p50=int(round(float(t50))),
        losses_p90=int(round(float(t90))),
        lost_power_p50=int(round(float(p50))),
        lost_power_p90=int(round(float(p90))),
        lost_gold_p50=int(round(float(g50))),
        lost_gold_p90=int(round(float(g90))),
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        focus_slot=focus_slot,
        focus_troop_name=focus_name,
        focus_kill_share=focus_share,
        focus_top_killer_prob=focus_top_prob,
        focus_expected_troops_killed=focus_exp_troops,
        focus_reason=focus_reason,
        enemy_kill_shares=shares,
    )


def simulate_live_battle_state(
    initial_player_grid: Sequence[Squad | None],
    initial_enemy_grid: Sequence[Squad | None],
    *,
    player_power_now: int,
    player_power_init: int,
    enemy_power_now: int,
    enemy_power_init: int,
    siege_slot: int = -1,
    n_simulations: int = 3_000,
) -> LiveBattleUpdate:
    """Dynamically estimate live Win Probability as player & enemy armies deplete mid-battle!"""
    t0 = time.perf_counter()
    p_init = max(1, int(player_power_init))
    e_init = max(1, int(enemy_power_init))
    p_now = max(0, min(p_init, int(player_power_now)))
    e_now = max(0, min(e_init, int(enemy_power_now)))
    p_pct = p_now / float(p_init)
    e_pct = e_now / float(e_init)

    if e_now <= 0 and p_now > 0:
        return LiveBattleUpdate(
            player_power_now=p_now, player_power_init=p_init,
            enemy_power_now=0, enemy_power_init=e_init,
            player_pct=p_pct, enemy_pct=0.0,
            win_rate=1.0, ci99_half_width=0.0,
            status="victory", simulations=0,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
    if p_now <= 0:
        return LiveBattleUpdate(
            player_power_now=0, player_power_init=p_init,
            enemy_power_now=e_now, enemy_power_init=e_init,
            player_pct=0.0, enemy_pct=e_pct,
            win_rate=0.0, ci99_half_width=0.0,
            status="defeat", simulations=0,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # Scale each deployed squad cleanly by live depletion fraction (frontline absorbs attrition faster than backline
    # while redistributing any clamped frontline overflow to the backline so total remaining power matches HUD power!)
    def _deplete_grid(grid: Sequence[Squad | None], ratio: float) -> list[Squad | None]:
        out: list[Squad | None] = [None] * NUM_SLOTS
        active = [(i, sq) for i, sq in enumerate(grid[:NUM_SLOTS]) if sq is not None and sq.count > 0]
        if not active:
            return out
        loss_frac = max(0.0, min(1.0, 1.0 - ratio))
        front = [(i, sq) for i, sq in active if i < NUM_COLS]
        back = [(i, sq) for i, sq in active if i >= NUM_COLS]
        front_pwr = sum(sq.total_power for _, sq in front)
        back_pwr = sum(sq.total_power for _, sq in back)
        tot_pwr = float(front_pwr + back_pwr) or 1.0
        target_lost_pwr = tot_pwr * loss_frac
        target_rem_pwr = max(0.0, tot_pwr - target_lost_pwr)

        if front and back:
            w_front = 1.25 * front_pwr
            w_back = 0.75 * back_pwr
            front_loss = min(float(front_pwr), target_lost_pwr * (w_front / (w_front + w_back)))
            back_loss = min(float(back_pwr), target_lost_pwr - front_loss)
            rem_loss = target_lost_pwr - front_loss - back_loss
            if rem_loss > 0.0:
                front_loss = min(float(front_pwr), front_loss + rem_loss)
            front_keep = max(0.0, min(1.0, 1.0 - front_loss / max(1.0, float(front_pwr))))
            back_keep = max(0.0, min(1.0, 1.0 - back_loss / max(1.0, float(back_pwr))))
        else:
            front_keep = back_keep = max(0.0, min(1.0, ratio))

        for i, sq in active:
            keep_frac = front_keep if i < NUM_COLS else back_keep
            rem_cnt = int(round(sq.count * keep_frac))
            if rem_cnt > 0:
                out[i] = Squad(
                    troop=sq.troop, count=rem_cnt,
                    roster_index=sq.roster_index, tier=sq.tier,
                    source=sq.source, reserve_index=sq.reserve_index,
                )
        # Ensure at least 1 unit remains if power > 0, picking the closest unit power to target_rem_pwr
        if not any(out) and active:
            i0, sq0 = min(active, key=lambda x: abs(x[1].troop.power - target_rem_pwr))
            out[i0] = Squad(troop=sq0.troop, count=1, roster_index=sq0.roster_index, tier=sq0.tier)
        return out

    live_p = _deplete_grid(initial_player_grid, p_pct)
    live_e = _deplete_grid(initial_enemy_grid, e_pct)
    # If aggregate depletion already zeroed the siege guard slot while combat is still ongoing,
    # don't let the heuristic fabricate an instant t=0 siege loss against a near-dead enemy.
    live_siege = siege_slot if (NUM_COLS <= siege_slot < NUM_SLOTS and live_p[siege_slot - NUM_COLS] is not None) else -1
    mc = simulate_battle_monte_carlo(
        live_p, live_e, n_simulations=max(2_000, min(25_000, int(n_simulations))), siege_slot=live_siege, seed=2026
    )
    return LiveBattleUpdate(
        player_power_now=p_now,
        player_power_init=p_init,
        enemy_power_now=e_now,
        enemy_power_init=e_init,
        player_pct=p_pct,
        enemy_pct=e_pct,
        win_rate=mc.win_rate,
        ci99_half_width=mc.ci99_half_width,
        focus_slot=mc.focus_slot,
        focus_troop_name=mc.focus_troop_name,
        focus_kill_share=mc.focus_kill_share,
        status="fighting",
        simulations=mc.simulations,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
    )


def _mc_rerank_score(mc: MonteCarloSummary, objective: str) -> float:
    """Rank finalist placements by Monte Carlo robustness against Magic (blue) & Rare (yellow) enemy rolls."""
    if objective == OBJECTIVE_MAX_WIN:
        return mc.win_rate * 10_000_000.0 + mc.siege_safe_rate * 1_000_000.0 - mc.lost_power_p90 * 25.0 - mc.lost_power_p50 * 40.0
    # OBJECTIVE_PRESERVE: prioritize winning + keeping Siege safe, then minimize median + worst-case 90% losses!
    return (
        mc.win_rate * 10_000_000.0
        + mc.siege_safe_rate * 1_500_000.0
        - mc.lost_gold_p50 * 6.0
        - mc.lost_gold_p90 * 4.0
        - mc.lost_power_p50 * 80.0
        - mc.lost_power_p90 * 50.0
    )


def _apply_monte_carlo_validation(
    best: BattleResult,
    alternatives: tuple[BattleResult, ...],
    e_grid: tuple[Squad | None, ...],
    *,
    objective: str,
    mc_simulations: int,
) -> tuple[BattleResult, tuple[BattleResult, ...], MonteCarloSummary | None]:
    """Re-rank top finalist placements under randomized Magic/Rare rolls, then run full N-sim MC on the winner."""
    if mc_simulations <= 0:
        return best, alternatives, None
    finalists = [best] + list(alternatives)
    # Stage 2: screen all finalists with fast MC (up to 10k each) so the most Rare-proof layout wins!
    if len(finalists) > 1:
        screen_n = min(10_000, max(4_000, mc_simulations // 5))
        scored: list[tuple[float, BattleResult]] = []
        for cand in finalists:
            mc_c = simulate_battle_monte_carlo(
                cand.player_grid, e_grid, n_simulations=screen_n, siege_slot=cand.siege_slot, seed=1337
            )
            scored.append((_mc_rerank_score(mc_c, objective), cand))
        scored.sort(key=lambda x: x[0], reverse=True)
        best = scored[0][1]
        alternatives = tuple(c for _, c in scored[1:4])

    # Stage 3: run the FULL user-configured N simulations (10,000 .. 1,000,000) on the winning placement!
    mc_final = simulate_battle_monte_carlo(
        best.player_grid, e_grid, n_simulations=mc_simulations, siege_slot=best.siege_slot, seed=1337
    )
    return best, alternatives, mc_final


@dataclass
class SolveReport:
    """Solver output with best placement, baseline comparison, Monte Carlo stats, and search stats."""

    best: BattleResult
    alternatives: tuple[BattleResult, ...]
    baseline: BattleResult | None
    evaluated_total: int
    full_sims: int
    exhaustive: bool
    monte_carlo: MonteCarloSummary | None = None


def _best_siege_slot_for_result(
    res: BattleResult,
    locked_siege_slot: int | None = None,
) -> tuple[int, float]:
    """Choose the safest empty Backline slot (4..7) for a Siege Weapon (or evaluate a gate-locked slot)."""
    if locked_siege_slot is not None and NUM_COLS <= locked_siege_slot < NUM_SLOTS:
        if res.player_grid[locked_siege_slot] is not None:
            return -1, -1e9
        empty_back = [locked_siege_slot]
    else:
        empty_back = [s for s in range(NUM_COLS, NUM_SLOTS) if res.player_grid[s] is None]
    if not empty_back:
        return -1, -1e9

    e_grid = res.enemy_grid
    best_slot = empty_back[0]
    best_bonus = -1e12
    for b_slot in empty_back:
        col = b_slot - NUM_COLS
        front_sq = res.player_grid[col]
        front_oc = res.player_outcomes.get(col)
        # 1. Strongest requirement: friendly frontline squad directly in front survives to shield the Siege Weapon!
        bonus = 0.0
        if front_sq is not None:
            if front_oc is not None:
                surv_frac = front_oc.surviving_count / max(1, front_oc.initial_count)
                if front_oc.surviving_count > 0:
                    bonus += 450_000.0 + surv_frac * 60_000.0 + min(30_000.0, front_sq.total_power * 2.0)
                else:
                    bonus -= 350_000.0
            else:
                bonus += 150_000.0
        else:
            bonus -= 450_000.0

        # 2. Avoid opposing backline snipers (targets_backline) in this column
        ef = e_grid[col]
        eb = e_grid[NUM_COLS + col]
        if (ef is not None and ef.troop.targets_backline) or (eb is not None and eb.troop.targets_backline):
            bonus -= 140_000.0

        # 3. Prefer columns with lower total enemy threat
        col_e_pwr = (ef.total_power if ef is not None else 0) + (eb.total_power if eb is not None else 0)
        bonus -= col_e_pwr * 1.5

        if bonus > best_bonus:
            best_bonus = bonus
            best_slot = b_slot
    return best_slot, best_bonus


def _score_with_siege(
    grid: tuple[Squad | None, ...],
    enemy_grid: tuple[Squad | None, ...],
    objective: str,
    locked_siege_slot: int | None = None,
) -> tuple[BattleResult, int, float]:
    """Simulate a <=7-squad grid and pick the safest empty Backline slot (or locked Gate slot) for Siege."""
    res = simulate_battle(grid, enemy_grid, objective=objective, build_details=True)
    s_slot, s_bonus = _best_siege_slot_for_result(res, locked_siege_slot=locked_siege_slot)
    res.siege_slot = s_slot
    return res, s_slot, res.score + s_bonus


def _has_isolated_unleashed(grid: Sequence[Squad | None]) -> bool:
    for slot, sq in enumerate(grid):
        if sq is not None and sq.troop.unleashed:
            if not any(grid[nb] is not None for nb in ADJACENT_SLOTS[slot]):
                return True
    return False


def _bench_worth_taking(
    full_res: BattleResult,
    bench_res: BattleResult,
    dropped_sq: Squad,
    objective: str,
) -> bool:
    """Guard non-siege benching so normal squads are only benched for real power savings or special traits."""
    if bench_res.victory and not full_res.victory:
        return True
    if not bench_res.victory:
        return False
    saved_power = full_res.player_lost_power - bench_res.player_lost_power
    if saved_power <= 0:
        return False
    # Consumables (always_removed) and isolating an Unleashed unit are intentional bench mechanics.
    if dropped_sq.troop.always_removed:
        return True
    if _has_isolated_unleashed(bench_res.player_grid) and not _has_isolated_unleashed(full_res.player_grid):
        return True
    if objective != OBJECTIVE_PRESERVE:
        return False
    # For normal squads, require a clear real Army Power savings (>=10% and >=150 power) so players don't get empty slots over noise.
    return saved_power >= 150 and saved_power >= full_res.player_lost_power * 0.10


def solve_battle(
    player_squads: Sequence[Squad],
    enemy_grid: Sequence[Squad | None],
    *,
    objective: str = OBJECTIVE_PRESERVE,
    baseline_grid: Sequence[Squad | None] | None = None,
    allow_bench: bool = False,
    has_siege_weapon: bool = False,
    locked_siege_slot: int | None = None,
    mc_simulations: int = 0,
    top_k_prescreen: int = 160,
) -> SolveReport:
    """Find the optimal 2x4 placement of `player_squads` against `enemy_grid`.

    - When `has_siege_weapon=True`: reserves 1 Backline slot (B1..B4) for the Siege Weapon
      (Catapult/Trebuchet) and optimizes the best <=7 troop squads + safest shielded Siege slot.
    - For <= 720 distinct placements: evaluates 100% exhaustively in the full tick simulator.
    - For > 720 distinct placements (up to 40,320): screens ALL placements with the exact-buff
      static model, runs full tick simulation on top candidates, and applies 2-opt + 3-cycle
      local polish until a strict optimum is reached.
    """
    e_grid = tuple(enemy_grid[:NUM_SLOTS]) + (None,) * max(0, NUM_SLOTS - len(enemy_grid))
    active_squads = [sq for sq in player_squads if sq is not None and sq.count > 0][:NUM_SLOTS]

    if has_siege_weapon:
        lock_s = (
            int(locked_siege_slot)
            if (locked_siege_slot is not None and NUM_COLS <= int(locked_siege_slot) < NUM_SLOTS)
            else None
        )
        baseline = (
            simulate_battle(baseline_grid, e_grid, objective=objective, build_details=True)
            if baseline_grid is not None
            else None
        )
        if not active_squads:
            empty = (None,) * NUM_SLOTS
            best = simulate_battle(empty, e_grid, objective=objective, build_details=True)
            best.siege_slot = lock_s if lock_s is not None else 4
            return SolveReport(best=best, alternatives=(), baseline=baseline, evaluated_total=1, full_sims=1, exhaustive=True)

        # Build candidate <=7-squad subsets: if 8 squads provided, try benching each 1 squad; if <=7, use directly
        subsets: list[list[Squad]] = (
            [active_squads[:i] + active_squads[i + 1:] for i in range(len(active_squads))]
            if len(active_squads) >= NUM_SLOTS
            else [active_squads]
        )
        sim_cache: dict[tuple, BattleResult] = {}
        e_eff_base = compute_side_effective(e_grid, (None,) * NUM_SLOTS)
        eval_tot = 0
        candidates: list[tuple[float, BattleResult]] = []

        for sub in subsets:
            # Generate placements leaving the locked Gate slot (or any Backline slot) open for the Siege Weapon
            if lock_s is not None:
                sub_grids = [g for g in _unique_grid_permutations(sub) if g[lock_s] is None]
            else:
                sub_grids = [
                    g for g in _unique_grid_permutations(sub)
                    if any(g[bs] is None for bs in range(NUM_COLS, NUM_SLOTS))
                ]
            eval_tot += len(sub_grids)
            if len(sub_grids) <= 180:
                pick_grids = sub_grids
            else:
                scored = [(_fast_static_prescore(g, e_eff_base, objective), idx) for idx, g in enumerate(sub_grids)]
                scored.sort(key=lambda x: x[0], reverse=True)
                pick_grids = [sub_grids[idx] for _, idx in scored[:max(24, top_k_prescreen // max(1, len(subsets)))]]

            sub_best_raw: list[BattleResult] = []
            for g in pick_grids:
                sig = tuple(None if sq is None else (sq.troop.id, sq.count, sq.tier) for sq in g)
                if sig not in sim_cache:
                    sim_cache[sig] = simulate_battle(g, e_grid, objective=objective, build_details=False)
                sub_best_raw.append(sim_cache[sig])
            sub_best_raw.sort(key=lambda r: r.score, reverse=True)

            # Polish top 2 seeds per subset keeping the Siege slot open (and ensuring a surviving frontline shield!)
            for seed in sub_best_raw[:2]:
                opt = _local_polish(seed.player_grid, e_grid, objective, sim_cache, locked_empty_slot=lock_s)
                opt_g = opt.player_grid
                if lock_s is not None:
                    res_s, _ss, sc_s = _score_with_siege(opt_g, e_grid, objective, locked_siege_slot=lock_s)
                    candidates.append((sc_s, res_s))
                    # Always generate tank-shielded variants when the frontline shield ahead of the locked Gate slot
                    # is empty or has thin deterministic survival (<65%) so Monte Carlo finds 100% Siege-safe layouts!
                    shield_f = lock_s - NUM_COLS
                    f_oc = res_s.player_outcomes.get(shield_f)
                    f_surv_frac = (
                        (f_oc.surviving_count / max(1, f_oc.initial_count))
                        if (f_oc is not None and f_oc.initial_count > 0)
                        else 0.0
                    )
                    if f_oc is None or f_surv_frac < 0.65:
                        tank_cands: list[tuple[float, BattleResult]] = []
                        for alt_s in range(NUM_SLOTS):
                            if alt_s in (lock_s, shield_f) or opt_g[alt_s] is None:
                                continue
                            gl = list(opt_g)
                            gl[shield_f], gl[alt_s] = gl[alt_s], gl[shield_f]
                            r_sw, _ss2, sc_sw = _score_with_siege(tuple(gl), e_grid, objective, locked_siege_slot=lock_s)
                            sw_oc = r_sw.player_outcomes.get(shield_f)
                            sw_frac = (
                                (sw_oc.surviving_count / max(1, sw_oc.initial_count))
                                if (sw_oc is not None and sw_oc.initial_count > 0)
                                else 0.0
                            )
                            tank_cands.append((sw_frac * 500_000.0 + sc_sw, r_sw))
                        tank_cands.sort(key=lambda x: x[0], reverse=True)
                        for _tsc, r_sw in tank_cands[:2]:
                            candidates.append((r_sw.score + _best_siege_slot_for_result(r_sw, locked_siege_slot=lock_s)[1], r_sw))
                    continue
                if not any(opt_g[bs] is None for bs in range(NUM_COLS, NUM_SLOTS)):
                    # Swap the empty front slot into the weakest backline slot
                    empty_f = next((fs for fs in range(NUM_COLS) if opt_g[fs] is None), -1)
                    if empty_f >= 0:
                        best_swap_res = None
                        best_swap_sc = -1e18
                        for bs in range(NUM_COLS, NUM_SLOTS):
                            gl = list(opt_g)
                            gl[empty_f], gl[bs] = gl[bs], None
                            r_sw, _ss, sc_sw = _score_with_siege(tuple(gl), e_grid, objective)
                            if sc_sw > best_swap_sc:
                                best_swap_sc = sc_sw
                                best_swap_res = r_sw
                        if best_swap_res is not None:
                            candidates.append((best_swap_sc, best_swap_res))
                    continue
                res_s, _ss, sc_s = _score_with_siege(opt_g, e_grid, objective)
                candidates.append((sc_s, res_s))

        candidates.sort(key=lambda x: x[0], reverse=True)
        # Deduplicate top results and guarantee diverse high-margin Siege-shielded finalists reach Monte Carlo!
        uniq: list[BattleResult] = []
        seen_s: set[tuple] = set()
        for _sc, res in candidates:
            sig = (tuple(None if sq is None else (sq.troop.id, sq.count, sq.tier) for sq in res.player_grid), res.siege_slot)
            if sig not in seen_s:
                seen_s.add(sig)
                uniq.append(res)
        finalists: list[BattleResult] = list(uniq[:6])
        if lock_s is not None and len(uniq) > 6:
            shield_f = lock_s - NUM_COLS
            by_shield = sorted(
                uniq[6:],
                key=lambda r: (
                    (
                        (r.player_outcomes[shield_f].surviving_count / max(1, r.player_outcomes[shield_f].initial_count))
                        if (shield_f in r.player_outcomes and r.player_outcomes[shield_f].initial_count > 0)
                        else 0.0
                    ),
                    r.player_grid[shield_f].total_power if r.player_grid[shield_f] is not None else 0,
                    r.score,
                ),
                reverse=True,
            )
            finalists.extend(by_shield[:4])
        best_s, alts_s, mc_s = _apply_monte_carlo_validation(
            finalists[0], tuple(finalists[1:]), e_grid, objective=objective, mc_simulations=mc_simulations
        )
        return SolveReport(
            best=best_s,
            alternatives=alts_s,
            baseline=baseline,
            evaluated_total=eval_tot,
            full_sims=len(sim_cache),
            exhaustive=(len(subsets) == 1 and eval_tot <= 180),
            monte_carlo=mc_s,
        )

    baseline = (
        simulate_battle(baseline_grid, e_grid, objective=objective, build_details=True)
        if baseline_grid is not None
        else None
    )

    if not active_squads:
        empty = (None,) * NUM_SLOTS
        best = simulate_battle(empty, e_grid, objective=objective, build_details=True)
        return SolveReport(best=best, alternatives=(), baseline=baseline, evaluated_total=1, full_sims=1, exhaustive=True)

    # Generate all unique full placements
    all_grids = list(_unique_grid_permutations(active_squads))
    total_count = len(all_grids)
    sim_cache: dict[tuple, BattleResult] = {}

    if total_count <= 720:
        results = [simulate_battle(g, e_grid, objective=objective, build_details=False) for g in all_grids]
        results.sort(key=lambda r: r.score, reverse=True)
        if allow_bench and len(active_squads) >= 2:
            full_best = results[0]
            cur_best_grid = full_best.player_grid
            seen_b = {tuple(None if sq is None else (sq.troop.id, sq.count, sq.tier) for sq in r.player_grid) for r in results}
            for drop_slot in range(NUM_SLOTS):
                dropped_sq = cur_best_grid[drop_slot]
                if dropped_sq is None:
                    continue
                benched = list(cur_best_grid)
                benched[drop_slot] = None
                opt_b = _local_polish(tuple(benched), e_grid, objective, sim_cache)
                if not _bench_worth_taking(full_best, opt_b, dropped_sq, objective):
                    continue
                sig = tuple(None if sq is None else (sq.troop.id, sq.count, sq.tier) for sq in opt_b.player_grid)
                if sig not in seen_b:
                    seen_b.add(sig)
                    results.append(opt_b)
            results.sort(key=lambda r: r.score, reverse=True)
        best_raw = results[0]
        exhaustive = True
        full_sims = len(results) + len(sim_cache)
        top_alts = results[1:4]
    else:
        # Stage 1: screen ALL distinct placements (exact static buffs + lane clash)
        e_eff_base = compute_side_effective(e_grid, (None,) * NUM_SLOTS)
        scored = [(_fast_static_prescore(g, e_eff_base, objective), idx) for idx, g in enumerate(all_grids)]
        scored.sort(key=lambda x: x[0], reverse=True)
        pick_indices = [idx for _, idx in scored[:top_k_prescreen]]

        # Also inject baseline if provided so we strictly dominate or match current placement
        cand_grids: list[tuple[Squad | None, ...]] = [all_grids[i] for i in pick_indices]
        if baseline_grid is not None:
            cand_grids.append(tuple(baseline_grid))

        # Stage 2: full tick simulation on top candidates
        sim_results: list[BattleResult] = []
        for g in cand_grids:
            sig = tuple(None if sq is None else (sq.troop.id, sq.count, sq.tier) for sq in g)
            if sig not in sim_cache:
                sim_cache[sig] = simulate_battle(g, e_grid, objective=objective, build_details=False)
            sim_results.append(sim_cache[sig])

        sim_results.sort(key=lambda r: r.score, reverse=True)

        # Stage 3: 2-opt + 3-cycle local polish from top 8 distinct seeds
        polished: list[BattleResult] = []
        seen_polished: set[tuple] = set()
        for seed in sim_results[:8]:
            opt = _local_polish(seed.player_grid, e_grid, objective, sim_cache)
            sig = tuple(None if sq is None else (sq.troop.id, sq.count, sq.tier) for sq in opt.player_grid)
            if sig not in seen_polished:
                seen_polished.add(sig)
                polished.append(opt)

        # Optional benching check (e.g. Unleashed Chimera or Always-Removed unit in Preserve mode)
        if allow_bench and len(active_squads) >= 2:
            full_best = max(polished, key=lambda r: r.score)
            cur_best_grid = full_best.player_grid
            for drop_slot in range(NUM_SLOTS):
                dropped_sq = cur_best_grid[drop_slot]
                if dropped_sq is None:
                    continue
                benched = list(cur_best_grid)
                benched[drop_slot] = None
                opt_b = _local_polish(tuple(benched), e_grid, objective, sim_cache)
                if not _bench_worth_taking(full_best, opt_b, dropped_sq, objective):
                    continue
                sig = tuple(None if sq is None else (sq.troop.id, sq.count, sq.tier) for sq in opt_b.player_grid)
                if sig not in seen_polished:
                    seen_polished.add(sig)
                    polished.append(opt_b)

        polished.sort(key=lambda r: r.score, reverse=True)
        best_raw = polished[0]
        top_alts = polished[1:4]
        exhaustive = False
        full_sims = len(sim_cache)

    # Re-simulate best & alternatives with full human-readable tactical details
    best_detailed = simulate_battle(best_raw.player_grid, e_grid, objective=objective, build_details=True)
    alts_detailed = tuple(
        simulate_battle(alt.player_grid, e_grid, objective=objective, build_details=True)
        for alt in top_alts
    )
    best_final, alts_final, mc_final = _apply_monte_carlo_validation(
        best_detailed, alts_detailed, e_grid, objective=objective, mc_simulations=mc_simulations
    )
    return SolveReport(
        best=best_final,
        alternatives=alts_final,
        baseline=baseline,
        evaluated_total=total_count,
        full_sims=full_sims,
        exhaustive=exhaustive,
        monte_carlo=mc_final,
    )


@dataclass
class LoadoutRecommendation:
    """Optimal 8-squad army selected from the player's full Active Army + Reserves pool."""

    report: SolveReport
    required_power: int
    selected_power: int
    meets_required_power: bool
    keep_army: dict[int, int]         # active army roster_index -> target battlefield slot (0..7)
    swap_out_army: tuple[int, ...]    # active army roster_indices to bench into Reserves
    take_reserves: dict[int, int]     # reserve_index -> target battlefield slot (0..7)
    reserve_to_army_slot: dict[int, int]  # reserve_index -> suggested YOUR ARMY slot to place it into
    current_army_report: SolveReport | None = None
    pool_size: int = 0
    has_siege_weapon: bool = False
    siege_slot: int = -1
    offscreen_take_up: tuple[Squad, ...] = ()
    offscreen_take_down: tuple[Squad, ...] = ()


def _squad_pool_score(sq: Squad, e_eff: dict[int, EffectiveSquad]) -> float:
    """Heuristic single-squad value against an enemy formation for seeding reserve selection."""
    tr = sq.troop
    power = float(sq.total_power)
    if power <= 0.0:
        return 0.0
    if not e_eff:
        return power

    # Average offensive & defensive efficiency across all enemies weighted by enemy power
    e_total_p = sum(ef.squad.total_power for ef in e_eff.values()) or 1
    base_hp, base_dmg = _calibrated_base_stats(tr)
    dummy_eff = EffectiveSquad(
        slot=0,
        squad=sq,
        unit_hp=max(1.0, base_hp * sq.tier_mult),
        unit_dps=max(0.0, base_dmg * sq.tier_mult * (2.0 if tr.hits_twice else 1.0)),
        elements=tuple(
            [e for e, f in (("fire", tr.dmg_fire), ("cold", tr.dmg_cold), ("lightning", tr.dmg_lightning)) if f]
            or ["physical"]
        ),
        intangible=tr.intangible,
        block_broken=False,
    )
    out_w = 0.0
    in_w = 0.0
    for ef in e_eff.values():
        w = ef.squad.total_power / e_total_p
        out_w += w * damage_multiplier(dummy_eff, ef)
        in_w += w * damage_multiplier(ef, dummy_eff)

    # Reward strong counters and tankiness against this enemy army
    matchup_factor = (0.45 + 0.55 * min(3.0, out_w)) / (0.35 + 0.65 * max(0.15, in_w))

    # Bonus for high-leverage army-wide / positional support auras & disruption
    aura_bonus = 0.0
    if tr.aura_invigorated or tr.aura_inspired or tr.aura_endurance or tr.aura_intangible:
        aura_bonus += 0.28
    if tr.empower_fire and any(ef.squad.troop.vuln_fire for ef in e_eff.values()):
        aura_bonus += 0.35
    if tr.empower_lightning and any(ef.squad.troop.vuln_lightning for ef in e_eff.values()):
        aura_bonus += 0.35
    if tr.aura_no_block and any(ef.squad.troop.blocks_ranged for ef in e_eff.values()):
        aura_bonus += 0.45
    if tr.aura_siphon:
        aura_bonus += 0.35
    if (tr.daze_close or tr.daze_distant) and any(not ef.squad.troop.unstoppable for ef in e_eff.values()):
        aura_bonus += 0.30
    if tr.never_removed:
        aura_bonus += 0.20

    # Small scaling boost so elite support units with moderate counts still enter the candidate shortlist
    return power * (matchup_factor + aura_bonus) + (aura_bonus * 2500.0)


def _arrange_seed_grid(team: Sequence[Squad]) -> tuple[Squad | None, ...]:
    """Quickly place up to 8 squads into sensible Front (melee) / Back (ranged) slots."""
    melee = sorted([s for s in team if not s.troop.can_attack_from_backline], key=lambda s: s.total_power, reverse=True)
    ranged = sorted([s for s in team if s.troop.can_attack_from_backline], key=lambda s: s.total_power, reverse=True)
    grid: list[Squad | None] = [None] * NUM_SLOTS
    # Place melee in Front 0..3 first, ranged in Back 4..7 first, then overflow cleanly
    f_idx = 0
    b_idx = NUM_COLS
    for sq in melee:
        if f_idx < NUM_COLS:
            grid[f_idx] = sq
            f_idx += 1
        elif b_idx < NUM_SLOTS:
            grid[b_idx] = sq
            b_idx += 1
    for sq in ranged:
        if b_idx < NUM_SLOTS:
            grid[b_idx] = sq
            b_idx += 1
        elif f_idx < NUM_COLS:
            grid[f_idx] = sq
            f_idx += 1
    return tuple(grid)


def _enforce_required_power(
    team: list[Squad],
    pool: Sequence[Squad],
    required_power: int,
    max_squads: int,
) -> list[Squad]:
    """Upgrade lowest-power slots with unused higher-power pool squads until required_power is met."""
    if required_power <= 0:
        return team
    chosen = list(team[:max_squads])
    used_ids = {id(s) for s in chosen}
    unused_by_pwr = sorted([s for s in pool if id(s) not in used_ids], key=lambda s: s.total_power, reverse=True)

    # First fill any empty slots if under max_squads
    while len(chosen) < max_squads and unused_by_pwr and sum(s.total_power for s in chosen) < required_power:
        nxt = unused_by_pwr.pop(0)
        chosen.append(nxt)

    # Then swap weakest chosen squad for strongest unused squad until power target met
    while unused_by_pwr and sum(s.total_power for s in chosen) < required_power:
        weakest_idx = min(range(len(chosen)), key=lambda i: chosen[i].total_power)
        strongest = unused_by_pwr[0]
        if strongest.total_power <= chosen[weakest_idx].total_power:
            break
        chosen[weakest_idx] = unused_by_pwr.pop(0)
    return chosen


def select_best_army_from_pool(
    pool_squads: Sequence[Squad],
    enemy_grid: Sequence[Squad | None],
    *,
    objective: str = OBJECTIVE_PRESERVE,
    required_power: int = 0,
    allow_bench: bool = False,
    has_siege_weapon: bool = False,
    locked_siege_slot: int | None = None,
    mc_simulations: int = 0,
    max_squads: int = NUM_SLOTS,
) -> LoadoutRecommendation:
    """Choose the optimal army from Active Army + Reserves against an enemy formation.

    When `has_siege_weapon=True`, reserves 1 Backline slot (B1..B4) for the Siege Weapon
    and selects the best 7 combat squads (with a shielded frontline defender in front of it).
    """
    deploy_cap = min(max_squads, NUM_SLOTS - 1 if has_siege_weapon else NUM_SLOTS)
    e_grid = tuple(enemy_grid[:NUM_SLOTS]) + (None,) * max(0, NUM_SLOTS - len(enemy_grid))
    pool = [sq for sq in pool_squads if sq is not None and sq.count > 0]
    active_army = [sq for sq in pool if sq.source == "army" and 0 <= sq.roster_index < NUM_SLOTS]

    # Evaluate current active army alone as baseline comparison (so user sees the gain from Reserves!)
    current_army_report: SolveReport | None = None
    if active_army:
        current_army_report = solve_battle(
            active_army, e_grid, objective=objective, allow_bench=allow_bench,
            has_siege_weapon=has_siege_weapon, locked_siege_slot=locked_siege_slot, top_k_prescreen=60,
        )

    if len(pool) <= deploy_cap:
        chosen_team = list(pool)
        report = solve_battle(
            chosen_team,
            e_grid,
            objective=objective,
            baseline_grid=(current_army_report.best.player_grid if current_army_report else None),
            allow_bench=allow_bench,
            has_siege_weapon=has_siege_weapon,
            locked_siege_slot=locked_siege_slot,
            mc_simulations=mc_simulations,
        )
    else:
        e_eff = compute_side_effective(e_grid, (None,) * NUM_SLOTS)
        lock_s = (
            int(locked_siege_slot)
            if (has_siege_weapon and locked_siege_slot is not None and NUM_COLS <= int(locked_siege_slot) < NUM_SLOTS)
            else None
        )
        # In Siege mode (7 deployed squads), an 8th kept active squad still contributes its power to Army Power.
        def _effective_army_power(team: Sequence[Squad]) -> int:
            pwr = sum(sq.total_power for sq in team)
            if has_siege_weapon and active_army:
                team_ids = {id(sq) for sq in team}
                extra_bench = max((sq.total_power for sq in active_army if id(sq) not in team_ids), default=0)
                pwr += extra_bench
            return pwr

        # Check whether ANY deploy_cap-squad subset of pool can satisfy required_power
        top_power_pool = sorted(pool, key=lambda s: s.total_power, reverse=True)
        max_possible_power = _effective_army_power(top_power_pool[:deploy_cap])
        enforce_req = required_power > 0 and max_possible_power >= required_power

        # Rank all pool squads by counter-adjusted score
        scored_pool = sorted(pool, key=lambda s: _squad_pool_score(s, e_eff), reverse=True)

        # Build diverse seed rosters of size <= deploy_cap
        seeds: list[list[Squad]] = []
        if active_army:
            base_seed = sorted(active_army, key=lambda s: _squad_pool_score(s, e_eff), reverse=True)[:deploy_cap]
            if len(base_seed) < deploy_cap:
                used = {id(s) for s in base_seed}
                for sq in scored_pool:
                    if id(sq) not in used:
                        base_seed.append(sq)
                        used.add(id(sq))
                        if len(base_seed) >= deploy_cap:
                            break
            seeds.append(base_seed)

        # Seed 2: Top counter-weighted score
        seeds.append(scored_pool[:deploy_cap])
        # Seed 3: Top raw power
        seeds.append(top_power_pool[:deploy_cap])
        # Seed 4: Balanced melee + ranged/support (4 melee + 3 ranged when siege takes 1 backline slot!)
        melee_c = [s for s in scored_pool if not s.troop.can_attack_from_backline]
        ranged_c = [s for s in scored_pool if s.troop.can_attack_from_backline]
        n_ranged = 3 if has_siege_weapon else 4
        bal = melee_c[:4] + ranged_c[:n_ranged]
        used_bal = {id(s) for s in bal}
        for sq in scored_pool:
            if len(bal) >= deploy_cap:
                break
            if id(sq) not in used_bal:
                bal.append(sq)
                used_bal.add(id(sq))
        seeds.append(bal[:deploy_cap])

        sim_cache: dict[tuple, BattleResult] = {}

        def _fast_eval(g: tuple[Squad | None, ...]) -> BattleResult:
            sig = tuple(None if sq is None else (sq.troop.id, sq.count, sq.tier) for sq in g)
            cached = sim_cache.get(sig)
            if cached is not None:
                return cached
            res = simulate_battle(g, e_grid, objective=objective, dt=1.0, max_ticks=60, build_details=False)
            sim_cache[sig] = res
            return res

        def _siege_valid_grid(g: Sequence[Squad | None]) -> bool:
            if not has_siege_weapon:
                return True
            if lock_s is not None:
                return g[lock_s] is None
            return any(g[bs] is None for bs in range(NUM_COLS, NUM_SLOTS))

        def _grid_score(res: BattleResult) -> float:
            if not has_siege_weapon:
                return res.score
            return res.score + _best_siege_slot_for_result(res, locked_siege_slot=lock_s)[1]

        def _fast_2opt(start_g: tuple[Squad | None, ...]) -> BattleResult:
            """Fast pairwise 2-opt polish using dt=1.0 (10x faster than full 3-cycle polish for pool screening)."""
            b = _fast_eval(start_g)
            b_sc = _grid_score(b)
            for _ in range(4):
                imp = False
                cur = list(b.player_grid)
                for i in range(NUM_SLOTS):
                    for j in range(i + 1, NUM_SLOTS):
                        if cur[i] is None and cur[j] is None:
                            continue
                        cur[i], cur[j] = cur[j], cur[i]
                        if not _siege_valid_grid(cur):
                            cur[i], cur[j] = cur[j], cur[i]
                            continue
                        cand = _fast_eval(tuple(cur))
                        cur[i], cur[j] = cur[j], cur[i]
                        c_sc = _grid_score(cand)
                        if c_sc > b_sc + 1e-6:
                            b = cand
                            b_sc = c_sc
                            imp = True
                if not imp:
                    break
            return b

        def _team_rank_score(res: BattleResult, team: Sequence[Squad]) -> float:
            keep_n = sum(1 for sq in team if sq.source == "army")
            pwr = _effective_army_power(team)
            req_pen = -1e12 if (enforce_req and pwr < required_power) else 0.0
            return _grid_score(res) + keep_n * 0.5 + req_pen

        # Evaluate each seed via fast 2-opt polish
        best_res: BattleResult | None = None
        best_team: list[Squad] = []
        best_rank = -1e18

        for raw_seed in seeds:
            team = _enforce_required_power(raw_seed, pool, required_power if enforce_req else 0, deploy_cap)
            seed_grid = _arrange_seed_grid(team)
            if has_siege_weapon and not _siege_valid_grid(seed_grid):
                gl = list(seed_grid)
                target_empty = lock_s if lock_s is not None else (NUM_SLOTS - 1)
                ef = next((i for i in range(NUM_SLOTS) if i != target_empty and gl[i] is None), -1)
                if ef >= 0:
                    gl[ef], gl[target_empty] = gl[target_empty], None
                    seed_grid = tuple(gl)
            opt = _fast_2opt(seed_grid)
            rk = _team_rank_score(opt, team)
            if rk > best_rank:
                best_rank = rk
                best_res = opt
                best_team = [sq for sq in opt.player_grid if sq is not None]

        # Build shortlist of promising reserve/pool candidates for swap refinement
        shortlist: list[Squad] = []
        seen_ids: set[int] = set()
        for src_list in (scored_pool[:16], top_power_pool[:12], active_army):
            for sq in src_list:
                if id(sq) not in seen_ids:
                    seen_ids.add(id(sq))
                    shortlist.append(sq)

        assert best_res is not None
        for _pass in range(3):
            improved = False
            cur_grid = list(best_res.player_grid)
            cur_ids = {id(sq) for sq in cur_grid if sq is not None}

            for cand in shortlist:
                if id(cand) in cur_ids:
                    continue
                slot_trials: list[tuple[float, int, tuple[Squad | None, ...]]] = []
                for slot in range(NUM_SLOTS):
                    if lock_s is not None and slot == lock_s:
                        continue
                    old_sq = cur_grid[slot]
                    # Never fill the reserved Siege backline slot when already at deploy_cap
                    if old_sq is None and sum(1 for x in cur_grid if x is not None) >= deploy_cap:
                        continue
                    trial_grid = list(cur_grid)
                    trial_grid[slot] = cand
                    if not _siege_valid_grid(trial_grid):
                        continue
                    trial_squads = [sq for sq in trial_grid if sq is not None]
                    if enforce_req and _effective_army_power(trial_squads) < required_power:
                        continue
                    tg = tuple(trial_grid)
                    r0 = _fast_eval(tg)
                    slot_trials.append((_grid_score(r0), slot, tg))
                if not slot_trials:
                    continue
                slot_trials.sort(key=lambda x: x[0], reverse=True)
                for _sc0, _slot, tg in slot_trials[:2]:
                    opt = _fast_2opt(tg)
                    trial_team = [sq for sq in opt.player_grid if sq is not None]
                    rk = _team_rank_score(opt, trial_team)
                    if rk > best_rank + 1e-6:
                        best_rank = rk
                        best_res = opt
                        best_team = trial_team
                        cur_grid = list(best_res.player_grid)
                        cur_ids = {id(sq) for sq in cur_grid if sq is not None}
                        improved = True
                        break
            if not improved:
                break

        # Final thorough solve of the winning team (including safest Backline Siege slot & full N-sim MC!)
        report = solve_battle(
            best_team,
            e_grid,
            objective=objective,
            baseline_grid=(current_army_report.best.player_grid if current_army_report else None),
            allow_bench=allow_bench,
            has_siege_weapon=has_siege_weapon,
            locked_siege_slot=locked_siege_slot,
            mc_simulations=mc_simulations,
            top_k_prescreen=120,
        )

    # Map winning placement back to YOUR ARMY (KEEP / SWAP OUT) and RESERVE TROOPS (TAKE)
    keep_army: dict[int, int] = {}
    take_reserves: dict[int, int] = {}
    selected_power = 0
    for slot, sq in enumerate(report.best.player_grid):
        if sq is None:
            continue
        selected_power += sq.total_power
        if sq.source == "army" and 0 <= sq.roster_index < NUM_SLOTS:
            keep_army[sq.roster_index] = slot
        elif sq.source == "reserve" and sq.reserve_index >= 0:
            take_reserves[sq.reserve_index] = slot

    active_indices = sorted({sq.roster_index for sq in active_army})
    swap_out_army = tuple(i for i in active_indices if i not in keep_army)

    # In Siege mode (7 deployed squads), only swap out as many YOUR ARMY cards as needed for TAKE reserves!
    # (Any extra kept active card simply sits benched in slot 8 while providing extra Army Power.)
    if has_siege_weapon and len(swap_out_army) > len(take_reserves):
        # Keep the highest-power extra active squad(s) in YOUR ARMY so no unnecessary swaps are asked for
        extra_n = len(swap_out_army) - len(take_reserves)
        army_by_idx = {sq.roster_index: sq for sq in active_army}
        extras_sorted = sorted(swap_out_army, key=lambda idx: army_by_idx[idx].total_power, reverse=True)
        for keep_extra in extras_sorted[:extra_n]:
            keep_army[keep_extra] = -1  # -1 = stays in YOUR ARMY as 8th benched squad (Siege takes 1 BF slot)
            selected_power += army_by_idx[keep_extra].total_power
        swap_out_army = tuple(i for i in active_indices if i not in keep_army)

    free_army_slots = [
        i for i in range(NUM_SLOTS) if i not in keep_army and i not in swap_out_army
    ] + list(swap_out_army)
    reserve_to_army_slot: dict[int, int] = {}
    for res_idx, free_slot in zip(sorted(take_reserves.keys()), free_army_slots):
        reserve_to_army_slot[res_idx] = free_slot

    return LoadoutRecommendation(
        report=report,
        required_power=required_power,
        selected_power=selected_power,
        meets_required_power=(required_power <= 0 or selected_power >= required_power),
        keep_army=keep_army,
        swap_out_army=swap_out_army,
        take_reserves=take_reserves,
        reserve_to_army_slot=reserve_to_army_slot,
        current_army_report=current_army_report,
        pool_size=len(pool),
        has_siege_weapon=has_siege_weapon,
        siege_slot=report.best.siege_slot,
    )


def _row_cards_from_reserve_squads(squads: Sequence[Squad], visible_rows: int = 0) -> list[list[Squad | None]]:
    """Arrange reserve squads (by `reserve_index`) into 4-column rows, preserving empty/occluded cells as None."""
    by_idx = {sq.reserve_index: sq for sq in squads if sq is not None and sq.count > 0 and sq.reserve_index >= 0}
    max_r = max((idx // NUM_COLS for idx in by_idx), default=-1)
    n_rows = max(visible_rows, max_r + 1)
    rows: list[list[Squad | None]] = []
    for r in range(n_rows):
        row = [by_idx.get(r * NUM_COLS + c) for c in range(NUM_COLS)]
        rows.append(row)
    while rows and all(cell is None for cell in rows[-1]):
        rows.pop()
    return rows


def _rows_compatible(a: Sequence[Squad | None], b: Sequence[Squad | None]) -> tuple[bool, int]:
    """Check whether two 4-slot reserve rows represent the same row (tolerating tooltip-occluded None cells)."""
    matches = 0
    for ca, cb in zip(a, b):
        if ca is None or cb is None:
            continue
        if ca.troop.id != cb.troop.id or ca.tier != cb.tier:
            return False, 0
        # Allow minor count OCR noise only if exact or within 10% (exact strongly preferred)
        if ca.count != cb.count:
            return False, 0
        matches += 1
    return (matches >= 1), matches


def merge_reserves_rows(
    existing_rows: Sequence[Sequence[Squad | None]],
    new_reserve_squads: Sequence[Squad],
    *,
    scroll_frac: float = 0.0,
    prev_scroll_frac: float = 0.0,
) -> tuple[list[list[Squad | None]], list[Squad]]:
    """Stitch newly scanned Reserve rows into existing rows across scrolling and tooltip occlusions.

    Matches overlapping rows on `(troop.id, tier, count)`, fills any tooltip-covered `None` gaps,
    and appends/prepends non-overlapping scrolled rows using `scroll_frac` order.
    """
    old_rows = [list(r) for r in existing_rows if any(c is not None for c in r)]
    new_rows = _row_cards_from_reserve_squads(new_reserve_squads)
    if not new_rows:
        return old_rows, _flatten_reserve_rows(old_rows)
    if not old_rows:
        return new_rows, _flatten_reserve_rows(new_rows)

    n_old = len(old_rows)
    n_new = len(new_rows)
    best_align: tuple[int, int, int, int] | None = None  # (matched_cards, matched_rows, -abs_shift, shift)
    for shift in range(-(n_new - 1), n_old):
        ok = True
        matched_rows = 0
        matched_cards = 0
        for j in range(n_new):
            i = shift + j
            if 0 <= i < n_old:
                compat, m_cnt = _rows_compatible(old_rows[i], new_rows[j])
                if not compat:
                    ok = False
                    break
                matched_rows += 1
                matched_cards += m_cnt
        if ok and matched_rows >= 1 and matched_cards >= 2:
            # Prefer larger overlap (cards, then rows), breaking ties toward shift aligned with scroll direction
            cand = (matched_cards, matched_rows, -abs(shift), shift)
            if best_align is None or cand[:3] > best_align[:3]:
                best_align = cand

    if best_align is not None:
        shift = best_align[3]
        start = min(0, shift)
        end = max(n_old, shift + n_new)
        merged: list[list[Squad | None]] = []
        for idx in range(start, end):
            row: list[Squad | None] = [None] * NUM_COLS
            if 0 <= idx < n_old:
                for c in range(NUM_COLS):
                    if old_rows[idx][c] is not None:
                        row[c] = old_rows[idx][c]
            j = idx - shift
            if 0 <= j < n_new:
                for c in range(NUM_COLS):
                    if new_rows[j][c] is not None:
                        # Fill tooltip-covered None gaps (or keep fresh card)
                        row[c] = new_rows[j][c]
            if any(c is not None for c in row):
                merged.append(row)
        return merged, _flatten_reserve_rows(merged)

    # Zero overlapping rows (e.g. user jumped straight from top to a far page): order by scrollbar position
    if scroll_frac + 0.05 < prev_scroll_frac:
        merged = new_rows + old_rows
    else:
        merged = old_rows + new_rows
    return merged, _flatten_reserve_rows(merged)


def _flatten_reserve_rows(rows: Sequence[Sequence[Squad | None]]) -> list[Squad]:
    out: list[Squad] = []
    for r_idx, row in enumerate(rows):
        for c_idx, sq in enumerate(row):
            if sq is None or sq.count <= 0:
                continue
            out.append(
                Squad(
                    troop=sq.troop,
                    count=sq.count,
                    tier=sq.tier,
                    source="reserve",
                    reserve_index=r_idx * NUM_COLS + c_idx,
                )
            )
    return out


def reconcile_live_reserves(
    loadout: LoadoutRecommendation,
    live_army: dict[int, tuple[str, int, int | None]],
    live_reserves: dict[int, tuple[str, int, int | None]],
    *,
    scroll_has_above: bool = False,
    scroll_has_below: bool = False,
    scroll_frac: float = 0.0,
    saved_pool: Sequence[Squad] = (),
) -> LoadoutRecommendation:
    """Recompute live KEEP / TAKE / SWAP OUT highlights as the player swaps or scrolls cards on Reserves.

    Also detects any recommended TAKE squads currently scrolled off-screen and classifies them into
    `offscreen_take_up` / `offscreen_take_down` so the overlay can show a SCROLL UP / SCROLL DOWN hint.
    """
    target_entries: list[tuple[int, Squad]] = [
        (slot, sq)
        for slot, sq in enumerate(loadout.report.best.player_grid)
        if sq is not None and sq.count > 0
    ]
    # Match highest-power target stacks first so larger stacks claim matching cards before smaller ones
    target_entries.sort(key=lambda item: item[1].total_power, reverse=True)

    def _pick_best_slot(
        sq: Squad,
        slots_map: dict[int, tuple[str, int, int | None]],
        used: set[int],
    ) -> int | None:
        want_p = sq.troop.portrait_medium
        want_t = sq.tier
        cands: list[tuple[float, int]] = []
        for idx, (fname, tier, cnt) in slots_map.items():
            if idx in used or fname != want_p or tier != want_t:
                continue
            if cnt is not None:
                # Avoid letting a tiny duplicate stack satisfy a massive target stack when counts were disambiguated
                if cnt < max(1, int(sq.count * 0.45)):
                    continue
                diff = abs(cnt - sq.count) / max(1.0, float(sq.count))
                cands.append((diff, idx))
            else:
                cands.append((0.0, idx))
        if not cands:
            return None
        cands.sort(key=lambda x: (x[0], x[1]))
        return cands[0][1]

    keep_army: dict[int, int] = {}
    take_reserves: dict[int, int] = {}
    used_army: set[int] = set()
    used_res: set[int] = set()
    unmatched_targets: list[tuple[int, Squad]] = []
    still_missing: list[Squad] = []

    # 1. Mark every optimal unit currently sitting in YOUR ARMY as ✓ CORRECT
    for t_slot, sq in target_entries:
        a_idx = _pick_best_slot(sq, live_army, used_army)
        if a_idx is not None:
            used_army.add(a_idx)
            keep_army[a_idx] = t_slot
        else:
            unmatched_targets.append((t_slot, sq))

    # 2. Mark remaining optimal units found in currently visible RESERVE TROOPS as TAKE (green clockwise Glow 2)
    for t_slot, sq in unmatched_targets:
        r_idx = _pick_best_slot(sq, live_reserves, used_res)
        if r_idx is not None:
            used_res.add(r_idx)
            take_reserves[r_idx] = t_slot
        else:
            still_missing.append(sq)

    # 2b. Classify any off-screen recommended TAKE squads as SCROLL UP vs SCROLL DOWN
    off_up: list[Squad] = []
    off_down: list[Squad] = []
    if still_missing:
        # Estimate the saved row index currently centered in the viewport
        max_saved_row = max(
            (s.reserve_index // NUM_COLS for s in saved_pool if s.source == "reserve" and s.reserve_index >= 0),
            default=0,
        )
        vis_rows = max(1, (max(live_reserves.keys(), default=0) // NUM_COLS) + 1)
        est_top_row = scroll_frac * max(0.0, float(max_saved_row + 1 - vis_rows))
        for sq in still_missing:
            if sq.source == "reserve" and sq.reserve_index >= 0 and max_saved_row > 0:
                sq_row = float(sq.reserve_index // NUM_COLS)
                if sq_row < est_top_row - 0.25 and scroll_has_above:
                    off_up.append(sq)
                elif scroll_has_below:
                    off_down.append(sq)
                elif scroll_has_above:
                    off_up.append(sq)
            elif scroll_has_below and not scroll_has_above:
                off_down.append(sq)
            elif scroll_has_above and not scroll_has_below:
                off_up.append(sq)
            elif scroll_has_below:
                off_down.append(sq)

    # 3. Any non-optimal cards currently in YOUR ARMY that must make room get SWAP OUT (red reverse Glow 2)
    non_optimal_army = [idx for idx in sorted(live_army.keys()) if idx not in keep_army]
    empty_army = [i for i in range(NUM_SLOTS) if i not in live_army]
    total_missing_from_army = len(take_reserves) + len(still_missing)
    need_swaps = max(0, total_missing_from_army - len(empty_army))

    if loadout.has_siege_weapon and len(non_optimal_army) > need_swaps:
        # In 7+1 Siege mode, up to 1 extra active squad can stay benched in YOUR ARMY once swaps are satisfied.
        # Prefer swapping out the exact squad(s) marked in loadout.swap_out_army (and lowest-power excess first)
        # so the live Reserves red glow ALWAYS agrees with the Atlas Map overlay instead of picking by slot index!
        saved_army_pwr = {
            sq.roster_index: sq.total_power
            for sq in saved_pool
            if sq.source == "army" and 0 <= sq.roster_index < NUM_SLOTS
        }
        saved_by_portrait: dict[tuple[str, int], int] = {}
        for sq in saved_pool:
            key_p = (sq.troop.portrait_medium, sq.tier)
            saved_by_portrait[key_p] = max(saved_by_portrait.get(key_p, 0), sq.troop.power)

        def _swap_out_priority(a_idx: int) -> tuple[int, int, int]:
            in_orig = 0 if a_idx in loadout.swap_out_army else 1
            if a_idx in saved_army_pwr:
                est_pwr = saved_army_pwr[a_idx]
            else:
                fn, tr, cnt = live_army[a_idx]
                est_pwr = (cnt or 0) * saved_by_portrait.get((fn, tr), 1)
            return (in_orig, est_pwr, a_idx)

        ordered_non_opt = sorted(non_optimal_army, key=_swap_out_priority)
        swap_out_list = ordered_non_opt[:need_swaps] if need_swaps > 0 else []
        for extra_idx in non_optimal_army:
            if extra_idx not in swap_out_list:
                keep_army[extra_idx] = -1  # ✓ BENCH
        swap_out_army = tuple(sorted(swap_out_list))
    else:
        if need_swaps > 0:
            swap_out_army = tuple(non_optimal_army[:need_swaps])
        elif unmatched_targets and not empty_army:
            swap_out_army = tuple(non_optimal_army[:len(unmatched_targets)])
        else:
            swap_out_army = ()

    free_army_slots = empty_army + list(swap_out_army)
    reserve_to_army_slot: dict[int, int] = {}
    for res_idx, free_slot in zip(sorted(take_reserves.keys()), free_army_slots):
        reserve_to_army_slot[res_idx] = free_slot

    return LoadoutRecommendation(
        report=loadout.report,
        required_power=loadout.required_power,
        selected_power=loadout.selected_power,
        meets_required_power=loadout.meets_required_power,
        keep_army=keep_army,
        swap_out_army=swap_out_army,
        take_reserves=take_reserves,
        reserve_to_army_slot=reserve_to_army_slot,
        current_army_report=loadout.current_army_report,
        pool_size=loadout.pool_size,
        has_siege_weapon=loadout.has_siege_weapon,
        siege_slot=loadout.siege_slot,
        offscreen_take_up=tuple(off_up),
        offscreen_take_down=tuple(off_down),
    )
