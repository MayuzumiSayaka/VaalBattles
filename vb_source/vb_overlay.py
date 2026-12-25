"""Click-through transparent visual overlay painted directly over PoE2's Battlefield grid."""

from __future__ import annotations

import tkinter as tk
from typing import Sequence

from PIL import Image, ImageDraw, ImageTk

from vb_scanner import (
    ENEMY_SLOT_REF_CENTERS,
    PLAYER_SLOT_REF_CENTERS,
    REFERENCE_H,
    ROSTER_COLS_REF_X,
    ROSTER_ROWS_REF_Y,
    ScanResult,
    ref_center_to_screen,
    ref_roster_box_to_screen,
)
from vb_solver import ADJACENT_SLOTS, BattleResult, NUM_COLS, NUM_SLOTS, SHORT_SLOT_LABELS, SolveReport
from vb_theme import AppTheme, TRANSPARENT_KEY, get_theme, hex_to_rgba
from vb_troops import load_portrait_pil
from vb_win32 import make_click_through

# High-contrast distinct colors per battlefield slot so players can match Roster -> Slot at a glance!
SLOT_COLORS: tuple[str, ...] = (
    "#ff7b54",  # F1 coral orange
    "#4cd3c2",  # F2 teal
    "#f6c90e",  # F3 gold
    "#ff5c8d",  # F4 rose
    "#6eb5ff",  # B1 sky blue
    "#a8e66c",  # B2 lime
    "#c98bff",  # B3 lavender
    "#ffaa5c",  # B4 amber
)


def _circular_badge_photo(filename: str, size: int, ring_color: str, master: tk.Misc) -> ImageTk.PhotoImage:
    """Create a clean circular portrait icon with a bright glowing ring on transparent background."""
    pad = 4
    total = size + pad * 2
    img = Image.new("RGBA", (total, total), (0, 0, 0, 0))
    portrait = load_portrait_pil(filename, medium=False, size=(size, size))

    mask = Image.new("L", (size, size), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.ellipse((1, 1, size - 2, size - 2), fill=255)
    img.paste(portrait, (pad, pad), mask)

    draw = ImageDraw.Draw(img)
    r, g, b, _ = hex_to_rgba(ring_color)
    draw.ellipse((1, 1, total - 2, total - 2), outline=(14, 12, 14, 255), width=4)
    draw.ellipse((2, 2, total - 3, total - 3), outline=(r, g, b, 255), width=3)
    return ImageTk.PhotoImage(img, master=master)


class BattlefieldOverlay:
    """Full-monitor click-through Tk overlay displaying optimal troop placements over PoE2."""

    def __init__(self, root: tk.Misc, theme: AppTheme | None = None):
        self.root = root
        self.theme = theme or get_theme("Vaal")
        self.win: tk.Toplevel | None = None
        self.canvas: tk.Canvas | None = None
        self._visible = False
        self._photos: list[ImageTk.PhotoImage] = []
        self._monitor: dict[str, int] | None = None
        self._last_report: SolveReport | None = None
        self._last_scan: ScanResult | None = None
        self._last_hotkeys: dict[str, str] = {"scan": "F7", "toggle_overlay": "F8"}

    @property
    def visible(self) -> bool:
        return self._visible

    def set_theme(self, theme: AppTheme):
        self.theme = theme
        if self._visible and self._last_report is not None:
            self.render(self._last_report, self._last_scan, self._monitor, hotkeys=self._last_hotkeys)

    def _ensure_window(self, monitor: dict[str, int]):
        left = int(monitor.get("left", 0))
        top = int(monitor.get("top", 0))
        width = int(monitor.get("width", 1920))
        height = int(monitor.get("height", 1080))
        if self.win is None or not self.win.winfo_exists():
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.attributes("-transparentcolor", TRANSPARENT_KEY)
            win.configure(bg=TRANSPARENT_KEY)
            canvas = tk.Canvas(win, bg=TRANSPARENT_KEY, bd=0, highlightthickness=0)
            canvas.pack(fill="both", expand=True)
            self.win = win
            self.canvas = canvas
        self.win.geometry(f"{width}x{height}+{left}+{top}")
        self.win.update_idletasks()
        make_click_through(self.win, no_activate=True)

    def hide(self):
        self._visible = False
        if self.win is not None and self.win.winfo_exists():
            self.win.withdraw()

    def destroy(self):
        self._visible = False
        if self.win is not None and self.win.winfo_exists():
            self.win.destroy()
        self.win = None
        self.canvas = None
        self._photos.clear()

    def show_existing(self):
        if self._last_report is not None and self._monitor is not None:
            self.render(self._last_report, self._last_scan, self._monitor, hotkeys=self._last_hotkeys)

    def render(
        self,
        report: SolveReport,
        scan: ScanResult | None,
        monitor: dict[str, int] | None,
        *,
        hotkeys: dict[str, str] | None = None,
    ):
        """Paint optimal placements, roster-to-slot tags, synergy links, and outcome banner."""
        if monitor is None:
            monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        self._monitor = dict(monitor)
        self._last_report = report
        self._last_scan = scan
        if hotkeys:
            self._last_hotkeys = dict(hotkeys)

        self._ensure_window(monitor)
        assert self.win is not None and self.canvas is not None
        self.win.deiconify()
        make_click_through(self.win, no_activate=True)
        self._visible = True

        c = self.canvas
        c.delete("all")
        self._photos.clear()

        w = int(monitor["width"])
        h = int(monitor["height"])
        scale = h / REFERENCE_H

        if scan is not None and scan.player_centers:
            p_centers = scan.player_centers
            e_centers = scan.enemy_centers
        else:
            p_centers = tuple(ref_center_to_screen(rx, ry, w, h) for rx, ry in PLAYER_SLOT_REF_CENTERS)
            e_centers = tuple(ref_center_to_screen(rx, ry, w, h) for rx, ry in ENEMY_SLOT_REF_CENTERS)

        best: BattleResult = report.best
        current_player_grid = scan.player_grid() if scan is not None else [None] * NUM_SLOTS

        # 1. Draw subtle golden synergy lines between allied buffer -> buffed slots!
        for slot, sq in enumerate(best.player_grid):
            if sq is None:
                continue
            tr = sq.troop
            x0, y0 = p_centers[slot]
            targets: list[tuple[int, str]] = []
            if tr.empower_fire:
                for nb in ADJACENT_SLOTS[slot]:
                    nsq = best.player_grid[nb]
                    if nsq is not None and nsq.troop.is_melee:
                        targets.append((nb, "#ff8b3d"))
            if tr.empower_lightning:
                for nb in ADJACENT_SLOTS[slot]:
                    nsq = best.player_grid[nb]
                    if nsq is not None and nsq.troop.is_melee:
                        targets.append((nb, "#58c4ff"))
            if tr.aura_endurance:
                for nb in ADJACENT_SLOTS[slot]:
                    if best.player_grid[nb] is not None:
                        targets.append((nb, "#7ee081"))
            if (tr.aura_invigorated or tr.aura_intangible) and slot >= NUM_COLS:
                front = slot - NUM_COLS
                if best.player_grid[front] is not None:
                    targets.append((front, "#f7d060"))
            for t_slot, col in targets:
                x1, y1 = p_centers[t_slot]
                c.create_line(x0, y0, x1, y1, fill=col, width=max(2, int(round(3 * scale))), dash=(6, 4))

        # 2. Draw glowing portrait guides + slot label + tactical callout at each optimal Player slot
        badge_sz = max(36, int(round(52 * scale)))
        used_roster_indices: dict[int, int] = {}

        for slot, sq in enumerate(best.player_grid):
            if sq is None:
                continue
            cx, cy = p_centers[slot]
            color = SLOT_COLORS[slot]
            cur_sq = current_player_grid[slot] if slot < len(current_player_grid) else None
            already_placed = (
                cur_sq is not None and cur_sq.troop.id == sq.troop.id and cur_sq.count == sq.count
            )
            ring = "#5ce08a" if already_placed else color

            if sq.roster_index >= 0:
                used_roster_indices[sq.roster_index] = slot

            photo = _circular_badge_photo(sq.troop.portrait_small, badge_sz, ring, self.win)
            self._photos.append(photo)
            c.create_image(cx, cy, image=photo)

            # Top slot code pill (e.g. "F1 ✓" or "F1")
            tag_text = f"{SHORT_SLOT_LABELS[slot]} \u2713" if already_placed else SHORT_SLOT_LABELS[slot]
            pill_y = cy - badge_sz * 0.5 - 12 * scale
            pw = max(24, int(round(28 * scale)))
            ph = max(10, int(round(10 * scale)))
            c.create_rectangle(cx - pw, pill_y - ph, cx + pw, pill_y + ph, fill="#110e10", outline=ring, width=2)
            c.create_text(
                cx, pill_y, text=tag_text, fill=ring,
                font=("Segoe UI", max(8, int(round(9 * scale))), "bold"),
            )

            # Bottom compact troop name + count + key synergy badge
            oc = best.player_outcomes.get(slot)
            sub_y = cy + badge_sz * 0.5 + 13 * scale
            short_name = sq.troop.name if len(sq.troop.name) <= 18 else sq.troop.name[:16] + ".."
            line1 = f"{short_name} ({sq.count})"
            box_w = max(72, int(round((len(line1) * 3.8 + 14) * scale)))
            box_h = max(10, int(round(11 * scale)))
            c.create_rectangle(cx - box_w, sub_y - box_h, cx + box_w, sub_y + box_h, fill="#130f12", outline=ring, width=1)
            c.create_text(
                cx, sub_y, text=line1, fill="#f8efe4",
                font=("Segoe UI", max(8, int(round(8.5 * scale))), "bold"),
            )

            # Optional second line showing top counter/buff reason
            reason = ""
            if oc is not None:
                if oc.buff_notes:
                    reason = oc.buff_notes[0]
                elif oc.matchup_notes:
                    reason = oc.matchup_notes[0]
            if reason:
                r_y = sub_y + box_h + 10 * scale
                rw = max(56, int(round((len(reason) * 3.4 + 12) * scale)))
                rh = max(8, int(round(9 * scale)))
                c.create_rectangle(cx - rw, r_y - rh, cx + rw, r_y + rh, fill="#1b1418", outline=self.theme.accent, width=1)
                c.create_text(
                    cx, r_y, text=reason, fill=self.theme.accent_hi,
                    font=("Segoe UI", max(7, int(round(7.5 * scale))), "bold"),
                )

        # 3. Paint crisp destination pills ("-> F1", "-> B3") right onto the bottom-left Roster Tray cards!
        roster_boxes = [
            ref_roster_box_to_screen(x0, y0, x1, y1, w, h)
            for (y0, y1) in ROSTER_ROWS_REF_Y
            for (x0, x1) in ROSTER_COLS_REF_X
        ]
        # Fallback match by troop id + count if roster_index wasn't preserved
        if not used_roster_indices and scan is not None and scan.roster_slots:
            claimed_r: set[int] = set()
            for slot, sq in enumerate(best.player_grid):
                if sq is None:
                    continue
                for r_idx, det in sorted(scan.roster_slots.items()):
                    if r_idx not in claimed_r and det.troop.id == sq.troop.id and det.count == sq.count:
                        used_roster_indices[r_idx] = slot
                        claimed_r.add(r_idx)
                        break

        for r_idx, target_slot in used_roster_indices.items():
            if not (0 <= r_idx < len(roster_boxes)):
                continue
            x0, y0, x1, y1 = roster_boxes[r_idx]
            col = SLOT_COLORS[target_slot]
            # Colored corner outline + crisp destination tag at top-left of card
            c.create_rectangle(x0 + 1, y0 + 1, x1 - 1, y1 - 1, outline=col, width=2)
            pw = max(22, int(round(24 * scale)))
            ph = max(10, int(round(10 * scale)))
            px, py = x0 + pw + 3, y0 + ph + 3
            c.create_rectangle(px - pw, py - ph, px + pw, py + ph, fill="#120e10", outline=col, width=2)
            c.create_text(
                px, py, text=f"\u2192 {SHORT_SLOT_LABELS[target_slot]}", fill=col,
                font=("Segoe UI", max(8, int(round(9 * scale))), "bold"),
            )

        # 4. Top-left compact floating summary HUD pill (never blocks BATTLEFIELD banner or troops!)
        status_col = self.theme.green if best.victory else self.theme.red
        outcome_word = "VICTORY" if best.victory else "DEFEAT"
        delta_txt = ""
        if report.baseline is not None and report.baseline.player_initial_power > 0:
            saved_p = report.baseline.player_lost_power - best.player_lost_power
            if saved_p > 0:
                delta_txt = f"  \u2022  Saved +{saved_p:,} Pwr"

        title_line = f"VAALBATTLES  \u2022  {outcome_word}  (Losses: {best.player_permanent_losses} troops / -{best.player_lost_power:,} Pwr / -{best.player_lost_gold:,}g){delta_txt}"
        hk_scan = self._last_hotkeys.get("scan", "F7")
        hk_hide = self._last_hotkeys.get("toggle_overlay", "F8")
        sub_line = f"Match each Roster card (\u2192 F1..B4) to its matching Battlefield slot   |   [{hk_scan}] Rescan   [{hk_hide}] Hide"

        hud_x = int(round(22 * scale))
        hud_y = int(round(20 * scale))
        hud_w = int(round(max(490, len(title_line) * 6.8 + 44, len(sub_line) * 5.6 + 44) * scale))
        hud_h = int(round(62 * scale))
        c.create_rectangle(
            hud_x, hud_y, hud_x + hud_w, hud_y + hud_h,
            fill=self.theme.panel, outline=self.theme.accent, width=2,
        )
        c.create_rectangle(
            hud_x, hud_y, hud_x + int(round(6 * scale)), hud_y + hud_h,
            fill=status_col, outline="",
        )

        c.create_text(
            hud_x + int(round(16 * scale)), hud_y + int(round(20 * scale)),
            anchor="w", text=title_line, fill=self.theme.text,
            font=("Segoe UI", max(8, int(round(9.5 * scale))), "bold"),
        )
        c.create_text(
            hud_x + int(round(16 * scale)), hud_y + int(round(44 * scale)),
            anchor="w", text=sub_line, fill=self.theme.muted,
            font=("Segoe UI", max(7, int(round(8 * scale)))),
        )
