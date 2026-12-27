"""Conquerors of Wraeclast troop catalog, structured combat traits, and portrait assets."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path

from PIL import Image

from vb_assets import open_asset_image, read_asset_text, resolve_asset
from vb_config import APP_DIR, DATA_DIR

TROOPS_REL_PATH = "vb_assets/troops.json"
SMALL_PORTRAITS_REL = "vb_assets/portraits_small"
MEDIUM_PORTRAITS_REL = "vb_assets/portraits_medium"
FEATURE_ICONS_REL = "vb_assets/feature_icons"
ARTWORK_REL = "vb_assets/artwork"


@dataclass(frozen=True)
class Troop:
    """Immutable definition of one Conquerors of Wraeclast troop type."""

    id: str
    name: str
    faction: str
    power: int
    life: int
    damage: int
    atlas_cost: int
    bastion_cost: int
    tags: tuple[str, ...]
    resistances: tuple[str, ...]
    mods: tuple[tuple[str, str], ...]
    portrait_small: str
    portrait_medium: str

    # Combat class & targeting flags
    is_melee: bool
    is_ranged: bool
    is_thrown_melee: bool
    targets_backline: bool
    can_attack_from_backline: bool
    counts_as_ranged_attack: bool

    # Creature & size tags
    is_human: bool
    is_beast: bool
    is_undead: bool
    is_gargantuan: bool
    is_lightweight: bool

    # Vulnerabilities & resistances
    vuln_fire: bool
    vuln_cold: bool
    vuln_lightning: bool
    res_fire: bool
    res_cold: bool
    res_lightning: bool

    # Innate elemental damage & tag counters
    dmg_fire: bool
    dmg_cold: bool
    dmg_lightning: bool
    vs_beasts: bool
    vs_humans: bool
    vs_undead: bool
    vs_gargantuan: bool
    vs_lightweight: bool
    hits_twice: bool
    uses_unholy_magic: bool

    # Defensive flags
    blocks_ranged: bool
    sturdy: bool
    intangible: bool
    immune_unholy_magic: bool
    unstoppable: bool

    # Positional auras, buffs & debuffs
    aura_endurance: bool
    aura_inspired: bool
    aura_invigorated: bool
    aura_intangible: bool
    empower_fire: bool
    empower_lightning: bool
    aura_no_block: bool
    aura_siphon: bool
    daze_close: bool
    daze_distant: bool
    unleashed: bool
    vampiric: bool

    # Casualty persistence
    never_removed: bool
    always_removed: bool

    def __hash__(self) -> int:
        return hash(self.id)

    @property
    def effective_gold_cost(self) -> int:
        if self.atlas_cost > 0:
            return self.atlas_cost
        # Bastion-only troops store incremental upgrade cost (~3-8x power), not full recruitment cost (25x power).
        return max(1, self.power * 25)

    @property
    def role_label(self) -> str:
        if self.targets_backline:
            return "Backline Sniper"
        if self.is_thrown_melee:
            return "Thrown Melee"
        return "Ranged" if self.is_ranged else "Melee"

    def short_traits(self) -> list[str]:
        """Concise player-friendly badges for cards, tooltips, and overlay."""
        out: list[str] = []
        if self.dmg_fire:
            out.append("Fire")
        if self.dmg_cold:
            out.append("Cold")
        if self.dmg_lightning:
            out.append("Lightning")
        if self.hits_twice:
            out.append("2x Hits")
        if self.vs_beasts:
            out.append("2x Beasts")
        if self.vs_humans:
            out.append("2x Humans")
        if self.vs_undead:
            out.append("2x Undead")
        if self.vs_gargantuan:
            out.append("2x Gargantuan")
        if self.vs_lightweight:
            out.append("2x Lightweight")
        if self.blocks_ranged:
            out.append("-75% Ranged")
        if self.sturdy:
            out.append("-50% Phys")
        if self.intangible:
            out.append("-90% Phys")
        if self.immune_unholy_magic:
            out.append("Immune Unholy")
        if self.unstoppable:
            out.append("Unstoppable")
        if self.aura_endurance:
            out.append("Adj +50% HP")
        if self.aura_inspired:
            out.append("Align +50% DMG")
        if self.aura_invigorated:
            out.append("Front +100% DMG")
        if self.aura_intangible:
            out.append("Front Intangible")
        if self.empower_fire:
            out.append("Adj Melee Fire")
        if self.empower_lightning:
            out.append("Adj Melee Ltng")
        if self.aura_no_block:
            out.append("Breaks Block")
        if self.aura_siphon:
            out.append("Align -50% Enemy HP")
        if self.daze_close:
            out.append("Dazes Close")
        if self.daze_distant:
            out.append("Dazes Distant")
        if self.targets_backline:
            out.append("Targets Back")
        if self.is_thrown_melee:
            out.append("Thrown Melee")
        if self.unleashed:
            out.append("Solo 2x Stats")
        if self.vampiric:
            out.append("Vampiric")
        if self.never_removed:
            out.append("Undying")
        if self.always_removed:
            out.append("Dies After Battle")
        return out


def _build_troop(raw: dict) -> Troop:
    tags = tuple(raw.get("tags") or ())
    resists = tuple(raw.get("resistances") or ())
    mods = tuple((m.get("icon", ""), m.get("text", "")) for m in (raw.get("mods") or ()))

    tag_set = {t.lower() for t in tags}
    res_set = {r.lower() for r in resists}
    mod_icons = {icon for icon, _ in mods}
    mod_texts = [text.lower() for _, text in mods]

    is_thrown = "FeatureIconThrownWeapon" in mod_icons
    targets_back = "FeatureIconTargetsBackLine" in mod_icons
    is_ranged = "ranged" in tag_set
    is_melee = "melee" in tag_set

    # Note: Ezomyte Longbowman has tag 'Melee' on poe2db despite being a backline bowman;
    # honor its ranged targeting for backline deployment and ranged-block interaction.
    can_backline = is_ranged or is_thrown or targets_back
    counts_ranged_atk = (is_ranged or targets_back) and not is_thrown

    daze_close = any("dazes close enemy" in t for t in mod_texts)
    daze_distant = any("dazes distant enemy" in t for t in mod_texts)

    return Troop(
        id=raw["id"],
        name=raw["name"],
        faction=raw.get("faction", "None"),
        power=int(raw["power"]),
        life=int(raw["life"]),
        damage=int(raw["damage"]),
        atlas_cost=int(raw.get("atlas_cost", 0)),
        bastion_cost=int(raw.get("bastion_cost", 0)),
        tags=tags,
        resistances=resists,
        mods=mods,
        portrait_small=raw["portrait_small"],
        portrait_medium=raw["portrait_medium"],
        is_melee=is_melee,
        is_ranged=is_ranged,
        is_thrown_melee=is_thrown,
        targets_backline=targets_back,
        can_attack_from_backline=can_backline,
        counts_as_ranged_attack=counts_ranged_atk,
        is_human="human" in tag_set,
        is_beast="beast" in tag_set,
        is_undead="undead" in tag_set,
        is_gargantuan="gargantuan" in tag_set,
        is_lightweight="lightweight" in tag_set,
        vuln_fire="vulnerable to fire" in res_set,
        vuln_cold="vulnerable to cold" in res_set,
        vuln_lightning=("vulnerable to lightning" in res_set) or ("beast" in tag_set),
        res_fire="resistance to fire" in res_set,
        res_cold="resistance to cold" in res_set,
        res_lightning=("resistance to lightning" in res_set) or ("FeatureIconGrounded" in mod_icons),
        dmg_fire="FeatureIconDamageFire" in mod_icons,
        dmg_cold="FeatureIconDamageCold" in mod_icons,
        dmg_lightning="FeatureIconDamageLightning" in mod_icons,
        vs_beasts="FeatureIconEffectiveAgainstBeasts" in mod_icons,
        vs_humans="FeatureIconEffectiveAgainstHumans" in mod_icons,
        vs_undead="FeatureIconEffectiveAgainstUndead" in mod_icons,
        vs_gargantuan="FeatureIconEffectiveGargantuan" in mod_icons,
        vs_lightweight="FeatureIconEffectiveLightweight" in mod_icons,
        hits_twice="FeatureIconHitsTwice" in mod_icons,
        uses_unholy_magic="FeatureIconUnholyMagic" in mod_icons,
        blocks_ranged="FeatureIconBlocksRangedAttacks" in mod_icons,
        sturdy=("FeatureIconSturdy" in mod_icons) or ("resistance to physical attacks" in res_set),
        intangible="FeatureIconIntangible" in mod_icons,
        immune_unholy_magic="FeatureIconImmunityUndeadMagic" in mod_icons,
        unstoppable="FeatureIconUnstoppable" in mod_icons,
        aura_endurance="FeatureIconBuffAlliedLife" in mod_icons,
        aura_inspired="FeatureIconMotivatingPercent" in mod_icons,
        aura_invigorated="FeatureIconBuffsAllies" in mod_icons,
        aura_intangible="FeatureIconAlliesIntangible" in mod_icons,
        empower_fire="FeatureIconEmpowersMeleeWithFire" in mod_icons,
        empower_lightning="FeatureIconEmpowersMeleeWithLightning" in mod_icons,
        aura_no_block="FeatureIconArmourBreaking" in mod_icons,
        aura_siphon="FeatureIconSiphoningShot" in mod_icons,
        daze_close=daze_close,
        daze_distant=daze_distant,
        unleashed="FeatureIconUnleashed" in mod_icons,
        vampiric="FeatureIconVampiric" in mod_icons,
        never_removed="FeatureIconNeverRemoved" in mod_icons,
        always_removed="FeatureIconAlwaysRemoved" in mod_icons,
    )


class TroopCatalog:
    """Loaded catalog of all Conquerors of Wraeclast troops with fast lookups."""

    def __init__(self, json_path: str | Path | None = None):
        if json_path is None:
            resolved = resolve_asset(TROOPS_REL_PATH, APP_DIR, DATA_DIR)
            if not resolved:
                raise FileNotFoundError(f"Could not locate {TROOPS_REL_PATH} on disk or in vaalbattles.pak")
            payload = json.loads(read_asset_text(resolved, encoding="utf-8"))
        else:
            payload = json.loads(read_asset_text(json_path, encoding="utf-8"))
        self.keywords: dict[str, str] = dict(payload.get("keywords") or {})
        self.troops: tuple[Troop, ...] = tuple(_build_troop(item) for item in payload["troops"])
        self.by_id: dict[str, Troop] = {t.id: t for t in self.troops}
        self.by_name: dict[str, Troop] = {t.name: t for t in self.troops}
        self.by_name_lower: dict[str, Troop] = {t.name.lower(): t for t in self.troops}
        self.by_small_portrait: dict[str, tuple[Troop, ...]] = {}
        self.by_medium_portrait: dict[str, tuple[Troop, ...]] = {}
        small_map: dict[str, list[Troop]] = {}
        med_map: dict[str, list[Troop]] = {}
        for troop in self.troops:
            small_map.setdefault(troop.portrait_small, []).append(troop)
            med_map.setdefault(troop.portrait_medium, []).append(troop)
        self.by_small_portrait = {k: tuple(v) for k, v in small_map.items()}
        self.by_medium_portrait = {k: tuple(v) for k, v in med_map.items()}
        self.sorted_names: tuple[str, ...] = tuple(sorted(self.by_name))

    def get(self, key: str) -> Troop | None:
        return self.by_name.get(key) or self.by_id.get(key) or self.by_name_lower.get(key.lower())

    def small_portrait_asset(self, troop: Troop) -> str | None:
        return resolve_asset(f"{SMALL_PORTRAITS_REL}/{troop.portrait_small}", APP_DIR, DATA_DIR)

    def medium_portrait_asset(self, troop: Troop) -> str | None:
        return resolve_asset(f"{MEDIUM_PORTRAITS_REL}/{troop.portrait_medium}", APP_DIR, DATA_DIR)


@lru_cache(maxsize=1)
def load_catalog() -> TroopCatalog:
    return TroopCatalog()


@lru_cache(maxsize=256)
def load_portrait_pil(filename: str, *, medium: bool = False, size: tuple[int, int] | None = None) -> Image.Image:
    rel_dir = MEDIUM_PORTRAITS_REL if medium else SMALL_PORTRAITS_REL
    asset = resolve_asset(f"{rel_dir}/{filename}", APP_DIR, DATA_DIR)
    if not asset:
        asset = resolve_asset(f"{SMALL_PORTRAITS_REL}/{filename}", APP_DIR, DATA_DIR)
    if not asset:
        raise FileNotFoundError(f"Portrait asset not found: {filename}")
    with open_asset_image(asset) as img:
        rgba = img.convert("RGBA")
        if size is not None:
            rgba = rgba.resize(size, Image.Resampling.LANCZOS)
        return rgba
