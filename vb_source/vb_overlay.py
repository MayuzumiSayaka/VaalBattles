"""Click-through transparent visual overlay painted directly over PoE2 screens.

Supports three live overlay modes:
  1. Battlefield placement guide (2x4 glowing circles, synergy lines, roster -> slot tags)
  2. Reserves highlight overlay (glowing green TAKE cards on RESERVE TROOPS + KEEP / SWAP OUT on YOUR ARMY)
  3. Atlas Map preview card (recommended 8-squad loadout & Reserve swaps beside the map popup)
"""

from __future__ import annotations

import tkinter as tk

from PIL import Image, ImageDraw, ImageTk

from vb_scanner import (
    ENEMY_SLOT_REF_CENTERS,
    PLAYER_SLOT_REF_CENTERS,
    REFERENCE_H,
    REFERENCE_W,
    ROSTER_COLS_REF_X,
    ROSTER_ROWS_REF_Y,
    ScanResult,
    ref_center_to_screen,
    ref_roster_box_to_screen,
    reserves_army_boxes_for_screen,
    reserves_pool_boxes_for_screen,
)
from vb_solver import (
    ADJACENT_SLOTS,
    BattleResult,
    LoadoutRecommendation,
    NUM_COLS,
    NUM_SLOTS,
    SHORT_SLOT_LABELS,
    SolveReport,
    Squad,
)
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

_ROSTER_CODES: tuple[str, ...] = ("I-1", "I-2", "I-3", "I-4", "II-1", "II-2", "II-3", "II-4")
_TAKE_GREEN = "#3df58b"
_KEEP_TEAL = "#58d4a2"
_SWAP_AMBER = "#ff824d"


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
    """Full-monitor click-through Tk overlay for Battlefield, Reserves Highlight, and Atlas Map."""

    def __init__(self, root: tk.Misc, theme: AppTheme | None = None):
        self.root = root
        self.theme = theme or get_theme("Vaal")
        self.win: tk.Toplevel | None = None
        self.canvas: tk.Canvas | None = None
        self._visible = False
        self._mode: str = "battlefield"  # "battlefield" | "reserves_highlight" | "reserves_saved" | "atlas_map"
        self._photos: list[ImageTk.PhotoImage] = []
        self._monitor: dict[str, int] | None = None
        self._last_report: SolveReport | None = None
        self._last_scan: ScanResult | None = None
        self._last_loadout: LoadoutRecommendation | None = None
        self._last_pool: list[Squad] = []
        self._last_saved_counts: tuple[int, int] = (0, 0)
        self._last_hotkeys: dict[str, str] = {"scan": "F7", "toggle_overlay": "F8"}

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def mode(self) -> str:
        return self._mode

    def set_theme(self, theme: AppTheme):
        self.theme = theme
        if self._visible:
            self.show_existing()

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

    def _begin_frame(self, monitor: dict[str, int] | None, hotkeys: dict[str, str] | None) -> tuple[tk.Canvas, int, int, float]:
        if monitor is None:
            monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        self._monitor = dict(monitor)
        if hotkeys:
            self._last_hotkeys = dict(hotkeys)
        self._ensure_window(self._monitor)
        assert self.win is not None and self.canvas is not None
        self.win.deiconify()
        make_click_through(self.win, no_activate=True)
        self._visible = True
        c = self.canvas
        c.delete("all")
        self._photos.clear()
        w = int(self._monitor["width"])
        h = int(self._monitor["height"])
        return c, w, h, h / REFERENCE_H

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
        if self._monitor is None:
            return
        if self._mode == "reserves_highlight" and self._last_loadout is not None:
            self.render_reserves_highlight(self._last_loadout, self._last_pool, self._monitor, hotkeys=self._last_hotkeys)
        elif self._mode == "reserves_saved":
            self.render_reserves_saved(self._last_saved_counts[0], self._last_saved_counts[1], self._monitor, hotkeys=self._last_hotkeys)
        elif self._mode == "atlas_map" and self._last_loadout is not None:
            self.render_atlas_summary(self._last_loadout, self._last_pool, self._monitor, hotkeys=self._last_hotkeys)
        elif self._last_report is not None:
            self.render(self._last_report, self._last_scan, self._monitor, hotkeys=self._last_hotkeys)

    def _draw_top_hud(self, c: tk.Canvas, scale: float, title_line: str, sub_line: str, accent_col: str):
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
            fill=accent_col, outline="",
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

    # ── Mode 1: Battlefield Placement Guide ──────────────────────────────────

    def render(
        self,
        report: SolveReport,
        scan: ScanResult | None,
        monitor: dict[str, int] | None,
        *,
        hotkeys: dict[str, str] | None = None,
    ):
        """Paint optimal placements, roster-to-slot tags, synergy links, and outcome banner."""
        self._mode = "battlefield"
        self._last_report = report
        self._last_scan = scan
        c, w, h, scale = self._begin_frame(monitor, hotkeys)

        if scan is not None and scan.player_centers:
            p_centers = scan.player_centers
        else:
            p_centers = tuple(ref_center_to_screen(rx, ry, w, h) for rx, ry in PLAYER_SLOT_REF_CENTERS)

        best: BattleResult = report.best
        current_player_grid = scan.player_grid() if scan is not None else [None] * NUM_SLOTS

        # 1. Draw subtle golden synergy lines between allied buffer -> buffed slots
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

            tag_text = f"{SHORT_SLOT_LABELS[slot]} \u2713" if already_placed else SHORT_SLOT_LABELS[slot]
            pill_y = cy - badge_sz * 0.5 - 12 * scale
            pw = max(24, int(round(28 * scale)))
            ph = max(10, int(round(10 * scale)))
            c.create_rectangle(cx - pw, pill_y - ph, cx + pw, pill_y + ph, fill="#110e10", outline=ring, width=2)
            c.create_text(
                cx, pill_y, text=tag_text, fill=ring,
                font=("Segoe UI", max(8, int(round(9 * scale))), "bold"),
            )

            oc = best.player_outcomes.get(slot)
            sub_y = cy + badge_sz * 0.5 + 13 * scale
            label_name = sq.display_name
            short_name = label_name if len(label_name) <= 18 else label_name[:16] + ".."
            line1 = f"{short_name} ({sq.count:,})"
            box_w = max(72, int(round((len(line1) * 3.8 + 14) * scale)))
            box_h = max(10, int(round(11 * scale)))
            c.create_rectangle(cx - box_w, sub_y - box_h, cx + box_w, sub_y + box_h, fill="#130f12", outline=ring, width=1)
            c.create_text(
                cx, sub_y, text=line1, fill="#f8efe4",
                font=("Segoe UI", max(8, int(round(8.5 * scale))), "bold"),
            )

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

        # 3. Paint crisp destination pills ("-> F1", "-> B3") right onto the bottom-left Roster Tray cards
        roster_boxes = [
            ref_roster_box_to_screen(x0, y0, x1, y1, w, h)
            for (y0, y1) in ROSTER_ROWS_REF_Y
            for (x0, x1) in ROSTER_COLS_REF_X
        ]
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
            c.create_rectangle(x0 + 1, y0 + 1, x1 - 1, y1 - 1, outline=col, width=2)
            pw = max(22, int(round(24 * scale)))
            ph = max(10, int(round(10 * scale)))
            px, py = x0 + pw + 3, y0 + ph + 3
            c.create_rectangle(px - pw, py - ph, px + pw, py + ph, fill="#120e10", outline=col, width=2)
            c.create_text(
                px, py, text=f"\u2192 {SHORT_SLOT_LABELS[target_slot]}", fill=col,
                font=("Segoe UI", max(8, int(round(9 * scale))), "bold"),
            )

        # 4. Top-left compact summary HUD pill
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
        self._draw_top_hud(c, scale, title_line, sub_line, status_col)

    # ── Mode 2: Reserves Highlight Overlay (over NEW3 Army & Reserves modal) ─

    def render_reserves_highlight(
        self,
        loadout: LoadoutRecommendation,
        pool: list[Squad],
        monitor: dict[str, int] | None,
        *,
        hotkeys: dict[str, str] | None = None,
    ):
        """Highlight which Reserve cards to TAKE and which YOUR ARMY cards to KEEP or SWAP OUT."""
        self._mode = "reserves_highlight"
        self._last_loadout = loadout
        self._last_pool = list(pool)
        c, w, h, scale = self._begin_frame(monitor, hotkeys)

        army_boxes = reserves_army_boxes_for_screen(w, h)
        res_boxes = reserves_pool_boxes_for_screen(w, h)

        # 1. Highlight RESERVE TROOPS cards to TAKE (bright glowing emerald frame + crisp TAKE pill!)
        for res_idx, target_slot in sorted(loadout.take_reserves.items()):
            if not (0 <= res_idx < len(res_boxes)):
                continue
            x0, y0, x1, y1 = res_boxes[res_idx]
            # Outer dark contrast halo + glowing emerald double border
            c.create_rectangle(x0 - 2, y0 - 2, x1 + 2, y1 + 2, outline="#081a10", width=max(4, int(round(5 * scale))))
            c.create_rectangle(x0 - 1, y0 - 1, x1 + 1, y1 + 1, outline=_TAKE_GREEN, width=max(3, int(round(3.5 * scale))))
            c.create_rectangle(x0 + 3, y0 + 3, x1 - 3, y1 - 3, outline="#b8ffda", width=1)

            # Top banner pill: "TAKE -> I-1" straddling top edge so portrait face & count stay visible
            dst_army = loadout.reserve_to_army_slot.get(res_idx)
            tag_txt = f"TAKE \u2192 {_ROSTER_CODES[dst_army]}" if (dst_army is not None and 0 <= dst_army < len(_ROSTER_CODES)) else f"TAKE ({SHORT_SLOT_LABELS[target_slot]})"
            cx = (x0 + x1) * 0.5
            ph = max(9, int(round(9 * scale)))
            py = y0 + int(round(4 * scale))
            c.create_rectangle(x0 + 1, py - ph, x1 - 1, py + ph, fill="#0b2416", outline=_TAKE_GREEN, width=2)
            c.create_text(
                cx, py, text=tag_txt, fill=_TAKE_GREEN,
                font=("Segoe UI", max(7, int(round(8.0 * scale))), "bold"),
            )

        # 2. Tag YOUR ARMY cards: KEEP (soft green check) vs SWAP OUT (warm amber dashed border)
        for army_idx, target_slot in sorted(loadout.keep_army.items()):
            if not (0 <= army_idx < len(army_boxes)):
                continue
            x0, y0, x1, y1 = army_boxes[army_idx]
            c.create_rectangle(x0, y0, x1, y1, outline=_KEEP_TEAL, width=max(2, int(round(2.5 * scale))))
            ph = max(8, int(round(8.5 * scale)))
            pw = max(28, int(round(32 * scale)))
            px = (x0 + x1) * 0.5
            py = y0 + int(round(4 * scale))
            c.create_rectangle(px - pw, py - ph, px + pw, py + ph, fill="#0c1f19", outline=_KEEP_TEAL, width=1)
            c.create_text(
                px, py, text="\u2713 KEEP", fill=_KEEP_TEAL,
                font=("Segoe UI", max(7, int(round(7.6 * scale))), "bold"),
            )

        for army_idx in loadout.swap_out_army:
            if not (0 <= army_idx < len(army_boxes)):
                continue
            x0, y0, x1, y1 = army_boxes[army_idx]
            c.create_rectangle(x0, y0, x1, y1, outline=_SWAP_AMBER, width=max(2, int(round(2.5 * scale))), dash=(6, 4))
            ph = max(8, int(round(8.5 * scale)))
            py = y0 + int(round(4 * scale))
            c.create_rectangle(x0 + 3, py - ph, x1 - 3, py + ph, fill="#29120c", outline=_SWAP_AMBER, width=1)
            c.create_text(
                (x0 + x1) * 0.5, py, text="\u21c4 SWAP OUT", fill=_SWAP_AMBER,
                font=("Segoe UI", max(7, int(round(7.6 * scale))), "bold"),
            )

        # 3. Top-left floating summary HUD (never overlaps YOUR ARMY or RESERVE TROOPS)
        best = loadout.report.best
        take_n = len(loadout.take_reserves)
        swap_n = len(loadout.swap_out_army)
        outcome_word = "VICTORY" if best.victory else "DEFEAT"
        accent = _TAKE_GREEN if best.victory else self.theme.red

        save_txt = ""
        if loadout.current_army_report is not None:
            saved_p = loadout.current_army_report.best.player_lost_power - best.player_lost_power
            saved_g = loadout.current_army_report.best.player_lost_gold - best.player_lost_gold
            if saved_p > 0:
                save_txt = f"  \u2022  Saves +{saved_p:,} Pwr (+{saved_g:,}g)"

        if take_n == 0:
            action_txt = "YOUR CURRENT ARMY IS ALREADY OPTIMAL! (0 swaps needed)"
        else:
            action_txt = f"TAKE {take_n} GREEN Reserve card{'s' if take_n != 1 else ''}  \u2022  SWAP OUT {swap_n} AMBER Army card{'s' if swap_n != 1 else ''}"

        hk_scan = self._last_hotkeys.get("scan", "F7")
        hk_hide = self._last_hotkeys.get("toggle_overlay", "F8")
        title_line = f"VAALBATTLES  \u2022  MAP LOADOUT: {outcome_word}  (Power {loadout.selected_power:,}){save_txt}"
        sub_line = f"{action_txt}   |   [{hk_scan}] Rescan   [{hk_hide}] Hide"
        self._draw_top_hud(c, scale, title_line, sub_line, accent)

    def render_reserves_saved(
        self,
        active_count: int,
        reserve_count: int,
        monitor: dict[str, int] | None,
        *,
        hotkeys: dict[str, str] | None = None,
    ):
        """Show a clean confirmation banner when the player scans Reserves before picking an Atlas Map."""
        self._mode = "reserves_saved"
        self._last_saved_counts = (active_count, reserve_count)
        c, _w, _h, scale = self._begin_frame(monitor, hotkeys)
        hk_scan = self._last_hotkeys.get("scan", "F7")
        hk_hide = self._last_hotkeys.get("toggle_overlay", "F8")
        title_line = f"VAALBATTLES  \u2022  RESERVES SAVED  ({active_count} Active + {reserve_count} Reserves = {active_count + reserve_count} Squads)"
        sub_line = f"Next: click any Atlas Map node and press [{hk_scan}] — recommended Reserves will glow green here!   [{hk_hide}] Hide"
        self._draw_top_hud(c, scale, title_line, sub_line, _TAKE_GREEN)

    # ── Mode 3: Atlas Map Node Summary Overlay (beside NEW4 popup) ───────────

    def render_atlas_summary(
        self,
        loadout: LoadoutRecommendation,
        pool: list[Squad],
        monitor: dict[str, int] | None,
        *,
        has_reserves: bool = True,
        hotkeys: dict[str, str] | None = None,
    ):
        """Paint a clean dark Vaal recommendation card right beside the Atlas Map Node popup."""
        self._mode = "atlas_map"
        self._last_loadout = loadout
        self._last_pool = list(pool)
        c, w, h, scale = self._begin_frame(monitor, hotkeys)

        best = loadout.report.best
        t = self.theme
        hk_scan = self._last_hotkeys.get("scan", "F7")
        hk_hide = self._last_hotkeys.get("toggle_overlay", "F8")

        # Index pool squads by (source, idx) for crisp display
        pool_by_res = {sq.reserve_index: sq for sq in pool if sq.source == "reserve" and sq.reserve_index >= 0}
        pool_by_army = {sq.roster_index: sq for sq in pool if sq.source == "army" and sq.roster_index >= 0}

        lines: list[tuple[str, str, bool]] = []  # (text, color, is_bold)
        req_str = ""
        if loadout.required_power > 0:
            chk = "\u2713" if loadout.meets_required_power else "\u2717 BELOW REQ"
            req_str = f"  (Req: {loadout.required_power:,} {chk})"
        lines.append((
            f"Team Power: {loadout.selected_power:,}{req_str}",
            _TAKE_GREEN if loadout.meets_required_power else t.red,
            True,
        ))
        loss_str = f"Est. Losses: {best.player_permanent_losses} troops (-{best.player_lost_power:,} Pwr / -{best.player_lost_gold:,}g)"
        lines.append((loss_str, t.text, False))

        if loadout.current_army_report is not None:
            saved_p = loadout.current_army_report.best.player_lost_power - best.player_lost_power
            saved_g = loadout.current_army_report.best.player_lost_gold - best.player_lost_gold
            if saved_p > 0:
                lines.append((f"Saves +{saved_p:,} Power (+{saved_g:,}g) vs Current Army!", t.gold, True))

        if not has_reserves:
            lines.append(("", t.muted, False))
            lines.append((f"Tip: Open Reserves tab & press [{hk_scan}] once to scan", t.gold, True))
            lines.append(("all your Reserves for optimal squad recommendations.", t.muted, False))
        elif not loadout.take_reserves:
            lines.append(("", t.muted, False))
            lines.append(("\u2713 Your current Active Army is already optimal!", _TAKE_GREEN, True))
            lines.append(("No Reserve swaps needed — go straight to Battle!", t.muted, False))
        else:
            lines.append(("", t.muted, False))
            lines.append((f"TAKE FROM RESERVES ({len(loadout.take_reserves)}):", _TAKE_GREEN, True))
            for res_idx, target_slot in sorted(loadout.take_reserves.items()):
                sq = pool_by_res.get(res_idx)
                if sq is None:
                    continue
                r_num, c_num = divmod(res_idx, 4)
                dst_a = loadout.reserve_to_army_slot.get(res_idx)
                dst_txt = f"\u2192 {_ROSTER_CODES[dst_a]}" if (dst_a is not None and 0 <= dst_a < len(_ROSTER_CODES)) else f"\u2192 {SHORT_SLOT_LABELS[target_slot]}"
                lines.append((f"  Row {r_num + 1}, Col {c_num + 1}: {sq.display_name} ({sq.count:,}) {dst_txt}", "#d8ffe8", False))

            if loadout.swap_out_army:
                lines.append(("", t.muted, False))
                lines.append((f"SWAP OUT OF YOUR ARMY ({len(loadout.swap_out_army)}):", _SWAP_AMBER, True))
                for a_idx in loadout.swap_out_army:
                    sq = pool_by_army.get(a_idx)
                    if sq is None:
                        continue
                    lines.append((f"  {_ROSTER_CODES[a_idx]}: {sq.display_name} ({sq.count:,})", "#ffd8c4", False))

            lines.append(("", t.muted, False))
            lines.append(("Open Reserves tab — cards will highlight automatically!", _TAKE_GREEN, True))

        # Place card neatly to the right of the centered Atlas Map Node popup (never covers the map popup!)
        card_w = int(round(410 * scale))
        line_h = int(round(19 * scale))
        hdr_h = int(round(36 * scale))
        ftr_h = int(round(24 * scale))
        card_h = hdr_h + len(lines) * line_h + ftr_h + int(round(16 * scale))

        card_x = int(round(w * 0.5 + 224 * scale))
        if card_x + card_w > w - 16:
            card_x = max(16, w - card_w - 16)
        card_y = int(round(max(80 * scale, min(h - card_h - 40 * scale, 390 * scale))))

        status_col = _TAKE_GREEN if best.victory else t.red
        outcome_word = "VICTORY" if best.victory else "DEFEAT"

        # Card body + glowing border + header strip
        c.create_rectangle(
            card_x, card_y, card_x + card_w, card_y + card_h,
            fill=t.panel, outline=t.accent, width=2,
        )
        c.create_rectangle(
            card_x, card_y, card_x + card_w, card_y + hdr_h,
            fill=t.panel_2, outline="",
        )
        c.create_rectangle(
            card_x, card_y, card_x + int(round(6 * scale)), card_y + card_h,
            fill=status_col, outline="",
        )
        c.create_text(
            card_x + int(round(16 * scale)), card_y + int(round(18 * scale)),
            anchor="w", text="VAALBATTLES  \u2022  MAP LOADOUT", fill=t.accent_hi,
            font=("Segoe UI", max(8, int(round(9.5 * scale))), "bold"),
        )
        c.create_text(
            card_x + card_w - int(round(14 * scale)), card_y + int(round(18 * scale)),
            anchor="e", text=outcome_word, fill=status_col,
            font=("Segoe UI", max(9, int(round(10 * scale))), "bold"),
        )

        # Body lines
        cur_y = card_y + hdr_h + int(round(12 * scale))
        for txt, col, bold in lines:
            if txt:
                c.create_text(
                    card_x + int(round(16 * scale)), cur_y,
                    anchor="w", text=txt, fill=col,
                    font=("Segoe UI", max(7, int(round(8.3 * scale))), "bold" if bold else "normal"),
                )
            cur_y += line_h

        # Footer hotkey hint
        c.create_text(
            card_x + int(round(16 * scale)), card_y + card_h - int(round(12 * scale)),
            anchor="w", text=f"[{hk_scan}] Rescan   |   [{hk_hide}] Hide Overlay",
            fill=t.muted, font=("Segoe UI", max(7, int(round(7.5 * scale)))),
        )
