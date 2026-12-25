"""Fast PoE2 Battlefield screen scanner: detects enemy grid, player grid, roster tray, and troop counts."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import threading
from typing import Sequence

import cv2
import numpy as np
from PIL import Image

from vb_assets import open_asset_image, resolve_asset
from vb_config import APP_DIR, DATA_DIR
from vb_solver import NUM_SLOTS, Squad
from vb_troops import MEDIUM_PORTRAITS_REL, SMALL_PORTRAITS_REL, Troop, TroopCatalog, load_catalog

REFERENCE_W = 1920.0
REFERENCE_H = 1080.0
BADGE_REF_SIZE = 59

# Canonical 1920x1080 slot centers (x, y) — anchored to screen horizontal center (W/2) and vertical scale (H/1080).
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

# Bottom-left roster tray card boxes in 1920x1080 coordinates (anchored to left & bottom edges).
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

# Power readout reference boxes
ROSTER_TOTAL_POWER_REF = (375.0, 870.0, 460.0, 898.0)   # Anchored left & bottom
CENTER_PLAYER_POWER_REF = (845.0, 922.0, 938.0, 952.0)  # Anchored center & bottom
CENTER_ENEMY_POWER_REF = (984.0, 922.0, 1082.0, 952.0)  # Anchored center & bottom


def ref_center_to_screen(rx: float, ry: float, width: int, height: int) -> tuple[float, float]:
    """Convert a center-anchored 1920x1080 reference point to screen pixel coordinates."""
    scale = height / REFERENCE_H
    cx = width * 0.5 + (rx - REFERENCE_W * 0.5) * scale
    cy = ry * scale
    return cx, cy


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


@dataclass
class DetectedSlot:
    """One detected troop on either the battlefield or the roster tray."""

    slot: int
    troop: Troop
    count: int
    confidence: float
    center: tuple[float, float]
    ambiguous_candidates: tuple[Troop, ...] = ()
    inferred: bool = False


@dataclass
class ScanResult:
    """Structured scan of a single PoE2 Battlefield frame."""

    frame_size: tuple[int, int]
    battlefield_detected: bool
    enemy_slots: dict[int, DetectedSlot] = field(default_factory=dict)
    player_slots: dict[int, DetectedSlot] = field(default_factory=dict)
    roster_slots: dict[int, DetectedSlot] = field(default_factory=dict)
    player_centers: tuple[tuple[float, float], ...] = ()
    enemy_centers: tuple[tuple[float, float], ...] = ()
    roster_centers: tuple[tuple[float, float], ...] = ()
    roster_total_power: int | None = None
    enemy_total_power: int | None = None
    player_deployed_power: int | None = None
    warnings: list[str] = field(default_factory=list)

    def enemy_grid(self) -> list[Squad | None]:
        grid: list[Squad | None] = [None] * NUM_SLOTS
        for slot, det in self.enemy_slots.items():
            if 0 <= slot < NUM_SLOTS and det.count > 0:
                grid[slot] = Squad(troop=det.troop, count=det.count)
        return grid

    def player_grid(self) -> list[Squad | None]:
        grid: list[Squad | None] = [None] * NUM_SLOTS
        for slot, det in self.player_slots.items():
            if 0 <= slot < NUM_SLOTS and det.count > 0:
                grid[slot] = Squad(troop=det.troop, count=det.count)
        return grid

    def available_player_squads(self) -> list[Squad]:
        """Return player's roster squads (falling back to placed battlefield squads if roster empty)."""
        if self.roster_slots:
            return [
                Squad(troop=det.troop, count=det.count, roster_index=idx)
                for idx, det in sorted(self.roster_slots.items())
                if det.count > 0
            ]
        return [
            Squad(troop=det.troop, count=det.count, roster_index=idx)
            for idx, det in sorted(self.player_slots.items())
            if det.count > 0
        ]


class _FastDigitOcr:
    """Lazy-loaded recognizer-only EasyOCR wrapper (skips CRAFT detector for <20ms reads)."""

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
        white_thresh: int = 135,
        min_ink_pixels: int = 6,
        strip_border: bool = True,
        reject_edge_touch: bool = False,
    ) -> int | None:
        """Read a bright white/cream integer from a dark PoE2 nameplate crop via tight ink boxing."""
        if bgr_crop is None or bgr_crop.size == 0:
            return None
        min_c = bgr_crop.min(axis=2)
        max_c = bgr_crop.max(axis=2)
        # White/pale-cream Fontin numerals have high min-channel and low saturation (excludes gold/bronze borders).
        ink = (min_c >= white_thresh) & ((max_c.astype(np.int16) - min_c.astype(np.int16)) <= 72)
        ch, cw = ink.shape
        if strip_border and ch > 4 and cw > 4:
            ink[:2, :] = False
            ink[-2:, :] = False
            ink[:, :2] = False
            ink[:, -2:] = False

        n_labels, labels, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8), connectivity=8)
        min_h = max(6, int(round(ch * 0.28)))
        keep = np.zeros_like(ink)
        for lb in range(1, n_labels):
            lx, ly, lw, lh, area = stats[lb]
            if lh < min_h or lw > int(cw * 0.72) or area < min_ink_pixels:
                continue
            if reject_edge_touch and (lx <= 1 or lx + lw >= cw - 1):
                continue
            if lw <= 2 and (lx <= 3 or lx + lw >= cw - 3):
                continue
            keep[labels == lb] = True

        ys, xs = np.where(keep)
        if ys.size < min_ink_pixels:
            return None

        reader = self._ensure_reader()
        if reader is None:
            return None

        y0 = max(0, int(ys.min()) - 2)
        y1 = min(ch, int(ys.max()) + 3)
        x0 = max(0, int(xs.min()) - 3)
        x1 = min(cw, int(xs.max()) + 4)
        gray = cv2.cvtColor(bgr_crop[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
        gray = np.pad(255 - gray, 6, constant_values=255)
        up = cv2.resize(gray, None, fx=3.0, fy=3.0, interpolation=cv2.INTER_CUBIC)
        uh, uw = up.shape[:2]
        try:
            reads = reader.recognize(
                up,
                horizontal_list=[[0, uw, 0, uh]],
                free_list=[],
                allowlist="0123456789,",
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
    """Template-matching + CRNN-OCR scanner for Path of Exile 2 Battlefield screens."""

    def __init__(self, catalog: TroopCatalog | None = None):
        self.catalog = catalog or load_catalog()
        self._ocr = _FastDigitOcr()
        self._small_templates: dict[str, np.ndarray] = {}
        self._medium_templates: dict[str, np.ndarray] = {}
        self._scaled_small_cache: dict[int, list[tuple[str, np.ndarray, np.ndarray]]] = {}
        self._scaled_med_cache: dict[tuple[int, int], list[tuple[str, np.ndarray]]] = {}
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

    def _get_small_templates(self, sz: int) -> list[tuple[str, np.ndarray, np.ndarray]]:
        cached = self._scaled_small_cache.get(sz)
        if cached is not None:
            return cached
        yy, xx = np.ogrid[:sz, :sz]
        r = sz * 0.5
        # Circular mask keeps portrait interior and avoids outer bronze ring/chevrons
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
        # Crop left-middle portion to exclude the orange checkmark in the top-right corner of placed cards!
        x0 = max(2, int(round(cell_w * 0.05)))
        x1 = max(x0 + 8, int(round(cell_w * 0.74)))
        y0 = max(2, int(round(crop_h * 0.08)))
        y1 = max(y0 + 8, int(round(crop_h * 0.90)))
        for fname, bgr in self._medium_templates.items():
            th, tw = bgr.shape[:2]
            scaled_h = max(crop_h, int(round(th * cell_w / max(1, tw))))
            resized = cv2.resize(bgr, (cell_w, scaled_h), interpolation=cv2.INTER_AREA)
            out.append((fname, resized[y0:y1, x0:x1]))
        self._scaled_med_cache[key] = out
        return out

    def _match_badge_at(
        self, frame: np.ndarray, cx: float, cy: float, scale: float, *, search_pad_ref: float = 20.0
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

        # Handle slots slightly clipped at the top edge (like EB0 under BATTLEFIELD banner)
        if x0 < 0 or y0 < 0 or x1 > w or y1 > h:
            return None, 0.0, (cx, cy)

        roi = frame[y0:y1, x0:x1]
        if roi.shape[0] < sz or roi.shape[1] < sz:
            return None, 0.0, (cx, cy)

        best_score = -1.0
        best_fname: str | None = None
        best_center = (cx, cy)

        # Fast inner square pre-screen across all 71 templates (FFT path, <2ms!), then exact circular verify on top 5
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

    def _match_roster_cell(
        self, frame: np.ndarray, box: tuple[int, int, int, int]
    ) -> tuple[str | None, float]:
        """Match one bottom-left roster tray portrait cell against all 71 MediumPortraits."""
        x0, y0, x1, y1 = box
        cell_w = x1 - x0
        cell_h = y1 - y0
        crop_h = max(20, int(round(cell_h * 0.72)))
        cell_roi = frame[y0:y0 + crop_h, x0:x1]
        if cell_roi.size == 0:
            return None, 0.0

        # Restrict horizontal search to the left-middle strip (skip top-right checkmark!)
        sx0 = max(0, int(round(cell_w * 0.02)))
        sx1 = min(cell_w, int(round(cell_w * 0.78)))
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
        x0 = max(0, int(round(cx - 26.0 * scale)))
        x1 = min(w, int(round(cx + 26.0 * scale)))
        y0 = max(0, int(round(cy + 33.0 * scale)))
        y1 = min(h, int(round(cy + 60.0 * scale)))
        if x1 <= x0 or y1 <= y0:
            return None
        return self._ocr.read_int(frame[y0:y1, x0:x1], white_thresh=135, min_ink_pixels=6)

    def _read_roster_count(self, frame: np.ndarray, box: tuple[int, int, int, int], scale: float) -> int | None:
        x0, y0, x1, y1 = box
        cell_w = x1 - x0
        cell_h = y1 - y0
        # Tight inner plaque between the left/right filigree brackets at the bottom of each roster card
        cx0 = x0 + int(round(cell_w * 0.23))
        cx1 = x1 - int(round(cell_w * 0.23))
        cy0 = y0 + int(round(cell_h * 0.75))
        cy1 = y1 - max(2, int(round(3.0 * scale)))
        if cx1 <= cx0 or cy1 <= cy0:
            return None
        return self._ocr.read_int(
            frame[cy0:cy1, cx0:cx1],
            white_thresh=130,
            min_ink_pixels=5,
            strip_border=False,
            reject_edge_touch=True,
        )

    def _disambiguate_side(
        self,
        slots: dict[int, DetectedSlot],
        total_power: int | None,
    ):
        """Resolve any of the 6 shared portrait pairs (Twilight Order vs Sanguar) using power sum & faction."""
        ambiguous_keys = [k for k, d in slots.items() if len(d.ambiguous_candidates) > 1]
        if not ambiguous_keys:
            return

        # 1. Exact power-sum matching when total_power is known and <= 4 ambiguous slots
        if total_power is not None and total_power > 0 and len(ambiguous_keys) <= 4:
            fixed_power = sum(
                d.troop.power * d.count for k, d in slots.items() if k not in ambiguous_keys
            )
            target_rem = total_power - fixed_power
            from itertools import product

            cand_lists = [slots[k].ambiguous_candidates for k in ambiguous_keys]
            exact_matches = []
            for combo in product(*cand_lists):
                if sum(tr.power * slots[k].count for k, tr in zip(ambiguous_keys, combo)) == target_rem:
                    exact_matches.append(combo)
            if len(exact_matches) == 1:
                for k, tr in zip(ambiguous_keys, exact_matches[0]):
                    slots[k].troop = tr
                return

        # 2. Fallback: faction context (if other Sanguar troops are on this side, prefer Sanguar variant)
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

        # Infer unit power from enemy_total_power - known_enemy_power
        known_power = sum(d.troop.power * d.count for d in enemy_slots.values())
        inferred_troop: Troop | None = None
        if enemy_total_power is not None and enemy_total_power > known_power:
            rem = enemy_total_power - known_power
            if rem % count == 0:
                unit_p = rem // count
                # Prefer a troop already present in the enemy army with matching power (very common in PoE2 camps!)
                present_same_p = [d.troop for d in enemy_slots.values() if d.troop.power == unit_p]
                if present_same_p:
                    # Prefer ranged/caster for backline slot 4
                    inferred_troop = next((t for t in present_same_p if t.is_ranged), present_same_p[0])
                else:
                    pool = [t for t in self.catalog.troops if t.power == unit_p]
                    if pool:
                        inferred_troop = next((t for t in pool if t.is_ranged), pool[0])

        if inferred_troop is None:
            # Default placeholder with visible count so the user sees it immediately and can 1-click change it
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

    def scan_frame(self, frame_bgr: np.ndarray) -> ScanResult:
        """Analyze one BGR screenshot / capture frame of the Path of Exile 2 Battlefield screen."""
        if frame_bgr is None or frame_bgr.size == 0:
            return ScanResult(frame_size=(0, 0), battlefield_detected=False)

        h, w = frame_bgr.shape[:2]
        scale = h / REFERENCE_H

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

        # 1. Scan enemy battlefield circular badges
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

        # 2. Scan player battlefield circular badges (may be empty before deployment!)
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

        # 3. Scan bottom-left 2x4 roster tray
        for idx, box in enumerate(roster_boxes):
            fname, score = self._match_roster_cell(frame_bgr, box)
            if fname and score >= 0.56:
                cands = self.catalog.by_medium_portrait.get(fname, ())
                if cands:
                    count = self._read_roster_count(frame_bgr, box, scale)
                    if count is not None and count > 0:
                        roster_slots[idx] = DetectedSlot(
                            slot=idx,
                            troop=cands[0],
                            count=count,
                            confidence=score,
                            center=roster_centers[idx],
                            ambiguous_candidates=cands,
                        )

        # 4. Read total power readouts (for shared-portrait disambiguation & EB0 recovery)
        r_box = ref_roster_box_to_screen(*ROSTER_TOTAL_POWER_REF, w, h)
        p_box = ref_bottom_center_box_to_screen(*CENTER_PLAYER_POWER_REF, w, h)
        e_box = ref_bottom_center_box_to_screen(*CENTER_ENEMY_POWER_REF, w, h)

        roster_total = self._ocr.read_int(frame_bgr[r_box[1]:r_box[3], r_box[0]:r_box[2]], white_thresh=130, min_ink_pixels=5)
        player_deployed = self._ocr.read_int(frame_bgr[p_box[1]:p_box[3], p_box[0]:p_box[2]], white_thresh=130, min_ink_pixels=5)
        enemy_total = self._ocr.read_int(frame_bgr[e_box[1]:e_box[3], e_box[0]:e_box[2]], white_thresh=130, min_ink_pixels=5)

        # 5. Disambiguate Twilight Order vs Sanguar shared portraits & recover hidden EB0
        self._disambiguate_side(roster_slots, roster_total)
        self._disambiguate_side(player_slots, player_deployed)
        self._disambiguate_side(enemy_slots, enemy_total)
        self._recover_hidden_eb0(frame_bgr, enemy_slots, enemy_centers, enemy_total, scale, warnings)

        # 6. Refine affine player/enemy centers if enemy circles shifted slightly from canonical reference
        # (ensures overlay badges track minor camera offsets accurately)
        if enemy_slots:
            dxs = [enemy_slots[i].center[0] - ref_center_to_screen(*ENEMY_SLOT_REF_CENTERS[i], w, h)[0]
                   for i in enemy_slots if not enemy_slots[i].inferred]
            dys = [enemy_slots[i].center[1] - ref_center_to_screen(*ENEMY_SLOT_REF_CENTERS[i], w, h)[1]
                   for i in enemy_slots if not enemy_slots[i].inferred]
            if dxs and dys:
                med_dx = float(np.median(dxs))
                med_dy = float(np.median(dys))
                if abs(med_dx) > 1.5 or abs(med_dy) > 1.5:
                    for i in range(NUM_SLOTS):
                        if i not in player_slots:
                            rx, ry = ref_center_to_screen(*PLAYER_SLOT_REF_CENTERS[i], w, h)
                            player_centers[i] = (rx + med_dx, ry + med_dy)
                        if i not in enemy_slots:
                            rx, ry = ref_center_to_screen(*ENEMY_SLOT_REF_CENTERS[i], w, h)
                            enemy_centers[i] = (rx + med_dx, ry + med_dy)

        battlefield_detected = bool(enemy_slots) and (bool(roster_slots) or bool(player_slots))

        # Power sanity check warnings (helpful feedback if a digit was ever misread)
        if roster_slots and roster_total:
            calc_p = sum(d.troop.power * d.count for d in roster_slots.values())
            if calc_p != roster_total:
                warnings.append(f"Roster power check: summed {calc_p:,} vs displayed {roster_total:,} — verify counts if needed.")
        if enemy_slots and enemy_total:
            calc_e = sum(d.troop.power * d.count for d in enemy_slots.values())
            if calc_e != enemy_total:
                warnings.append(f"Enemy power check: summed {calc_e:,} vs displayed {enemy_total:,} — verify counts if needed.")

        return ScanResult(
            frame_size=(w, h),
            battlefield_detected=battlefield_detected,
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

    def scan_file(self, image_path: str) -> ScanResult:
        """Load an image file from disk and scan it."""
        data = np.fromfile(image_path, dtype=np.uint8)
        frame = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if frame is None:
            return ScanResult(frame_size=(0, 0), battlefield_detected=False, warnings=[f"Could not read {image_path}"])
        return self.scan_frame(frame)
