"""Click-through transparent visual overlay painted directly over PoE2 screens.

Supports three live overlay modes:
  1. Battlefield placement guide (2x4 glowing circles, synergy lines, Siege Weapon badge, roster -> slot tags)
  2. Reserves highlight overlay (constantly rotating VaalAuras 'Glow 2' aura on TAKE cards + KEEP / SWAP OUT)
  3. Atlas Map preview card (recommended loadout & Reserve swaps anchored beside the map popup anywhere on screen)
"""

from __future__ import annotations

import ctypes
import math
import sys
import time
import tkinter as tk
from typing import Callable

from PIL import Image, ImageDraw, ImageTk

from vb_assets import open_asset_image, resolve_asset
from vb_config import APP_DIR, DATA_DIR
from vb_effect_glow import EFFECT_GLOW_FPS, glow2_frame_index, glow2_premultiplied_bgra, glow2_rgba_image
from vb_scanner import (
    ENEMY_SLOT_REF_CENTERS,
    PLAYER_SLOT_REF_CENTERS,
    REFERENCE_H,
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
    LiveBattleUpdate,
    LoadoutRecommendation,
    NUM_COLS,
    NUM_SLOTS,
    SHORT_SLOT_LABELS,
    SolveReport,
    Squad,
)
from vb_theme import AppTheme, TRANSPARENT_KEY, get_theme, hex_to_rgba
from vb_troops import ARTWORK_REL, load_portrait_pil
from vb_win32 import format_catapult_keys_hint, make_click_through, make_draggable_overlay

OVERLAY_POSITION_KEYS: tuple[str, ...] = ("atlas_card", "top_hud", "live_battle_hud")


def sanitize_overlay_positions(raw: object) -> dict[str, list[float]]:
    """Validate saved normalized (rx, ry) overlay card positions in [0.0, 1.0]."""
    out: dict[str, list[float]] = {}
    if not isinstance(raw, dict):
        return out
    for key in OVERLAY_POSITION_KEYS:
        val = raw.get(key)
        if not isinstance(val, (list, tuple)) or len(val) != 2:
            continue
        try:
            rx = float(val[0])
            ry = float(val[1])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(rx) and math.isfinite(ry)):
            continue
        out[key] = [round(max(0.0, min(1.0, rx)), 5), round(max(0.0, min(1.0, ry)), 5)]
    return out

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
_TAKE_GLOW_RGB = (61, 245, 139)
_KEEP_TEAL = "#3df58b"
_SWAP_AMBER = "#ff824d"
_SWAP_RED = "#ff3b5c"
_SWAP_RED_RGB = (255, 55, 82)
_SIEGE_GOLD = "#f5c249"
_FOCUS_RED = "#ff3b5c"


def _fmt_sims_short(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    return f"{n // 1000}k" if n >= 1000 else str(n)

_IS_WIN = sys.platform == "win32"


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


def _siege_badge_photo(size: int, ring_color: str, master: tk.Misc) -> ImageTk.PhotoImage:
    """Create a circular Siege Weapon badge icon from packed artwork (with clean drawn fallback)."""
    pad = 4
    total = size + pad * 2
    img = Image.new("RGBA", (total, total), (0, 0, 0, 0))
    asset = resolve_asset(f"{ARTWORK_REL}/siege_trebuchet.png", APP_DIR, DATA_DIR)
    if asset:
        with open_asset_image(asset) as im:
            art = im.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    else:
        art = Image.new("RGBA", (size, size), (48, 36, 24, 255))
        d = ImageDraw.Draw(art)
        d.line((size * 0.2, size * 0.75, size * 0.8, size * 0.75), fill=(245, 194, 73, 255), width=3)
        d.line((size * 0.3, size * 0.75, size * 0.72, size * 0.25), fill=(245, 194, 73, 255), width=3)

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((1, 1, size - 2, size - 2), fill=255)
    img.paste(art, (pad, pad), mask)

    draw = ImageDraw.Draw(img)
    r, g, b, _ = hex_to_rgba(ring_color)
    draw.ellipse((1, 1, total - 2, total - 2), outline=(18, 14, 10, 255), width=4)
    draw.ellipse((2, 2, total - 3, total - 3), outline=(r, g, b, 255), width=3)
    return ImageTk.PhotoImage(img, master=master)


class _Win32LayeredGlowCard:
    """Hardware-composited per-pixel alpha Win32 layered window for smooth 30 FPS VaalAuras Glow 2."""

    def __init__(
        self,
        owner_hwnd: int,
        x: int,
        y: int,
        width: int,
        height: int,
        color: tuple[int, int, int],
        *,
        reverse: bool = False,
    ):
        self.x = int(x)
        self.y = int(y)
        self.width = max(16, int(width))
        self.height = max(16, int(height))
        self.color = color
        self.reverse = bool(reverse)
        self._hwnd = None
        self._dc = None
        self._bitmap = None
        self._old_obj = None
        self._bits = None
        self._shown = False
        self._create(owner_hwnd)

    def _create(self, owner_hwnd: int):
        if not _IS_WIN:
            return
        user, gdi = ctypes.windll.user32, ctypes.windll.gdi32
        ptr = ctypes.c_void_p
        gdi.CreateCompatibleDC.restype = ptr
        gdi.CreateDIBSection.restype = ptr
        gdi.SelectObject.restype = ptr
        user.CreateWindowExW.restype = ptr

        dc = ptr(gdi.CreateCompatibleDC(None))
        if not dc:
            return
        header = (ctypes.c_int32 * 10)(40, self.width, -self.height, (32 << 16) | 1)
        bits = ptr()
        bitmap = ptr(gdi.CreateDIBSection(dc, header, 0, ctypes.byref(bits), None, 0))
        if not bitmap or not bits:
            gdi.DeleteDC(dc)
            return
        old_obj = ptr(gdi.SelectObject(dc, bitmap))
        # WS_EX_LAYERED (0x80000) | WS_EX_TRANSPARENT (0x20) | WS_EX_TOOLWINDOW (0x80) | WS_EX_TOPMOST (0x8) | WS_EX_NOACTIVATE (0x08000000)
        ex_style = 0x080800A8
        hwnd = ptr(user.CreateWindowExW(
            ex_style, "STATIC", None, 0x80000000,
            self.x, self.y, self.width, self.height,
            ptr(owner_hwnd) if owner_hwnd else None, None, None, None,
        ))
        if not hwnd:
            gdi.SelectObject(dc, old_obj)
            gdi.DeleteObject(bitmap)
            gdi.DeleteDC(dc)
            return
        self._dc = dc
        self._bitmap = bitmap
        self._old_obj = old_obj
        self._bits = bits
        self._hwnd = hwnd

    @property
    def valid(self) -> bool:
        return self._hwnd is not None and self._bits is not None

    def update_frame(self, frame: int, *, show: bool = True):
        if not self.valid:
            return
        buf = glow2_premultiplied_bgra(self.width, self.height, self.color, frame, reverse=self.reverse)
        ctypes.memmove(self._bits, buf, len(buf))
        user = ctypes.windll.user32
        pt_dst = (ctypes.c_long * 2)(self.x, self.y)
        size = (ctypes.c_long * 2)(self.width, self.height)
        pt_src = (ctypes.c_long * 2)(0, 0)
        blend = (ctypes.c_ubyte * 4)(0, 0, 255, 1)  # AC_SRC_OVER, alpha=255, AC_SRC_ALPHA=1
        user.UpdateLayeredWindow(self._hwnd, None, pt_dst, size, self._dc, pt_src, 0, blend, 2)
        if show and not self._shown:
            # HWND_TOPMOST=-1, SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE|SWP_SHOWWINDOW = 0x0053
            user.SetWindowPos(self._hwnd, -1, 0, 0, 0, 0, 0x0053)
            self._shown = True

    def set_visible(self, visible: bool):
        if not self.valid:
            return
        user = ctypes.windll.user32
        if visible:
            user.SetWindowPos(self._hwnd, -1, 0, 0, 0, 0, 0x0053)
            self._shown = True
        else:
            # SWP_NOMOVE|SWP_NOSIZE|SWP_NOZORDER|SWP_NOACTIVATE|SWP_HIDEWINDOW = 0x0097
            user.SetWindowPos(self._hwnd, 0, 0, 0, 0, 0, 0x0097)
            self._shown = False

    def destroy(self):
        if not _IS_WIN:
            return
        user, gdi = ctypes.windll.user32, ctypes.windll.gdi32
        if self._hwnd is not None:
            try:
                user.DestroyWindow(self._hwnd)
            except Exception:
                pass
            self._hwnd = None
        if self._dc is not None:
            try:
                if self._old_obj is not None:
                    gdi.SelectObject(self._dc, self._old_obj)
                if self._bitmap is not None:
                    gdi.DeleteObject(self._bitmap)
                gdi.DeleteDC(self._dc)
            except Exception:
                pass
            self._dc = None
            self._bitmap = None
            self._old_obj = None
            self._bits = None
        self._shown = False


class BattlefieldOverlay:
    """Click-through full-monitor overlay plus draggable floating HUD cards for PoE2 screens."""

    def __init__(
        self,
        root: tk.Misc,
        theme: AppTheme | None = None,
        *,
        positions: dict[str, list[float]] | None = None,
        on_positions_changed: Callable[[dict[str, list[float]]], None] | None = None,
    ):
        self.root = root
        self.theme = theme or get_theme("Vaal")
        self.win: tk.Toplevel | None = None
        self.canvas: tk.Canvas | None = None
        self._hud_win: tk.Toplevel | None = None
        self._hud_canvas: tk.Canvas | None = None
        self._full_active = False
        self._hud_active = False
        self._visible = False
        self._fg_shown = True
        self._mode: str = "battlefield"  # "battlefield" | "reserves_highlight" | "reserves_saved" | "atlas_map" | "live_battle"
        self._photos: list[ImageTk.PhotoImage] = []
        self._monitor: dict[str, int] | None = None
        self._last_report: SolveReport | None = None
        self._last_scan: ScanResult | None = None
        self._last_loadout: LoadoutRecommendation | None = None
        self._last_live_update: LiveBattleUpdate | None = None
        self._last_pool: list[Squad] = []
        self._last_has_reserves: bool = True
        self._last_reserves_x_offset_ref: float = 0.0
        self._last_reserves_y_offset_ref: float = 0.0
        self._last_reserves_max_rows: int = 8
        self._last_reserves_scroll_dy_ref: float = 0.0
        self._last_saved_counts: tuple[int, int] = (0, 0)
        self._last_saved_scroll_flags: tuple[bool, bool, bool] = (False, False, False)
        self._last_hotkeys: dict[str, str] = {"scan": "F7", "toggle_overlay": "F8"}
        # Saved normalized (rx, ry) positions for draggable floating cards ("atlas_card", "top_hud", "live_battle_hud")
        self._positions: dict[str, list[float]] = sanitize_overlay_positions(positions)
        self._on_positions_changed = on_positions_changed
        self._hud_widget_key: str | None = None
        self._hud_x: int = 0
        self._hud_y: int = 0
        self._hud_w: int = 0
        self._hud_h: int = 0
        self._hud_geom: str | None = None
        self._drag_state: tuple[int, int, int, int, int, int, bool] | None = None
        # Rotating Glow 2 state (Win32 layered windows + Tk fallback canvas items)
        self._glow_cards: list[_Win32LayeredGlowCard] = []
        self._reusable_glow_cards: dict[tuple[int, int, int, int, tuple[int, int, int], bool], list[_Win32LayeredGlowCard]] = {}
        self._fallback_glow_items: list[tuple[int, int, int, tuple[int, int, int], bool]] = []  # (item_id, w, h, rgb, reverse)
        self._fallback_photos: dict[tuple[int, int, tuple[int, int, int], bool, int], ImageTk.PhotoImage] = {}
        self._glow_after_id: str | None = None
        self._last_glow_frame: int = -1
        self._last_geom: str | None = None
        self._live_hud_geom: str | None = None
        self._live_hud_items: dict[str, int] = {}
        self._live_hud_bar_bounds: tuple[int, int, int, int] = (0, 0, 0, 0)

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def mode(self) -> str:
        return self._mode

    def get_positions(self) -> dict[str, list[float]]:
        return {k: list(v) for k, v in self._positions.items()}

    def reset_positions(self, widget_key: str | None = None):
        if widget_key is None:
            if not self._positions:
                return
            self._positions.clear()
        else:
            if widget_key not in self._positions:
                return
            self._positions.pop(widget_key, None)
        self._live_hud_items.clear()
        self._live_hud_geom = None
        if self._on_positions_changed is not None:
            try:
                self._on_positions_changed(self.get_positions())
            except Exception:
                pass
        if self._visible:
            self.show_existing()

    def _resolve_hud_pos(
        self,
        widget_key: str,
        default_x: int,
        default_y: int,
        hud_w: int,
        hud_h: int,
        mon_w: int,
        mon_h: int,
    ) -> tuple[int, int]:
        if self._drag_state is not None and self._hud_widget_key == widget_key:
            x, y = self._hud_x, self._hud_y
        elif widget_key in self._positions:
            rx, ry = self._positions[widget_key]
            x = int(round(rx * mon_w))
            y = int(round(ry * mon_h))
        else:
            x, y = default_x, default_y
        x = max(0, min(max(0, mon_w - hud_w), int(x)))
        y = max(0, min(max(0, mon_h - hud_h), int(y)))
        return x, y

    def _ensure_hud_window(
        self,
        widget_key: str,
        monitor: dict[str, int],
        x: int,
        y: int,
        hud_w: int,
        hud_h: int,
    ) -> tk.Canvas:
        mon_left = int(monitor.get("left", 0))
        mon_top = int(monitor.get("top", 0))
        hud_w = max(80, int(hud_w))
        hud_h = max(40, int(hud_h))
        target_geom = f"{hud_w}x{hud_h}+{mon_left + x}+{mon_top + y}"
        created = False
        if self._hud_win is None or not self._hud_win.winfo_exists():
            win = tk.Toplevel(self.root)
            win.title("VaalBattles Overlay")
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg=self.theme.panel)
            canvas = tk.Canvas(win, bg=self.theme.panel, bd=0, highlightthickness=0, cursor="fleur")
            canvas.pack(fill="both", expand=True)
            canvas.bind("<ButtonPress-1>", self._on_hud_press)
            canvas.bind("<B1-Motion>", self._on_hud_drag)
            canvas.bind("<ButtonRelease-1>", self._on_hud_release)
            canvas.bind("<Double-Button-1>", self._on_hud_double_click)
            self._hud_win = win
            self._hud_canvas = canvas
            self._hud_geom = None
            created = True
        assert self._hud_win is not None and self._hud_canvas is not None
        self._hud_canvas.configure(bg=self.theme.panel)
        self._hud_win.configure(bg=self.theme.panel)
        was_hidden = (not self._hud_active) or (not self._fg_shown)
        if created or self._hud_geom != target_geom:
            self._hud_win.geometry(target_geom)
            self._hud_win.update_idletasks()
            self._hud_geom = target_geom
        if created or was_hidden:
            self._hud_win.deiconify()
        make_draggable_overlay(self._hud_win, no_activate=True)
        self._hud_widget_key = widget_key
        self._hud_x = int(x)
        self._hud_y = int(y)
        self._hud_w = hud_w
        self._hud_h = hud_h
        self._hud_active = True
        return self._hud_canvas

    def _on_hud_press(self, event):
        if not self._hud_active or self._hud_win is None:
            return
        self._drag_state = (
            int(event.x_root),
            int(event.y_root),
            int(self._hud_x),
            int(self._hud_y),
            int(self._hud_w),
            int(self._hud_h),
            False,
        )

    def _on_hud_drag(self, event):
        if self._drag_state is None or self._hud_win is None or not self._hud_win.winfo_exists():
            return
        sx, sy, ox, oy, hw, hh, moved = self._drag_state
        dx = int(event.x_root) - sx
        dy = int(event.y_root) - sy
        if not moved and (abs(dx) >= 2 or abs(dy) >= 2):
            moved = True
        mon = self._monitor or {"left": 0, "top": 0, "width": 1920, "height": 1080}
        mon_left = int(mon.get("left", 0))
        mon_top = int(mon.get("top", 0))
        mon_w = max(1, int(mon.get("width", 1920)))
        mon_h = max(1, int(mon.get("height", 1080)))
        nx = max(0, min(max(0, mon_w - hw), ox + dx))
        ny = max(0, min(max(0, mon_h - hh), oy + dy))
        self._drag_state = (sx, sy, ox, oy, hw, hh, moved)
        self._hud_x = nx
        self._hud_y = ny
        geom = f"{hw}x{hh}+{mon_left + nx}+{mon_top + ny}"
        self._hud_win.geometry(geom)
        self._hud_geom = geom
        if self._mode == "live_battle":
            self._live_hud_geom = geom

    def _on_hud_release(self, _event):
        state = self._drag_state
        self._drag_state = None
        if state is None or not state[6] or not self._hud_widget_key:
            return
        mon = self._monitor or {"width": 1920, "height": 1080}
        mon_w = max(1, int(mon.get("width", 1920)))
        mon_h = max(1, int(mon.get("height", 1080)))
        rx = round(max(0.0, min(1.0, self._hud_x / float(mon_w))), 5)
        ry = round(max(0.0, min(1.0, self._hud_y / float(mon_h))), 5)
        self._positions[self._hud_widget_key] = [rx, ry]
        if self._on_positions_changed is not None:
            try:
                self._on_positions_changed(self.get_positions())
            except Exception:
                pass

    def _on_hud_double_click(self, _event):
        self._drag_state = None
        if self._hud_widget_key and self._hud_widget_key in self._positions:
            self.reset_positions(self._hud_widget_key)

    def _hide_full_window(self):
        self._full_active = False
        if self.win is not None and self.win.winfo_exists():
            self.win.withdraw()

    def _hide_hud_window(self):
        self._hud_active = False
        self._drag_state = None
        if self._hud_win is not None and self._hud_win.winfo_exists():
            self._hud_win.withdraw()

    def set_theme(self, theme: AppTheme):
        self.theme = theme
        self._live_hud_items.clear()
        if self._visible:
            self.show_existing()

    def _clear_glow_cards(self):
        if self._glow_after_id is not None and self.root.winfo_exists():
            try:
                self.root.after_cancel(self._glow_after_id)
            except Exception:
                pass
        self._glow_after_id = None
        for card in self._glow_cards:
            card.destroy()
        self._glow_cards.clear()
        for bucket in self._reusable_glow_cards.values():
            for card in bucket:
                card.destroy()
        self._reusable_glow_cards.clear()
        self._fallback_glow_items.clear()
        self._fallback_photos.clear()
        self._last_glow_frame = -1

    def _stash_glow_cards_for_reuse(self):
        self._reusable_glow_cards.clear()
        for card in self._glow_cards:
            key = (card.x, card.y, card.width, card.height, card.color, card.reverse)
            self._reusable_glow_cards.setdefault(key, []).append(card)
        self._glow_cards.clear()
        self._fallback_glow_items.clear()
        self._fallback_photos.clear()

    def _discard_unused_stashed_glow_cards(self):
        for bucket in self._reusable_glow_cards.values():
            for card in bucket:
                card.destroy()
        self._reusable_glow_cards.clear()
        if not self._glow_cards and not self._fallback_glow_items:
            if self._glow_after_id is not None and self.root.winfo_exists():
                try:
                    self.root.after_cancel(self._glow_after_id)
                except Exception:
                    pass
            self._glow_after_id = None
            self._last_glow_frame = -1

    def _start_glow_animation(self):
        if not self._glow_cards and not self._fallback_glow_items:
            return
        if self._glow_after_id is not None:
            return
        self._last_glow_frame = -1
        self._tick_glow_animation()

    def _tick_glow_animation(self):
        self._glow_after_id = None
        if not self._visible or (not self._glow_cards and not self._fallback_glow_items):
            return
        if not self.root.winfo_exists():
            self._clear_glow_cards()
            return
        if self._fg_shown:
            frame = glow2_frame_index(time.monotonic())
            if frame != self._last_glow_frame:
                self._last_glow_frame = frame
                for card in self._glow_cards:
                    card.update_frame(frame, show=True)
                if self._fallback_glow_items and self.canvas is not None and self.canvas.winfo_exists():
                    for item_id, gw, gh, rgb, rev in self._fallback_glow_items:
                        key = (gw, gh, rgb, rev, frame)
                        ph = self._fallback_photos.get(key)
                        if ph is None:
                            img = glow2_rgba_image(gw, gh, rgb, frame, reverse=rev)
                            ph = ImageTk.PhotoImage(img, master=self.win)
                            self._fallback_photos[key] = ph
                        self.canvas.itemconfigure(item_id, image=ph)
        interval_ms = max(25, int(round(1000.0 / EFFECT_GLOW_FPS)))
        self._glow_after_id = self.root.after(interval_ms, self._tick_glow_animation)

    def _ensure_window(self, monitor: dict[str, int], *, geom: str | None = None):
        left = int(monitor.get("left", 0))
        top = int(monitor.get("top", 0))
        width = int(monitor.get("width", 1920))
        height = int(monitor.get("height", 1080))
        target_geom = geom or f"{width}x{height}+{left}+{top}"
        created = False
        if self.win is None or not self.win.winfo_exists():
            win = tk.Toplevel(self.root)
            win.title("VaalBattles Overlay")
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.attributes("-transparentcolor", TRANSPARENT_KEY)
            win.configure(bg=TRANSPARENT_KEY)
            canvas = tk.Canvas(win, bg=TRANSPARENT_KEY, bd=0, highlightthickness=0)
            canvas.pack(fill="both", expand=True)
            self.win = win
            self.canvas = canvas
            self._last_geom = None
            created = True
        if created or self._last_geom != target_geom:
            self.win.geometry(target_geom)
            self.win.update_idletasks()
            self._last_geom = target_geom
            make_click_through(self.win, no_activate=True)

    def _begin_frame(
        self, monitor: dict[str, int] | None, hotkeys: dict[str, str] | None, *, reuse_glow_cards: bool = False
    ) -> tuple[tk.Canvas, int, int, float]:
        if reuse_glow_cards and self._visible and self._fg_shown and self._glow_cards:
            self._stash_glow_cards_for_reuse()
        else:
            self._clear_glow_cards()
        self._live_hud_items.clear()
        self._live_hud_geom = None
        if monitor is None:
            monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        self._monitor = dict(monitor)
        if hotkeys:
            self._last_hotkeys = dict(hotkeys)
        was_hidden = (not self._full_active) or (not self._fg_shown)
        self._ensure_window(self._monitor)
        assert self.win is not None and self.canvas is not None
        if was_hidden:
            self.win.deiconify()
            make_click_through(self.win, no_activate=True)
        self._full_active = True
        self._visible = True
        self._fg_shown = True
        c = self.canvas
        c.delete("all")
        self._photos.clear()
        w = int(self._monitor["width"])
        h = int(self._monitor["height"])
        return c, w, h, h / REFERENCE_H

    def set_foreground_shown(self, shown: bool):
        """Temporarily withdraw/restore active overlay windows and Win32 Glow 2 cards on PoE2 alt-tab."""
        if not self._visible:
            return
        if shown == self._fg_shown:
            return
        self._fg_shown = shown
        if self._full_active and self.win is not None and self.win.winfo_exists():
            if shown:
                self.win.deiconify()
                make_click_through(self.win, no_activate=True)
            else:
                self.win.withdraw()
        if self._hud_active and self._hud_win is not None and self._hud_win.winfo_exists():
            if shown:
                self._hud_win.deiconify()
                make_draggable_overlay(self._hud_win, no_activate=True)
            else:
                self._drag_state = None
                self._hud_win.withdraw()
        for card in self._glow_cards:
            card.set_visible(shown)

    def hide(self):
        self._visible = False
        self._fg_shown = False
        self._clear_glow_cards()
        self._live_hud_items.clear()
        self._live_hud_geom = None
        self._hide_full_window()
        self._hide_hud_window()

    def destroy(self):
        self._visible = False
        self._fg_shown = False
        self._full_active = False
        self._hud_active = False
        self._drag_state = None
        self._clear_glow_cards()
        self._live_hud_items.clear()
        self._live_hud_geom = None
        self._last_geom = None
        self._hud_geom = None
        if self.win is not None and self.win.winfo_exists():
            self.win.destroy()
        if self._hud_win is not None and self._hud_win.winfo_exists():
            self._hud_win.destroy()
        self.win = None
        self.canvas = None
        self._hud_win = None
        self._hud_canvas = None
        self._photos.clear()

    def show_existing(self):
        if self._monitor is None:
            return
        if self._mode == "reserves_highlight" and self._last_loadout is not None:
            self.render_reserves_highlight(
                self._last_loadout,
                self._last_pool,
                self._monitor,
                hotkeys=self._last_hotkeys,
                reserves_x_offset_ref=self._last_reserves_x_offset_ref,
                reserves_y_offset_ref=self._last_reserves_y_offset_ref,
                reserves_max_rows=self._last_reserves_max_rows,
                reserves_scroll_dy_ref=self._last_reserves_scroll_dy_ref,
            )
        elif self._mode == "reserves_saved":
            sb_has, sb_up, sb_dn = self._last_saved_scroll_flags
            self.render_reserves_saved(
                self._last_saved_counts[0],
                self._last_saved_counts[1],
                self._monitor,
                hotkeys=self._last_hotkeys,
                has_scrollbar=sb_has,
                scroll_has_above=sb_up,
                scroll_has_below=sb_dn,
            )
        elif self._mode == "atlas_map" and self._last_loadout is not None:
            self.render_atlas_summary(
                self._last_loadout,
                self._last_pool,
                self._monitor,
                scan=self._last_scan,
                has_reserves=self._last_has_reserves,
                hotkeys=self._last_hotkeys,
            )
        elif self._mode == "live_battle" and self._last_live_update is not None:
            self.render_live_battle(self._last_live_update, self._monitor, hotkeys=self._last_hotkeys)
        elif self._last_report is not None:
            self.render(self._last_report, self._last_scan, self._monitor, hotkeys=self._last_hotkeys)

    def _draw_top_hud(self, _c: tk.Canvas | None, scale: float, title_line: str, sub_line: str, accent_col: str):
        mon = self._monitor or {"left": 0, "top": 0, "width": 1920, "height": 1080}
        mon_w = int(mon.get("width", 1920))
        mon_h = int(mon.get("height", 1080))
        hud_w = min(
            max(160, mon_w - 16),
            int(round(max(490, len(title_line) * 6.8 + 58, len(sub_line) * 5.6 + 58) * scale)),
        )
        hud_h = int(round(62 * scale))
        def_x = int(round(22 * scale))
        def_y = int(round(20 * scale))
        hud_x, hud_y = self._resolve_hud_pos("top_hud", def_x, def_y, hud_w, hud_h, mon_w, mon_h)
        hc = self._ensure_hud_window("top_hud", mon, hud_x, hud_y, hud_w, hud_h)
        hc.delete("all")
        hc.create_rectangle(
            1, 1, hud_w - 1, hud_h - 1,
            fill=self.theme.panel, outline=self.theme.accent, width=2,
        )
        hc.create_rectangle(
            1, 1, max(4, int(round(6 * scale))), hud_h - 1,
            fill=accent_col, outline="",
        )
        hc.create_text(
            int(round(16 * scale)), int(round(20 * scale)),
            anchor="w", text=title_line, fill=self.theme.text,
            font=("Segoe UI", max(8, int(round(9.5 * scale))), "bold"),
        )
        hc.create_text(
            int(round(16 * scale)), int(round(44 * scale)),
            anchor="w", text=sub_line, fill=self.theme.muted,
            font=("Segoe UI", max(7, int(round(8 * scale)))),
        )
        # Subtle 6-dot drag grip on right edge
        gx = hud_w - int(round(16 * scale))
        gy0 = int(round(21 * scale))
        dot_r = max(1, int(round(1.5 * scale)))
        for row in range(3):
            for col in range(2):
                dx = gx + col * int(round(5 * scale))
                dy = gy0 + row * int(round(6 * scale))
                hc.create_oval(dx - dot_r, dy - dot_r, dx + dot_r, dy + dot_r, fill=self.theme.muted, outline="")

    def _attach_glow2_card(
        self,
        c: tk.Canvas,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        scale: float,
        color: tuple[int, int, int],
        *,
        reverse: bool = False,
    ):
        """Attach a constantly rotating VaalAuras 'Glow 2' border onto one card rectangle."""
        pad = max(4, int(round(5 * scale)))
        gw = max(24, (x1 - x0) + pad * 2)
        gh = max(24, (y1 - y0) + pad * 2)
        mon_left = int(self._monitor.get("left", 0)) if self._monitor else 0
        mon_top = int(self._monitor.get("top", 0)) if self._monitor else 0

        if _IS_WIN and self.win is not None and self.win.winfo_exists():
            gx = mon_left + x0 - pad
            gy = mon_top + y0 - pad
            gkey = (gx, gy, gw, gh, color, bool(reverse))
            bucket = self._reusable_glow_cards.get(gkey)
            if bucket:
                reused = bucket.pop()
                if not bucket:
                    self._reusable_glow_cards.pop(gkey, None)
                if reused.valid:
                    self._glow_cards.append(reused)
                    return
            owner = ctypes.windll.user32.GetAncestor(self.win.winfo_id(), 2) or self.win.winfo_id()
            card = _Win32LayeredGlowCard(owner, gx, gy, gw, gh, color, reverse=reverse)
            if card.valid:
                card.update_frame(glow2_frame_index(time.monotonic()), show=True)
                self._glow_cards.append(card)
                return

        # Cross-platform / fallback Tk canvas glow item
        img = glow2_rgba_image(gw, gh, color, glow2_frame_index(time.monotonic()), reverse=reverse)
        ph = ImageTk.PhotoImage(img, master=self.win)
        self._photos.append(ph)
        item_id = c.create_image((x0 + x1) * 0.5, (y0 + y1) * 0.5, image=ph)
        self._fallback_glow_items.append((item_id, gw, gh, color, bool(reverse)))

    # ── Mode 1: Battlefield Placement Guide ──────────────────────────────────

    def render(
        self,
        report: SolveReport,
        scan: ScanResult | None,
        monitor: dict[str, int] | None,
        *,
        hotkeys: dict[str, str] | None = None,
    ):
        """Paint optimal placements, Siege Weapon backline slot, roster tags, synergy lines, and outcome banner."""
        self._mode = "battlefield"
        self._last_report = report
        self._last_scan = scan
        c, w, h, scale = self._begin_frame(monitor, hotkeys)

        if scan is not None and scan.player_centers:
            p_centers = scan.player_centers
            e_centers = scan.enemy_centers or tuple(ref_center_to_screen(rx, ry, w, h) for rx, ry in ENEMY_SLOT_REF_CENTERS)
        else:
            p_centers = tuple(ref_center_to_screen(rx, ry, w, h) for rx, ry in PLAYER_SLOT_REF_CENTERS)
            e_centers = tuple(ref_center_to_screen(rx, ry, w, h) for rx, ry in ENEMY_SLOT_REF_CENTERS)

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

        # 2b. If Siege Weapon is active, draw a dedicated golden SIEGE WEAPON guide at best.siege_slot!
        if 0 <= best.siege_slot < NUM_SLOTS:
            scx, scy = p_centers[best.siege_slot]
            gate_matched = (scan is not None and scan.checkpoint_box is not None and scan.gate_slot == best.siege_slot)
            # When CHECKPOINT gate matches the chosen Siege lane, draw a golden line of fire straight to it!
            if gate_matched and scan is not None and scan.checkpoint_box is not None:
                gx0, gy0, gx1, gy1 = scan.checkpoint_box
                gcx = (gx0 + gx1) * 0.5
                gcy = (gy0 + gy1) * 0.5
                c.create_line(
                    scx, scy, gcx, gcy, fill=_SIEGE_GOLD, width=2, dash=(8, 6), arrow=tk.LAST,
                )
                c.create_rectangle(gx0 - 3, gy0 - 3, gx1 + 3, gy1 + 3, outline=_SIEGE_GOLD, width=2)
                gpw = max(36, int(round(40 * scale)))
                gph = max(9, int(round(9.5 * scale)))
                gpy = gy0 - gph - 4
                c.create_rectangle(gcx - gpw, gpy - gph, gcx + gpw, gpy + gph, fill="#1c1408", outline=_SIEGE_GOLD, width=2)
                c.create_text(
                    gcx, gpy, text=f"GATE \u2192 {SHORT_SLOT_LABELS[best.siege_slot]}", fill=_SIEGE_GOLD,
                    font=("Segoe UI", max(7, int(round(8.2 * scale))), "bold"),
                )

            s_photo = _siege_badge_photo(badge_sz, _SIEGE_GOLD, self.win)
            self._photos.append(s_photo)
            c.create_image(scx, scy, image=s_photo)

            pill_y = scy - badge_sz * 0.5 - 12 * scale
            pill_lbl = f"{SHORT_SLOT_LABELS[best.siege_slot]} \u2022 SIEGE"
            pw = max(38, int(round(44 * scale)))
            ph = max(10, int(round(10 * scale)))
            c.create_rectangle(scx - pw, pill_y - ph, scx + pw, pill_y + ph, fill="#1e1508", outline=_SIEGE_GOLD, width=2)
            c.create_text(
                scx, pill_y, text=pill_lbl, fill=_SIEGE_GOLD,
                font=("Segoe UI", max(8, int(round(8.8 * scale))), "bold"),
            )
            sub_y = scy + badge_sz * 0.5 + 13 * scale
            sub_lbl = "Siege Weapon (Faces Gate)" if gate_matched else "Siege Weapon (Protected)"
            bw = max(72, int(round(78 * scale)))
            bh = max(10, int(round(11 * scale)))
            c.create_rectangle(scx - bw, sub_y - bh, scx + bw, sub_y + bh, fill="#18120a", outline=_SIEGE_GOLD, width=1)
            c.create_text(
                scx, sub_y, text=sub_lbl, fill="#fff0c4",
                font=("Segoe UI", max(7, int(round(8.0 * scale))), "bold"),
            )
            # Tag the bottom-left Siege Weapon box with "-> B1" so player drags it straight there!
            if scan is not None and scan.siege_box is not None:
                sx0, sy0, sx1, sy1 = scan.siege_box
                c.create_rectangle(sx0, sy0, sx1, sy1, outline=_SIEGE_GOLD, width=3)
                spw = max(24, int(round(26 * scale)))
                sph = max(10, int(round(10 * scale)))
                spx, spy = sx0 + spw + 3, sy0 + sph + 3
                c.create_rectangle(spx - spw, spy - sph, spx + spw, spy + sph, fill="#1c1408", outline=_SIEGE_GOLD, width=2)
                c.create_text(
                    spx, spy, text=f"\u2192 {SHORT_SLOT_LABELS[best.siege_slot]}", fill=_SIEGE_GOLD,
                    font=("Segoe UI", max(8, int(round(9 * scale))), "bold"),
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

        # If Siege Weapon (or voluntary loss-saving benching) leaves 1 roster card off the field, label clearly!
        if scan is not None and scan.roster_slots:
            is_siege_bench = 0 <= best.siege_slot < NUM_SLOTS
            bench_txt = "BENCH" if is_siege_bench else "BENCH (SAVE)"
            for r_idx in scan.roster_slots:
                if r_idx not in used_roster_indices and 0 <= r_idx < len(roster_boxes):
                    x0, y0, x1, y1 = roster_boxes[r_idx]
                    c.create_rectangle(x0 + 1, y0 + 1, x1 - 1, y1 - 1, outline="#6f665d", width=2, dash=(5, 4))
                    pw = max(24 if is_siege_bench else 38, int(round((26 if is_siege_bench else 42) * scale)))
                    ph = max(9, int(round(9 * scale)))
                    px, py = x0 + pw + 3, y0 + ph + 3
                    c.create_rectangle(px - pw, py - ph, px + pw, py + ph, fill="#181514", outline="#8c8075", width=1)
                    c.create_text(
                        px, py, text=bench_txt, fill="#c8beb4",
                        font=("Segoe UI", max(7, int(round((8 if is_siege_bench else 7.2) * scale))), "bold"),
                    )

        # 3b. Paint crimson FOCUS FIRST crosshair reticle directly onto the #1 killer enemy badge!
        mc = report.monte_carlo
        if mc is not None and 0 <= mc.focus_slot < len(e_centers) and best.enemy_grid[mc.focus_slot] is not None:
            ecx, ecy = e_centers[mc.focus_slot]
            r_out = max(26, int(round(36 * scale)))
            r_in = max(21, int(round(31 * scale)))
            c.create_oval(ecx - r_out, ecy - r_out, ecx + r_out, ecy + r_out, outline="#1c050a", width=max(4, int(round(5 * scale))))
            c.create_oval(ecx - r_in, ecy - r_in, ecx + r_in, ecy + r_in, outline=_FOCUS_RED, width=max(3, int(round(3 * scale))))
            tk_len = max(8, int(round(11 * scale)))
            w_tk = max(2, int(round(3 * scale)))
            c.create_line(ecx - r_out - tk_len, ecy, ecx - r_in + 2, ecy, fill=_FOCUS_RED, width=w_tk)
            c.create_line(ecx + r_in - 2, ecy, ecx + r_out + tk_len, ecy, fill=_FOCUS_RED, width=w_tk)
            c.create_line(ecx, ecy - r_out - tk_len, ecx, ecy - r_in + 2, fill=_FOCUS_RED, width=w_tk)
            c.create_line(ecx, ecy + r_in - 2, ecx, ecy + r_out + tk_len, fill=_FOCUS_RED, width=w_tk)

            f_y = max(18 * scale, ecy - r_out - 14 * scale)
            fpw = max(56, int(round(62 * scale)))
            fph = max(10, int(round(11 * scale)))
            c.create_rectangle(ecx - fpw, f_y - fph, ecx + fpw, f_y + fph, fill="#290810", outline=_FOCUS_RED, width=2)
            c.create_text(
                ecx, f_y, text="\u2316 FOCUS FIRST", fill="#ff859a",
                font=("Segoe UI", max(8, int(round(9.0 * scale))), "bold"),
            )
            if mc.focus_kill_share > 0.01:
                sub_txt = f"#1 Killer ({mc.focus_kill_share * 100:.0f}% of losses)"
                fsy = ecy + r_out + 40 * scale
                fsw = max(68, int(round((len(sub_txt) * 3.5 + 12) * scale)))
                fsh = max(9, int(round(9.5 * scale)))
                c.create_rectangle(ecx - fsw, fsy - fsh, ecx + fsw, fsy + fsh, fill="#22080e", outline=_FOCUS_RED, width=1)
                c.create_text(
                    ecx, fsy, text=sub_txt, fill="#ffd0d9",
                    font=("Segoe UI", max(7, int(round(7.8 * scale))), "bold"),
                )

        # 4. Top-left compact summary HUD pill
        if mc is not None:
            pct = mc.win_rate * 100.0
            status_col = self.theme.green if pct >= 95.0 else (self.theme.gold if pct >= 70.0 else self.theme.red)
            outcome_word = f"{pct:.1f}% WIN"
            loss_summary = (
                f"Losses: {mc.losses_p10:,}\u2013{mc.losses_p90:,} troops (med -{mc.lost_power_p50:,} Pwr) \u2022 {_fmt_sims_short(mc.simulations)} sims"
            )
        else:
            status_col = self.theme.green if best.victory else self.theme.red
            outcome_word = "VICTORY" if best.victory else "DEFEAT"
            loss_summary = f"Losses: {best.player_permanent_losses} troops / -{best.player_lost_power:,} Pwr / -{best.player_lost_gold:,}g"
        siege_txt = f"  \u2022  Siege \u2192 {SHORT_SLOT_LABELS[best.siege_slot]}" if 0 <= best.siege_slot < NUM_SLOTS else ""
        delta_txt = ""
        if report.baseline is not None and report.baseline.player_initial_power > 0:
            saved_p = report.baseline.player_lost_power - best.player_lost_power
            if saved_p > 0:
                delta_txt = f"  \u2022  Saved +{saved_p:,} Pwr"

        title_line = f"VAALBATTLES  \u2022  {outcome_word}{siege_txt}  ({loss_summary}){delta_txt}"
        hk_scan = self._last_hotkeys.get("scan", "F7")
        hk_hide = self._last_hotkeys.get("toggle_overlay", "F8")
        focus_hint = (
            f"\u2316 Focus First: E{SHORT_SLOT_LABELS[mc.focus_slot]} {mc.focus_troop_name} ({mc.focus_kill_share * 100:.0f}% losses)   |   "
            if (mc is not None and 0 <= mc.focus_slot < NUM_SLOTS and mc.focus_troop_name)
            else ""
        )
        cat_keys = format_catapult_keys_hint(self._last_hotkeys)
        cat_hint = f"[{cat_keys}] Catapult B1\u2013B4   " if 0 <= best.siege_slot < NUM_SLOTS else f"[{cat_keys}] Siege B1\u2013B4   "
        sub_line = f"{focus_hint}{cat_hint}[{hk_scan}] Rescan   [{hk_hide}] Hide"
        self._draw_top_hud(c, scale, title_line, sub_line, status_col)

    # ── Mode 2: Reserves Highlight Overlay with VaalAuras Rotating Glow 2 ────

    def render_reserves_highlight(
        self,
        loadout: LoadoutRecommendation,
        pool: list[Squad],
        monitor: dict[str, int] | None,
        *,
        hotkeys: dict[str, str] | None = None,
        reserves_x_offset_ref: float = 0.0,
        reserves_y_offset_ref: float = 0.0,
        reserves_max_rows: int = 8,
        reserves_scroll_dy_ref: float = 0.0,
    ):
        """Highlight TAKE Reserve cards (green clockwise Glow 2), SWAP OUT Army cards (red reverse Glow 2), and ✓ CORRECT."""
        can_reuse = (self._mode == "reserves_highlight" and self._monitor == monitor)
        self._mode = "reserves_highlight"
        self._last_loadout = loadout
        self._last_pool = list(pool)
        self._last_reserves_x_offset_ref = float(reserves_x_offset_ref)
        self._last_reserves_y_offset_ref = float(reserves_y_offset_ref)
        self._last_reserves_max_rows = int(reserves_max_rows)
        self._last_reserves_scroll_dy_ref = float(reserves_scroll_dy_ref)
        c, w, h, scale = self._begin_frame(monitor, hotkeys, reuse_glow_cards=can_reuse)

        army_boxes = reserves_army_boxes_for_screen(
            w, h, x_offset_ref=reserves_x_offset_ref, y_offset_ref=reserves_y_offset_ref
        )
        res_boxes = reserves_pool_boxes_for_screen(
            w, h,
            x_offset_ref=reserves_x_offset_ref,
            y_offset_ref=reserves_y_offset_ref,
            max_rows=reserves_max_rows,
            scroll_dy_ref=reserves_scroll_dy_ref,
        )
        base_res_boxes = reserves_pool_boxes_for_screen(
            w, h, x_offset_ref=reserves_x_offset_ref, y_offset_ref=reserves_y_offset_ref, max_rows=reserves_max_rows
        )

        # 1. Highlight RESERVE TROOPS cards to TAKE with forward-rotating green VaalAuras Glow 2!
        for res_idx, target_slot in sorted(loadout.take_reserves.items()):
            if not (0 <= res_idx < len(res_boxes)):
                continue
            x0, y0, x1, y1 = res_boxes[res_idx]
            self._attach_glow2_card(c, x0, y0, x1, y1, scale, _TAKE_GLOW_RGB, reverse=False)

            dst_army = loadout.reserve_to_army_slot.get(res_idx)
            tag_txt = (
                f"TAKE \u2192 {_ROSTER_CODES[dst_army]}"
                if (dst_army is not None and 0 <= dst_army < len(_ROSTER_CODES))
                else f"TAKE ({SHORT_SLOT_LABELS[target_slot]})"
            )
            cx = (x0 + x1) * 0.5
            ph = max(9, int(round(9 * scale)))
            py = y0 + int(round(3 * scale))
            c.create_rectangle(x0 + 2, py - ph, x1 - 2, py + ph, fill="#091f13", outline=_TAKE_GREEN, width=2)
            c.create_text(
                cx, py, text=tag_txt, fill=_TAKE_GREEN,
                font=("Segoe UI", max(7, int(round(8.0 * scale))), "bold"),
            )

        # 2. Tag YOUR ARMY cards: ✓ CORRECT (optimal units in place) vs SWAP OUT (reverse-rotating RED Glow 2!)
        for army_idx, target_slot in sorted(loadout.keep_army.items()):
            if not (0 <= army_idx < len(army_boxes)):
                continue
            x0, y0, x1, y1 = army_boxes[army_idx]
            c.create_rectangle(x0, y0, x1, y1, outline=_KEEP_TEAL, width=max(2, int(round(2.5 * scale))))
            ph = max(8, int(round(8.5 * scale)))
            pw = max(36, int(round(40 * scale)))
            px = (x0 + x1) * 0.5
            py = y0 + int(round(4 * scale))
            lbl = "\u2713 BENCH" if target_slot < 0 else "\u2713 CORRECT"
            c.create_rectangle(px - pw, py - ph, px + pw, py + ph, fill="#092114", outline=_KEEP_TEAL, width=2)
            c.create_text(
                px, py, text=lbl, fill=_KEEP_TEAL,
                font=("Segoe UI", max(7, int(round(7.6 * scale))), "bold"),
            )

        for army_idx in loadout.swap_out_army:
            if not (0 <= army_idx < len(army_boxes)):
                continue
            x0, y0, x1, y1 = army_boxes[army_idx]
            self._attach_glow2_card(c, x0, y0, x1, y1, scale, _SWAP_RED_RGB, reverse=True)
            ph = max(9, int(round(9 * scale)))
            py = y0 + int(round(3 * scale))
            c.create_rectangle(x0 + 2, py - ph, x1 - 2, py + ph, fill="#2b0810", outline=_SWAP_RED, width=2)
            c.create_text(
                (x0 + x1) * 0.5, py, text="\u21c4 SWAP OUT", fill="#ff94a6",
                font=("Segoe UI", max(7, int(round(7.8 * scale))), "bold"),
            )

        # 2b. Off-screen SCROLL UP / SCROLL DOWN hints when recommended TAKE squads are scrolled out of view!
        if base_res_boxes:
            panel_x0 = base_res_boxes[0][0]
            panel_x1 = base_res_boxes[min(3, len(base_res_boxes) - 1)][2]
            panel_cx = (panel_x0 + panel_x1) * 0.5
            panel_y0 = base_res_boxes[0][1]
            panel_y1 = base_res_boxes[-1][3]
            if loadout.offscreen_take_up:
                names = ", ".join(f"{sq.troop.name} x{sq.count}" for sq in loadout.offscreen_take_up[:2])
                extra = f" +{len(loadout.offscreen_take_up) - 2} more" if len(loadout.offscreen_take_up) > 2 else ""
                pill = f"\u25b2 SCROLL UP for {len(loadout.offscreen_take_up)} TAKE: {names}{extra}"
                bh = max(13, int(round(13 * scale)))
                by = max(bh + 6, panel_y0 - int(round(14 * scale)))
                c.create_rectangle(panel_x0, by - bh, panel_x1, by + bh, fill="#241908", outline=_SIEGE_GOLD, width=2)
                c.create_text(
                    panel_cx, by, text=pill, fill="#ffe08a",
                    font=("Segoe UI", max(8, int(round(8.5 * scale))), "bold"),
                )
            if loadout.offscreen_take_down:
                names = ", ".join(f"{sq.troop.name} x{sq.count}" for sq in loadout.offscreen_take_down[:2])
                extra = f" +{len(loadout.offscreen_take_down) - 2} more" if len(loadout.offscreen_take_down) > 2 else ""
                pill = f"\u25bc SCROLL DOWN for {len(loadout.offscreen_take_down)} TAKE: {names}{extra}"
                bh = max(13, int(round(13 * scale)))
                by = min(h - bh - 6, panel_y1 + int(round(16 * scale)))
                c.create_rectangle(panel_x0, by - bh, panel_x1, by + bh, fill="#241908", outline=_SIEGE_GOLD, width=2)
                c.create_text(
                    panel_cx, by, text=pill, fill="#ffe08a",
                    font=("Segoe UI", max(8, int(round(8.5 * scale))), "bold"),
                )

        # 3. Top-left floating summary HUD
        best = loadout.report.best
        mc = loadout.report.monte_carlo
        take_n = len(loadout.take_reserves)
        off_up_n = len(loadout.offscreen_take_up)
        off_dn_n = len(loadout.offscreen_take_down)
        swap_n = len(loadout.swap_out_army)
        if mc is not None:
            pct = mc.win_rate * 100.0
            outcome_word = f"{pct:.1f}% WIN ({_fmt_sims_short(mc.simulations)} sims)"
            accent = _TAKE_GREEN if pct >= 95.0 else (self.theme.gold if pct >= 70.0 else self.theme.red)
        else:
            outcome_word = "VICTORY" if best.victory else "DEFEAT"
            accent = _TAKE_GREEN if best.victory else self.theme.red
        siege_txt = f"  \u2022  7+1 Siege ({SHORT_SLOT_LABELS[loadout.siege_slot]})" if loadout.has_siege_weapon and 0 <= loadout.siege_slot < NUM_SLOTS else ""

        save_txt = ""
        if loadout.current_army_report is not None:
            saved_p = loadout.current_army_report.best.player_lost_power - best.player_lost_power
            saved_g = loadout.current_army_report.best.player_lost_gold - best.player_lost_gold
            if saved_p > 0:
                save_txt = f"  \u2022  Saves +{saved_p:,} Pwr (+{saved_g:,}g)"

        if take_n == 0 and swap_n == 0 and off_up_n == 0 and off_dn_n == 0:
            accent = _TAKE_GREEN
            action_txt = "\u2713 ALL UNITS CORRECT! YOUR ARMY IS READY FOR BATTLE"
        else:
            parts = []
            if take_n > 0:
                parts.append(f"TAKE {take_n} GREEN Reserve card{'s' if take_n != 1 else ''}")
            if off_dn_n > 0:
                parts.append(f"SCROLL DOWN for {off_dn_n} more")
            if off_up_n > 0:
                parts.append(f"SCROLL UP for {off_up_n} more")
            if swap_n > 0:
                parts.append(f"SWAP OUT {swap_n} RED Army card{'s' if swap_n != 1 else ''}")
            action_txt = "  \u2022  ".join(parts)

        hk_scan = self._last_hotkeys.get("scan", "F7")
        hk_hide = self._last_hotkeys.get("toggle_overlay", "F8")
        title_line = f"VAALBATTLES  \u2022  MAP LOADOUT: {outcome_word}{siege_txt}  (Power {loadout.selected_power:,}){save_txt}"
        sub_line = f"{action_txt}   |   [{hk_scan}] Rescan   [{hk_hide}] Hide"
        self._draw_top_hud(c, scale, title_line, sub_line, accent)
        self._discard_unused_stashed_glow_cards()

        # Kick off smooth 30 FPS constantly rotating VaalAuras Glow 2 animation (green forward, red reverse)!
        self._start_glow_animation()

    def render_reserves_saved(
        self,
        active_count: int,
        reserve_count: int,
        monitor: dict[str, int] | None,
        *,
        hotkeys: dict[str, str] | None = None,
        has_scrollbar: bool = False,
        scroll_has_above: bool = False,
        scroll_has_below: bool = False,
    ):
        """Show a draggable confirmation banner when the player scans Reserves (with live scroll-to-scan status)."""
        self._mode = "reserves_saved"
        self._last_saved_counts = (active_count, reserve_count)
        self._last_saved_scroll_flags = (bool(has_scrollbar), bool(scroll_has_above), bool(scroll_has_below))
        self._clear_glow_cards()
        self._live_hud_items.clear()
        self._live_hud_geom = None
        self._hide_full_window()
        if monitor is None:
            monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        self._monitor = dict(monitor)
        if hotkeys:
            self._last_hotkeys = dict(hotkeys)
        self._visible = True
        self._fg_shown = True
        scale = int(self._monitor["height"]) / REFERENCE_H
        hk_scan = self._last_hotkeys.get("scan", "F7")
        hk_hide = self._last_hotkeys.get("toggle_overlay", "F8")
        title_line = f"VAALBATTLES  \u2022  RESERVES SAVED  ({active_count} Active + {reserve_count} Reserves = {active_count + reserve_count} Squads)"
        if has_scrollbar and scroll_has_below:
            sub_line = f"Scroll down to auto-save remaining rows! Or click a map/mission and press [{hk_scan}].   [{hk_hide}] Hide"
            accent = _SIEGE_GOLD
        elif has_scrollbar:
            sub_line = f"All scrolled rows captured! Next: hover or click a map/mission and press [{hk_scan}].   [{hk_hide}] Hide"
            accent = _TAKE_GREEN
        else:
            sub_line = f"Next: hover or click any map/mission and press [{hk_scan}] to see glowing Reserve picks.   [{hk_hide}] Hide"
            accent = _TAKE_GREEN
        self._draw_top_hud(None, scale, title_line, sub_line, accent)

    # ── Mode 3: Atlas Map Node Summary Overlay (draggable card with saved placement) ─

    def render_atlas_summary(
        self,
        loadout: LoadoutRecommendation,
        pool: list[Squad],
        monitor: dict[str, int] | None,
        *,
        scan: ScanResult | None = None,
        has_reserves: bool = True,
        hotkeys: dict[str, str] | None = None,
    ):
        """Paint a clean, draggable dark Vaal recommendation card for Atlas Map / Mission popups."""
        self._mode = "atlas_map"
        self._last_loadout = loadout
        self._last_pool = list(pool)
        self._last_has_reserves = bool(has_reserves)
        if scan is not None:
            self._last_scan = scan
        self._clear_glow_cards()
        self._live_hud_items.clear()
        self._live_hud_geom = None
        self._hide_full_window()
        if monitor is None:
            monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        self._monitor = dict(monitor)
        if hotkeys:
            self._last_hotkeys = dict(hotkeys)
        self._visible = True
        self._fg_shown = True
        w = int(self._monitor["width"])
        h = int(self._monitor["height"])
        scale = h / REFERENCE_H

        best = loadout.report.best
        t = self.theme
        hk_scan = self._last_hotkeys.get("scan", "F7")
        hk_hide = self._last_hotkeys.get("toggle_overlay", "F8")

        pool_by_res = {sq.reserve_index: sq for sq in pool if sq.source == "reserve" and sq.reserve_index >= 0}
        pool_by_army = {sq.roster_index: sq for sq in pool if sq.source == "army" and sq.roster_index >= 0}

        lines: list[tuple[str, str, bool]] = []
        if loadout.has_siege_weapon:
            s_lbl = SHORT_SLOT_LABELS[loadout.siege_slot] if 0 <= loadout.siege_slot < NUM_SLOTS else "Backline"
            lines.append((f"\u2694 Siege Weapon Required  (7 Troops + Siege \u2192 {s_lbl})", _SIEGE_GOLD, True))

        mc = loadout.report.monte_carlo
        req_str = ""
        if loadout.required_power > 0:
            chk = "\u2713" if loadout.meets_required_power else "\u2717 BELOW REQ"
            req_str = f"  (Req: {loadout.required_power:,} {chk})"
        lines.append((
            f"Team Power: {loadout.selected_power:,}{req_str}",
            _TAKE_GREEN if loadout.meets_required_power else t.red,
            True,
        ))
        if mc is not None:
            lines.append((
                f"Win Chance: {mc.win_rate * 100.0:.1f}% (\u00b1{mc.ci99_half_width * 100.0:.1f}% \u2022 {_fmt_sims_short(mc.simulations)} sims)",
                _TAKE_GREEN if mc.win_rate >= 0.95 else (t.gold if mc.win_rate >= 0.70 else t.red),
                True,
            ))
            lines.append((
                f"Blue/Yellow Losses: {mc.losses_p10:,}\u2013{mc.losses_p90:,} troops (med -{mc.lost_power_p50:,} Pwr)",
                t.text,
                False,
            ))
            if 0 <= mc.focus_slot < NUM_SLOTS and mc.focus_troop_name:
                r_tag = "Row I" if mc.focus_slot < NUM_COLS else "Row II"
                c_tag = (mc.focus_slot % NUM_COLS) + 1
                share_s = f" ({mc.focus_kill_share * 100:.0f}% losses)" if mc.focus_kill_share > 0.01 else ""
                lines.append((
                    f"\u2316 Focus First: {r_tag}-{c_tag} {mc.focus_troop_name}{share_s}",
                    "#ff7b8f",
                    True,
                ))
        else:
            lines.append((
                f"Est. Losses: {best.player_permanent_losses} troops (-{best.player_lost_power:,} Pwr / -{best.player_lost_gold:,}g)",
                t.text,
                False,
            ))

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
            lines.append(("No Reserve swaps needed. You are ready for battle!", t.muted, False))
        else:
            lines.append(("", t.muted, False))
            lines.append((f"TAKE FROM RESERVES ({len(loadout.take_reserves)}):", _TAKE_GREEN, True))
            for res_idx, target_slot in sorted(loadout.take_reserves.items()):
                sq = pool_by_res.get(res_idx)
                if sq is None:
                    continue
                r_num, c_num = divmod(res_idx, 4)
                dst_a = loadout.reserve_to_army_slot.get(res_idx)
                dst_txt = (
                    f"\u2192 {_ROSTER_CODES[dst_a]}"
                    if (dst_a is not None and 0 <= dst_a < len(_ROSTER_CODES))
                    else f"\u2192 {SHORT_SLOT_LABELS[target_slot]}"
                )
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
            lines.append(("Open Reserves to see your glowing troop picks.", _TAKE_GREEN, True))

        # Place at user's saved spot if dragged, else neatly beside the Atlas Map popup.
        card_w = int(round(420 * scale))
        line_h = int(round(19 * scale))
        hdr_h = int(round(36 * scale))
        ftr_h = int(round(24 * scale))
        card_h = hdr_h + len(lines) * line_h + ftr_h + int(round(16 * scale))

        use_scan = scan or self._last_scan
        if use_scan is not None and use_scan.atlas_origin is not None:
            ox, oy = use_scan.atlas_origin
            grid_right = max((b[2] for b in use_scan.atlas_boxes), default=ox + 320.0 * scale)
            popup_right = grid_right + 48.0 * scale
            popup_left = ox - 45.0 * scale
            if popup_right + card_w + 18 <= w:
                def_x = int(round(popup_right + 16 * scale))
            elif popup_left - card_w - 18 >= 0:
                def_x = int(round(popup_left - card_w - 16 * scale))
            else:
                def_x = max(16, w - card_w - 16)
            def_y = int(round(max(40 * scale, min(h - card_h - 40 * scale, oy - 75 * scale))))
        else:
            def_x = int(round(w * 0.5 + 224 * scale))
            if def_x + card_w > w - 16:
                def_x = max(16, w - card_w - 16)
            def_y = int(round(max(80 * scale, min(h - card_h - 40 * scale, 390 * scale))))

        card_x, card_y = self._resolve_hud_pos("atlas_card", def_x, def_y, card_w, card_h, w, h)
        hc = self._ensure_hud_window("atlas_card", self._monitor, card_x, card_y, card_w, card_h)
        hc.delete("all")

        if mc is not None:
            pct = mc.win_rate * 100.0
            status_col = _TAKE_GREEN if pct >= 95.0 else (t.gold if pct >= 70.0 else t.red)
            outcome_word = f"{pct:.1f}% WIN"
        else:
            status_col = _TAKE_GREEN if best.victory else t.red
            outcome_word = "VICTORY" if best.victory else "DEFEAT"

        hc.create_rectangle(
            1, 1, card_w - 1, card_h - 1,
            fill=t.panel, outline=t.accent, width=2,
        )
        hc.create_rectangle(
            2, 2, card_w - 2, hdr_h,
            fill=t.panel_2, outline="",
        )
        hc.create_rectangle(
            1, 1, max(4, int(round(6 * scale))), card_h - 1,
            fill=status_col, outline="",
        )
        hc.create_text(
            int(round(16 * scale)), int(round(18 * scale)),
            anchor="w", text="VAALBATTLES  \u2022  MAP LOADOUT", fill=t.accent_hi,
            font=("Segoe UI", max(8, int(round(9.5 * scale))), "bold"),
        )
        hc.create_text(
            card_w - int(round(14 * scale)), int(round(18 * scale)),
            anchor="e", text=outcome_word, fill=status_col,
            font=("Segoe UI", max(9, int(round(10 * scale))), "bold"),
        )

        cur_y = hdr_h + int(round(12 * scale))
        for txt, col, bold in lines:
            if txt:
                hc.create_text(
                    int(round(16 * scale)), cur_y,
                    anchor="w", text=txt, fill=col,
                    font=("Segoe UI", max(7, int(round(8.3 * scale))), "bold" if bold else "normal"),
                )
            cur_y += line_h

        hc.create_text(
            int(round(16 * scale)), card_h - int(round(12 * scale)),
            anchor="w", text=f"[{hk_scan}] Rescan   |   [{hk_hide}] Hide   |   Drag to move",
            fill=t.muted, font=("Segoe UI", max(7, int(round(7.5 * scale)))),
        )

    # ── Mode 4: Live In-Battle Dynamic Win Probability HUD ───────────────────

    def render_live_battle(
        self,
        update: LiveBattleUpdate,
        monitor: dict[str, int] | None,
        *,
        hotkeys: dict[str, str] | None = None,
    ):
        """Render a compact, draggable, in-place updated live combat Win % HUD."""
        self._mode = "live_battle"
        self._last_live_update = update
        if monitor is None:
            monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        self._monitor = dict(monitor)
        if hotkeys:
            self._last_hotkeys = dict(hotkeys)
        t = self.theme
        hk_hide = self._last_hotkeys.get("toggle_overlay", "F8")
        mon_w = int(self._monitor["width"])
        mon_h = int(self._monitor["height"])
        scale = mon_h / REFERENCE_H

        pct = update.win_rate * 100.0
        if update.status == "victory":
            accent = _TAKE_GREEN
            verdict_txt = "VICTORY!"
        elif update.status == "defeat":
            accent = _FOCUS_RED
            verdict_txt = "DEFEAT"
        else:
            accent = _TAKE_GREEN if pct >= 85.0 else (t.gold if pct >= 55.0 else _FOCUS_RED)
            verdict_txt = f"{pct:.1f}% WIN"

        p_txt = f"YOU {update.player_power_now:,}/{update.player_power_init:,} ({update.player_pct * 100:.0f}%)"
        e_txt = f"ENEMY {update.enemy_power_now:,}/{update.enemy_power_init:,} ({update.enemy_pct * 100:.0f}%)"

        if update.status == "fighting" and 0 <= update.focus_slot < NUM_SLOTS and update.focus_troop_name:
            sh = f" ({update.focus_kill_share * 100:.0f}%)" if update.focus_kill_share > 0.01 else ""
            f_line = f"\u2316 Focus: E{SHORT_SLOT_LABELS[update.focus_slot]} {update.focus_troop_name}{sh}"
            f_col = "#ff7b8f"
        elif update.status == "victory":
            f_line = "Enemy army wiped out!"
            f_col = _TAKE_GREEN
        elif update.status == "defeat":
            f_line = "Your army was depleted."
            f_col = _FOCUS_RED
        else:
            f_line = "Tracking live troop depletion..."
            f_col = t.muted

        hud_w = max(120, int(round(460 * scale)))
        hud_h = max(60, int(round(118 * scale)))
        hud_x, hud_y = self._resolve_hud_pos(
            "live_battle_hud", int(round(22 * scale)), int(round(20 * scale)), hud_w, hud_h, mon_w, mon_h
        )
        mon_left = int(self._monitor.get("left", 0))
        mon_top = int(self._monitor.get("top", 0))
        target_geom = f"{hud_w}x{hud_h}+{mon_left + hud_x}+{mon_top + hud_y}"

        # Fast path: update existing compact HUD canvas items in place with zero Win32 window churn!
        if (
            self._visible
            and self._hud_active
            and self._live_hud_geom == target_geom
            and self._live_hud_items
            and self._hud_win is not None
            and self._hud_win.winfo_exists()
            and self._hud_canvas is not None
            and self._hud_canvas.winfo_exists()
        ):
            c = self._hud_canvas
            items = self._live_hud_items
            bx0, by0, bx1, by1 = self._live_hud_bar_bounds
            fill_w = max(0, int(round((bx1 - bx0 - 2) * max(0.0, min(1.0, update.win_rate)))))
            c.itemconfigure(items["bg"], fill=t.panel, outline=accent)
            c.itemconfigure(items["stripe"], fill=accent)
            c.itemconfigure(items["title"], fill=t.accent_hi)
            c.itemconfigure(items["verdict"], text=verdict_txt, fill=accent)
            c.itemconfigure(items["bar_fill"], fill=accent, state=("normal" if fill_w > 0 else "hidden"))
            if fill_w > 0:
                c.coords(items["bar_fill"], bx0 + 1, by0 + 1, bx0 + 1 + fill_w, by1 - 1)
            c.itemconfigure(items["p_txt"], text=p_txt)
            c.itemconfigure(items["e_txt"], text=e_txt)
            c.itemconfigure(items["focus"], text=f_line, fill=f_col)
            c.itemconfigure(items["hint"], text=f"[{hk_hide}] Hide  \u2022  Drag", fill=t.muted)
            return

        # Full creation (only once when entering live_battle mode or when monitor/theme changes)
        self._clear_glow_cards()
        self._hide_full_window()
        c = self._ensure_hud_window("live_battle_hud", self._monitor, hud_x, hud_y, hud_w, hud_h)
        self._visible = True
        self._fg_shown = True
        c.delete("all")
        self._photos.clear()

        bx0 = int(round(16 * scale))
        bx1 = hud_w - int(round(14 * scale))
        by0 = int(round(34 * scale))
        by1 = int(round(48 * scale))
        fill_w = max(0, int(round((bx1 - bx0 - 2) * max(0.0, min(1.0, update.win_rate)))))
        mid_x = (bx0 + bx1) * 0.5

        bg_id = c.create_rectangle(
            1, 1, hud_w - 1, hud_h - 1,
            fill=t.panel, outline=accent, width=2,
        )
        stripe_id = c.create_rectangle(
            1, 1, max(4, int(round(6 * scale))), hud_h - 1,
            fill=accent, outline="",
        )
        title_id = c.create_text(
            int(round(16 * scale)), int(round(18 * scale)),
            anchor="w", text="VAALBATTLES  \u2022  LIVE BATTLE", fill=t.accent_hi,
            font=("Segoe UI", max(8, int(round(9.0 * scale))), "bold"),
        )
        verdict_id = c.create_text(
            hud_w - int(round(14 * scale)), int(round(19 * scale)),
            anchor="e", text=verdict_txt, fill=accent,
            font=("Segoe UI", max(10, int(round(12.0 * scale))), "bold"),
        )
        c.create_rectangle(bx0, by0, bx1, by1, fill="#1a1518", outline=t.line, width=1)
        bar_fill_id = c.create_rectangle(
            bx0 + 1, by0 + 1, bx0 + 1 + max(1, fill_w), by1 - 1,
            fill=accent, outline="", state=("normal" if fill_w > 0 else "hidden"),
        )
        c.create_line(mid_x, by0 - 1, mid_x, by1 + 1, fill="#e8dfd4", width=1)

        p_id = c.create_text(
            bx0, int(round(65 * scale)),
            anchor="w", text=p_txt, fill="#f5d57a",
            font=("Segoe UI", max(7, int(round(8.0 * scale))), "bold"),
        )
        e_id = c.create_text(
            bx1, int(round(65 * scale)),
            anchor="e", text=e_txt, fill="#ff8f8f",
            font=("Segoe UI", max(7, int(round(8.0 * scale))), "bold"),
        )
        focus_id = c.create_text(
            bx0, int(round(92 * scale)),
            anchor="w", text=f_line, fill=f_col,
            font=("Segoe UI", max(7, int(round(8.3 * scale))), "bold"),
        )
        hint_id = c.create_text(
            bx1, int(round(94 * scale)),
            anchor="e", text=f"[{hk_hide}] Hide  \u2022  Drag", fill=t.muted,
            font=("Segoe UI", max(7, int(round(7.5 * scale)))),
        )
        self._live_hud_geom = target_geom
        self._live_hud_bar_bounds = (bx0, by0, bx1, by1)
        self._live_hud_items = {
            "bg": bg_id,
            "stripe": stripe_id,
            "title": title_id,
            "verdict": verdict_id,
            "bar_fill": bar_fill_id,
            "p_txt": p_id,
            "e_txt": e_id,
            "focus": focus_id,
            "hint": hint_id,
        }
