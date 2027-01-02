"""Fast PoE2 Conquerors of Wraeclast screen scanner.

Auto-detects and reads all three PoE2 league screens:
  1. Battlefield war screen (multi-biome adaptive 2x4 enemy/player grid + bottom-left roster tray)
  2. Army & Reserves management screen (YOUR ARMY 2x4 + RESERVE TROOPS 8x4 + Veteran/Elite tiers)
  3. Atlas Map Node preview popup (2x4 enemy formation + Enemy Power + Required Power)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import product
import math
import re
import threading

import cv2
import numpy as np

from vb_assets import open_asset_image, resolve_asset
from vb_config import APP_DIR, DATA_DIR
from vb_solver import NUM_COLS, NUM_SLOTS, Squad
from vb_troops import ARTWORK_REL, MEDIUM_PORTRAITS_REL, SMALL_PORTRAITS_REL, Troop, TroopCatalog, load_catalog

REFERENCE_W = 1920.0
REFERENCE_H = 1080.0
BADGE_REF_SIZE = 59

# Canonical 1920x1080 Battlefield slot centers (Jungle Ruins reference).
# Order: Front 0..3 (top-left -> bottom-right along canal), Back 4..7 (directly behind 0..3).
PLAYER_SLOT_REF_CENTERS: tuple[tuple[float, float], ...] = (
    (516.0, 258.0),
    (739.0, 425.0),
    (962.0, 592.0),
    (1185.0, 760.0),
    (413.0, 335.0),
    (636.0, 502.0),
    (859.0, 669.0),
    (1083.0, 836.0),
)

ENEMY_SLOT_REF_CENTERS: tuple[tuple[float, float], ...] = (
    (733.0, 95.0),
    (956.0, 262.0),
    (1179.0, 430.0),
    (1402.0, 597.0),
    (836.0, 18.0),   # Often obscured behind the BATTLEFIELD banner; count box below remains visible.
    (1059.0, 185.0),
    (1282.0, 353.0),
    (1505.0, 520.0),
)

# Invariant PoE2 isometric battlefield grid vectors at canonical zoom=1.0 (1920x1080)
_REF_COL_VEC = (223.0, 167.5)
_REF_ROW_VEC = (103.0, -77.0)
_CANAL_ROW_RATIO = 2.11  # PF0 = EF0 - 2.11 * row_vec across canal

# Bottom-left Battlefield roster tray boxes (anchored to left & bottom edges).
ROSTER_COLS_REF_X: tuple[tuple[float, float], ...] = (
    (62.0, 158.0),
    (164.0, 259.0),
    (265.0, 360.0),
    (366.0, 461.0),
)
ROSTER_ROWS_REF_Y: tuple[tuple[float, float], ...] = (
    (906.0, 988.0),
    (995.0, 1076.0),
)

# Battlefield power readout reference boxes
ROSTER_TOTAL_POWER_REF = (365.0, 868.0, 462.0, 900.0)   # Anchored left & bottom
CENTER_PLAYER_POWER_REF = (845.0, 920.0, 942.0, 954.0)  # Anchored center & bottom
CENTER_ENEMY_POWER_REF = (982.0, 920.0, 1085.0, 954.0)  # Anchored center & bottom
CENTER_POWER_BAR_REF = (812.0, 956.0, 1108.0, 976.0)    # Tug-of-war gold/red bar below power numbers
START_BATTLE_BTN_REF = (842.0, 1006.0, 1078.0, 1072.0)  # Pre-battle START BATTLE button below power bar

# Reserves modal layouts as (x_offset_ref, y_offset_ref, max_pool_rows) at 1920x1080:
# - Endgame WORLD fullscreen modal: centered (0, 0) or left-shifted (-333, 0) when Inventory is open (8x4 reserves)
# - Endgame WORLD River Keep compact modal: centered (0, +244) or left-shifted (-333, +244) with Inventory open (4x4 reserves)
# - Campaign MISSIONS modal: compact centered (-95, +245) or left-shifted (-428, +245) with Inventory open (4x4 reserves)
RESERVES_X_OFFSETS_REF: tuple[float, ...] = (0.0, -333.0)
RESERVES_LAYOUTS_REF: tuple[tuple[float, float, int], ...] = (
    (0.0, 0.0, 8),
    (-333.0, 0.0, 8),
    (0.0, 244.0, 4),
    (-333.0, 244.0, 4),
    (-95.0, 245.0, 4),
    (-428.0, 245.0, 4),
)
INVENTORY_PANEL_REF_W = 664.0

# Army Management / Reserves modal boxes (1920x1080, horizontally center-anchored, vertically scaled).
RESERVES_ARMY_COLS_REF_X: tuple[tuple[float, float], ...] = (
    (610.0, 704.0),
    (711.0, 805.0),
    (812.0, 906.0),
    (912.0, 1008.0),
)
RESERVES_ARMY_ROWS_REF_Y: tuple[tuple[float, float], ...] = (
    (132.0, 214.0),
    (220.0, 302.0),
)
RESERVES_ARMY_POWER_REF = (912.0, 94.0, 1005.0, 126.0)

RESERVES_POOL_COLS_REF_X: tuple[tuple[float, float], ...] = (
    (1070.0, 1164.0),
    (1171.0, 1265.0),
    (1272.0, 1366.0),
    (1374.0, 1468.0),
)
RESERVES_POOL_ROWS_REF_Y: tuple[tuple[float, float], ...] = tuple(
    (132.0 + r * 88.0, 214.0 + r * 88.0) for r in range(8)
)
NUM_RESERVE_SLOTS = 32  # 8 visible rows x 4 columns

# Atlas Map Node Preview popup boxes (1920x1080, horizontally center-anchored).
# Note: Top row labeled "II" is Enemy Backline (slots 4..7); Bottom row labeled "I" is Enemy Frontline (slots 0..3).
ATLAS_COLS_REF_X: tuple[tuple[float, float], ...] = (
    (794.0, 869.0),
    (875.0, 950.0),
    (956.0, 1031.0),
    (1037.0, 1112.0),
)
ATLAS_ROW_BACK_REF_Y: tuple[float, float] = (523.0, 588.0)
ATLAS_ROW_FRONT_REF_Y: tuple[float, float] = (593.0, 658.0)
ATLAS_CARD_REF_W = 75.0
ATLAS_CARD_REF_H = 65.0
ATLAS_COL_REF_STEP = 81.0
ATLAS_ROW_REF_STEP = 70.0
ATLAS_ENEMY_POWER_REF = (1000.0, 485.0, 1085.0, 515.0)
ATLAS_REQUIRED_POWER_REF = (945.0, 745.0, 1040.0, 776.0)

# Bottom-left Battlefield Siege Weapon box (above roster slot I-1, bottom-left anchored)
SIEGE_SLOT_REF_BOX = (4.0, 800.0, 104.0, 896.0)


def _is_checkpoint_text(alpha: str) -> bool:
    """Return True only when OCR letters match 'CHECKPOINT' (rejects quest tracker sentences)."""
    if not (7 <= len(alpha) <= 14):
        return False
    if "checkpoint" in alpha:
        return True
    return len(alpha) <= 13 and SequenceMatcher(None, alpha, "checkpoint").ratio() >= 0.72


def ref_center_to_screen(rx: float, ry: float, width: int, height: int) -> tuple[float, float]:
    """Convert a center-anchored 1920x1080 reference point to screen pixel coordinates."""
    scale = height / REFERENCE_H
    cx = width * 0.5 + (rx - REFERENCE_W * 0.5) * scale
    cy = ry * scale
    return cx, cy


def ref_center_box_to_screen(
    x0: float, y0: float, x1: float, y1: float, width: int, height: int
) -> tuple[int, int, int, int]:
    """Convert a horizontally center-anchored 1920x1080 rectangle to screen pixels."""
    scale = height / REFERENCE_H
    sx0 = max(0, min(width - 1, int(round(width * 0.5 + (x0 - REFERENCE_W * 0.5) * scale))))
    sx1 = max(sx0 + 1, min(width, int(round(width * 0.5 + (x1 - REFERENCE_W * 0.5) * scale))))
    sy0 = max(0, min(height - 1, int(round(y0 * scale))))
    sy1 = max(sy0 + 1, min(height, int(round(y1 * scale))))
    return sx0, sy0, sx1, sy1


def ref_roster_box_to_screen(
    x0: float, y0: float, x1: float, y1: float, width: int, height: int
) -> tuple[int, int, int, int]:
    """Convert a bottom-left anchored 1920x1080 rectangle to screen pixels."""
    scale = height / REFERENCE_H
    sx0 = max(0, min(width - 1, int(round(x0 * scale))))
    sx1 = max(sx0 + 1, min(width, int(round(x1 * scale))))
    sy0 = max(0, min(height - 1, int(round(height - (REFERENCE_H - y0) * scale))))
    sy1 = max(sy0 + 1, min(height, int(round(height - (REFERENCE_H - y1) * scale))))
    return sx0, sy0, sx1, sy1


def ref_bottom_center_box_to_screen(
    x0: float, y0: float, x1: float, y1: float, width: int, height: int
) -> tuple[int, int, int, int]:
    """Convert a bottom-center anchored 1920x1080 rectangle to screen pixels."""
    scale = height / REFERENCE_H
    sx0 = max(0, min(width - 1, int(round(width * 0.5 + (x0 - REFERENCE_W * 0.5) * scale))))
    sx1 = max(sx0 + 1, min(width, int(round(width * 0.5 + (x1 - REFERENCE_W * 0.5) * scale))))
    sy0 = max(0, min(height - 1, int(round(height - (REFERENCE_H - y0) * scale))))
    sy1 = max(sy0 + 1, min(height, int(round(height - (REFERENCE_H - y1) * scale))))
    return sx0, sy0, sx1, sy1


def reserves_army_boxes_for_screen(
    width: int, height: int, *, x_offset_ref: float = 0.0, y_offset_ref: float = 0.0
) -> tuple[tuple[int, int, int, int], ...]:
    """Return the 8 YOUR ARMY card rectangles on the Reserves modal (Endgame or Campaign, with or without Inventory)."""
    return tuple(
        ref_center_box_to_screen(
            x0 + x_offset_ref, y0 + y_offset_ref, x1 + x_offset_ref, y1 + y_offset_ref, width, height
        )
        for (y0, y1) in RESERVES_ARMY_ROWS_REF_Y
        for (x0, x1) in RESERVES_ARMY_COLS_REF_X
    )


def reserves_pool_boxes_for_screen(
    width: int,
    height: int,
    *,
    x_offset_ref: float = 0.0,
    y_offset_ref: float = 0.0,
    max_rows: int = 8,
    scroll_dy_ref: float = 0.0,
) -> tuple[tuple[int, int, int, int], ...]:
    """Return complete visible RESERVE TROOPS card rectangles (8x4 Endgame or 4x4 Campaign) at any scroll offset."""
    n_rows = max(1, min(len(RESERVES_POOL_ROWS_REF_Y), int(max_rows)))
    base_rows = RESERVES_POOL_ROWS_REF_Y[:n_rows]
    if abs(scroll_dy_ref) < 0.5:
        return tuple(
            ref_center_box_to_screen(
                x0 + x_offset_ref, y0 + y_offset_ref, x1 + x_offset_ref, y1 + y_offset_ref, width, height
            )
            for (y0, y1) in base_rows
            for (x0, x1) in RESERVES_POOL_COLS_REF_X
        )

    base_y0 = base_rows[0][0]
    card_h = base_rows[0][1] - base_rows[0][0]
    row_pitch = (base_rows[1][0] - base_rows[0][0]) if n_rows >= 2 else 88.0
    clip_y0 = base_y0 - 4.0
    clip_y1 = base_rows[-1][1] + 12.0
    boxes: list[tuple[int, int, int, int]] = []
    for r in range(n_rows + 1):
        ry0 = base_y0 + scroll_dy_ref + r * row_pitch
        ry1 = ry0 + card_h
        if ry0 < clip_y0 or ry1 > clip_y1:
            continue
        for (x0, x1) in RESERVES_POOL_COLS_REF_X:
            boxes.append(
                ref_center_box_to_screen(
                    x0 + x_offset_ref, ry0 + y_offset_ref, x1 + x_offset_ref, ry1 + y_offset_ref, width, height
                )
            )
    return tuple(boxes)


def atlas_enemy_boxes_from_origin(
    ox: float,
    oy: float,
    width: int,
    height: int,
    *,
    card_w_ref: float = ATLAS_CARD_REF_W,
    card_h_ref: float = ATLAS_CARD_REF_H,
    col_step_ref: float = ATLAS_COL_REF_STEP,
    row_step_ref: float = ATLAS_ROW_REF_STEP,
) -> tuple[tuple[int, int, int, int], ...]:
    """Build the 8 Atlas/Campaign enemy card boxes from arbitrary screen origin (ox, oy) of Row II col 0."""
    scale = height / REFERENCE_H
    cw = card_w_ref * scale
    ch = card_h_ref * scale
    cs = col_step_ref * scale
    rs = row_step_ref * scale

    def _box(x0f: float, y0f: float) -> tuple[int, int, int, int]:
        x0 = max(0, min(width - 1, int(round(x0f))))
        y0 = max(0, min(height - 1, int(round(y0f))))
        x1 = max(x0 + 1, min(width, int(round(x0f + cw))))
        y1 = max(y0 + 1, min(height, int(round(y0f + ch))))
        return (x0, y0, x1, y1)

    # Solver slots 0..3 = Front Row I (bottom row, oy + rs); 4..7 = Back Row II (top row, oy)
    front = [_box(ox + c * cs, oy + rs) for c in range(NUM_COLS)]
    back = [_box(ox + c * cs, oy) for c in range(NUM_COLS)]
    return tuple(front + back)


def atlas_enemy_boxes_for_screen(
    width: int, height: int, *, dy_ref: float = 0.0
) -> tuple[tuple[int, int, int, int], ...]:
    """Return the 8 centered Atlas Map enemy card boxes ordered by solver slot (0..3 Front I, 4..7 Back II)."""
    scale = height / REFERENCE_H
    ox = width * 0.5 + (ATLAS_COLS_REF_X[0][0] - REFERENCE_W * 0.5) * scale
    oy = (ATLAS_ROW_BACK_REF_Y[0] + dy_ref) * scale
    return atlas_enemy_boxes_from_origin(ox, oy, width, height)


@dataclass
class DetectedSlot:
    """One detected troop on Battlefield, Roster, Reserves, or Atlas Map Preview."""

    slot: int
    troop: Troop
    count: int
    confidence: float
    center: tuple[float, float]
    ambiguous_candidates: tuple[Troop, ...] = ()
    inferred: bool = False
    tier: int = 0  # 0 = Regular, 1 = Veteran (+50%), 2 = Elite (+100%)
    box: tuple[int, int, int, int] | None = None


@dataclass
class ScanResult:
    """Structured scan of a single PoE2 Battlefield, Reserves, or Atlas Map frame."""

    frame_size: tuple[int, int]
    battlefield_detected: bool
    screen_type: str = "none"  # "battlefield" | "reserves" | "atlas_map" | "none"
    enemy_slots: dict[int, DetectedSlot] = field(default_factory=dict)
    player_slots: dict[int, DetectedSlot] = field(default_factory=dict)
    roster_slots: dict[int, DetectedSlot] = field(default_factory=dict)
    reserve_slots: dict[int, DetectedSlot] = field(default_factory=dict)
    player_centers: tuple[tuple[float, float], ...] = ()
    enemy_centers: tuple[tuple[float, float], ...] = ()
    roster_centers: tuple[tuple[float, float], ...] = ()
    army_boxes: tuple[tuple[int, int, int, int], ...] = ()
    reserve_boxes: tuple[tuple[int, int, int, int], ...] = ()
    reserves_x_offset_ref: float = 0.0
    reserves_y_offset_ref: float = 0.0
    reserves_max_rows: int = 8
    reserves_scroll_dy_ref: float = 0.0
    reserves_has_scrollbar: bool = False
    reserves_scroll_has_above: bool = False
    reserves_scroll_has_below: bool = False
    reserves_scroll_frac: float = 0.0
    atlas_boxes: tuple[tuple[int, int, int, int], ...] = ()
    atlas_origin: tuple[float, float] | None = None
    atlas_dy_ref: float = 0.0
    roster_total_power: int | None = None
    enemy_total_power: int | None = None
    player_deployed_power: int | None = None
    required_power: int | None = None
    has_siege_weapon: bool = False
    requires_siege: bool = False
    siege_box: tuple[int, int, int, int] | None = None
    gate_slot: int | None = None  # Backline slot 4..7 (B1..B4) facing the CHECKPOINT gate
    checkpoint_box: tuple[int, int, int, int] | None = None
    mission_name: str = ""
    warnings: list[str] = field(default_factory=list)

    def enemy_grid(self) -> list[Squad | None]:
        grid: list[Squad | None] = [None] * NUM_SLOTS
        for slot, det in self.enemy_slots.items():
            if 0 <= slot < NUM_SLOTS and det.count > 0:
                grid[slot] = Squad(troop=det.troop, count=det.count, tier=det.tier)
        return grid

    def player_grid(self) -> list[Squad | None]:
        grid: list[Squad | None] = [None] * NUM_SLOTS
        for slot, det in self.player_slots.items():
            if 0 <= slot < NUM_SLOTS and det.count > 0:
                grid[slot] = Squad(troop=det.troop, count=det.count, tier=det.tier)
        return grid

    def available_player_squads(self) -> list[Squad]:
        """Return player's active roster squads (falling back to placed battlefield squads if roster empty)."""
        if self.roster_slots:
            return [
                Squad(troop=det.troop, count=det.count, roster_index=idx, tier=det.tier, source="army")
                for idx, det in sorted(self.roster_slots.items())
                if det.count > 0
            ]
        return [
            Squad(troop=det.troop, count=det.count, roster_index=idx, tier=det.tier, source="army")
            for idx, det in sorted(self.player_slots.items())
            if det.count > 0
        ]

    def full_pool_squads(self) -> list[Squad]:
        """Return Active Army + Reserve Troops combined as a full selectable pool."""
        pool: list[Squad] = []
        for idx, det in sorted(self.roster_slots.items()):
            if det.count > 0:
                pool.append(Squad(troop=det.troop, count=det.count, roster_index=idx, tier=det.tier, source="army"))
        for idx, det in sorted(self.reserve_slots.items()):
            if det.count > 0:
                pool.append(
                    Squad(troop=det.troop, count=det.count, tier=det.tier, source="reserve", reserve_index=idx)
                )
        return pool


def _find_plaque_interior(bgr: np.ndarray, *, tall_plaque: bool = False) -> np.ndarray:
    """Locate the dark rectangular interior of a PoE2 count plaque without silver borders or outer art."""
    h, w = bgr.shape[:2]
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)

    if tall_plaque:
        # Battlefield badge plaques have tall ~21px digits filling almost the full ~24px height;
        # even a dense vertical stem like '4' still leaves >=1 pitch-black margin pixel in [14%..88%].
        y_top = max(0, int(h * 0.14))
        y_bot = min(h, max(y_top + 4, int(h * 0.88)))
        band = gray[y_top:y_bot, :]
        col_in_box = band.min(axis=0) <= 34
    else:
        # Card plaques (Roster, Your Army, Reserves, Atlas Map) have ~10px digits inside a shorter plaque;
        # sampling [20%..86%] cleanly stops at the solid metallic side walls without seeing portrait art above.
        y_top = max(0, int(h * 0.20))
        y_bot = min(h, max(y_top + 4, int(h * 0.86)))
        band = gray[y_top:y_bot, :]
        if h <= 18:
            col_in_box = ((band <= 44).sum(axis=0) >= 1) & (band.min(axis=0) <= 32)
        else:
            col_in_box = ((band <= 44).sum(axis=0) >= 2) & (band.min(axis=0) <= 36)

    cx = w // 2
    if not col_in_box[cx]:
        valid = np.where(col_in_box)[0]
        if valid.size == 0:
            return bgr
        cx = int(valid[np.argmin(np.abs(valid - cx))])

    lx = cx
    while lx > 0 and col_in_box[lx - 1]:
        lx -= 1
    rx = cx
    while rx + 1 < w and col_in_box[rx + 1]:
        rx += 1

    sub = gray[:, lx:rx + 1]
    min_row_frac = 0.12 if h <= 18 else 0.22
    row_in_box = ((sub <= 46).mean(axis=1) >= min_row_frac) & (sub.min(axis=1) <= 38)
    cy = h // 2
    if not row_in_box[cy]:
        valid_r = np.where(row_in_box)[0]
        if valid_r.size == 0:
            return bgr[:, lx:rx + 1]
        cy = int(valid_r[np.argmin(np.abs(valid_r - cy))])
    ty = cy
    while ty > 0 and row_in_box[ty - 1]:
        ty -= 1
    by = cy
    while by + 1 < h and row_in_box[by + 1]:
        by += 1

    if tall_plaque or h <= 18:
        if rx - lx >= 4 and gray[ty:by + 1, lx].mean() > 50:
            lx += 1
        if rx - lx >= 4 and gray[ty:by + 1, rx].mean() > 50:
            rx -= 1
        if by - ty >= 6 and gray[ty, lx:rx + 1].mean() > 50:
            ty += 1
        if by - ty >= 6 and gray[by, lx:rx + 1].mean() > 50:
            by -= 1
    else:
        lx = min(rx, lx + 1)
        rx = max(lx, rx - 1)
        ty = min(by, ty + 1)
        by = max(ty, by - 1)
    out = bgr[ty:by + 1, lx:rx + 1]
    if h <= 18 and (out.shape[0] < 5 or out.shape[1] < 6):
        return bgr
    return out


class _FastDigitOcr:
    """Lazy-loaded recognizer-only EasyOCR wrapper with plaque-interior & comma-stripped blob packing."""

    def __init__(self):
        self._lock = threading.Lock()
        self._reader = None
        self._init_error: str | None = None

    def warmup_async(self):
        threading.Thread(target=self._ensure_reader, daemon=True, name="vb-ocr-warmup").start()

    def _ensure_reader(self):
        if self._reader is not None or self._init_error is not None:
            return self._reader
        with self._lock:
            if self._reader is not None or self._init_error is not None:
                return self._reader
            try:
                cv2.setNumThreads(1)
                import torch
                try:
                    torch.set_num_threads(1)
                    torch.set_num_interop_threads(1)
                except RuntimeError:
                    pass
                import easyocr
                self._reader = easyocr.Reader(
                    ["en"],
                    gpu=False,
                    verbose=False,
                    detector=False,
                    recognizer=True,
                )
            except Exception as exc:
                self._init_error = str(exc)
        return self._reader

    def read_text(self, bgr_crop: np.ndarray) -> str:
        """Read a short UI label (such as 'Siege Weapon') using the recognizer-only EasyOCR model."""
        if bgr_crop is None or bgr_crop.size == 0:
            return ""
        reader = self._ensure_reader()
        if reader is None:
            return ""
        gray = cv2.cvtColor(bgr_crop, cv2.COLOR_BGR2GRAY)
        up = cv2.resize(255 - gray, None, fx=2.5, fy=2.5, interpolation=cv2.INTER_CUBIC)
        uh, uw = up.shape[:2]
        try:
            reads = reader.recognize(
                up,
                horizontal_list=[[0, uw, 0, uh]],
                free_list=[],
                detail=0,
                contrast_ths=0.05,
            )
            return " ".join(str(r) for r in reads).strip()
        except Exception:
            return ""

    def read_int(
        self,
        bgr_crop: np.ndarray,
        *,
        has_plaque_box: bool = True,
        tall_plaque: bool = False,
        scale: float = 1.0,
    ) -> int | None:
        """Read a PoE2 white/cream Fontin integer (1..6 digits, with or without commas) without border hallucinations."""
        if bgr_crop is None or bgr_crop.size == 0:
            return None
        h, w = bgr_crop.shape[:2]
        if h < 6 or w < 6:
            return None

        crop = _find_plaque_interior(bgr_crop, tall_plaque=tall_plaque) if has_plaque_box else bgr_crop
        ch, cw = crop.shape[:2]
        if ch < 5 or cw < 4:
            return None

        low_res = scale < 0.85
        tiny_plaque = low_res and has_plaque_box and not tall_plaque and ch <= 11
        min_c = crop.min(axis=2)
        max_c = crop.max(axis=2)
        if has_plaque_box:
            thresh = 94 if tiny_plaque else (108 if low_res else 118)
        else:
            thresh = 114 if low_res else 132
        ink = (min_c >= thresh) & ((max_c.astype(np.int16) - min_c.astype(np.int16)) <= (85 if low_res else 80))

        n_labels, labels, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8), connectivity=8)
        min_h = max(4, int(round(6.0 * scale))) if low_res else max(6, int(round(7.0 * scale)))
        max_h = max(18, int(round(26.0 * scale)))
        min_w = 1 if low_res else max(2, int(round(2.0 * scale)))
        min_area = max(4, int(round(7.0 * scale * scale))) if low_res else max(6, int(round(7.0 * scale * scale)))

        cands: list[tuple[int, int, int, int, int, int]] = []
        for lb in range(1, n_labels):
            x, y, bw, bh, area = (int(v) for v in stats[lb])
            if not (min_h <= bh <= max_h):
                continue
            if bw < min_w or bw > int(round(bh * 4.8)) or area < min_area:
                continue
            density = area / max(1.0, float(bw * bh))
            # Reject hollow plaque border frames (density < 0.20) and solid horizontal rules
            if density < 0.20:
                continue
            if bw > max(cw - 2, int(round(bh * 1.4))) and density > 0.85:
                continue
            cands.append((lb, x, y, bw, bh, area))
        if not cands:
            return None

        # Isolate the dominant horizontal digit baseline (drops commas, icon fragments, and stray sparks)
        best_band: list[tuple[int, int, int, int, int, int]] = []
        h_lo = 0.65 if low_res else 0.72
        h_hi = 1.50 if low_res else 1.38
        for ref in cands:
            ref_yc = ref[2] + ref[4] * 0.5
            ref_h = ref[4]
            band = [
                c for c in cands
                if abs((c[2] + c[4] * 0.5) - ref_yc) <= max(3.0, ref_h * 0.35)
                and (ref_h * h_lo <= c[4] <= ref_h * h_hi)
            ]
            if len(band) > len(best_band) or (
                len(band) == len(best_band) and sum(c[5] for c in band) > sum(c[5] for c in best_band)
            ):
                best_band = band

        if not best_band:
            return None

        best_band.sort(key=lambda c: c[1])
        med_h = float(np.median([c[4] for c in best_band]))
        # Bridge dropped-comma gaps (e.g. '1,242' or '75,783') without splitting off leading digits.
        max_gap = max(14, int(round(med_h * 1.55))) if has_plaque_box else max(12, int(round(med_h * 1.45)))
        groups: list[list[tuple[int, int, int, int, int, int]]] = [[best_band[0]]]
        for c in best_band[1:]:
            prev = groups[-1][-1]
            gap = c[1] - (prev[1] + prev[3])
            if gap <= max_gap:
                groups[-1].append(c)
            else:
                groups.append([c])

        mid_x = cw * 0.5
        best_group = max(
            groups,
            key=lambda g: len(g) * 100.0 - abs(((g[0][1] + g[-1][1] + g[-1][3]) * 0.5) - mid_x),
        )

        reader = self._ensure_reader()
        if reader is None:
            return None

        # Pack kept digit blobs onto a clean strip (closes removed-comma gaps while preserving exact positions of split digits)
        gray_full = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        kept_ids = {c[0] for c in best_group}
        if low_res:
            # At low resolution, only suppress substantial rejected blobs (commas/borders/icons), not 1-2px digit tips
            suppress_ids = [
                lb for lb in range(1, n_labels)
                if lb not in kept_ids and (int(stats[lb][4]) >= 4 or int(stats[lb][3]) >= min_h)
            ]
            rejected_mask = np.isin(labels, suppress_ids) if suppress_ids else np.zeros_like(labels, dtype=bool)
        else:
            rejected_mask = (labels > 0) & (~np.isin(labels, list(kept_ids)))

        y_min = max(0, min(c[2] for c in best_group) - 2)
        y_max = min(ch, max(c[2] + c[4] for c in best_group) + 3)
        out_h = y_max - y_min
        normal_gap = max(2, int(round(2.0 * scale)))
        max_keep_gap = max(3, int(round(3.5 * scale)))

        # Compute packed x-origin per kept blob: keep native spacing for touching/split strokes, compress comma gaps.
        dst_xs: list[int] = []
        cursor = 1
        prev_end = best_group[0][1]
        for idx, (_lb, bx, _by, bw, _bh, _area) in enumerate(best_group):
            if idx == 0:
                dst_xs.append(1)
                cursor = 1 + bw
                prev_end = bx + bw
            else:
                raw_gap = bx - prev_end
                step = normal_gap if raw_gap > max_keep_gap else raw_gap
                x_dst = max(1, cursor + step)
                dst_xs.append(x_dst)
                cursor = max(cursor, x_dst + bw)
                prev_end = max(prev_end, bx + bw)

        total_w = max(4, cursor + 2)
        clean = np.zeros((out_h, total_w), dtype=np.uint8)
        dil_k = np.ones((3, 3), dtype=np.uint8)
        for x_dst, (lb, bx, _by, bw, _bh, _area) in zip(dst_xs, best_group):
            sx0 = max(0, bx - 1)
            sx1 = min(cw, bx + bw + 1)
            blob_mask = (labels[y_min:y_max, sx0:sx1] == lb).astype(np.uint8) * 255
            blob_dil = cv2.dilate(blob_mask, dil_k, iterations=1)
            blob_dil[rejected_mask[y_min:y_max, sx0:sx1]] = 0
            sub_gray = gray_full[y_min:y_max, sx0:sx1]
            patch = np.where(blob_dil > 0, sub_gray, 0).astype(np.uint8)
            dx0 = x_dst - (bx - sx0)
            dx1 = dx0 + patch.shape[1]
            px0 = max(0, -dx0)
            dx0 = max(0, dx0)
            px1 = patch.shape[1] - max(0, dx1 - total_w)
            dx1 = min(total_w, dx1)
            if dx1 > dx0 and px1 > px0:
                np.maximum(clean[:, dx0:dx1], patch[:, px0:px1], out=clean[:, dx0:dx1])

        inv = np.pad(255 - clean, 8, constant_values=255)
        up_f = max(2.5, min(4.0, 28.0 / max(5.0, float(out_h)))) if low_res else 2.5
        up = cv2.resize(inv, None, fx=up_f, fy=up_f, interpolation=cv2.INTER_CUBIC)
        uh, uw = up.shape[:2]
        try:
            reads = reader.recognize(
                up,
                horizontal_list=[[0, uw, 0, uh]],
                free_list=[],
                allowlist="0123456789",
                detail=0,
                contrast_ths=0.05,
            )
        except Exception:
            return None
        digits = re.sub(r"[^0-9]", "", "".join(reads))
        if not digits:
            return None
        try:
            val = int(digits)
            return val if val >= 0 else None
        except ValueError:
            return None


class BattlefieldScanner:
    """Template-matching + CRNN-OCR scanner for Path of Exile 2 Battlefield, Reserves, and Atlas screens."""

    def __init__(self, catalog: TroopCatalog | None = None):
        self.catalog = catalog or load_catalog()
        self._ocr = _FastDigitOcr()
        self._small_templates: dict[str, np.ndarray] = {}
        self._medium_templates: dict[str, np.ndarray] = {}
        self._chevron_templates: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        self._siege_template: np.ndarray | None = None
        self._scaled_small_cache: dict[int, list[tuple[str, np.ndarray, np.ndarray]]] = {}
        self._scaled_med_cache: dict[tuple[int, int], tuple[list[tuple[str, np.ndarray]], np.ndarray]] = {}
        self._atlas_search_tmpl_cache: dict[tuple[int, int, float], list[tuple[str, np.ndarray]]] = {}
        self._small_search_tmpl_cache: dict[tuple[int, int, float], list[tuple[str, np.ndarray]]] = {}
        self._scaled_chevron_cache: dict[int, dict[int, tuple[np.ndarray, np.ndarray]]] = {}
        self._live_ocr_cache: dict[str, tuple[np.ndarray, object]] = {}
        self._reserves_roi_thumbs: dict[str, np.ndarray] = {}
        self._reserves_frame_buf: np.ndarray | None = None
        self._last_reserves_occluded_army: frozenset[int] = frozenset()
        self._load_templates()

    def reset_live_ocr_cache(self):
        self._live_ocr_cache.clear()

    def reset_reserves_watch_cache(self, key: str | None = None):
        if key is None:
            self._reserves_roi_thumbs.clear()
        else:
            self._reserves_roi_thumbs.pop(key, None)

    def capture_reserves_frame_if_changed(
        self,
        mon: dict[str, int],
        *,
        key: str = "reserves_watch",
        prefer_window_capture: bool = False,
    ) -> np.ndarray | None:
        """Grab only the Reserves modal ROI (~50% of screen) and skip scanning when pixels are unchanged."""
        from vb_win32 import capture_game_frame, capture_game_region, capture_poe2_window_frame

        w = int(mon.get("width", 0))
        h = int(mon.get("height", 0))
        if w <= 0 or h <= 0:
            return None
        rx0, ry0, rx1, ry1 = ref_center_box_to_screen(170.0, 88.0, 1510.0, 865.0, w, h)
        full_frame = capture_poe2_window_frame(mon) if prefer_window_capture else None
        if full_frame is not None:
            roi = full_frame[ry0:ry1, rx0:rx1]
        else:
            roi = capture_game_region(mon, (rx0, ry0, rx1, ry1))
            if roi.size == 0 or (not roi[::8, ::8].any() and not roi.any()):
                frame, _ = capture_game_frame()
                roi = frame[ry0:ry1, rx0:rx1]
                full_frame = frame

        if roi.size == 0:
            return None
        thumb = cv2.resize(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY), (64, 40), interpolation=cv2.INTER_AREA)
        prev = self._reserves_roi_thumbs.get(key)
        if prev is not None and prev.shape == thumb.shape:
            diff = np.abs(thumb.astype(np.int16) - prev.astype(np.int16))
            if float(diff.mean()) < 1.5 and int(diff.max()) < 14:
                return None
        self._reserves_roi_thumbs[key] = thumb
        if full_frame is not None:
            self._reserves_frame_buf = full_frame
            return full_frame
        if self._reserves_frame_buf is None or self._reserves_frame_buf.shape != (h, w, 3):
            self._reserves_frame_buf = np.zeros((h, w, 3), dtype=np.uint8)
        self._reserves_frame_buf[ry0:ry1, rx0:rx1] = roi
        return self._reserves_frame_buf

    @staticmethod
    def _crop_thumb(crop: np.ndarray) -> np.ndarray | None:
        if crop is None or crop.size == 0:
            return None
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        return cv2.resize(gray, (20, 10), interpolation=cv2.INTER_AREA)

    def _read_cached_live_int(self, key: str, crop: np.ndarray, scale: float) -> int | None:
        thumb = self._crop_thumb(crop)
        if thumb is None:
            return None
        prev = self._live_ocr_cache.get(key)
        if prev is not None and prev[0].shape == thumb.shape:
            diff = np.abs(thumb.astype(np.int16) - prev[0].astype(np.int16))
            if float(diff.mean()) < 1.5 and int(diff.max()) < 12:
                return prev[1]  # type: ignore[return-value]
        val = self._ocr.read_int(crop, has_plaque_box=False, scale=scale)
        self._live_ocr_cache[key] = (thumb, val)
        return val

    def _read_cached_start_btn(self, crop: np.ndarray) -> bool:
        if crop is None or crop.size == 0 or int(crop.max()) < 95:
            self._live_ocr_cache.pop("start_btn", None)
            return False
        thumb = self._crop_thumb(crop)
        if thumb is not None:
            prev = self._live_ocr_cache.get("start_btn")
            if prev is not None and prev[0].shape == thumb.shape:
                diff = np.abs(thumb.astype(np.int16) - prev[0].astype(np.int16))
                if float(diff.mean()) < 2.0 and int(diff.max()) < 16:
                    return bool(prev[1])
        txt = self._ocr.read_text(crop).lower()
        visible = ("start" in txt) or ("battle" in txt)
        if thumb is not None:
            self._live_ocr_cache["start_btn"] = (thumb, visible)
        return visible

    def warmup_ocr_async(self):
        self._ocr.warmup_async()

    def _load_templates(self):
        for fname in self.catalog.by_small_portrait:
            asset = resolve_asset(f"{SMALL_PORTRAITS_REL}/{fname}", APP_DIR, DATA_DIR)
            if asset:
                with open_asset_image(asset) as im:
                    rgb = np.array(im.convert("RGB"))
                self._small_templates[fname] = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        for fname in self.catalog.by_medium_portrait:
            asset = resolve_asset(f"{MEDIUM_PORTRAITS_REL}/{fname}", APP_DIR, DATA_DIR)
            if asset:
                with open_asset_image(asset) as im:
                    rgb = np.array(im.convert("RGB"))
                self._medium_templates[fname] = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        for tier, fname in ((1, "chevron_veteran.png"), (2, "chevron_elite.png")):
            asset = resolve_asset(f"{ARTWORK_REL}/{fname}", APP_DIR, DATA_DIR)
            if asset:
                with open_asset_image(asset) as im:
                    rgba = np.array(im.convert("RGBA"))
                bgr = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2BGR)
                mask = (rgba[:, :, 3] >= 128).astype(np.uint8) * 255
                self._chevron_templates[tier] = (bgr, mask)
        siege_asset = resolve_asset(f"{ARTWORK_REL}/siege_trebuchet.png", APP_DIR, DATA_DIR)
        if siege_asset:
            with open_asset_image(siege_asset) as im:
                rgb = np.array(im.convert("RGB"))
            self._siege_template = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

    def _get_small_templates(self, sz: int) -> list[tuple[str, np.ndarray, np.ndarray]]:
        cached = self._scaled_small_cache.get(sz)
        if cached is not None:
            return cached
        yy, xx = np.ogrid[:sz, :sz]
        r = sz * 0.5
        mask = (((xx - r) ** 2 + (yy - r) ** 2) <= (r * 0.78) ** 2).astype(np.uint8) * 255
        out: list[tuple[str, np.ndarray, np.ndarray]] = []
        interp = cv2.INTER_AREA if sz <= BADGE_REF_SIZE else cv2.INTER_LINEAR
        for fname, bgr in self._small_templates.items():
            resized = cv2.resize(bgr, (sz, sz), interpolation=interp)
            out.append((fname, resized, mask))
        self._scaled_small_cache[sz] = out
        return out

    @staticmethod
    def _card_feature_vec(bgr: np.ndarray) -> np.ndarray | None:
        if bgr.size == 0:
            return None
        small = cv2.resize(bgr, (12, 8), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
        small -= small.mean()
        norm = float(np.linalg.norm(small))
        if norm < 1e-4:
            return None
        return small / norm

    def _get_medium_templates(self, cell_w: int, crop_h: int) -> tuple[list[tuple[str, np.ndarray]], np.ndarray]:
        key = (cell_w, crop_h)
        cached = self._scaled_med_cache.get(key)
        if cached is not None:
            return cached
        out: list[tuple[str, np.ndarray]] = []
        vecs: list[np.ndarray] = []
        # Skip top-left rank chevrons (left 20%) and top-right placed checkmark (right 26%)!
        x0 = max(2, int(round(cell_w * 0.16)))
        x1 = max(x0 + 8, int(round(cell_w * 0.76)))
        y0 = max(2, int(round(crop_h * 0.10)))
        y1 = max(y0 + 8, int(round(crop_h * 0.90)))
        for fname, bgr in self._medium_templates.items():
            th, tw = bgr.shape[:2]
            scaled_h = max(crop_h, int(round(th * cell_w / max(1, tw))))
            resized = cv2.resize(bgr, (cell_w, scaled_h), interpolation=cv2.INTER_AREA)
            crop = resized[y0:y1, x0:x1]
            out.append((fname, crop))
            vec = self._card_feature_vec(crop)
            vecs.append(vec if vec is not None else np.zeros(288, dtype=np.float32))
        mat = np.stack(vecs, axis=0) if vecs else np.empty((0, 288), dtype=np.float32)
        pair = (out, mat)
        self._scaled_med_cache[key] = pair
        return pair

    def _get_chevron_templates(self, scale: float) -> dict[int, tuple[np.ndarray, np.ndarray]]:
        key = max(10, int(round(scale * 100)))
        cached = self._scaled_chevron_cache.get(key)
        if cached is not None:
            return cached
        out: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        for tier, (bgr, mask) in self._chevron_templates.items():
            th, tw = bgr.shape[:2]
            nh = max(8, int(round(th * scale)))
            nw = max(8, int(round(tw * scale)))
            interp = cv2.INTER_AREA if scale <= 1.0 else cv2.INTER_LINEAR
            rbgr = cv2.resize(bgr, (nw, nh), interpolation=interp)
            rmask = (cv2.resize(mask, (nw, nh), interpolation=cv2.INTER_NEAREST) >= 128).astype(np.uint8) * 255
            out[tier] = (rbgr, rmask)
        self._scaled_chevron_cache[key] = out
        return out

    def _detect_card_tier(self, frame: np.ndarray, box: tuple[int, int, int, int], scale: float) -> int:
        """Detect Veteran (1 chevron = 1) or Elite (2 chevrons = 2) badge at top-left of a card."""
        if not self._chevron_templates:
            return 0
        x0, y0, x1, y1 = box
        h, w = frame.shape[:2]
        roi_w = max(12, int(round(26.0 * scale)))
        roi_h = max(12, int(round(30.0 * scale)))
        rx1 = min(w, x1, x0 + roi_w)
        ry1 = min(h, y1, y0 + roi_h)
        roi = frame[y0:ry1, x0:rx1]
        if roi.size == 0:
            return 0

        chevs = self._get_chevron_templates(scale)
        scores: dict[int, float] = {}
        for tier, (tmpl, mask) in chevs.items():
            if roi.shape[0] < tmpl.shape[0] or roi.shape[1] < tmpl.shape[1]:
                continue
            res = cv2.matchTemplate(roi, tmpl, cv2.TM_CCOEFF_NORMED, mask=mask)
            _, mv, _, _ = cv2.minMaxLoc(res)
            if np.isfinite(mv):
                scores[tier] = float(mv)

        s1 = scores.get(1, 0.0)
        s2 = scores.get(2, 0.0)
        if s2 >= 0.72 and s2 >= s1 + 0.06:
            return 2
        if s1 >= 0.72:
            return 1
        return 0

    def _match_badge_at(
        self, frame: np.ndarray, cx: float, cy: float, scale: float, *, search_pad_ref: float = 22.0
    ) -> tuple[str | None, float, tuple[float, float]]:
        """Match a circular battlefield troop portrait within a tight ROI around (cx, cy)."""
        h, w = frame.shape[:2]
        sz = max(24, int(round(BADGE_REF_SIZE * scale)))
        half = sz // 2
        pad = max(6, int(round(search_pad_ref * scale)))

        x0 = int(round(cx)) - half - pad
        y0 = int(round(cy)) - half - pad
        x1 = int(round(cx)) + half + pad + (sz & 1)
        y1 = int(round(cy)) + half + pad + (sz & 1)

        if x0 < 0 or y0 < 0 or x1 > w or y1 > h:
            return None, 0.0, (cx, cy)

        roi = frame[y0:y1, x0:x1]
        if roi.shape[0] < sz or roi.shape[1] < sz:
            return None, 0.0, (cx, cy)

        best_score = -1.0
        best_fname: str | None = None
        best_center = (cx, cy)

        inner_pad = max(4, int(round(sz * 0.20)))
        inner_sz = sz - 2 * inner_pad
        inner_roi = roi[inner_pad:roi.shape[0] - inner_pad, inner_pad:roi.shape[1] - inner_pad]
        templates = self._get_small_templates(sz)

        shortlist: list[tuple[float, str, np.ndarray, np.ndarray]] = []
        for fname, tmpl, mask in templates:
            inner_t = tmpl[inner_pad:inner_pad + inner_sz, inner_pad:inner_pad + inner_sz]
            if inner_roi.shape[0] < inner_t.shape[0] or inner_roi.shape[1] < inner_t.shape[1]:
                continue
            res = cv2.matchTemplate(inner_roi, inner_t, cv2.TM_CCOEFF_NORMED)
            _, mv, _, _ = cv2.minMaxLoc(res)
            shortlist.append((float(mv), fname, tmpl, mask))

        shortlist.sort(key=lambda r: r[0], reverse=True)
        for _pre, fname, tmpl, mask in shortlist[:5]:
            res = cv2.matchTemplate(roi, tmpl, cv2.TM_CCOEFF_NORMED, mask=mask)
            _, mv, _, ml = cv2.minMaxLoc(res)
            if not np.isfinite(mv):
                continue
            score = float(mv)
            if score > best_score:
                best_score = score
                best_fname = fname
                best_center = (float(x0 + ml[0] + sz * 0.5), float(y0 + ml[1] + sz * 0.5))

        return best_fname, best_score, best_center

    def _match_card_cell(
        self, frame: np.ndarray, box: tuple[int, int, int, int]
    ) -> tuple[str | None, float]:
        """Match one troop card cell (Roster, Your Army, Reserves, or Atlas Map) against all 71 MediumPortraits."""
        x0, y0, x1, y1 = box
        cell_w = x1 - x0
        cell_h = y1 - y0
        crop_h = max(20, int(round(cell_h * 0.72)))
        cell_roi = frame[y0:y0 + crop_h, x0:x1]
        if cell_roi.size == 0:
            return None, 0.0

        # Empty dark Reserve/Army slots have very low visual variance; skip all 71 templates immediately.
        if float(cell_roi.std()) < 16.0:
            return None, 0.0

        sx0 = max(0, int(round(cell_w * 0.12)))
        sx1 = min(cell_w, int(round(cell_w * 0.80)))
        sub_roi = cell_roi[:, sx0:sx1]

        templates, vec_mat = self._get_medium_templates(cell_w, crop_h)
        # Fast vectorized cosine shortlist (~6x faster than running cv2.matchTemplate on all 71 portraits!)
        sh, sw = sub_roi.shape[:2]
        if len(templates) > 14 and vec_mat.shape[0] == len(templates) and sh >= 12 and sw >= 12:
            iy0 = max(0, int(round(sh * 0.10)))
            iy1 = max(iy0 + 4, int(round(sh * 0.90)))
            ix0 = max(0, int(round(sw * 0.06)))
            ix1 = max(ix0 + 4, int(round(sw * 0.94)))
            qvec = self._card_feature_vec(sub_roi[iy0:iy1, ix0:ix1])
            if qvec is not None:
                pre_scores = vec_mat @ qvec
                top_k = 14
                cand_idx = np.argpartition(pre_scores, -top_k)[-top_k:]
                candidates = [templates[int(i)] for i in cand_idx]
            else:
                candidates = templates
        else:
            candidates = templates

        best_score = -1.0
        best_fname: str | None = None
        for fname, tmpl in candidates:
            if sub_roi.shape[0] < tmpl.shape[0] or sub_roi.shape[1] < tmpl.shape[1]:
                continue
            res = cv2.matchTemplate(sub_roi, tmpl, cv2.TM_CCOEFF_NORMED)
            _, mv, _, _ = cv2.minMaxLoc(res)
            score = float(mv)
            if score > best_score:
                best_score = score
                best_fname = fname

        return best_fname, best_score

    def _read_badge_count(self, frame: np.ndarray, cx: float, cy: float, scale: float) -> int | None:
        h, w = frame.shape[:2]
        x0 = max(0, int(round(cx - 38.0 * scale)))
        x1 = min(w, int(round(cx + 38.0 * scale)))
        y0 = max(0, int(round(cy + 31.5 * scale)))
        y1 = min(h, int(round(cy + 63.5 * scale)))
        if x1 <= x0 or y1 <= y0:
            return None
        return self._ocr.read_int(frame[y0:y1, x0:x1], has_plaque_box=True, tall_plaque=True, scale=scale)

    def _read_card_count(self, frame: np.ndarray, box: tuple[int, int, int, int], scale: float) -> int | None:
        x0, y0, x1, y1 = box
        cell_w = x1 - x0
        cell_h = y1 - y0
        cx0 = x0 + max(3, int(round(cell_w * 0.06)))
        cx1 = x1 - max(3, int(round(cell_w * 0.06)))
        cy0 = y0 + int(round(cell_h * 0.68))
        cy1 = y1
        if cx1 <= cx0 or cy1 <= cy0:
            return None
        return self._ocr.read_int(frame[cy0:cy1, cx0:cx1], has_plaque_box=True, tall_plaque=False, scale=scale)

    def _detect_biome_enemy_lattice(
        self, frame: np.ndarray, scale: float
    ) -> tuple[list[tuple[float, float]], list[tuple[float, float]]] | None:
        """Full-field enemy circle detector + isometric 2x4 lattice fitter for zoomed/shifted Battlefield biomes."""
        h, w = frame.shape[:2]
        sz = max(24, int(round(BADGE_REF_SIZE * scale)))
        inner_pad = max(4, int(round(sz * 0.20)))
        inner_sz = sz - 2 * inner_pad

        # Search enemy battlefield region (upper-right / center, excluding bottom HUD & top banner)
        rx0 = int(round(w * 0.28))
        ry0 = int(round(h * 0.03))
        rx1 = int(round(w * 0.94))
        ry1 = int(round(h * 0.78))
        zone = frame[ry0:ry1, rx0:rx1]
        if zone.shape[0] < inner_sz or zone.shape[1] < inner_sz:
            return None

        # Downscale 0.5x with cached inner templates for fast full-field candidate discovery across all 71 portraits
        ds = 0.5
        zone_s = cv2.resize(zone, None, fx=ds, fy=ds, interpolation=cv2.INTER_AREA)
        t_sz = max(12, int(round(inner_sz * ds)))
        min_dist_sq = (52.0 * scale) ** 2

        cache_key = (sz, t_sz, ds)
        search_tmpls = self._small_search_tmpl_cache.get(cache_key)
        if search_tmpls is None:
            search_tmpls = []
            for _fname, tmpl, _mask in self._get_small_templates(sz):
                inner_t = tmpl[inner_pad:inner_pad + inner_sz, inner_pad:inner_pad + inner_sz]
                search_tmpls.append((_fname, cv2.resize(inner_t, (t_sz, t_sz), interpolation=cv2.INTER_AREA)))
            self._small_search_tmpl_cache[cache_key] = search_tmpls

        peaks: list[tuple[float, float, float]] = []  # (score, full_cx, full_cy)
        for _fname, t_s in search_tmpls:
            if zone_s.shape[0] < t_s.shape[0] or zone_s.shape[1] < t_s.shape[1]:
                continue
            res = cv2.matchTemplate(zone_s, t_s, cv2.TM_CCOEFF_NORMED)
            # Extract up to 4 well-separated peaks above 0.74 per template (handles duplicate enemy types)
            for _ in range(4):
                _, mv, _, ml = cv2.minMaxLoc(res)
                if mv < 0.74 or not np.isfinite(mv):
                    break
                full_cx = rx0 + (ml[0] + t_sz * 0.5) / ds
                full_cy = ry0 + (ml[1] + t_sz * 0.5) / ds
                peaks.append((float(mv), full_cx, full_cy))
                # Suppress local neighborhood in res map
                rad = max(8, int(round(24 * scale * ds)))
                sy0 = max(0, ml[1] - rad)
                sy1 = min(res.shape[0], ml[1] + rad + 1)
                sx0 = max(0, ml[0] - rad)
                sx1 = min(res.shape[1], ml[0] + rad + 1)
                res[sy0:sy1, sx0:sx1] = -1.0

        if not peaks:
            return None

        # Non-maximum suppression across templates & full-resolution circular verification
        peaks.sort(key=lambda p: p[0], reverse=True)
        verified_pts: list[tuple[float, float]] = []
        for _sc, px, py in peaks:
            if any((px - vx) ** 2 + (py - vy) ** 2 < min_dist_sq for vx, vy in verified_pts):
                continue
            fname, score, det_c = self._match_badge_at(frame, px, py, scale, search_pad_ref=12.0)
            if fname and score >= 0.76:
                verified_pts.append(det_c)
                if len(verified_pts) >= 8:
                    break

        if len(verified_pts) < 2:
            return None

        # Project verified centers onto PoE2's invariant isometric basis (col_vec, row_vec) at scale!
        cvx, cvy = _REF_COL_VEC[0] * scale, _REF_COL_VEC[1] * scale
        rvx, rvy = _REF_ROW_VEC[0] * scale, _REF_ROW_VEC[1] * scale
        det_m = cvx * rvy - rvx * cvy
        if abs(det_m) < 1e-6:
            return None

        def to_grid(dx: float, dy: float) -> tuple[float, float]:
            u = (dx * rvy - rvx * dy) / det_m
            v = (cvx * dy - dx * cvy) / det_m
            return u, v

        # Estimate biome zoom factor from pairwise integer-step ratios
        zoom_samples: list[float] = []
        for i in range(len(verified_pts)):
            for j in range(i + 1, len(verified_pts)):
                u, v = to_grid(verified_pts[j][0] - verified_pts[i][0], verified_pts[j][1] - verified_pts[i][1])
                for z_cand in np.linspace(0.80, 1.30, 51):
                    du = u / z_cand
                    dv = v / z_cand
                    ru, rv = round(du), round(dv)
                    if abs(ru) <= 3 and abs(rv) <= 1 and (ru != 0 or rv != 0):
                        if abs(du - ru) < 0.08 and abs(dv - rv) < 0.08:
                            # Refine exact zoom from vector length ratio
                            pred_dx = ru * cvx + rv * rvx
                            pred_dy = ru * cvy + rv * rvy
                            pred_len = math.hypot(pred_dx, pred_dy)
                            obs_len = math.hypot(verified_pts[j][0] - verified_pts[i][0], verified_pts[j][1] - verified_pts[i][1])
                            if pred_len > 1.0:
                                zoom_samples.append(obs_len / pred_len)
                            break

        zoom = float(np.median(zoom_samples)) if zoom_samples else 1.0
        zoom = max(0.78, min(1.32, zoom))
        col_vx, col_vy = cvx * zoom, cvy * zoom
        row_vx, row_vy = rvx * zoom, rvy * zoom

        # Snap each verified point to integer (col in 0..3, row in 0..1) maximizing inliers & matching canonical center
        canon_ef0 = ref_center_to_screen(*ENEMY_SLOT_REF_CENTERS[0], w, h)
        best_fit: tuple[int, float, float, float] | None = None  # (inliers, -dist_to_canon, ox, oy)

        for anchor_x, anchor_y in verified_pts:
            for a_row in (0, 1):
                for a_col in range(NUM_COLS):
                    ox = anchor_x - a_col * col_vx - a_row * row_vx
                    oy = anchor_y - a_col * col_vy - a_row * row_vy
                    # Count how many verified points snap within 18*scale px of valid (0..3, 0..1) lattice sites
                    inliers: list[tuple[int, int, float, float]] = []
                    used_slots: set[tuple[int, int]] = set()
                    for px, py in verified_pts:
                        u, v = to_grid((px - ox) / zoom, (py - oy) / zoom)
                        c_i, r_i = int(round(u)), int(round(v))
                        if 0 <= c_i < NUM_COLS and r_i in (0, 1) and (c_i, r_i) not in used_slots:
                            ex = ox + c_i * col_vx + r_i * row_vx
                            ey = oy + c_i * col_vy + r_i * row_vy
                            if math.hypot(px - ex, py - ey) <= 18.0 * scale:
                                used_slots.add((c_i, r_i))
                                inliers.append((c_i, r_i, px, py))
                    # Reject fits where EF0 would sit way outside the upper-left battlefield
                    dist_canon = math.hypot(ox - canon_ef0[0], oy - canon_ef0[1])
                    if dist_canon > 190.0 * scale:
                        continue
                    # Refine origin as mean residual over all inliers
                    if inliers:
                        ox = float(np.mean([px - c_i * col_vx - r_i * row_vx for c_i, r_i, px, py in inliers]))
                        oy = float(np.mean([py - c_i * col_vy - r_i * row_vy for c_i, r_i, px, py in inliers]))
                    cand_key = (len(inliers), -dist_canon, ox, oy)
                    if best_fit is None or cand_key[:2] > best_fit[:2]:
                        best_fit = cand_key

        if best_fit is None or best_fit[0] < 2:
            return None

        _, _, ef0_x, ef0_y = best_fit
        enemy_centers = [
            (ef0_x + col * col_vx + row * row_vx, ef0_y + col * col_vy + row * row_vy)
            for row in (0, 1)
            for col in range(NUM_COLS)
        ]
        pf0_x = ef0_x - _CANAL_ROW_RATIO * row_vx
        pf0_y = ef0_y - _CANAL_ROW_RATIO * row_vy
        player_centers = [
            (pf0_x + col * col_vx - row * row_vx, pf0_y + col * col_vy - row * row_vy)
            for row in (0, 1)
            for col in range(NUM_COLS)
        ]
        return enemy_centers, player_centers

    def _disambiguate_side(
        self,
        slots: dict[int, DetectedSlot],
        total_power: int | None,
    ):
        """Resolve any of the 6 shared portrait pairs (Twilight Order vs Sanguar) using power sum & faction."""
        ambiguous_keys = [k for k, d in slots.items() if len(d.ambiguous_candidates) > 1]
        if not ambiguous_keys:
            return

        def _det_power(d: DetectedSlot, tr: Troop | None = None, *, use_tier: bool = False) -> int:
            troop = tr or d.troop
            mult = (1.0 if d.tier <= 0 else (1.5 if d.tier == 1 else 2.0)) if use_tier else 1.0
            return int(round(troop.power * mult * d.count))

        if total_power is not None and total_power > 0 and len(ambiguous_keys) <= 4:
            cand_lists = [slots[k].ambiguous_candidates for k in ambiguous_keys]
            for use_tier in (False, True):
                fixed_power = sum(_det_power(d, use_tier=use_tier) for k, d in slots.items() if k not in ambiguous_keys)
                target_rem = total_power - fixed_power
                exact_matches = []
                for combo in product(*cand_lists):
                    if sum(_det_power(slots[k], tr, use_tier=use_tier) for k, tr in zip(ambiguous_keys, combo)) == target_rem:
                        exact_matches.append(combo)
                if len(exact_matches) == 1:
                    for k, tr in zip(ambiguous_keys, exact_matches[0]):
                        slots[k].troop = tr
                    return

        has_sanguar = any(
            d.troop.faction == "Sanguar"
            for k, d in slots.items()
            if k not in ambiguous_keys
        )
        for k in ambiguous_keys:
            cands = slots[k].ambiguous_candidates
            if has_sanguar:
                pick = next((t for t in cands if t.faction == "Sanguar"), cands[0])
            else:
                pick = next((t for t in cands if t.faction != "Sanguar"), cands[0])
            slots[k].troop = pick

    def _recover_hidden_eb0(
        self,
        frame: np.ndarray,
        enemy_slots: dict[int, DetectedSlot],
        enemy_centers: list[tuple[float, float]],
        enemy_total_power: int | None,
        scale: float,
        warnings: list[str],
    ):
        """Recover Enemy Back 1 (slot 4) when its circular portrait is covered by the BATTLEFIELD banner."""
        if 4 in enemy_slots:
            return
        cx, cy = enemy_centers[4]
        count = self._read_badge_count(frame, cx, cy, scale)
        if count is None or count <= 0:
            return

        known_power = sum(d.troop.power * d.count for d in enemy_slots.values())
        inferred_troop: Troop | None = None
        if enemy_total_power is not None and enemy_total_power > known_power:
            rem = enemy_total_power - known_power
            if rem % count == 0:
                unit_p = rem // count
                present_same_p = [d.troop for d in enemy_slots.values() if d.troop.power == unit_p]
                if present_same_p:
                    inferred_troop = next((t for t in present_same_p if t.is_ranged), present_same_p[0])
                else:
                    pool = [t for t in self.catalog.troops if t.power == unit_p]
                    if pool:
                        inferred_troop = next((t for t in pool if t.is_ranged), pool[0])

        if inferred_troop is None:
            inferred_troop = next((d.troop for d in enemy_slots.values() if d.troop.is_ranged), None) or self.catalog.troops[0]
            warnings.append(
                f"Enemy Back 1 (count {count}) is hidden under the BATTLEFIELD banner. Guessed {inferred_troop.name}; click to verify."
            )
        else:
            warnings.append(
                f"Enemy Back 1 (count {count}) is under the BATTLEFIELD banner. Matched {inferred_troop.name} (Power {inferred_troop.power}) from total power."
            )

        enemy_slots[4] = DetectedSlot(
            slot=4,
            troop=inferred_troop,
            count=count,
            confidence=0.50,
            center=(cx, cy),
            inferred=True,
        )

    def _detect_bar_and_powers_in_top_band(
        self, band: np.ndarray, scale: float, *, use_cache: bool = False
    ) -> tuple[bool, int | None, int | None]:
        """Detect a top-center tug-of-war bar and read flanking power integers within a pre-cropped top band."""
        if band is None or band.size == 0:
            return False, None, None
        bh, bw = band.shape[:2]
        b = band[:, :, 0].astype(np.int16)
        g = band[:, :, 1].astype(np.int16)
        r = band[:, :, 2].astype(np.int16)
        bar_mask = ((r >= 70) & (r - g >= 24) & (r - b >= 24)) | ((r >= 95) & (g >= 70) & (r - b >= 35))
        row_counts = bar_mask.sum(axis=1)
        min_span = max(80, int(round(115.0 * scale)))
        bar_rows = np.where(row_counts >= min_span)[0]
        if bar_rows.size < max(3, int(round(4.0 * scale))):
            return False, None, None
        ry0 = int(bar_rows[0])
        ry1 = int(bar_rows[-1]) + 1
        if (ry1 - ry0) > int(round(28.0 * scale)):
            return False, None, None
        col_hits = np.where(bar_mask[ry0:ry1, :].any(axis=0))[0]
        if col_hits.size < min_span:
            return False, None, None
        bx0 = int(col_hits[0])
        bx1 = int(col_hits[-1]) + 1
        by0 = ry0
        by1 = ry1

        dy = int(round(32.0 * scale))
        dx = int(round(105.0 * scale))
        candidates = (
            ((bx0 - int(round(15 * scale)), by0 - dy, bx0 + dx, by0 + 2),
             (bx1 - dx, by0 - dy, bx1 + int(round(15 * scale)), by0 + 2)),
            ((bx0 - int(round(15 * scale)), by1 - 2, bx0 + dx, by1 + dy),
             (bx1 - dx, by1 - 2, bx1 + int(round(15 * scale)), by1 + dy)),
            ((bx0 - dx, by0 - int(round(8 * scale)), bx0 - 4, by1 + int(round(8 * scale))),
             (bx1 + 4, by0 - int(round(8 * scale)), bx1 + dx, by1 + int(round(8 * scale)))),
        )
        for idx, (lp, rp) in enumerate(candidates):
            lx0, ly0, lx1, ly1 = max(0, lp[0]), max(0, lp[1]), min(bw, lp[2]), min(bh, lp[3])
            rx0, ry0c, rx1, ry1c = max(0, rp[0]), max(0, rp[1]), min(bw, rp[2]), min(bh, rp[3])
            if lx1 <= lx0 + 10 or ly1 <= ly0 + 8 or rx1 <= rx0 + 10 or ry1c <= ry0c + 8:
                continue
            p_crop = band[ly0:ly1, lx0:lx1]
            e_crop = band[ry0c:ry1c, rx0:rx1]
            if use_cache:
                p_pwr = self._read_cached_live_int(f"top_p_{idx}", p_crop, scale)
                e_pwr = self._read_cached_live_int(f"top_e_{idx}", e_crop, scale)
            else:
                p_pwr = self._ocr.read_int(p_crop, has_plaque_box=False, scale=scale)
                e_pwr = self._ocr.read_int(e_crop, has_plaque_box=False, scale=scale)
            if p_pwr is not None and e_pwr is not None:
                return True, p_pwr, e_pwr
        return False, None, None

    def _detect_bar_and_powers_at_top(
        self, frame_bgr: np.ndarray, scale: float
    ) -> tuple[bool, int | None, int | None]:
        """Fallback live-combat detector if PoE2 places the gold/crimson tug-of-war bar at top-center."""
        h, w = frame_bgr.shape[:2]
        x0 = max(0, int(round(w * 0.5 - 260.0 * scale)))
        x1 = min(w, int(round(w * 0.5 + 260.0 * scale)))
        y0 = max(0, int(round(6.0 * scale)))
        y1 = min(h, int(round(125.0 * scale)))
        return self._detect_bar_and_powers_in_top_band(frame_bgr[y0:y1, x0:x1], scale, use_cache=False)

    def scan_live_battle_roi(
        self,
        mon: dict[str, int],
        *,
        check_prep: bool = True,
        grab_region=None,
        grab_full=None,
    ) -> tuple[bool, int | None, int | None, bool]:
        """Low-overhead ROI live poll (grabs ~1-3% of screen + caches unchanged OCR crops to prevent PoE2 stutter).

        Returns `(hud_present, player_value, enemy_value, in_prep)`.
        """
        if grab_region is None or grab_full is None:
            from vb_win32 import capture_game_frame, capture_game_region
            grab_region = grab_region or capture_game_region
            grab_full = grab_full or capture_game_frame

        w = int(mon.get("width", 0))
        h = int(mon.get("height", 0))
        if w <= 0 or h <= 0:
            return False, None, None, False
        scale = h / REFERENCE_H

        bar_box = ref_bottom_center_box_to_screen(*CENTER_POWER_BAR_REF, w, h)
        p_box = ref_bottom_center_box_to_screen(*CENTER_PLAYER_POWER_REF, w, h)
        e_box = ref_bottom_center_box_to_screen(*CENTER_ENEMY_POWER_REF, w, h)
        btn_box = ref_bottom_center_box_to_screen(*START_BATTLE_BTN_REF, w, h) if check_prep else None

        boxes = (bar_box, p_box, e_box, btn_box) if btn_box is not None else (bar_box, p_box, e_box)
        ux0 = min(b[0] for b in boxes)
        uy0 = min(b[1] for b in boxes)
        ux1 = max(b[2] for b in boxes)
        uy1 = max(b[3] for b in boxes)

        roi = grab_region(mon, (ux0, uy0, ux1, uy1))
        if roi.size == 0 or (not roi[::4, ::4].any() and not roi.any()):
            # Exclusive Fullscreen / MPO can return an all-black GDI ROI; fall back to full capture once.
            frame, _ = grab_full()
            hud_ok, p_val, e_val = self.scan_live_battle_powers(frame)
            in_prep = self.is_start_battle_button_visible(frame) if (check_prep or p_val == 0) else False
            return hud_ok, p_val, e_val, in_prep

        def _sub(box: tuple[int, int, int, int]) -> np.ndarray:
            return roi[box[1] - uy0:box[3] - uy0, box[0] - ux0:box[2] - ux0]

        in_prep = self._read_cached_start_btn(_sub(btn_box)) if btn_box is not None else False

        bar = _sub(bar_box)
        if bar.size > 0:
            b = bar[:, :, 0].astype(np.int16)
            g = bar[:, :, 1].astype(np.int16)
            r = bar[:, :, 2].astype(np.int16)
            crimson = (r >= 70) & (r - g >= 24) & (r - b >= 24)
            gold = (r >= 95) & (g >= 70) & (r - b >= 35)
            bar_mask = crimson | gold
            if float(bar_mask.mean()) >= 0.08 and float(bar_mask.any(axis=0).mean()) >= 0.45:
                p_pwr = self._read_cached_live_int("live_p", _sub(p_box), scale)
                e_pwr = self._read_cached_live_int("live_e", _sub(e_box), scale)
                if p_pwr is not None or e_pwr is not None:
                    # During active combat (check_prep=False), check START BATTLE only when p_pwr==0 so
                    # retreating/returning to pre-battle prep (0 deployed power) never triggers a false DEFEAT.
                    if not check_prep and p_pwr == 0:
                        prep_box = ref_bottom_center_box_to_screen(*START_BATTLE_BTN_REF, w, h)
                        prep_crop = grab_region(mon, prep_box)
                        in_prep = self._read_cached_start_btn(prep_crop)
                    return True, p_pwr, e_pwr, in_prep

        # Only grab the small top-center fallback strip when bottom bar is absent
        tx0 = max(0, int(round(w * 0.5 - 260.0 * scale)))
        tx1 = min(w, int(round(w * 0.5 + 260.0 * scale)))
        ty0 = max(0, int(round(6.0 * scale)))
        ty1 = min(h, int(round(125.0 * scale)))
        top_band = grab_region(mon, (tx0, ty0, tx1, ty1))
        hud_ok, p_pwr, e_pwr = self._detect_bar_and_powers_in_top_band(top_band, scale, use_cache=True)
        return hud_ok, p_pwr, e_pwr, in_prep

    def scan_live_battle_powers(self, frame_bgr: np.ndarray) -> tuple[bool, int | None, int | None]:
        """Ultra-fast (~15ms) live combat poll of Player vs Enemy remaining Army Power / Troop counts.

        Checks the bottom-center Battlefield power bar first (zero false positives on Atlas/Reserves),
        then falls back to top-center if PoE2 repositions the tug-of-war bar during active combat.
        Returns (hud_present, player_value, enemy_value).
        """
        if frame_bgr is None or frame_bgr.size == 0:
            return False, None, None
        h, w = frame_bgr.shape[:2]
        scale = h / REFERENCE_H

        # Quick check that the gold/crimson bottom-center Battlefield power bar is actually on screen
        bar_box = ref_bottom_center_box_to_screen(*CENTER_POWER_BAR_REF, w, h)
        bar = frame_bgr[bar_box[1]:bar_box[3], bar_box[0]:bar_box[2]]
        if bar.size > 0:
            b = bar[:, :, 0].astype(np.int16)
            g = bar[:, :, 1].astype(np.int16)
            r = bar[:, :, 2].astype(np.int16)
            crimson = (r >= 70) & (r - g >= 24) & (r - b >= 24)
            gold = (r >= 95) & (g >= 70) & (r - b >= 35)
            bar_mask = crimson | gold
            col_cov = float(bar_mask.any(axis=0).mean())
            area_frac = float(bar_mask.mean())
            if area_frac >= 0.08 and col_cov >= 0.45:
                p_box = ref_bottom_center_box_to_screen(*CENTER_PLAYER_POWER_REF, w, h)
                e_box = ref_bottom_center_box_to_screen(*CENTER_ENEMY_POWER_REF, w, h)
                p_pwr = self._ocr.read_int(
                    frame_bgr[p_box[1]:p_box[3], p_box[0]:p_box[2]], has_plaque_box=False, scale=scale
                )
                e_pwr = self._ocr.read_int(
                    frame_bgr[e_box[1]:e_box[3], e_box[0]:e_box[2]], has_plaque_box=False, scale=scale
                )
                if p_pwr is not None or e_pwr is not None:
                    return True, p_pwr, e_pwr

        return self._detect_bar_and_powers_at_top(frame_bgr, scale)

    def is_start_battle_button_visible(self, frame_bgr: np.ndarray) -> bool:
        """Fast (~6ms) check whether PoE2's pre-battle 'START BATTLE' button is still on screen."""
        if frame_bgr is None or frame_bgr.size == 0:
            return False
        h, w = frame_bgr.shape[:2]
        box = ref_bottom_center_box_to_screen(*START_BATTLE_BTN_REF, w, h)
        crop = frame_bgr[box[1]:box[3], box[0]:box[2]]
        if crop.size == 0 or int(crop.max()) < 95:
            return False
        txt = self._ocr.read_text(crop).lower()
        return ("start" in txt) or ("battle" in txt)

    def is_inventory_panel_open(self, frame_bgr: np.ndarray) -> bool:
        """Fast (~5ms) check whether PoE2's right-hand INVENTORY panel is open."""
        if frame_bgr is None or frame_bgr.size == 0:
            return False
        h, w = frame_bgr.shape[:2]
        scale = h / REFERENCE_H
        x0 = max(0, int(round(w - 430.0 * scale)))
        x1 = min(w, int(round(w - 220.0 * scale)))
        y0 = max(0, int(round(44.0 * scale)))
        y1 = min(h, int(round(86.0 * scale)))
        crop = frame_bgr[y0:y1, x0:x1]
        if crop.size == 0 or int(crop.max()) < 130:
            return False
        txt = self._ocr.read_text(crop).lower()
        return "invent" in txt

    @staticmethod
    def _is_card_slot_occluded(frame_bgr: np.ndarray, box: tuple[int, int, int, int]) -> bool:
        """True when a non-matching card box contains bright tooltip/drag art instead of a dark empty slot."""
        x0, y0, x1, y1 = box
        roi = frame_bgr[y0:y1, x0:x1]
        if roi.size == 0:
            return False
        # Empty YOUR ARMY slots are dark crossed-sword boxes (std <= 19, p95 <= 46); tooltips have std >= 23, p95 >= 74.
        return float(roi.std()) >= 21.0 and float(np.percentile(roi, 95)) >= 58.0

    def _has_reserves_panel_header(self, frame_bgr: np.ndarray, x_off: float, y_off: float) -> bool:
        """Verify YOUR ARMY / RESERVE TROOPS headers when only one Reserves panel matched cards."""
        h, w = frame_bgr.shape[:2]
        scale = h / 1080.0
        cx = w * 0.5
        hy0 = max(0, int(round((92.0 + y_off) * scale)))
        hy1 = min(h, int(round((128.0 + y_off) * scale)))
        if hy1 <= hy0 + 4:
            return False
        hx0 = max(0, int(round(cx + (605.0 + x_off - 960.0) * scale)))
        hx1 = min(w, int(round(cx + (830.0 + x_off - 960.0) * scale)))
        if hx1 > hx0 + 8:
            hdr_a = self._ocr.read_text(frame_bgr[hy0:hy1, hx0:hx1]).lower()
            if "your" in hdr_a and "army" in hdr_a:
                return True
        rx0 = max(0, int(round(cx + (1065.0 + x_off - 960.0) * scale)))
        rx1 = min(w, int(round(cx + (1350.0 + x_off - 960.0) * scale)))
        if rx1 > rx0 + 8:
            hdr_r = self._ocr.read_text(frame_bgr[hy0:hy1, rx0:rx1]).lower()
            if "reserve" in hdr_r:
                return True
        return False

    def _find_reserves_layout(
        self, frame_bgr: np.ndarray
    ) -> tuple[
        tuple[float, float, int],
        tuple[tuple[int, int, int, int], ...],
        tuple[tuple[int, int, int, int], ...],
        dict[tuple[str, int], tuple[str | None, float]],
    ] | None:
        """Identify which Reserves modal layout (if any) is open with strict consensus to prevent Atlas false hits."""
        if frame_bgr is None or frame_bgr.size == 0:
            return None
        if self._has_battlefield_power_bar(frame_bgr):
            return None
        h, w = frame_bgr.shape[:2]
        best: tuple[
            tuple[int, float],
            tuple[float, float, int],
            tuple[tuple[int, int, int, int], ...],
            tuple[tuple[int, int, int, int], ...],
            dict[tuple[str, int], tuple[str | None, float]],
        ] | None = None

        for x_off, y_off, max_rows in RESERVES_LAYOUTS_REF:
            cand_army = reserves_army_boxes_for_screen(w, h, x_offset_ref=x_off, y_offset_ref=y_off)
            cand_res = reserves_pool_boxes_for_screen(w, h, x_offset_ref=x_off, y_offset_ref=y_off, max_rows=max_rows)
            cand_cache: dict[tuple[str, int], tuple[str | None, float]] = {}
            army_scores: list[float] = []
            res_scores: list[float] = []
            # Probe top row of both panels first (8 cells) to bail early on non-Reserves screens like Atlas Maps.
            for idx, box in enumerate(cand_army[:4]):
                m = self._match_card_cell(frame_bgr, box)
                cand_cache[("army", idx)] = m
                if m[0] and m[1] >= 0.72:
                    army_scores.append(m[1])
            for idx, box in enumerate(cand_res[:min(4, len(cand_res))]):
                m = self._match_card_cell(frame_bgr, box)
                cand_cache[("res", idx)] = m
                if m[0] and m[1] >= 0.72:
                    res_scores.append(m[1])
            if not army_scores and not res_scores:
                continue
            for idx in range(4, len(cand_army)):
                m = self._match_card_cell(frame_bgr, cand_army[idx])
                cand_cache[("army", idx)] = m
                if m[0] and m[1] >= 0.72:
                    army_scores.append(m[1])
            for idx in range(4, min(12, len(cand_res))):
                m = self._match_card_cell(frame_bgr, cand_res[idx])
                cand_cache[("res", idx)] = m
                if m[0] and m[1] >= 0.72:
                    res_scores.append(m[1])
            all_scores = army_scores + res_scores
            total_hits = len(all_scores)
            # Real Reserves screens match >= 0.78-0.98 across many cards; require >=3 strong matches (or 2 very strong
            # cross-panel matches for brand-new 2-squad players) so Atlas map terrain never false-triggers Reserves.
            # When only one side has cards (e.g. a 0-reserves player vs a floating 4x2 Campaign/Atlas mission popup
            # landing inside one panel), verify the YOUR ARMY / RESERVE TROOPS header before accepting.
            both_panels = len(army_scores) >= 1 and len(res_scores) >= 1
            if (both_panels and (total_hits >= 3 or (max(army_scores) + max(res_scores)) >= 1.56)) or (
                not both_panels and total_hits >= 3 and self._has_reserves_panel_header(frame_bgr, x_off, y_off)
            ):
                key = (total_hits, sum(all_scores))
                if best is None or key > best[0]:
                    best = (key, (x_off, y_off, max_rows), cand_army, cand_res, cand_cache)

        if best is None:
            return None
        return best[1], best[2], best[3], best[4]

    def detect_reserves_layout_fast(self, frame_bgr: np.ndarray) -> tuple[float, float, int] | None:
        """Ultra-fast (~20ms, zero OCR) Reserves detector supporting Endgame & Campaign, with or without Inventory.

        Returns `(x_offset_ref, y_offset_ref, max_pool_rows)` or `None` if Reserves is closed.
        """
        found = self._find_reserves_layout(frame_bgr)
        return found[0] if found is not None else None

    def detect_reserves_offset_fast(self, frame_bgr: np.ndarray) -> float | None:
        """Return horizontal offset (`0.0`, `-333.0`, `-95.0`, `-428.0`) if Reserves is open, else `None`."""
        layout = self.detect_reserves_layout_fast(frame_bgr)
        return layout[0] if layout is not None else None

    def is_reserves_screen_fast(self, frame_bgr: np.ndarray) -> bool:
        """Ultra-fast (~20ms, zero OCR) check whether PoE2's Reserves modal is currently open."""
        return self.detect_reserves_layout_fast(frame_bgr) is not None

    def _detect_reserves_scroll_shift(
        self, frame_bgr: np.ndarray, x_off: float, y_off: float, max_rows: int,
        *, probe_cache: dict[tuple[str, int], tuple[str | None, float]] | None = None,
    ) -> float:
        """Detect vertical scroll offset (0..86 ref px) to align cleanly with complete unclipped Reserve rows."""
        h, w = frame_bgr.shape[:2]

        def _score_dy(dy_ref: float) -> tuple[int, float]:
            boxes = reserves_pool_boxes_for_screen(
                w, h, x_offset_ref=x_off, y_offset_ref=y_off, max_rows=max_rows, scroll_dy_ref=dy_ref
            )
            hits = 0
            ssum = 0.0
            for idx, box in enumerate(boxes[:min(8, len(boxes))]):
                cached = probe_cache.get(("res", idx)) if (dy_ref == 0.0 and probe_cache is not None) else None
                fname, score = cached if cached is not None else self._match_card_cell(frame_bgr, box)
                if fname and score >= 0.56:
                    hits += 1
                    ssum += score
            return hits, ssum

        # Fast path (~3ms): if unshifted rows already align cleanly, require a clear gain before shifting away from 0.0
        # so compression/hover noise never jitters scroll_dy between 0 and 4 and flickers the Reserves overlay.
        h0, s0 = _score_dy(0.0)
        if h0 >= 2 and (s0 / h0) >= 0.72:
            best = (h0, s0, 0.0)
            for dy in (4.0, 8.0):
                hc, sc = _score_dy(dy)
                if hc > best[0] or (hc == best[0] and sc >= best[1] + 0.05 * max(1, best[0])):
                    best = (hc, sc, dy)
            return best[2]

        # Mid-scroll fallback: sweep across one full 88px row pitch to lock onto complete unclipped rows.
        best = (h0, s0, 0.0)
        for dy in range(4, 88, 4):
            hc, sc = _score_dy(float(dy))
            if (hc, sc) > (best[0], best[1]):
                best = (hc, sc, float(dy))
        if best[0] >= 1:
            base_dy = best[2]
            for delta in (-2.0, 2.0):
                cand = base_dy + delta
                if 0.0 <= cand <= 86.0:
                    hc, sc = _score_dy(cand)
                    if (hc, sc) > (best[0], best[1]):
                        best = (hc, sc, cand)
        return best[2]

    def _detect_reserves_scrollbar(
        self, frame_bgr: np.ndarray, x_off: float, y_off: float, max_rows: int
    ) -> tuple[bool, bool, bool, float]:
        """Inspect the Reserves scrollbar track to detect overflow and scroll thumb position.

        Returns `(has_scrollbar, has_above, has_below, scroll_frac)`.
        """
        h, w = frame_bgr.shape[:2]
        scale = h / REFERENCE_H
        n_rows = max(1, min(len(RESERVES_POOL_ROWS_REF_Y), int(max_rows)))
        col3_r_ref = RESERVES_POOL_COLS_REF_X[-1][1] + x_off
        track_y0_ref = RESERVES_POOL_ROWS_REF_Y[0][0] + y_off + 2.0
        track_y1_ref = RESERVES_POOL_ROWS_REF_Y[n_rows - 1][1] + y_off + 12.0
        tx0, ty0, tx1, ty1 = ref_center_box_to_screen(
            col3_r_ref + 15.0, track_y0_ref, col3_r_ref + 25.0, track_y1_ref, w, h
        )
        strip = frame_bgr[ty0:ty1, tx0:tx1]
        if strip.size == 0 or strip.shape[0] < 40:
            return False, False, False, 0.0
        gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
        row_peak = gray.max(axis=1)
        if int(row_peak.max()) < 92:
            return False, False, False, 0.0
        # Hysteresis: peak >= 92 confirms a real scrollbar thumb; measure its full gradient span at >= 65.
        bright = row_peak >= 65
        # Find longest contiguous thumb run (tolerates 2px dark bevel speckles)
        best_len = 0
        best_s = 0
        best_e = 0
        cur_s = -1
        gap = 0
        for i, is_b in enumerate(bright):
            if is_b:
                if cur_s < 0:
                    cur_s = i
                gap = 0
                cur_len = i - cur_s + 1
                if cur_len > best_len:
                    best_len = cur_len
                    best_s = cur_s
                    best_e = i
            elif cur_s >= 0:
                gap += 1
                if gap > 2:
                    cur_s = -1
                    gap = 0
        track_h = strip.shape[0]
        if best_len < max(20, int(round(24.0 * scale))) or best_len >= int(round(track_h * 0.94)):
            return False, False, False, 0.0
        if int(row_peak[best_s:best_e + 1].max()) < 92:
            return False, False, False, 0.0
        top_gap = float(best_s)
        bot_gap = float(max(0, (track_h - 1) - best_e))
        travel = max(1.0, float(track_h - best_len))
        scroll_frac = max(0.0, min(1.0, top_gap / travel))
        has_above = top_gap > 8.0 * scale
        has_below = bot_gap > 14.0 * scale
        return True, has_above, has_below, scroll_frac

    @staticmethod
    def _is_plausible_single_char_ocr_fix(ocr_cnt: int, cand_cnt: int) -> bool:
        """True if `cand_cnt` differs from `ocr_cnt` by one realistic OCR digit drop, extra digit, or 1-digit swap."""
        if cand_cnt <= 0 or cand_cnt == ocr_cnt:
            return False
        a = str(int(ocr_cnt))
        b = str(int(cand_cnt))
        if len(a) == len(b):
            return sum(1 for x, y in zip(a, b) if x != y) == 1
        if abs(len(a) - len(b)) == 1:
            short, long_ = (a, b) if len(a) < len(b) else (b, a)
            # Dropped/added leading or trailing digit (e.g. '8' <-> '28', '500' <-> '5000')
            if long_.endswith(short) or long_.startswith(short):
                return True
            # Single interior insertion/deletion
            i = j = diffs = 0
            while i < len(short) and j < len(long_):
                if short[i] == long_[j]:
                    i += 1
                    j += 1
                else:
                    diffs += 1
                    j += 1
                    if diffs > 1:
                        return False
            return True
        return False

    @staticmethod
    def _slot_power_totals(slots: dict[int, DetectedSlot]) -> tuple[int, int]:
        """Return (base_power_sum, tiered_power_sum); PoE2's UI displays base troop.power * count even for chevron tiers."""
        base_tot = sum(int(d.troop.power) * int(d.count) for d in slots.values())
        tier_tot = sum(
            int(round(d.troop.power * (1.0 if d.tier <= 0 else (1.5 if d.tier == 1 else 2.0)) * d.count))
            for d in slots.values()
        )
        return base_tot, tier_tot

    def _repair_single_slot_count_from_total(
        self, slots: dict[int, DetectedSlot], total_power: int | None
    ) -> None:
        """Auto-repair an unambiguous single-slot OCR count drop using the verified displayed Total Power."""
        if not slots or not total_power or total_power <= 0:
            return
        base_total, tier_total = self._slot_power_totals(slots)
        if int(total_power) in (base_total, tier_total):
            return
        for use_tier in (False, True):
            cur_total = tier_total if use_tier else base_total
            diff = int(total_power) - cur_total
            if diff == 0:
                return
            lead_drop_repairs: list[tuple[int, int]] = []
            repairs: list[tuple[int, int]] = []
            for idx, d in slots.items():
                unit_p = d.troop.power * (
                    (1.0 if d.tier <= 0 else (1.5 if d.tier == 1 else 2.0)) if use_tier else 1.0
                )
                if unit_p <= 0:
                    continue
                delta_f = diff / unit_p
                delta = int(round(delta_f))
                if abs(delta_f - delta) > 1e-4:
                    continue
                cand_cnt = d.count + delta
                if self._is_plausible_single_char_ocr_fix(d.count, cand_cnt):
                    repairs.append((idx, cand_cnt))
                    a_s, b_s = str(int(d.count)), str(int(cand_cnt))
                    if len(b_s) == len(a_s) + 1 and b_s.endswith(a_s):
                        lead_drop_repairs.append((idx, cand_cnt))
            if len(lead_drop_repairs) == 1:
                fix_idx, fix_cnt = lead_drop_repairs[0]
                slots[fix_idx].count = fix_cnt
                return
            if len(repairs) == 1:
                fix_idx, fix_cnt = repairs[0]
                slots[fix_idx].count = fix_cnt
                return

    def _reconcile_enemy_counts_with_total(
        self,
        slots: dict[int, DetectedSlot],
        enemy_total: int | None,
        *,
        required_power: int | None = None,
    ) -> None:
        """Auto-repair missing or multi-slot truncated enemy counts using PoE2's verified displayed Enemy Power."""
        if not slots or not enemy_total or enemy_total <= 0:
            return
        if required_power and enemy_total < required_power:
            return
        base_tot, tier_tot = self._slot_power_totals(slots)
        has_zero = any(d.count <= 0 for d in slots.values())
        if not has_zero and (
            enemy_total in (base_tot, tier_tot)
            or abs(enemy_total - base_tot) <= max(20, int(enemy_total * 0.08))
        ):
            return
        if not has_zero and base_tot >= int(enemy_total * 0.92):
            return

        pos_pwrs = sorted(int(d.troop.power) * int(d.count) for d in slots.values() if d.count > 0)
        # Upper-half median stays anchored to healthy slots even when 3-4 of 8 cards dropped digits.
        ref_pwr = float(np.median(pos_pwrs[len(pos_pwrs) // 2:])) if pos_pwrs else 0.0
        suspect = [
            idx for idx, d in sorted(slots.items())
            if d.count <= 0 or (len(pos_pwrs) >= 2 and ref_pwr > 0.0 and (d.troop.power * d.count) < ref_pwr * 0.30)
        ]

        if suspect:
            healthy_pwr = sum(int(d.troop.power) * int(d.count) for i, d in slots.items() if i not in suspect)
            deficit = int(enemy_total) - healthy_pwr
            if deficit > 0:
                weights = [math.sqrt(max(1.0, float(slots[i].troop.power))) for i in suspect]
                tot_w = sum(weights)
                if tot_w > 0.0:
                    for idx, w in zip(suspect, weights):
                        d = slots[idx]
                        unit_p = max(1, int(d.troop.power))
                        est_cnt = max(1, int(round((deficit * (w / tot_w)) / unit_p)))
                        if d.count <= 0 or est_cnt > d.count:
                            d.count = est_cnt
                    return

        if base_tot > 0 and base_tot < int(enemy_total * 0.85):
            ratio = float(enemy_total) / float(base_tot)
            for d in slots.values():
                if d.count > 0:
                    d.count = max(1, int(round(d.count * ratio)))

    def scan_reserves_live_state(
        self,
        frame_bgr: np.ndarray,
        *,
        target_squads: Sequence[Squad] = (),
    ) -> tuple[
        tuple[float, float, int] | None,
        float,
        tuple[bool, bool, bool, float],
        dict[int, tuple[str, int, int | None]],
        dict[int, tuple[str, int, int | None]],
    ]:
        """Scroll-aware live scan of YOUR ARMY (8) and visible RESERVE TROOPS at any scroll position."""
        self._last_reserves_occluded_army = frozenset()
        found = self._find_reserves_layout(frame_bgr)
        if found is None:
            return None, 0.0, (False, False, False, 0.0), {}, {}
        layout, army_boxes, unshifted_res_boxes, probe_cache = found
        x_off, y_off, max_rows = layout
        scroll_dy = self._detect_reserves_scroll_shift(frame_bgr, x_off, y_off, max_rows, probe_cache=probe_cache)
        sb_info = self._detect_reserves_scrollbar(frame_bgr, x_off, y_off, max_rows)
        if not sb_info[1] and abs(scroll_dy) <= 4.0:
            scroll_dy = 0.0
        h, w = frame_bgr.shape[:2]
        scale = h / REFERENCE_H
        res_boxes = unshifted_res_boxes if scroll_dy == 0.0 else reserves_pool_boxes_for_screen(
            w, h, x_offset_ref=x_off, y_offset_ref=y_off, max_rows=max_rows, scroll_dy_ref=scroll_dy
        )

        raw_army: dict[int, tuple[str, int, tuple[int, int, int, int]]] = {}
        raw_res: dict[int, tuple[str, int, tuple[int, int, int, int]]] = {}
        occluded_army: set[int] = set()
        key_counts: dict[tuple[str, int], int] = {}

        for idx, box in enumerate(army_boxes):
            cached = probe_cache.get(("army", idx))
            fname, score = cached if cached is not None else self._match_card_cell(frame_bgr, box)
            if fname and score >= 0.54:
                tier = self._detect_card_tier(frame_bgr, box, scale)
                raw_army[idx] = (fname, tier, box)
                key_counts[(fname, tier)] = key_counts.get((fname, tier), 0) + 1
            elif self._is_card_slot_occluded(frame_bgr, box):
                occluded_army.add(idx)
        self._last_reserves_occluded_army = frozenset(occluded_army)
        for idx, box in enumerate(res_boxes):
            cached = probe_cache.get(("res", idx)) if scroll_dy == 0.0 else None
            fname, score = cached if cached is not None else self._match_card_cell(frame_bgr, box)
            if fname and score >= 0.54:
                tier = self._detect_card_tier(frame_bgr, box, scale)
                raw_res[idx] = (fname, tier, box)
                key_counts[(fname, tier)] = key_counts.get((fname, tier), 0) + 1

        target_keys = {(sq.troop.portrait_medium, sq.tier) for sq in target_squads if sq is not None}
        dup_keys = {k for k in target_keys if key_counts.get(k, 0) > 1}

        live_army: dict[int, tuple[str, int, int | None]] = {}
        for idx, (fname, tier, box) in raw_army.items():
            cnt = self._read_card_count(frame_bgr, box, scale) if (fname, tier) in dup_keys else None
            live_army[idx] = (fname, tier, cnt)

        live_res: dict[int, tuple[str, int, int | None]] = {}
        for idx, (fname, tier, box) in raw_res.items():
            cnt = self._read_card_count(frame_bgr, box, scale) if (fname, tier) in dup_keys else None
            live_res[idx] = (fname, tier, cnt)

        return layout, scroll_dy, sb_info, live_army, live_res

    def scan_reserves_live_slots(
        self,
        frame_bgr: np.ndarray,
        *,
        target_squads: Sequence[Squad] = (),
    ) -> tuple[
        tuple[float, float, int] | None,
        dict[int, tuple[str, int, int | None]],
        dict[int, tuple[str, int, int | None]],
    ]:
        """Fast (~25ms) live scan of YOUR ARMY (8) and visible RESERVE TROOPS slots for real-time swap detection.

        Returns `(layout, live_army, live_reserves)` where `layout = (x_off, y_off, max_rows)` or `None`.
        """
        layout, _scroll_dy, _sb_info, live_army, live_res = self.scan_reserves_live_state(
            frame_bgr, target_squads=target_squads
        )
        return layout, live_army, live_res

    def _scan_reserves_screen(self, frame_bgr: np.ndarray, scale: float) -> ScanResult | None:
        """Detect and scan the Reserves screen (Endgame WORLD or Campaign MISSIONS, with or without Inventory)."""
        h, w = frame_bgr.shape[:2]
        found = self._find_reserves_layout(frame_bgr)
        if found is None:
            return None
        matched_layout, army_boxes, reserve_boxes, probe_cache = found
        matched_x_off, matched_y_off, matched_max_rows = matched_layout
        scroll_dy_ref = self._detect_reserves_scroll_shift(frame_bgr, matched_x_off, matched_y_off, matched_max_rows)
        has_sb, sb_above, sb_below, sb_frac = self._detect_reserves_scrollbar(
            frame_bgr, matched_x_off, matched_y_off, matched_max_rows
        )
        if not sb_above and abs(scroll_dy_ref) <= 4.0:
            scroll_dy_ref = 0.0
        if abs(scroll_dy_ref) >= 0.5:
            reserve_boxes = reserves_pool_boxes_for_screen(
                w, h,
                x_offset_ref=matched_x_off,
                y_offset_ref=matched_y_off,
                max_rows=matched_max_rows,
                scroll_dy_ref=scroll_dy_ref,
            )
            # Clear cached unshifted reserve probes when scrolled
            probe_cache = {k: v for k, v in probe_cache.items() if k[0] != "res"}

        roster_slots: dict[int, DetectedSlot] = {}
        reserve_slots: dict[int, DetectedSlot] = {}
        warnings: list[str] = []

        # Scan all 8 YOUR ARMY slots
        for idx, box in enumerate(army_boxes):
            fname, score = probe_cache.get(("army", idx)) or self._match_card_cell(frame_bgr, box)
            if fname and score >= 0.54:
                cands = self.catalog.by_medium_portrait.get(fname, ())
                if cands:
                    count = self._read_card_count(frame_bgr, box, scale)
                    if count is not None and count > 0:
                        tier = self._detect_card_tier(frame_bgr, box, scale)
                        roster_slots[idx] = DetectedSlot(
                            slot=idx,
                            troop=cands[0],
                            count=count,
                            confidence=score,
                            center=((box[0] + box[2]) * 0.5, (box[1] + box[3]) * 0.5),
                            ambiguous_candidates=cands,
                            tier=tier,
                            box=box,
                        )

        # Scan all 32 visible RESERVE TROOPS slots (8x4)
        for idx, box in enumerate(reserve_boxes):
            fname, score = probe_cache.get(("res", idx)) or self._match_card_cell(frame_bgr, box)
            if fname and score >= 0.54:
                cands = self.catalog.by_medium_portrait.get(fname, ())
                if cands:
                    count = self._read_card_count(frame_bgr, box, scale)
                    if count is not None and count > 0:
                        tier = self._detect_card_tier(frame_bgr, box, scale)
                        reserve_slots[idx] = DetectedSlot(
                            slot=idx,
                            troop=cands[0],
                            count=count,
                            confidence=score,
                            center=((box[0] + box[2]) * 0.5, (box[1] + box[3]) * 0.5),
                            ambiguous_candidates=cands,
                            tier=tier,
                            box=box,
                        )

        if not roster_slots and not reserve_slots:
            return None

        pwr_box = ref_center_box_to_screen(
            RESERVES_ARMY_POWER_REF[0] + matched_x_off,
            RESERVES_ARMY_POWER_REF[1] + matched_y_off,
            RESERVES_ARMY_POWER_REF[2] + matched_x_off,
            RESERVES_ARMY_POWER_REF[3] + matched_y_off,
            w,
            h,
        )
        army_total_power = self._ocr.read_int(
            frame_bgr[pwr_box[1]:pwr_box[3], pwr_box[0]:pwr_box[2]], has_plaque_box=False, scale=scale
        )
        self._disambiguate_side(roster_slots, army_total_power)
        self._repair_single_slot_count_from_total(roster_slots, army_total_power)
        self._disambiguate_side(reserve_slots, None)

        if roster_slots and army_total_power:
            base_p, tier_p = self._slot_power_totals(roster_slots)
            if army_total_power not in (base_p, tier_p):
                warnings.append(
                    f"Active army power check: summed {base_p:,} vs displayed {army_total_power:,}. Verify counts if needed."
                )

        return ScanResult(
            frame_size=(w, h),
            battlefield_detected=False,
            screen_type="reserves",
            roster_slots=roster_slots,
            reserve_slots=reserve_slots,
            roster_centers=tuple(((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5) for b in army_boxes),
            army_boxes=army_boxes,
            reserve_boxes=reserve_boxes,
            reserves_x_offset_ref=matched_x_off,
            reserves_y_offset_ref=matched_y_off,
            reserves_max_rows=matched_max_rows,
            reserves_scroll_dy_ref=scroll_dy_ref,
            reserves_has_scrollbar=has_sb,
            reserves_scroll_has_above=sb_above,
            reserves_scroll_has_below=sb_below,
            reserves_scroll_frac=sb_frac,
            roster_total_power=army_total_power,
            warnings=warnings,
        )

    def _detect_battlefield_siege(
        self, frame_bgr: np.ndarray, scale: float, *, has_checkpoint_gate: bool = False
    ) -> tuple[bool, tuple[int, int, int, int] | None]:
        """Detect the dedicated Siege Weapon slot above the bottom-left roster tray on Battlefield screens."""
        h, w = frame_bgr.shape[:2]
        slot_box = ref_roster_box_to_screen(*SIEGE_SLOT_REF_BOX, w, h)
        rx0 = max(0, slot_box[0] - int(round(4 * scale)))
        ry0 = max(0, slot_box[1] - int(round(6 * scale)))
        rx1 = min(w, slot_box[2] + int(round(10 * scale)))
        ry1 = min(h, slot_box[3] + int(round(6 * scale)))
        roi = frame_bgr[ry0:ry1, rx0:rx1]
        if roi.size == 0:
            return False, None

        # 1. Direct template match against our Siege Weapon (Trebuchet/Catapult) art
        if self._siege_template is not None:
            th, tw = self._siege_template.shape[:2]
            stw = max(16, int(round(tw * scale)))
            sth = max(16, int(round(th * scale)))
            if roi.shape[0] >= sth and roi.shape[1] >= stw:
                tmpl = cv2.resize(self._siege_template, (stw, sth), interpolation=cv2.INTER_AREA if scale <= 1.0 else cv2.INTER_LINEAR)
                res = cv2.matchTemplate(roi, tmpl, cv2.TM_CCOEFF_NORMED)
                _, mv, _, _ = cv2.minMaxLoc(res)
                if np.isfinite(mv) and float(mv) >= 0.45:
                    return True, slot_box

        # 2. Generic metallic square frame fallback (alternate Siege icons like Rams/Ballistae);
        #    gated on a detected CHECKPOINT gate so non-siege terrain/shadows never false-trigger 7+1 Siege.
        if not has_checkpoint_gate:
            return False, None
        sx0, sy0, sx1, sy1 = slot_box
        card = frame_bgr[sy0:sy1, sx0:sx1]
        ch, cw = card.shape[:2]
        if ch >= 24 and cw >= 24:
            gray = cv2.cvtColor(card, cv2.COLOR_BGR2GRAY)
            inner = gray[int(ch * 0.14):int(ch * 0.84), int(cw * 0.14):int(cw * 0.84)]
            top_edge = float(gray[:max(2, int(ch * 0.05)), int(cw * 0.12):int(cw * 0.88)].mean())
            top_in = float(gray[int(ch * 0.08):int(ch * 0.22), int(cw * 0.12):int(cw * 0.88)].mean())
            bot_dark = float(gray[int(ch * 0.88):int(ch * 0.96), int(cw * 0.12):int(cw * 0.88)].mean())
            left_edge = float(gray[int(ch * 0.12):int(ch * 0.84), :max(2, int(cw * 0.06))].mean())
            right_edge = float(gray[int(ch * 0.12):int(ch * 0.84), int(cw * 0.94):].mean())
            if (
                float(inner.mean()) >= 50.0
                and float(inner.std()) >= 22.0
                and (top_in - top_edge) >= 30.0
                and left_edge >= 30.0
                and right_edge >= 18.0
                and bot_dark <= 42.0
            ):
                return True, slot_box
        return False, None

    def _detect_checkpoint_gate(
        self,
        frame_bgr: np.ndarray,
        scale: float,
        player_centers: Sequence[tuple[float, float]],
        enemy_centers: Sequence[tuple[float, float]],
    ) -> tuple[int | None, tuple[int, int, int, int] | None]:
        """Locate PoE2's world 'CHECKPOINT' gate label and map it to the facing Backline lane (B1..B4).

        Even though battlefield terrain and gate art vary by biome, PoE2 consistently places the
        crisp dark-pill white 'CHECKPOINT' nameplate on the gate behind the enemy army. Projecting
        its center onto the 4 diagonal lane rays (B_c -> EB_c) identifies the exact Siege slot.
        """
        if frame_bgr is None or frame_bgr.size == 0 or len(player_centers) < NUM_SLOTS or len(enemy_centers) < NUM_SLOTS:
            return None, None
        h, w = frame_bgr.shape[:2]
        rx0 = max(0, int(round(w * 0.25)))
        ry0 = max(0, int(round(h * 0.02)))
        rx1 = min(w, int(round(w * 0.98)))
        ry1 = min(h, int(round(h * 0.78)))
        roi = frame_bgr[ry0:ry1, rx0:rx1]
        if roi.size == 0:
            return None, None

        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        sat = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)[:, :, 1]
        white_txt = ((gray >= 155) & (sat <= 55)).astype(np.uint8) * 255
        kx = max(5, int(round(12.0 * scale)))
        ky = max(2, int(round(3.0 * scale)))
        merged = cv2.dilate(white_txt, np.ones((ky, kx), np.uint8), iterations=1)
        n_lbl, _labels, stats, _centroids = cv2.connectedComponentsWithStats(merged)

        p_mid = np.mean(np.array(player_centers[:NUM_SLOTS], dtype=np.float64), axis=0)
        e_mid = np.mean(np.array(enemy_centers[:NUM_SLOTS], dtype=np.float64), axis=0)
        axis_pe = e_mid - p_mid

        min_bw, max_bw = int(round(65.0 * scale)), int(round(205.0 * scale))
        min_bh, max_bh = int(round(9.0 * scale)), int(round(32.0 * scale))
        pad_x = max(4, int(round(6.0 * scale)))
        pad_y = max(3, int(round(5.0 * scale)))

        cands: list[tuple[float, int, int, int, int, np.ndarray]] = []
        for i in range(1, n_lbl):
            bx, by, bw, bh, _area = stats[i]
            if not (min_bw <= bw <= max_bw and min_bh <= bh <= max_bh):
                continue
            if (bw / max(1.0, float(bh))) < 2.5:
                continue
            x0 = max(0, int(bx) - pad_x)
            y0 = max(0, int(by) - pad_y)
            x1 = min(roi.shape[1], int(bx + bw) + pad_x)
            y1 = min(roi.shape[0], int(by + bh) + pad_y)
            # Reject labels on the player side of the battlefield (e.g. 'PRISON HIDEOUT')
            cx_abs = rx0 + (x0 + x1) * 0.5
            cy_abs = ry0 + (y0 + y1) * 0.5
            if float(np.dot(np.array([cx_abs, cy_abs]) - p_mid, axis_pe)) <= 0.0:
                continue
            crop = roi[y0:y1, x0:x1]
            cg = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            dark_frac = float((cg < 60).mean())
            if dark_frac < 0.42:
                continue
            cands.append((dark_frac, rx0 + x0, ry0 + y0, rx0 + x1, ry0 + y1, crop))

        if not cands:
            return None, None
        # Deprioritize right-edge Quest Tracker lines (right-aligned near x >= 0.965*w) so CHECKPOINT hits first.
        right_edge_x = int(round(w * 0.965))
        cands.sort(key=lambda item: (item[3] >= right_edge_x, -item[0]))

        cp_box: tuple[int, int, int, int] | None = None
        for _df, x0, y0, x1, y1, crop in cands[:16]:
            txt = self._ocr.read_text(crop).strip()
            alpha = "".join(ch for ch in txt.lower() if ch.isalpha())
            if _is_checkpoint_text(alpha):
                cp_box = (int(x0), int(y0), int(x1), int(y1))
                break

        if cp_box is None:
            return None, None

        cx = (cp_box[0] + cp_box[2]) * 0.5
        cy = (cp_box[1] + cp_box[3]) * 0.5
        pt = np.array([cx, cy], dtype=np.float64)

        best_col = -1
        best_perp = 1e18
        for col in range(NUM_COLS):
            p0 = np.array(player_centers[NUM_COLS + col], dtype=np.float64)
            p1 = np.array(enemy_centers[NUM_COLS + col], dtype=np.float64)
            dvec = p1 - p0
            dnorm = float(np.linalg.norm(dvec))
            if dnorm < 1.0:
                continue
            uvec = dvec / dnorm
            rel = pt - p0
            proj = float(np.dot(rel, uvec))
            if proj <= 0.0:
                continue
            perp = float(np.linalg.norm(rel - proj * uvec))
            if perp < best_perp:
                best_perp = perp
                best_col = col

        if best_col < 0:
            return None, cp_box
        return NUM_COLS + best_col, cp_box

    def _find_atlas_grid_anywhere(self, frame_bgr: np.ndarray, scale: float) -> tuple[float, float, bool] | None:
        """Locate an Endgame Atlas (75x65) OR Campaign MISSIONS (94x82) enemy popup anywhere on screen.

        Returns `(ox, oy, is_campaign)` of Row II Col 0, or `None` if no enemy popup is visible.
        """
        h, w = frame_bgr.shape[:2]
        # 1. Fast path (~10ms): check canonical center position first (Endgame Atlas)
        canon_ox = w * 0.5 + (ATLAS_COLS_REF_X[0][0] - REFERENCE_W * 0.5) * scale
        canon_oy = ATLAS_ROW_BACK_REF_Y[0] * scale
        boxes0 = atlas_enemy_boxes_from_origin(canon_ox, canon_oy, w, h)
        hits = 0
        for idx in (0, 1, 4, 5):
            fname, score = self._match_card_cell(frame_bgr, boxes0[idx])
            if fname and score >= 0.58:
                hits += 1
        if hits >= 2:
            return (canon_ox, canon_oy, False)

        # 2. Full-screen 0.5x template search: finds popups opened or hovered near ANY Atlas OR Campaign node!
        # Extend down to 92.5% so hovered popups overlapping the bottom compact Your Army bar still capture Row I,
        # while capping top row origin `oy <= 0.78*h` so the bottom Your Army bar itself never matches.
        search_h = int(round(h * 0.925))
        max_oy = h * 0.78
        search_w = w
        if self.is_inventory_panel_open(frame_bgr):
            search_w = max(int(round(w * 0.45)), int(round(w - INVENTORY_PANEL_REF_W * scale)))
        zone = frame_bgr[:search_h, :search_w]
        if zone.shape[0] < 80 or zone.shape[1] < 160:
            return None

        ds = 0.375
        zone_s = cv2.resize(zone, None, fx=ds, fy=ds, interpolation=cv2.INTER_AREA)

        # Test both Endgame Atlas (75x65, step 81x70) and Campaign MISSIONS (94x82, step 101x88) popup scales!
        geom_presets = (
            (False, ATLAS_CARD_REF_W, ATLAS_CARD_REF_H, ATLAS_COL_REF_STEP, ATLAS_ROW_REF_STEP,
             ATLAS_ENEMY_POWER_REF[0] - ATLAS_COLS_REF_X[0][0],
             ATLAS_ENEMY_POWER_REF[2] - ATLAS_COLS_REF_X[0][0],
             ATLAS_ENEMY_POWER_REF[1] - ATLAS_ROW_BACK_REF_Y[0],
             ATLAS_ENEMY_POWER_REF[3] - ATLAS_ROW_BACK_REF_Y[0]),
            (True, 94.0, 82.0, 101.0, 88.0, 235.0, 360.0, -48.0, -12.0),
        )

        best_overall: tuple[int, int, float, float, float, bool] | None = None
        for is_camp, cw_ref, ch_ref, cs_ref, rs_ref, ep0, ep1, epy0, epy1 in geom_presets:
            cell_w = max(20, int(round(cw_ref * scale)))
            cell_h = max(20, int(round(ch_ref * scale)))
            crop_h = max(16, int(round(cell_h * 0.72)))
            tx_off = max(2, int(round(cell_w * 0.16)))
            ty_off = max(2, int(round(crop_h * 0.10)))
            cache_key = (cell_w, crop_h, ds)
            search_tmpls = self._atlas_search_tmpl_cache.get(cache_key)
            if search_tmpls is None:
                templates, _ = self._get_medium_templates(cell_w, crop_h)
                search_tmpls = []
                for _fname, tmpl in templates:
                    tw_s = max(8, int(round(tmpl.shape[1] * ds)))
                    th_s = max(8, int(round(tmpl.shape[0] * ds)))
                    search_tmpls.append((_fname, cv2.resize(tmpl, (tw_s, th_s), interpolation=cv2.INTER_AREA)))
                self._atlas_search_tmpl_cache[cache_key] = search_tmpls

            col_step = cs_ref * scale
            row_step = rs_ref * scale
            nms_rad = max(8, int(round(28.0 * scale * ds)))
            min_dist_sq = (42.0 * scale) ** 2

            peaks: list[tuple[float, float, float]] = []
            for _fname, t_s in search_tmpls:
                if zone_s.shape[0] < t_s.shape[0] or zone_s.shape[1] < t_s.shape[1]:
                    continue
                res = cv2.matchTemplate(zone_s, t_s, cv2.TM_CCOEFF_NORMED)
                for _ in range(5):
                    _, mv, _, ml = cv2.minMaxLoc(res)
                    if mv < 0.70 or not np.isfinite(mv):
                        break
                    card_x0 = ml[0] / ds - tx_off
                    card_y0 = ml[1] / ds - ty_off
                    peaks.append((float(mv), card_x0, card_y0))
                    sy0 = max(0, ml[1] - nms_rad)
                    sy1 = min(res.shape[0], ml[1] + nms_rad + 1)
                    sx0 = max(0, ml[0] - nms_rad)
                    sx1 = min(res.shape[1], ml[0] + nms_rad + 1)
                    res[sy0:sy1, sx0:sx1] = -1.0

            if len(peaks) < 2:
                continue

            peaks.sort(key=lambda p: p[0], reverse=True)
            unique_cards: list[tuple[float, float, float]] = []
            for sc, px, py in peaks:
                if any((px - ux) ** 2 + (py - uy) ** 2 < min_dist_sq for _, ux, uy in unique_cards):
                    continue
                unique_cards.append((sc, px, py))
                if len(unique_cards) >= 24:
                    break

            best_fit: tuple[int, int, float, float, float, tuple[int, ...]] | None = None
            tol = 12.0 * scale
            ep_dx0, ep_dx1 = ep0 * scale, ep1 * scale
            ep_dy0, ep_dy1 = epy0 * scale, epy1 * scale

            def _has_header_ink(ox_f: float, oy_f: float) -> int:
                x0 = max(0, min(w - 1, int(round(ox_f + ep_dx0))))
                x1 = max(x0 + 1, min(w, int(round(ox_f + ep_dx1))))
                y0 = max(0, min(h - 1, int(round(oy_f + ep_dy0))))
                y1 = max(y0 + 1, min(h, int(round(oy_f + ep_dy1))))
                patch = frame_bgr[y0:y1, x0:x1]
                if patch.size == 0:
                    return 0
                bright = int((patch.min(axis=2) >= 135).sum())
                return 1 if 18 <= bright <= int(patch.shape[0] * patch.shape[1] * 0.45) else 0

            for _sc, ax, ay in unique_cards:
                for a_row in (0, 1):
                    for a_col in range(NUM_COLS):
                        ox = ax - a_col * col_step
                        oy = ay - a_row * row_step
                        if ox < -10 or oy < -10 or oy > max_oy or ox + 3 * col_step + cell_w > w + 10 or oy + row_step + cell_h > search_h + 10:
                            continue
                        inliers: list[tuple[int, int, float, float, float]] = []
                        used_cells: set[tuple[int, int]] = set()
                        for sc, px, py in unique_cards:
                            ci = int(round((px - ox) / col_step))
                            ri = int(round((py - oy) / row_step))
                            if 0 <= ci < NUM_COLS and ri in (0, 1) and (ci, ri) not in used_cells:
                                ex = ox + ci * col_step
                                ey = oy + ri * row_step
                                if abs(px - ex) <= tol and abs(py - ey) <= tol:
                                    used_cells.add((ci, ri))
                                    inliers.append((ci, ri, px, py, sc))
                        if len(inliers) >= 2:
                            ref_ox = float(np.mean([px - ci * col_step for ci, _ri, px, _py, _sc in inliers]))
                            ref_oy = float(np.mean([py - ri * row_step for _ci, ri, _px, py, _sc in inliers]))
                            sc_sum = sum(s for *_, s in inliers)
                            matched_slots = tuple(sorted((ci if ri == 1 else NUM_COLS + ci) for ci, ri, *_ in inliers))
                            hdr_ok = _has_header_ink(ref_ox, ref_oy)
                            cand = (len(inliers), hdr_ok, sc_sum, ref_ox, ref_oy, matched_slots)
                            if best_fit is None or cand[:3] > best_fit[:3]:
                                best_fit = cand

            if best_fit is None:
                continue

            _, hdr_ok, _, raw_ox, raw_oy, matched_slots = best_fit
            check_slots = matched_slots[:4] if len(matched_slots) >= 2 else tuple(range(NUM_SLOTS))
            best_fine = (raw_ox, raw_oy)
            best_fine_sc = -1.0
            best_fine_good = 0
            for dy in (-2, 0, 2):
                for dx in (-2, 0, 2):
                    cand_boxes = atlas_enemy_boxes_from_origin(
                        raw_ox + dx, raw_oy + dy, w, h,
                        card_w_ref=cw_ref, card_h_ref=ch_ref, col_step_ref=cs_ref, row_step_ref=rs_ref,
                    )
                    tot_sc = 0.0
                    good = 0
                    for idx in check_slots:
                        fn, sc = self._match_card_cell(frame_bgr, cand_boxes[idx])
                        if fn and sc >= 0.58:
                            tot_sc += sc
                            good += 1
                    if good >= 2 and tot_sc > best_fine_sc:
                        best_fine_sc = tot_sc
                        best_fine_good = good
                        best_fine = (raw_ox + dx, raw_oy + dy)
            if best_fine_good >= 2 and (best_fine_sc / best_fine_good) >= 0.70:
                mean_sc = best_fine_sc / best_fine_good
                overall_cand = (len(matched_slots), hdr_ok, mean_sc, best_fine[0], best_fine[1], is_camp)
                if best_overall is None or overall_cand[:3] > best_overall[:3]:
                    best_overall = overall_cand

        if best_overall is None:
            return None
        return (best_overall[3], best_overall[4], best_overall[5])

    def _detect_atlas_siege_requirement(
        self, frame_bgr: np.ndarray, ox: float, oy: float, scale: float, *, is_campaign: bool = False
    ) -> bool:
        """Detect whether the Atlas/Campaign Map Node popup lists 'Required: Siege Weapon' (red X or green check)."""
        h, w = frame_bgr.shape[:2]
        # Campaign MISSIONS renders 'Required:' at oy+180..215 and 'Siege Weapon' at oy+242..282 (Endgame: oy+186..222).
        y_bands = [(240.0, 286.0), (210.0, 250.0)] if is_campaign else [(186.0, 224.0)]
        x0_ref = 110.0 if is_campaign else 138.0
        x1_ref = 350.0 if is_campaign else 265.0
        for yb0, yb1 in y_bands:
            tx0 = max(0, min(w - 1, int(round(ox + x0_ref * scale))))
            tx1 = max(tx0 + 1, min(w, int(round(ox + x1_ref * scale))))
            ty0 = max(0, min(h - 1, int(round(oy + yb0 * scale))))
            ty1 = max(ty0 + 1, min(h, int(round(oy + yb1 * scale))))
            if tx1 - tx0 >= 16 and ty1 - ty0 >= 10:
                txt = self._ocr.read_text(frame_bgr[ty0:ty1, tx0:tx1]).lower()
                if any(k in txt for k in ("siege", "weapon", "catapult", "trebuchet")):
                    return True

        if self._siege_template is not None:
            ix0 = max(0, min(w - 1, int(round(ox + (85.0 if is_campaign else 100.0) * scale))))
            ix1 = max(ix0 + 1, min(w, int(round(ox + (195.0 if is_campaign else 146.0) * scale))))
            iy0 = max(0, min(h - 1, int(round(oy + (210.0 if is_campaign else 180.0) * scale))))
            iy1 = max(iy0 + 1, min(h, int(round(oy + (288.0 if is_campaign else 224.0) * scale))))
            roi = frame_bgr[iy0:iy1, ix0:ix1]
            sz = max(14, int(round((30.0 if is_campaign else 26.0) * scale)))
            if roi.shape[0] >= sz and roi.shape[1] >= sz:
                s_small = cv2.resize(self._siege_template, (sz, sz), interpolation=cv2.INTER_AREA)
                res = cv2.matchTemplate(roi, s_small, cv2.TM_CCOEFF_NORMED)
                _, mv, _, _ = cv2.minMaxLoc(res)
                if np.isfinite(mv) and float(mv) >= 0.52:
                    return True
        return False

    def _read_atlas_mission_name(
        self, frame_bgr: np.ndarray, ox: float, oy: float, scale: float, *, is_campaign: bool = False,
    ) -> str:
        """Read the ornate title banner (e.g. 'Besieged Village', 'Vulnerable Colony') on Atlas/Mission popups."""
        h, w = frame_bgr.shape[:2]
        # Endgame Atlas banner shifts ~25px upward when a Waystone inserts 'MONSTER LEVEL: XX' above the quest line.
        y_top_off = 262.0 if not is_campaign else 225.0
        y_bot_off = 165.0 if not is_campaign else 86.0
        x_lo_off = 16.0 if not is_campaign else 4.0
        x_hi_off = 306.0 if not is_campaign else 396.0
        x0 = max(0, min(w - 1, int(round(ox + x_lo_off * scale))))
        x1 = max(x0 + 1, min(w, int(round(ox + x_hi_off * scale))))
        y0 = max(0, min(h - 1, int(round(oy - y_top_off * scale))))
        y1 = max(y0 + 1, min(h, int(round(oy - y_bot_off * scale))))
        roi = frame_bgr[y0:y1, x0:x1]
        if roi.shape[0] < 14 or roi.shape[1] < 40:
            return ""
        b = roi[:, :, 0].astype(np.int16)
        g = roi[:, :, 1].astype(np.int16)
        r = roi[:, :, 2].astype(np.int16)
        title_mask = (r >= 135) & (g >= 120) & (b >= 85) & ~((r - b > 88) & (g < 155))
        row_counts = title_mask.sum(axis=1)
        min_px = max(6, int(round(14 * scale)))
        active_rows = np.where(row_counts >= min_px)[0]
        if active_rows.size < max(4, int(round(6 * scale))):
            return ""

        # Split active rows into ALL separate horizontal text bands so thin ornate borders above the title are skipped.
        bands: list[tuple[int, int]] = []
        max_gap = max(2, int(round(4 * scale)))
        b_start = int(active_rows[0])
        b_end = b_start
        for r_idx in active_rows[1:]:
            ri = int(r_idx)
            if ri - b_end <= max_gap:
                b_end = ri
            else:
                bands.append((b_start, b_end))
                b_start = b_end = ri
        bands.append((b_start, b_end))

        _BAD_PREFIXES = (
            "BIOME", "BOME", "ENEMY", "MAP FAILED", "MAP COMPLETED", "REQUIRED",
            "SUPPLIES", "MONSTER", "RESERVE", "YOUR ARMY", "RIVER KEEP", "THE SOVEREIGN",
        )
        pad_y = max(3, int(round(5 * scale)))
        pad_x = max(6, int(round(10 * scale)))
        min_bh = max(7, int(round(10 * scale)))
        max_bh = int(round(48 * scale))

        for band_start, band_end in bands:
            band_h = band_end - band_start + 1
            if band_h < min_bh or band_h > max_bh:
                continue
            by0 = max(0, band_start - pad_y)
            by1 = min(roi.shape[0], band_end + pad_y + 1)
            cols = np.where(title_mask[band_start:band_end + 1].sum(axis=0) > 0)[0]
            if cols.size < max(12, int(round(20 * scale))):
                continue
            bx0 = max(0, int(cols[0]) - pad_x)
            bx1 = min(roi.shape[1], int(cols[-1]) + pad_x + 1)
            raw = self._ocr.read_text(roi[by0:by1, bx0:bx1])
            cleaned = re.sub(r"[^A-Za-z0-9' -]+", " ", raw or "").strip()
            cleaned = re.sub(r"\s+", " ", cleaned)
            # Trim stray 1-2 char scroll-endcap glyphs (digits/mixed) at the far left or right of the banner
            words = cleaned.split(" ")
            while len(words) >= 2 and (any(ch.isdigit() for ch in words[0]) or len(words[0]) <= 1):
                words.pop(0)
            while len(words) >= 2 and (any(ch.isdigit() for ch in words[-1]) or len(words[-1]) <= 1):
                words.pop()
            cleaned = " ".join(words).strip()
            upper = cleaned.upper()
            alpha_n = sum(1 for ch in cleaned if ch.isalpha())
            if alpha_n < 4 or any(upper.startswith(bad) for bad in _BAD_PREFIXES):
                continue
            return " ".join(w[0].upper() + w[1:].lower() if w else "" for w in cleaned.split(" "))
        return ""

    def _scan_atlas_map_screen(self, frame_bgr: np.ndarray, scale: float) -> ScanResult | None:
        """Detect and scan an Endgame Atlas OR Campaign MISSIONS enemy preview popup anywhere on screen."""
        found = self._find_atlas_grid_anywhere(frame_bgr, scale)
        if found is None:
            return None

        h, w = frame_bgr.shape[:2]
        ox, oy, is_campaign = found
        if is_campaign:
            atlas_boxes = atlas_enemy_boxes_from_origin(
                ox, oy, w, h, card_w_ref=94.0, card_h_ref=82.0, col_step_ref=101.0, row_step_ref=88.0
            )
        else:
            atlas_boxes = atlas_enemy_boxes_from_origin(ox, oy, w, h)
        enemy_slots: dict[int, DetectedSlot] = {}
        warnings: list[str] = []

        for slot_idx, box in enumerate(atlas_boxes):
            fname, score = self._match_card_cell(frame_bgr, box)
            if fname and score >= 0.56:
                cands = self.catalog.by_medium_portrait.get(fname, ())
                if cands:
                    count = self._read_card_count(frame_bgr, box, scale)
                    if (count is not None and count > 0) or score >= 0.68:
                        tier = self._detect_card_tier(frame_bgr, box, scale)
                        enemy_slots[slot_idx] = DetectedSlot(
                            slot=slot_idx,
                            troop=cands[0],
                            count=int(count) if (count is not None and count > 0) else 0,
                            confidence=score,
                            center=((box[0] + box[2]) * 0.5, (box[1] + box[3]) * 0.5),
                            ambiguous_candidates=cands,
                            tier=tier,
                            box=box,
                        )

        if len(enemy_slots) < 2:
            return None
        # Near the bottom edge (oy >= 0.68*h), require at least 1 card in Row II (slots 4..7) so the
        # Battlefield bottom-left roster or Campaign bottom Your Army bar (whose Row I sits near y=0.84*h)
        # can never match as an enemy popup's Row I alone (even with its own power badge above Row I!).
        if oy >= h * 0.68 and not any(s >= NUM_COLS for s in enemy_slots):
            return None

        # Read ENEMY POWER relative to discovered (ox, oy)
        if is_campaign:
            ep_x0 = max(0, min(w - 1, int(round(ox + 252.0 * scale))))
            ep_x1 = max(ep_x0 + 1, min(w, int(round(ox + 365.0 * scale))))
            ep_y0 = max(0, min(h - 1, int(round(oy - 48.0 * scale))))
            ep_y1 = max(ep_y0 + 1, min(h, int(round(oy - 12.0 * scale))))
        else:
            ep_x0 = max(0, min(w - 1, int(round(ox + (ATLAS_ENEMY_POWER_REF[0] - ATLAS_COLS_REF_X[0][0]) * scale))))
            ep_x1 = max(ep_x0 + 1, min(w, int(round(ox + (ATLAS_ENEMY_POWER_REF[2] - ATLAS_COLS_REF_X[0][0]) * scale))))
            ep_y0 = max(0, min(h - 1, int(round(oy + (ATLAS_ENEMY_POWER_REF[1] - ATLAS_ROW_BACK_REF_Y[0]) * scale))))
            ep_y1 = max(ep_y0 + 1, min(h, int(round(oy + (ATLAS_ENEMY_POWER_REF[3] - ATLAS_ROW_BACK_REF_Y[0]) * scale))))
        enemy_total = self._ocr.read_int(frame_bgr[ep_y0:ep_y1, ep_x0:ep_x1], has_plaque_box=False, scale=scale)
        # Reject false positives with neither an Enemy Power header nor any Row II cards
        if enemy_total is None and not any(s >= NUM_COLS for s in enemy_slots):
            return None

        # Detect Required: Siege Weapon
        requires_siege = self._detect_atlas_siege_requirement(frame_bgr, ox, oy, scale, is_campaign=is_campaign)

        # Read Required Power relative to (ox, oy)
        req_power: int | None = None
        if is_campaign:
            # With Siege Weapon row above Supplies+Power: Power sits at oy+265..312; without Siege: oy+212..252.
            req_bands = ((265.0, 312.0), (212.0, 252.0)) if requires_siege else ((212.0, 252.0), (265.0, 312.0))
            for y0_off, y1_off in req_bands:
                rx0 = max(0, min(w - 1, int(round(ox + 225.0 * scale))))
                rx1 = max(rx0 + 1, min(w, int(round(ox + 368.0 * scale))))
                ry0 = max(0, min(h - 1, int(round(oy + y0_off * scale))))
                ry1 = max(ry0 + 1, min(h, int(round(oy + y1_off * scale))))
                val = self._ocr.read_int(frame_bgr[ry0:ry1, rx0:rx1], has_plaque_box=False, scale=scale)
                if val is not None and val >= 50:
                    req_power = val
                    break
        else:
            req_dx0 = (ATLAS_REQUIRED_POWER_REF[0] - ATLAS_COLS_REF_X[0][0]) * scale
            req_dx1 = (ATLAS_REQUIRED_POWER_REF[2] - ATLAS_COLS_REF_X[0][0]) * scale
            req_dy0 = (ATLAS_REQUIRED_POWER_REF[1] - ATLAS_ROW_BACK_REF_Y[0]) * scale
            req_dy1 = (ATLAS_REQUIRED_POWER_REF[3] - ATLAS_ROW_BACK_REF_Y[0]) * scale
            offsets = (0.0, -38.0, 32.0) if requires_siege else (-38.0, 0.0, 32.0)
            for req_dy in offsets:
                ry0 = max(0, min(h - 1, int(round(oy + req_dy0 + req_dy * scale))))
                ry1 = max(ry0 + 1, min(h, int(round(oy + req_dy1 + req_dy * scale))))
                # When a Waystone is socketed, PoE2 splits 'Required:' into two pills: [Supplies] (left) + [Power] (right),
                # leaving a clear dark vertical gap between x=ox+172 and x=ox+196. Detect dual-pill vs single centered pill!
                gx0 = max(0, min(w - 1, int(round(ox + 172.0 * scale))))
                gx1 = max(gx0 + 1, min(w, int(round(ox + 196.0 * scale))))
                gap_patch = frame_bgr[ry0:ry1, gx0:gx1]
                gap_ink = int((gap_patch.min(axis=2) >= 132).sum()) if gap_patch.size else 0
                if gap_ink <= max(2, int(round(3 * scale))):
                    # Dual-pill layout (Waystone socketed): read the right pill as Required Power!
                    rx0 = max(0, min(w - 1, int(round(ox + 188.0 * scale))))
                    rx1 = max(rx0 + 1, min(w, int(round(ox + 336.0 * scale))))
                    val = self._ocr.read_int(frame_bgr[ry0:ry1, rx0:rx1], has_plaque_box=False, scale=scale)
                    if val is not None and val >= 50:
                        req_power = val
                        break
                # Single centered pill layout (no Waystone) or fallback
                rx0 = max(0, min(w - 1, int(round(ox + req_dx0))))
                rx1 = max(rx0 + 1, min(w, int(round(ox + req_dx1))))
                val = self._ocr.read_int(frame_bgr[ry0:ry1, rx0:rx1], has_plaque_box=False, scale=scale)
                if val is not None and val >= 50:
                    req_power = val
                    break
                # Right-pill fallback in case bright border dots sat inside the center gap
                rx0 = max(0, min(w - 1, int(round(ox + 188.0 * scale))))
                rx1 = max(rx0 + 1, min(w, int(round(ox + 336.0 * scale))))
                val = self._ocr.read_int(frame_bgr[ry0:ry1, rx0:rx1], has_plaque_box=False, scale=scale)
                if val is not None and val >= 50:
                    req_power = val
                    break

        self._disambiguate_side(enemy_slots, enemy_total)
        self._repair_single_slot_count_from_total(enemy_slots, enemy_total)
        self._reconcile_enemy_counts_with_total(enemy_slots, enemy_total, required_power=req_power)
        enemy_slots = {k: v for k, v in enemy_slots.items() if v.count > 0}
        if len(enemy_slots) < 2:
            return None

        if enemy_slots and enemy_total:
            base_e, tier_e = self._slot_power_totals(enemy_slots)
            # Reject obvious non-Atlas false positives (e.g. a stray Reserve card count like 31 read as Enemy Power vs 2,185 summed)
            if base_e >= 200 and enemy_total < int(base_e * 0.25):
                return None
            if enemy_total not in (base_e, tier_e):
                warnings.append(
                    f"Map enemy power check: summed {base_e:,} vs displayed {enemy_total:,}. Verify counts if needed."
                )

        mission_name = self._read_atlas_mission_name(frame_bgr, ox, oy, scale, is_campaign=is_campaign)
        dy_ref = (oy / scale) - ATLAS_ROW_BACK_REF_Y[0]
        return ScanResult(
            frame_size=(w, h),
            battlefield_detected=False,
            screen_type="atlas_map",
            enemy_slots=enemy_slots,
            atlas_boxes=atlas_boxes,
            atlas_origin=(ox, oy),
            atlas_dy_ref=dy_ref,
            enemy_total_power=enemy_total,
            required_power=req_power,
            has_siege_weapon=requires_siege,
            requires_siege=requires_siege,
            mission_name=mission_name,
            warnings=warnings,
        )

    def _scan_battlefield_screen(self, frame_bgr: np.ndarray, scale: float) -> ScanResult:
        """Scan a live PoE2 Battlefield war screen (supports all biomes & camera zoom levels)."""
        h, w = frame_bgr.shape[:2]
        player_centers = [ref_center_to_screen(rx, ry, w, h) for rx, ry in PLAYER_SLOT_REF_CENTERS]
        enemy_centers = [ref_center_to_screen(rx, ry, w, h) for rx, ry in ENEMY_SLOT_REF_CENTERS]
        roster_boxes = [
            ref_roster_box_to_screen(x0, y0, x1, y1, w, h)
            for (y0, y1) in ROSTER_ROWS_REF_Y
            for (x0, x1) in ROSTER_COLS_REF_X
        ]
        roster_centers = tuple(((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5) for b in roster_boxes)

        enemy_slots: dict[int, DetectedSlot] = {}
        player_slots: dict[int, DetectedSlot] = {}
        roster_slots: dict[int, DetectedSlot] = {}
        warnings: list[str] = []

        # 1. Scan bottom-left 2x4 roster tray first (invariant screen position across ALL biomes!)
        for idx, box in enumerate(roster_boxes):
            fname, score = self._match_card_cell(frame_bgr, box)
            if fname and score >= 0.54:
                cands = self.catalog.by_medium_portrait.get(fname, ())
                if cands:
                    count = self._read_card_count(frame_bgr, box, scale)
                    if count is not None and count > 0:
                        tier = self._detect_card_tier(frame_bgr, box, scale)
                        roster_slots[idx] = DetectedSlot(
                            slot=idx,
                            troop=cands[0],
                            count=count,
                            confidence=score,
                            center=roster_centers[idx],
                            ambiguous_candidates=cands,
                            tier=tier,
                            box=box,
                        )

        # 2. Scan enemy battlefield circular badges at canonical Jungle Ruins coordinates
        for idx, (cx, cy) in enumerate(enemy_centers):
            fname, score, det_center = self._match_badge_at(frame_bgr, cx, cy, scale)
            if fname and score >= 0.72:
                cands = self.catalog.by_small_portrait.get(fname, ())
                if cands:
                    count = self._read_badge_count(frame_bgr, det_center[0], det_center[1], scale)
                    if count is not None and count > 0:
                        enemy_centers[idx] = det_center
                        enemy_slots[idx] = DetectedSlot(
                            slot=idx,
                            troop=cands[0],
                            count=count,
                            confidence=score,
                            center=det_center,
                            ambiguous_candidates=cands,
                        )

        # 3. Multi-biome adaptive lattice fallback (handles Desert Canyon & shifted/zoomed Atlas arenas!)
        # Also trigger when canonical positions miss part of the displayed enemy army power.
        e_total_hint: int | None = None
        if len(roster_slots) >= 2 and 3 <= len(enemy_slots) < 7 and self._has_battlefield_power_bar(frame_bgr):
            e_box_hint = ref_bottom_center_box_to_screen(*CENTER_ENEMY_POWER_REF, w, h)
            e_total_hint = self._ocr.read_int(
                frame_bgr[e_box_hint[1]:e_box_hint[3], e_box_hint[0]:e_box_hint[2]], has_plaque_box=False, scale=scale
            )
        canon_enemy_pwr = sum(d.troop.power * d.count for d in enemy_slots.values())
        need_biome_fit = len(roster_slots) >= 2 and (
            len(enemy_slots) < 3
            or (
                e_total_hint is not None
                and e_total_hint > 0
                and len(enemy_slots) < 7
                and canon_enemy_pwr < int(e_total_hint * 0.80)
            )
        )
        if need_biome_fit:
            fitted = self._detect_biome_enemy_lattice(frame_bgr, scale)
            if fitted is not None:
                fit_enemy_c, fit_player_c = fitted
                fit_enemies: dict[int, DetectedSlot] = {}
                for idx, (cx, cy) in enumerate(fit_enemy_c):
                    fname, score, det_center = self._match_badge_at(frame_bgr, cx, cy, scale, search_pad_ref=22.0)
                    if fname and score >= 0.72:
                        cands = self.catalog.by_small_portrait.get(fname, ())
                        if cands:
                            count = self._read_badge_count(frame_bgr, det_center[0], det_center[1], scale)
                            if count is not None and count > 0:
                                fit_enemy_c[idx] = det_center
                                fit_enemies[idx] = DetectedSlot(
                                    slot=idx,
                                    troop=cands[0],
                                    count=count,
                                    confidence=score,
                                    center=det_center,
                                    ambiguous_candidates=cands,
                                )
                fit_enemy_pwr = sum(d.troop.power * d.count for d in fit_enemies.values())
                better_pwr = (
                    e_total_hint is not None
                    and e_total_hint > 0
                    and len(fit_enemies) >= len(enemy_slots)
                    and abs(fit_enemy_pwr - e_total_hint) < abs(canon_enemy_pwr - e_total_hint)
                )
                if len(fit_enemies) > len(enemy_slots) or better_pwr:
                    enemy_slots = fit_enemies
                    enemy_centers = fit_enemy_c
                    player_centers = fit_player_c

        # 4. Scan player battlefield circular badges (may be empty before deployment!)
        for idx, (cx, cy) in enumerate(player_centers):
            fname, score, det_center = self._match_badge_at(frame_bgr, cx, cy, scale)
            if fname and score >= 0.72:
                cands = self.catalog.by_small_portrait.get(fname, ())
                if cands:
                    count = self._read_badge_count(frame_bgr, det_center[0], det_center[1], scale)
                    if count is not None and count > 0:
                        player_centers[idx] = det_center
                        player_slots[idx] = DetectedSlot(
                            slot=idx,
                            troop=cands[0],
                            count=count,
                            confidence=score,
                            center=det_center,
                            ambiguous_candidates=cands,
                        )

        # 5. Read total power readouts (only when at least one battlefield/roster slot matched)
        roster_total: int | None = None
        player_deployed: int | None = None
        enemy_total: int | None = None
        if enemy_slots or roster_slots or player_slots:
            r_box = ref_roster_box_to_screen(*ROSTER_TOTAL_POWER_REF, w, h)
            p_box = ref_bottom_center_box_to_screen(*CENTER_PLAYER_POWER_REF, w, h)
            e_box = ref_bottom_center_box_to_screen(*CENTER_ENEMY_POWER_REF, w, h)

            roster_total = self._ocr.read_int(
                frame_bgr[r_box[1]:r_box[3], r_box[0]:r_box[2]], has_plaque_box=False, scale=scale
            )
            player_deployed = self._ocr.read_int(
                frame_bgr[p_box[1]:p_box[3], p_box[0]:p_box[2]], has_plaque_box=False, scale=scale
            )
            enemy_total = e_total_hint if e_total_hint is not None else self._ocr.read_int(
                frame_bgr[e_box[1]:e_box[3], e_box[0]:e_box[2]], has_plaque_box=False, scale=scale
            )

        # 6. Disambiguate Twilight Order vs Sanguar shared portraits & recover hidden EB0 (only when battlefield enemies exist)
        self._disambiguate_side(roster_slots, roster_total)
        self._repair_single_slot_count_from_total(roster_slots, roster_total)
        self._disambiguate_side(player_slots, player_deployed)
        self._disambiguate_side(enemy_slots, enemy_total)
        if enemy_slots:
            self._recover_hidden_eb0(frame_bgr, enemy_slots, enemy_centers, enemy_total, scale, warnings)
            self._repair_single_slot_count_from_total(enemy_slots, enemy_total)
            self._reconcile_enemy_counts_with_total(enemy_slots, enemy_total)

        # 7. Minor offset polish if canonical positions shifted slightly
        if enemy_slots and len(enemy_slots) >= 2:
            dxs = [
                enemy_slots[i].center[0] - ref_center_to_screen(*ENEMY_SLOT_REF_CENTERS[i], w, h)[0]
                for i in enemy_slots if not enemy_slots[i].inferred
            ]
            dys = [
                enemy_slots[i].center[1] - ref_center_to_screen(*ENEMY_SLOT_REF_CENTERS[i], w, h)[1]
                for i in enemy_slots if not enemy_slots[i].inferred
            ]
            # Only apply simple translation polish when canonical grid (not biome-fitted) was used
            if dxs and dys and float(np.std(dxs)) < 8.0 * scale and float(np.std(dys)) < 8.0 * scale:
                med_dx = float(np.median(dxs))
                med_dy = float(np.median(dys))
                if 1.5 < abs(med_dx) < 25.0 * scale or 1.5 < abs(med_dy) < 25.0 * scale:
                    for i in range(NUM_SLOTS):
                        if i not in player_slots:
                            rx, ry = ref_center_to_screen(*PLAYER_SLOT_REF_CENTERS[i], w, h)
                            player_centers[i] = (rx + med_dx, ry + med_dy)
                        if i not in enemy_slots:
                            rx, ry = ref_center_to_screen(*ENEMY_SLOT_REF_CENTERS[i], w, h)
                            enemy_centers[i] = (rx + med_dx, ry + med_dy)

        battlefield_detected = bool(enemy_slots) and (bool(roster_slots) or bool(player_slots))
        gate_slot, checkpoint_box = (
            self._detect_checkpoint_gate(frame_bgr, scale, player_centers, enemy_centers)
            if battlefield_detected
            else (None, None)
        )
        has_siege, siege_box = (
            self._detect_battlefield_siege(frame_bgr, scale, has_checkpoint_gate=(checkpoint_box is not None))
            if battlefield_detected
            else (False, None)
        )

        if roster_slots and roster_total:
            base_p, tier_p = self._slot_power_totals(roster_slots)
            if roster_total not in (base_p, tier_p):
                warnings.append(f"Roster power check: summed {base_p:,} vs displayed {roster_total:,}. Verify counts if needed.")
        if enemy_slots and enemy_total:
            base_e, tier_e = self._slot_power_totals(enemy_slots)
            if enemy_total not in (base_e, tier_e):
                warnings.append(f"Enemy power check: summed {base_e:,} vs displayed {enemy_total:,}. Verify counts if needed.")

        return ScanResult(
            frame_size=(w, h),
            battlefield_detected=battlefield_detected,
            screen_type=("battlefield" if battlefield_detected else "none"),
            enemy_slots=enemy_slots,
            player_slots=player_slots,
            roster_slots=roster_slots,
            player_centers=tuple(player_centers),
            enemy_centers=tuple(enemy_centers),
            roster_centers=roster_centers,
            roster_total_power=roster_total,
            enemy_total_power=enemy_total,
            player_deployed_power=player_deployed,
            has_siege_weapon=has_siege,
            siege_box=siege_box,
            gate_slot=gate_slot,
            checkpoint_box=checkpoint_box,
            warnings=warnings,
        )

    def _has_battlefield_power_bar(self, frame_bgr: np.ndarray) -> bool:
        """Sub-millisecond check for PoE2's bottom-center gold/crimson Battlefield tug-of-war power bar."""
        h, w = frame_bgr.shape[:2]
        bar_box = ref_bottom_center_box_to_screen(*CENTER_POWER_BAR_REF, w, h)
        bar = frame_bgr[bar_box[1]:bar_box[3], bar_box[0]:bar_box[2]]
        if bar.size == 0:
            return False
        b = bar[:, :, 0].astype(np.int16)
        g = bar[:, :, 1].astype(np.int16)
        r = bar[:, :, 2].astype(np.int16)
        bar_mask = ((r >= 70) & (r - g >= 24) & (r - b >= 24)) | ((r >= 95) & (g >= 70) & (r - b >= 35))
        return float(bar_mask.mean()) >= 0.08 and float(bar_mask.any(axis=0).mean()) >= 0.45

    def _is_battlefield_screen_fast(self, frame_bgr: np.ndarray) -> bool:
        """Fast (~10ms) Battlefield screen check so scan_frame skips the full-screen Atlas search on live battlefields."""
        if not self._has_battlefield_power_bar(frame_bgr):
            return False
        h, w = frame_bgr.shape[:2]
        roster_boxes = [
            ref_roster_box_to_screen(x0, y0, x1, y1, w, h)
            for (y0, y1) in ROSTER_ROWS_REF_Y
            for (x0, x1) in ROSTER_COLS_REF_X
        ]
        hits = 0
        for idx in (0, 1, 2, 4, 5):
            fname, score = self._match_card_cell(frame_bgr, roster_boxes[idx])
            if fname and score >= 0.54:
                hits += 1
                if hits >= 2:
                    return True
        return False

    def scan_frame(self, frame_bgr: np.ndarray) -> ScanResult:
        """Auto-detect and analyze any PoE2 Conquerors screen (Reserves, Atlas Map, or Battlefield)."""
        if frame_bgr is None or frame_bgr.size == 0:
            return ScanResult(frame_size=(0, 0), battlefield_detected=False, screen_type="none")

        h, _w = frame_bgr.shape[:2]
        scale = h / REFERENCE_H

        # 1. Reserves / Army Management screen
        reserves_scan = self._scan_reserves_screen(frame_bgr, scale)
        if reserves_scan is not None:
            return reserves_scan

        # 2. Fast-path Battlefield check (~10ms): skip full-screen Atlas popup search on live Battlefields
        if self._is_battlefield_screen_fast(frame_bgr):
            bf_scan = self._scan_battlefield_screen(frame_bgr, scale)
            if bf_scan.battlefield_detected:
                return bf_scan

        # 3. Atlas Map Node Preview popup
        atlas_scan = self._scan_atlas_map_screen(frame_bgr, scale)
        if atlas_scan is not None:
            return atlas_scan

        # 4. Live Battlefield screen fallback (any biome)
        return self._scan_battlefield_screen(frame_bgr, scale)

    def scan_file(self, image_path: str) -> ScanResult:
        """Load an image file from disk and scan it."""
        data = np.fromfile(image_path, dtype=np.uint8)
        frame = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if frame is None:
            return ScanResult(
                frame_size=(0, 0),
                battlefield_detected=False,
                screen_type="none",
                warnings=[f"Could not read {image_path}"],
            )
        return self.scan_frame(frame)
