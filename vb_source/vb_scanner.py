"""Fast PoE2 Conquerors of Wraeclast screen scanner.

Auto-detects and reads all three PoE2 league screens:
  1. Battlefield war screen (multi-biome adaptive 2x4 enemy/player grid + bottom-left roster tray)
  2. Army & Reserves management screen (YOUR ARMY 2x4 + RESERVE TROOPS 8x4 + Veteran/Elite tiers)
  3. Atlas Map Node preview popup (2x4 enemy formation + Enemy Power + Required Power)
"""

from __future__ import annotations

from dataclasses import dataclass, field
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
ATLAS_ENEMY_POWER_REF = (1000.0, 485.0, 1085.0, 515.0)
ATLAS_REQUIRED_POWER_REF = (945.0, 745.0, 1040.0, 776.0)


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


def reserves_army_boxes_for_screen(width: int, height: int) -> tuple[tuple[int, int, int, int], ...]:
    """Return the 8 YOUR ARMY card rectangles on the Reserves modal for any screen size."""
    return tuple(
        ref_center_box_to_screen(x0, y0, x1, y1, width, height)
        for (y0, y1) in RESERVES_ARMY_ROWS_REF_Y
        for (x0, x1) in RESERVES_ARMY_COLS_REF_X
    )


def reserves_pool_boxes_for_screen(width: int, height: int) -> tuple[tuple[int, int, int, int], ...]:
    """Return the 32 RESERVE TROOPS card rectangles (8x4) on the Reserves modal for any screen size."""
    return tuple(
        ref_center_box_to_screen(x0, y0, x1, y1, width, height)
        for (y0, y1) in RESERVES_POOL_ROWS_REF_Y
        for (x0, x1) in RESERVES_POOL_COLS_REF_X
    )


def atlas_enemy_boxes_for_screen(
    width: int, height: int, *, dy_ref: float = 0.0
) -> tuple[tuple[int, int, int, int], ...]:
    """Return the 8 Atlas Map enemy card boxes ordered by solver slot (0..3 Front Row I, 4..7 Back Row II)."""
    front_y0, front_y1 = ATLAS_ROW_FRONT_REF_Y[0] + dy_ref, ATLAS_ROW_FRONT_REF_Y[1] + dy_ref
    back_y0, back_y1 = ATLAS_ROW_BACK_REF_Y[0] + dy_ref, ATLAS_ROW_BACK_REF_Y[1] + dy_ref
    front = [ref_center_box_to_screen(x0, front_y0, x1, front_y1, width, height) for (x0, x1) in ATLAS_COLS_REF_X]
    back = [ref_center_box_to_screen(x0, back_y0, x1, back_y1, width, height) for (x0, x1) in ATLAS_COLS_REF_X]
    return tuple(front + back)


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
    atlas_boxes: tuple[tuple[int, int, int, int], ...] = ()
    atlas_dy_ref: float = 0.0
    roster_total_power: int | None = None
    enemy_total_power: int | None = None
    player_deployed_power: int | None = None
    required_power: int | None = None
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
    row_in_box = ((sub <= 44).mean(axis=1) >= 0.22) & (sub.min(axis=1) <= 36)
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

    if tall_plaque:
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
    return bgr[ty:by + 1, lx:rx + 1]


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
        if h < 8 or w < 6:
            return None

        crop = _find_plaque_interior(bgr_crop, tall_plaque=tall_plaque) if has_plaque_box else bgr_crop
        ch, cw = crop.shape[:2]
        if ch < 6 or cw < 4:
            return None

        min_c = crop.min(axis=2)
        max_c = crop.max(axis=2)
        thresh = 118 if has_plaque_box else 132
        ink = (min_c >= thresh) & ((max_c.astype(np.int16) - min_c.astype(np.int16)) <= 80)

        n_labels, labels, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8), connectivity=8)
        min_h = max(6, int(round(7.0 * scale)))
        max_h = max(18, int(round(26.0 * scale)))
        min_w = max(2, int(round(2.5 * scale)))
        min_area = max(8, int(round(10.0 * scale * scale)))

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
        for ref in cands:
            ref_yc = ref[2] + ref[4] * 0.5
            ref_h = ref[4]
            band = [
                c for c in cands
                if abs((c[2] + c[4] * 0.5) - ref_yc) <= max(3.0, ref_h * 0.35)
                and (ref_h * 0.72 <= c[4] <= ref_h * 1.38)
            ]
            if len(band) > len(best_band) or (
                len(band) == len(best_band) and sum(c[5] for c in band) > sum(c[5] for c in best_band)
            ):
                best_band = band

        if not best_band:
            return None

        best_band.sort(key=lambda c: c[1])
        med_h = float(np.median([c[4] for c in best_band]))
        max_gap = max(11, int(round(med_h * 1.15)))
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

        # Pack kept digit blobs onto a clean strip (closes removed-comma gaps & excludes rejected ink)
        gray_full = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        kept_ids = {c[0] for c in best_group}
        rejected_mask = (labels > 0) & (~np.isin(labels, list(kept_ids)))

        y_min = max(0, min(c[2] for c in best_group) - 2)
        y_max = min(ch, max(c[2] + c[4] for c in best_group) + 3)
        out_h = y_max - y_min
        normal_gap = max(2, int(round(2.0 * scale)))
        max_keep_gap = max(3, int(round(3.5 * scale)))

        strips: list[np.ndarray] = []
        for idx, (lb, bx, _by, bw, _bh, _area) in enumerate(best_group):
            if idx > 0:
                prev = best_group[idx - 1]
                raw_gap = bx - (prev[1] + prev[3])
                gap_px = normal_gap if raw_gap > max_keep_gap else max(1, raw_gap)
                strips.append(np.zeros((out_h, gap_px), dtype=np.uint8))

            sx0 = max(0, bx - 1)
            sx1 = min(cw, bx + bw + 1)
            blob_mask = (labels[y_min:y_max, sx0:sx1] == lb).astype(np.uint8) * 255
            blob_dil = cv2.dilate(blob_mask, np.ones((3, 3), dtype=np.uint8), iterations=1)
            blob_dil[rejected_mask[y_min:y_max, sx0:sx1]] = 0
            sub_gray = gray_full[y_min:y_max, sx0:sx1]
            strips.append(np.where(blob_dil > 0, sub_gray, 0).astype(np.uint8))

        clean = np.concatenate(strips, axis=1)
        inv = np.pad(255 - clean, 8, constant_values=255)
        up = cv2.resize(inv, None, fx=2.5, fy=2.5, interpolation=cv2.INTER_CUBIC)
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
        self._scaled_small_cache: dict[int, list[tuple[str, np.ndarray, np.ndarray]]] = {}
        self._scaled_med_cache: dict[tuple[int, int], list[tuple[str, np.ndarray]]] = {}
        self._scaled_chevron_cache: dict[int, dict[int, tuple[np.ndarray, np.ndarray]]] = {}
        self._load_templates()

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

    def _get_medium_templates(self, cell_w: int, crop_h: int) -> list[tuple[str, np.ndarray]]:
        key = (cell_w, crop_h)
        cached = self._scaled_med_cache.get(key)
        if cached is not None:
            return cached
        out: list[tuple[str, np.ndarray]] = []
        # Skip top-left rank chevrons (left 20%) and top-right placed checkmark (right 26%)!
        x0 = max(2, int(round(cell_w * 0.16)))
        x1 = max(x0 + 8, int(round(cell_w * 0.76)))
        y0 = max(2, int(round(crop_h * 0.10)))
        y1 = max(y0 + 8, int(round(crop_h * 0.90)))
        for fname, bgr in self._medium_templates.items():
            th, tw = bgr.shape[:2]
            scaled_h = max(crop_h, int(round(th * cell_w / max(1, tw))))
            resized = cv2.resize(bgr, (cell_w, scaled_h), interpolation=cv2.INTER_AREA)
            out.append((fname, resized[y0:y1, x0:x1]))
        self._scaled_med_cache[key] = out
        return out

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

        # Empty dark Reserve/Army slots have very low visual variance — skip all 71 templates immediately!
        if float(cell_roi.std()) < 16.0:
            return None, 0.0

        sx0 = max(0, int(round(cell_w * 0.12)))
        sx1 = min(cell_w, int(round(cell_w * 0.80)))
        sub_roi = cell_roi[:, sx0:sx1]

        templates = self._get_medium_templates(cell_w, crop_h)
        best_score = -1.0
        best_fname: str | None = None
        for fname, tmpl in templates:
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

        # Downscale 0.5x for blazing-fast (<80ms) full-field candidate discovery across all 71 portraits
        ds = 0.5
        zone_s = cv2.resize(zone, None, fx=ds, fy=ds, interpolation=cv2.INTER_AREA)
        t_sz = max(12, int(round(inner_sz * ds)))
        min_dist_sq = (52.0 * scale) ** 2

        peaks: list[tuple[float, float, float]] = []  # (score, full_cx, full_cy)
        for _fname, tmpl, _mask in self._get_small_templates(sz):
            inner_t = tmpl[inner_pad:inner_pad + inner_sz, inner_pad:inner_pad + inner_sz]
            t_s = cv2.resize(inner_t, (t_sz, t_sz), interpolation=cv2.INTER_AREA)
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

        def _det_power(d: DetectedSlot, tr: Troop | None = None) -> int:
            troop = tr or d.troop
            mult = 1.0 if d.tier <= 0 else (1.5 if d.tier == 1 else 2.0)
            return int(round(troop.power * mult * d.count))

        if total_power is not None and total_power > 0 and len(ambiguous_keys) <= 4:
            fixed_power = sum(_det_power(d) for k, d in slots.items() if k not in ambiguous_keys)
            target_rem = total_power - fixed_power
            cand_lists = [slots[k].ambiguous_candidates for k in ambiguous_keys]
            exact_matches = []
            for combo in product(*cand_lists):
                if sum(_det_power(slots[k], tr) for k, tr in zip(ambiguous_keys, combo)) == target_rem:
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
                f"Enemy Back 1 (count {count}) is hidden under the BATTLEFIELD banner — guessed {inferred_troop.name}; click to verify."
            )
        else:
            warnings.append(
                f"Enemy Back 1 (count {count}) is under the BATTLEFIELD banner — inferred {inferred_troop.name} (Power {inferred_troop.power}) from total power."
            )

        enemy_slots[4] = DetectedSlot(
            slot=4,
            troop=inferred_troop,
            count=count,
            confidence=0.50,
            center=(cx, cy),
            inferred=True,
        )

    def is_reserves_screen_fast(self, frame_bgr: np.ndarray) -> bool:
        """Ultra-fast (~15ms, zero OCR) check whether PoE2's Reserves modal is currently open."""
        if frame_bgr is None or frame_bgr.size == 0:
            return False
        h, w = frame_bgr.shape[:2]
        army_boxes = reserves_army_boxes_for_screen(w, h)
        res_boxes = reserves_pool_boxes_for_screen(w, h)
        # Check across top 12 Reserve slots + YOUR ARMY row 0 so even overlaid TAKE/KEEP cards never mask detection.
        hits = 0
        for box in res_boxes[:12] + army_boxes[:4]:
            fname, score = self._match_card_cell(frame_bgr, box)
            if fname and score >= 0.58:
                hits += 1
                if hits >= 2:
                    return True
        return False

    def _scan_reserves_screen(self, frame_bgr: np.ndarray, scale: float) -> ScanResult | None:
        """Detect and scan the Army Management / Reserves screen (YOUR ARMY 2x4 + RESERVE TROOPS 8x4)."""
        h, w = frame_bgr.shape[:2]
        army_boxes = reserves_army_boxes_for_screen(w, h)
        reserve_boxes = reserves_pool_boxes_for_screen(w, h)

        # Quick probe on top row of YOUR ARMY + first 2 RESERVE slots (~15ms)
        probe_hits = 0
        probe_cache: dict[tuple[str, int], tuple[str | None, float]] = {}
        for idx in range(4):
            m = self._match_card_cell(frame_bgr, army_boxes[idx])
            probe_cache[("army", idx)] = m
            if m[0] and m[1] >= 0.58:
                probe_hits += 1
        for idx in range(2):
            m = self._match_card_cell(frame_bgr, reserve_boxes[idx])
            probe_cache[("res", idx)] = m
            if m[0] and m[1] >= 0.58:
                probe_hits += 1

        if probe_hits < 2:
            return None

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

        pwr_box = ref_center_box_to_screen(*RESERVES_ARMY_POWER_REF, w, h)
        army_total_power = self._ocr.read_int(
            frame_bgr[pwr_box[1]:pwr_box[3], pwr_box[0]:pwr_box[2]], has_plaque_box=False, scale=scale
        )
        self._disambiguate_side(roster_slots, army_total_power)
        self._disambiguate_side(reserve_slots, None)

        if roster_slots and army_total_power:
            calc_p = sum(
                int(round(d.troop.power * (1.0 if d.tier == 0 else (1.5 if d.tier == 1 else 2.0)) * d.count))
                for d in roster_slots.values()
            )
            if calc_p != army_total_power:
                warnings.append(
                    f"Active army power check: summed {calc_p:,} vs displayed {army_total_power:,} — verify counts if needed."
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
            roster_total_power=army_total_power,
            warnings=warnings,
        )

    def _find_atlas_vertical_offset(self, frame_bgr: np.ndarray, scale: float) -> float | None:
        """Detect Atlas Map Node popup and measure any vertical shift dy_ref (handles variable flavor/siege height)."""
        h, w = frame_bgr.shape[:2]
        # Fast check at canonical dy_ref = 0 on col 0 (Row II back & Row I front) and col 1
        boxes0 = atlas_enemy_boxes_for_screen(w, h, dy_ref=0.0)
        hits = 0
        for idx in (0, 1, 4, 5):
            fname, score = self._match_card_cell(frame_bgr, boxes0[idx])
            if fname and score >= 0.58:
                hits += 1
        if hits >= 2:
            return 0.0

        # Fallback: scan a small grid of vertical offsets (-90..+90 ref px, step 10) on col 0 front + back
        for dy in (-60, -40, -20, 20, 40, 60, -80, 80, -30, -10, 10, 30, 50, -50):
            cand_boxes = atlas_enemy_boxes_for_screen(w, h, dy_ref=float(dy))
            c_hits = 0
            for idx in (0, 4):
                fname, score = self._match_card_cell(frame_bgr, cand_boxes[idx])
                if fname and score >= 0.62:
                    c_hits += 1
            if c_hits >= 1:
                # Fine-tune dy within ±8px for exact plaque alignment
                best_dy = float(dy)
                best_sc = -1.0
                for fine in range(dy - 8, dy + 9, 2):
                    fb = atlas_enemy_boxes_for_screen(w, h, dy_ref=float(fine))
                    _, sc0 = self._match_card_cell(frame_bgr, fb[0])
                    _, sc4 = self._match_card_cell(frame_bgr, fb[4])
                    tot = sc0 + sc4
                    if tot > best_sc:
                        best_sc = tot
                        best_dy = float(fine)
                if best_sc >= 1.15:
                    return best_dy
        return None

    def _scan_atlas_map_screen(self, frame_bgr: np.ndarray, scale: float) -> ScanResult | None:
        """Detect and scan an Atlas Map Node enemy preview popup."""
        dy_ref = self._find_atlas_vertical_offset(frame_bgr, scale)
        if dy_ref is None:
            return None

        h, w = frame_bgr.shape[:2]
        atlas_boxes = atlas_enemy_boxes_for_screen(w, h, dy_ref=dy_ref)
        enemy_slots: dict[int, DetectedSlot] = {}
        warnings: list[str] = []

        for slot_idx, box in enumerate(atlas_boxes):
            fname, score = self._match_card_cell(frame_bgr, box)
            if fname and score >= 0.56:
                cands = self.catalog.by_medium_portrait.get(fname, ())
                if cands:
                    count = self._read_card_count(frame_bgr, box, scale)
                    if count is not None and count > 0:
                        tier = self._detect_card_tier(frame_bgr, box, scale)
                        enemy_slots[slot_idx] = DetectedSlot(
                            slot=slot_idx,
                            troop=cands[0],
                            count=count,
                            confidence=score,
                            center=((box[0] + box[2]) * 0.5, (box[1] + box[3]) * 0.5),
                            ambiguous_candidates=cands,
                            tier=tier,
                            box=box,
                        )

        if len(enemy_slots) < 2:
            return None

        # Read ENEMY POWER & optional Required power
        ep_box = ref_center_box_to_screen(
            ATLAS_ENEMY_POWER_REF[0], ATLAS_ENEMY_POWER_REF[1] + dy_ref,
            ATLAS_ENEMY_POWER_REF[2], ATLAS_ENEMY_POWER_REF[3] + dy_ref,
            w, h,
        )
        enemy_total = self._ocr.read_int(
            frame_bgr[ep_box[1]:ep_box[3], ep_box[0]:ep_box[2]], has_plaque_box=False, scale=scale
        )

        # Required power can sit at standard offset (with Siege Weapon row) or higher (without Siege Weapon row)
        req_power: int | None = None
        for req_dy in (0.0, -38.0, 32.0):
            rq_box = ref_center_box_to_screen(
                ATLAS_REQUIRED_POWER_REF[0], ATLAS_REQUIRED_POWER_REF[1] + dy_ref + req_dy,
                ATLAS_REQUIRED_POWER_REF[2], ATLAS_REQUIRED_POWER_REF[3] + dy_ref + req_dy,
                w, h,
            )
            val = self._ocr.read_int(
                frame_bgr[rq_box[1]:rq_box[3], rq_box[0]:rq_box[2]], has_plaque_box=False, scale=scale
            )
            if val is not None and val >= 50:
                req_power = val
                break

        self._disambiguate_side(enemy_slots, enemy_total)

        if enemy_slots and enemy_total:
            calc_e = sum(
                int(round(d.troop.power * (1.0 if d.tier == 0 else (1.5 if d.tier == 1 else 2.0)) * d.count))
                for d in enemy_slots.values()
            )
            if calc_e != enemy_total:
                warnings.append(
                    f"Map enemy power check: summed {calc_e:,} vs displayed {enemy_total:,} — verify counts if needed."
                )

        return ScanResult(
            frame_size=(w, h),
            battlefield_detected=False,
            screen_type="atlas_map",
            enemy_slots=enemy_slots,
            atlas_boxes=atlas_boxes,
            atlas_dy_ref=dy_ref,
            enemy_total_power=enemy_total,
            required_power=req_power,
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

        # 3. Multi-biome adaptive lattice fallback (handles Desert Canyon & other zoomed/shifted arenas!)
        if len(enemy_slots) < 3 and len(roster_slots) >= 2:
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
                if len(fit_enemies) > len(enemy_slots):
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

        # 5. Read total power readouts (for shared-portrait disambiguation & EB0 recovery)
        r_box = ref_roster_box_to_screen(*ROSTER_TOTAL_POWER_REF, w, h)
        p_box = ref_bottom_center_box_to_screen(*CENTER_PLAYER_POWER_REF, w, h)
        e_box = ref_bottom_center_box_to_screen(*CENTER_ENEMY_POWER_REF, w, h)

        roster_total = self._ocr.read_int(
            frame_bgr[r_box[1]:r_box[3], r_box[0]:r_box[2]], has_plaque_box=False, scale=scale
        )
        player_deployed = self._ocr.read_int(
            frame_bgr[p_box[1]:p_box[3], p_box[0]:p_box[2]], has_plaque_box=False, scale=scale
        )
        enemy_total = self._ocr.read_int(
            frame_bgr[e_box[1]:e_box[3], e_box[0]:e_box[2]], has_plaque_box=False, scale=scale
        )

        # 6. Disambiguate Twilight Order vs Sanguar shared portraits & recover hidden EB0
        self._disambiguate_side(roster_slots, roster_total)
        self._disambiguate_side(player_slots, player_deployed)
        self._disambiguate_side(enemy_slots, enemy_total)
        self._recover_hidden_eb0(frame_bgr, enemy_slots, enemy_centers, enemy_total, scale, warnings)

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

        if roster_slots and roster_total:
            calc_p = sum(
                int(round(d.troop.power * (1.0 if d.tier == 0 else (1.5 if d.tier == 1 else 2.0)) * d.count))
                for d in roster_slots.values()
            )
            if calc_p != roster_total:
                warnings.append(f"Roster power check: summed {calc_p:,} vs displayed {roster_total:,} — verify counts if needed.")
        if enemy_slots and enemy_total:
            calc_e = sum(d.troop.power * d.count for d in enemy_slots.values())
            if calc_e != enemy_total:
                warnings.append(f"Enemy power check: summed {calc_e:,} vs displayed {enemy_total:,} — verify counts if needed.")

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
            warnings=warnings,
        )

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

        # 2. Atlas Map Node Preview popup
        atlas_scan = self._scan_atlas_map_screen(frame_bgr, scale)
        if atlas_scan is not None:
            return atlas_scan

        # 3. Live Battlefield screen (any biome)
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
