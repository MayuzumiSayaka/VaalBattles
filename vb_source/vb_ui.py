"""Main VaalBattles interactive visual battlefield planner, roster editor, and overlay controller."""

from __future__ import annotations

from datetime import datetime
import json
import math
import os
from pathlib import Path
import queue
import sys
from tempfile import NamedTemporaryFile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageDraw, ImageEnhance, ImageTk

from vb_assets import open_asset_image, resolve_asset
from vb_brand import EYE_CENTER, EyeAnimationController, logo_with_gaze
from vb_config import APP_DIR, APP_VERSION, DATA_DIR, SETTINGS_PATH
from vb_log import (
    DEFAULT_BATTLE_LOG_LIMIT,
    MAX_BATTLE_LOG_LIMIT,
    MIN_BATTLE_LOG_LIMIT,
    SessionLogger,
    build_battle_entry,
    clamp_battle_log_limit,
    serialize_scan_details,
)
from vb_overlay import BattlefieldOverlay, SLOT_COLORS, _siege_badge_photo
from vb_scanner import BattlefieldScanner, ScanResult, reserves_pool_boxes_for_screen
from vb_solver import (
    ADJACENT_SLOTS,
    ALIGNED_SLOTS,
    BattleResult,
    DEFAULT_MC_SIMULATIONS,
    LiveBattleUpdate,
    LoadoutRecommendation,
    MAX_MC_SIMULATIONS,
    MIN_MC_SIMULATIONS,
    NUM_COLS,
    NUM_SLOTS,
    OBJECTIVE_MAX_WIN,
    OBJECTIVE_PRESERVE,
    SHORT_SLOT_LABELS,
    SLOT_LABELS,
    SolveReport,
    Squad,
    _row_cards_from_reserve_squads,
    damage_multiplier,
    merge_reserves_rows,
    reconcile_live_reserves,
    select_best_army_from_pool,
    simulate_live_battle_state,
    solve_battle,
)
from vb_theme import (
    APP_THEME_NAMES,
    AppTheme,
    DEFAULT_APP_THEME,
    apply_dark_titlebar,
    build_ornament_rail,
    get_theme,
    hex_to_rgba,
    load_artwork,
    render_header_backdrop,
    render_uniform_wordmark,
    styled_button,
)
from vb_tray import SystemTrayIcon, tray_supported
from vb_troops import ARTWORK_REL, Troop, TroopCatalog, load_catalog, load_portrait_pil
from vb_win32 import (
    ALL_HOTKEY_ACTIONS,
    BattlefieldKeyWatcher,
    CATAPULT_HOTKEY_ACTIONS,
    DEFAULT_HOTKEYS,
    GLOBAL_HOTKEY_ACTIONS,
    GlobalHotkeyManager,
    HOTKEY_LABELS,
    activate_main_window,
    capture_game_frame,
    format_catapult_keys_hint,
    get_poe2_monitor_rect,
    is_app_or_poe2_in_foreground,
    is_poe2_in_foreground,
    sanitize_hotkeys,
    tk_event_to_hotkey,
    validate_hotkey_binding,
)

# Visual diagonal layout normalized coordinates inside the planner battlefield canvas (mirrors in-game PoE2!)
_CANVAS_PLAYER_POS: tuple[tuple[float, float], ...] = (
    (0.20, 0.27), (0.35, 0.45), (0.50, 0.63), (0.65, 0.81),  # F1..F4 along left bank of canal
    (0.11, 0.37), (0.26, 0.55), (0.41, 0.73), (0.56, 0.90),  # B1..B4 behind F1..F4
)
_CANVAS_ENEMY_POS: tuple[tuple[float, float], ...] = (
    (0.37, 0.14), (0.52, 0.32), (0.67, 0.50), (0.82, 0.68),  # EF1..EF4 along right bank of canal
    (0.46, 0.05), (0.61, 0.22), (0.76, 0.40), (0.91, 0.58),  # EB1..EB4 behind EF1..EF4
)
_ROSTER_CODES: tuple[str, ...] = ("I-1", "I-2", "I-3", "I-4", "II-1", "II-2", "II-3", "II-4")


def _settings_path() -> Path:
    path = Path(SETTINGS_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _slider_pos_to_sims(pos: float) -> int:
    """Map slider [0..100] logarithmically onto [10,000 .. 1,000,000] with clean human-friendly snap steps."""
    t = max(0.0, min(100.0, float(pos))) / 100.0
    raw = MIN_MC_SIMULATIONS * ((MAX_MC_SIMULATIONS / MIN_MC_SIMULATIONS) ** t)
    if raw <= 50_000:
        step = 5_000
    elif raw <= 200_000:
        step = 10_000
    elif raw <= 500_000:
        step = 25_000
    else:
        step = 50_000
    val = int(round(raw / step) * step)
    return max(MIN_MC_SIMULATIONS, min(MAX_MC_SIMULATIONS, val))


def _sims_to_slider_pos(sims: int) -> float:
    clamped = max(MIN_MC_SIMULATIONS, min(MAX_MC_SIMULATIONS, int(sims)))
    return 100.0 * math.log(clamped / MIN_MC_SIMULATIONS) / math.log(MAX_MC_SIMULATIONS / MIN_MC_SIMULATIONS)


def _format_sims_short(sims: int) -> str:
    if sims >= 1_000_000:
        return f"{sims / 1_000_000:.1f}M".replace(".0M", "M")
    return f"{sims // 1000}k"


def _format_seconds(seconds: float) -> str:
    """Format a duration cleanly in rounded seconds (never raw milliseconds like 4799 ms)."""
    sec = max(0.0, float(seconds))
    if sec < 0.05:
        return "<0.1s"
    if sec >= 10.0:
        return f"{int(round(sec))}s"
    rounded = round(sec, 1)
    if rounded >= 10.0:
        return f"{int(round(rounded))}s"
    text = f"{rounded:.1f}"
    if text.endswith(".0"):
        text = text[:-2]
    return f"{text}s"


def _load_settings() -> dict:
    path = _settings_path()
    defaults = {
        "theme": DEFAULT_APP_THEME,
        "objective": OBJECTIVE_PRESERVE,
        "allow_bench": False,
        "auto_show_overlay_on_scan": True,
        "live_battle_tracker": True,
        "minimize_to_tray": False,
        "mc_simulations": DEFAULT_MC_SIMULATIONS,
        "hotkeys": dict(DEFAULT_HOTKEYS),
        "saved_pool": [],
        "battle_log_limit": DEFAULT_BATTLE_LOG_LIMIT,
        "battle_history": [],
    }
    if not path.exists():
        return defaults
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            defaults.update(raw)
    except Exception:
        pass
    return defaults


def _serialize_pool(pool: list[Squad]) -> list[dict]:
    return [
        {
            "troop_id": sq.troop.id,
            "count": int(sq.count),
            "tier": int(sq.tier),
            "source": str(sq.source),
            "roster_index": int(sq.roster_index),
            "reserve_index": int(sq.reserve_index),
        }
        for sq in pool
        if sq is not None and sq.count > 0
    ]


def _deserialize_pool(raw_list, catalog: TroopCatalog) -> list[Squad]:
    if not isinstance(raw_list, list):
        return []
    out: list[Squad] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        tr = catalog.by_id.get(str(item.get("troop_id", "")))
        if tr is None:
            continue
        try:
            cnt = int(item.get("count", 0))
            tier = int(item.get("tier", 0))
            r_idx = int(item.get("roster_index", -1))
            res_idx = int(item.get("reserve_index", -1))
        except (TypeError, ValueError):
            continue
        if cnt <= 0:
            continue
        src = "reserve" if item.get("source") == "reserve" else "army"
        out.append(Squad(troop=tr, count=cnt, roster_index=r_idx, tier=tier, source=src, reserve_index=res_idx))
    return out


def _save_settings(data: dict):
    path = _settings_path()
    tmp_path: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as fh:
            tmp_path = Path(fh.name)
            json.dump(data, fh, indent=2)
        tmp_path.replace(path)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


class HowToUseDialog(tk.Toplevel):
    """Clear dark Vaal-styled step-by-step walkthrough showing how to use VaalBattles in-game."""

    def __init__(self, parent: tk.Misc, theme: AppTheme, hotkeys: dict[str, str]):
        super().__init__(parent)
        self.theme = theme
        hk_scan = hotkeys.get("scan", "F7")
        hk_ov = hotkeys.get("toggle_overlay", "F8")
        hk_win = hotkeys.get("show_window", "F9")
        hk_cat = format_catapult_keys_hint(hotkeys)
        hk_b1 = hotkeys.get("catapult_b1", "1")
        hk_b2 = hotkeys.get("catapult_b2", "2")
        hk_b3 = hotkeys.get("catapult_b3", "3")
        hk_b4 = hotkeys.get("catapult_b4", "4")

        self.title("How to Use VaalBattles")
        self.configure(bg=theme.bg)
        self.transient(parent)
        self.grab_set()
        apply_dark_titlebar(self, theme)

        hdr = tk.Frame(self, bg=theme.panel, padx=16, pady=12)
        hdr.pack(fill="x")
        tk.Label(
            hdr, text=f"{theme.section_glyph}  HOW TO USE VAALBATTLES",
            bg=theme.panel, fg=theme.accent_hi, font=(theme.title_font, 13, "bold"),
        ).pack(anchor="w")
        tk.Label(
            hdr, text="Four quick steps to pick your best troops and placements in Path of Exile 2.",
            bg=theme.panel, fg=theme.muted, font=("Segoe UI", 9),
        ).pack(anchor="w", pady=(2, 0))
        build_ornament_rail(self, theme, height=4).pack(fill="x")

        # Pack footer first so the Got It button is always visible even on compact or high-DPI screens
        ftr = tk.Frame(self, bg=theme.bg, padx=14, pady=10)
        ftr.pack(side="bottom", fill="x")
        styled_button(ftr, "Got It", self.destroy, theme, primary=True, padx=18, pady=5).pack(side="right")

        body = tk.Frame(self, bg=theme.bg, padx=14, pady=8)
        body.pack(fill="both", expand=True)

        steps = (
            (
                "1",
                f"Scan Your Reserves  [{hk_scan}]",
                "#3df58b",
                f"Open your Reserves screen in Campaign or Endgame (works even with Inventory open) and press [{hk_scan}]. "
                "If your Reserves list has a scrollbar, scroll down and VaalBattles automatically merges and saves the rest of your troops. "
                f"Press [{hk_scan}] again whenever you recruit or lose troops.",
            ),
            (
                "2",
                f"Scan a Map or Mission  [{hk_scan}]",
                "#6eb5ff",
                f"Hover or click any mission or Atlas map to show the enemy troops, then press [{hk_scan}]. "
                "VaalBattles reads the enemies, Required Power, and Siege Weapon needs, then picks your strongest army.",
            ),
            (
                "3",
                "Swap Your Glowing Troops in Reserves",
                "#3df58b",
                "Open Reserves again and swap your troops (hold Ctrl + Click in PoE2 to quick-move cards). "
                "Green glowing cards in Reserves are the ones to take, red reverse-glowing cards in Your Army are the ones to swap out, "
                "and completed slots flip to green \u2713 CORRECT automatically.",
            ),
            (
                "4",
                f"Place Your Army & Catapult on the Battlefield  [{hk_scan} / {hk_cat}]",
                "#f5c249",
                f"Enter the battle and press [{hk_scan}] before starting. VaalBattles shows where to place each squad, "
                "marks the deadliest enemy to focus first, and lines up your Catapult with the Gate. "
                "In case of VaalBattles not recognizing correctly where to place the Catapult, "
                f"press [{hk_b1}], [{hk_b2}], [{hk_b3}] or [{hk_b4}] to move the Catapult to B1, B2, B3 or B4 anytime. "
                "Once the fight begins, the overlay switches to a live Win % tracker.",
            ),
        )

        wrap_w = 605
        for num, title, accent, desc in steps:
            card = tk.Frame(
                body, bg=theme.panel, highlightthickness=1, highlightbackground=theme.panel_border,
                padx=12, pady=8,
            )
            card.pack(fill="x", pady=4)

            top = tk.Frame(card, bg=theme.panel)
            top.pack(fill="x")
            tk.Label(
                top, text=f" STEP {num} ", bg=theme.panel_3, fg=accent,
                font=("Segoe UI", 8, "bold"), padx=6, pady=1,
            ).pack(side="left")
            tk.Label(
                top, text=f"  {title}", bg=theme.panel, fg=theme.text,
                font=("Segoe UI", 10, "bold"),
            ).pack(side="left")

            tk.Label(
                card, text=desc, bg=theme.panel, fg=theme.muted,
                font=("Segoe UI", 9), wraplength=wrap_w, justify="left", anchor="w",
            ).pack(fill="x", pady=(4, 0))

        # Hotkeys & quick tips strip (wrapped so text never clips horizontally or vertically)
        tips = tk.Frame(
            body, bg=theme.panel_2, highlightthickness=1, highlightbackground=theme.line,
            padx=12, pady=8,
        )
        tips.pack(fill="x", pady=(6, 0))
        tk.Label(
            tips,
            text=(
                f"Hotkeys:  [{hk_scan}] Smart Scan  |  [{hk_cat}] Catapult B1-B4  |  "
                f"[{hk_ov}] Overlay  |  [{hk_win}] Focus Window"
            ),
            bg=theme.panel_2, fg=theme.accent_hi, font=("Segoe UI", 8, "bold"),
            wraplength=wrap_w, justify="left", anchor="w",
        ).pack(fill="x")
        tk.Label(
            tips,
            text=(
                "Tips:\n"
                "  \u2022 Allow Benching: lets VaalBattles leave a fragile or costly squad out of the battle if sitting it out saves troops and still wins.\n"
                "  \u2022 Monte Carlo: runs thousands of simulated fights with random blue and yellow enemy modifiers to estimate your real Win % and losses.\n"
                "  \u2022 Click Keybinds in the top bar to change keys (keys PoE2 normally uses are blocked).\n"
                "  \u2022 Use Minimize Losses to save gold and power, or Max Win Margin for close fights, and adjust the Simulations slider (10k to 1M)."
            ),
            bg=theme.panel_2, fg=theme.muted, font=("Segoe UI", 8),
            wraplength=wrap_w, justify="left", anchor="w",
        ).pack(fill="x", pady=(4, 0))

        self.update_idletasks()
        win_w = max(668, self.winfo_reqwidth() + 12)
        req_h = max(560, self.winfo_reqheight() + 14)
        max_h = max(560, int(self.winfo_screenheight() * 0.90))
        final_h = min(req_h, max_h)
        self.geometry(f"{win_w}x{final_h}")
        self.minsize(min(win_w, 640), min(final_h, 620))
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Return>", lambda _e: self.destroy())


class BattleLogDialog(tk.Toplevel):
    """Player-facing history of recent battles (1-10) plus one-click full session log export."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: AppTheme,
        session_log: SessionLogger,
        *,
        on_limit_change,
        on_save_log,
        on_clear_battles,
    ):
        super().__init__(parent)
        self.theme = theme
        self.session_log = session_log
        self._on_limit_change = on_limit_change
        self._on_save_log = on_save_log
        self._on_clear_battles = on_clear_battles

        self.title("Battle Log & Diagnostics")
        self.configure(bg=theme.bg)
        self.resizable(True, True)
        self.transient(parent)
        apply_dark_titlebar(self, theme)

        hdr = tk.Frame(self, bg=theme.panel, padx=16, pady=12)
        hdr.pack(fill="x")
        top_row = tk.Frame(hdr, bg=theme.panel)
        top_row.pack(fill="x")
        tk.Label(
            top_row, text="\u25aa  BATTLE LOG", bg=theme.panel, fg=theme.accent_hi,
            font=(theme.title_font, 13, "bold"),
        ).pack(side="left")

        controls = tk.Frame(top_row, bg=theme.panel)
        controls.pack(side="right")
        tk.Label(
            controls, text="Keep last:", bg=theme.panel, fg=theme.muted, font=("Segoe UI", 8),
        ).pack(side="left", padx=(0, 4))
        self.limit_var = tk.IntVar(value=session_log.battle_limit)
        limit_choices = list(range(MIN_BATTLE_LOG_LIMIT, MAX_BATTLE_LOG_LIMIT + 1))
        lmenu = tk.OptionMenu(controls, self.limit_var, *limit_choices, command=self._handle_limit)
        lmenu.configure(
            bg=theme.panel_3, fg=theme.text, activebackground=theme.btn_hover, activeforeground=theme.text,
            relief="flat", highlightthickness=1, highlightbackground=theme.btn_border, font=("Segoe UI", 8, "bold"),
        )
        lmenu["menu"].configure(bg=theme.panel_2, fg=theme.text)
        lmenu.pack(side="left", padx=(0, 4))
        tk.Label(
            controls, text="battles (1-10)", bg=theme.panel, fg=theme.muted, font=("Segoe UI", 8),
        ).pack(side="left", padx=(0, 10))
        styled_button(
            controls, "Save Session Log...", self._handle_save, theme, primary=True, padx=9, pady=3, font_size=8,
        ).pack(side="left", padx=(0, 5))
        styled_button(
            controls, "Clear", self._handle_clear, theme, padx=8, pady=3, font_size=8,
        ).pack(side="left")

        self.sub_lbl = tk.Label(
            hdr, text="", bg=theme.panel, fg=theme.muted, font=("Segoe UI", 8), anchor="w", justify="left",
        )
        self.sub_lbl.pack(fill="x", pady=(6, 0))
        tk.Frame(self, bg=theme.accent, height=2).pack(fill="x")

        wrap = tk.Frame(self, bg=theme.bg, padx=12, pady=10)
        wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(wrap, bg=theme.bg, highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, bg=theme.bg)
        self._inner_win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._inner_win, width=e.width))
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.canvas.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(int(-1 * (e.delta / 120)), "units"))

        self._render_battles()
        self.geometry("760x600")
        self.minsize(640, 460)
        self.bind("<Escape>", lambda _e: self.destroy())

    def _handle_limit(self, raw_val):
        self._on_limit_change(clamp_battle_log_limit(raw_val))
        self._render_battles()

    def _handle_save(self):
        saved = self._on_save_log(parent=self)
        if saved is not None:
            self.sub_lbl.configure(text=f"Saved full session log to {saved.name} ({len(self.session_log.events)} app events).")

    def _handle_clear(self):
        self._on_clear_battles()
        self._render_battles()

    def _render_battles(self):
        t = self.theme
        for child in self.inner.winfo_children():
            child.destroy()

        battles = list(reversed(self.session_log.get_battles()))
        self.sub_lbl.configure(
            text=(
                f"Showing {len(battles)} of up to {self.session_log.battle_limit} recent battles  |  "
                f"{len(self.session_log.events)} app events recorded this session. "
                "Use Save Session Log to export everything detected for troubleshooting."
            )
        )
        if not battles:
            tk.Label(
                self.inner,
                text="No battles logged yet.\nScan a Battlefield with [F7] to record predicted vs actual results here.",
                bg=t.bg, fg=t.muted, font=("Segoe UI", 10), justify="center", pady=48,
            ).pack(fill="x")
            return

        for idx, b in enumerate(battles, start=1):
            card = tk.Frame(self.inner, bg=t.panel, padx=12, pady=10, highlightthickness=1, highlightbackground=t.line)
            card.pack(fill="x", pady=(0, 8))

            pred = b.get("predicted") or {}
            actual = b.get("actual") or {}
            ts = b.get("timestamp", "")
            p_pwr = int(b.get("player_power", 0))
            e_pwr = int(b.get("enemy_power", 0))
            gate = b.get("gate_slot")
            siege_txt = f"  |  Siege ({gate})" if b.get("siege") and gate else ("  |  Siege" if b.get("siege") else "")
            head = tk.Frame(card, bg=t.panel)
            head.pack(fill="x")
            tk.Label(
                head, text=f"#{idx}  {ts}  |  Power {p_pwr:,} vs {e_pwr:,}{siege_txt}",
                bg=t.panel, fg=t.text, font=("Segoe UI", 9, "bold"),
            ).pack(side="left")

            act_status = str(actual.get("status") or "not_tracked")
            act_loss = actual.get("player_loss_pct")
            if act_status == "victory":
                badge_txt = f"ACTUAL: VICTORY ({act_loss:.1f}% lost)" if act_loss is not None else "ACTUAL: VICTORY"
                badge_fg = t.green if (act_loss is None or act_loss < 40.0) else t.gold
            elif act_status == "defeat":
                badge_txt = f"ACTUAL: DEFEAT ({act_loss:.1f}% lost)" if act_loss is not None else "ACTUAL: DEFEAT"
                badge_fg = t.red
            elif act_status in ("fighting", "ended"):
                badge_txt = f"ACTUAL: {act_status.upper()} ({act_loss:.1f}% lost)" if act_loss is not None else f"ACTUAL: {act_status.upper()}"
                badge_fg = t.gold
            else:
                badge_txt = "LIVE OUTCOME NOT TRACKED"
                badge_fg = t.muted
            tk.Label(head, text=badge_txt, bg=t.panel, fg=badge_fg, font=("Segoe UI", 8, "bold")).pack(side="right")

            win_pct = float(pred.get("win_pct", 0.0))
            l10 = int(pred.get("losses_p10", 0))
            l50 = int(pred.get("losses_p50", 0))
            l90 = int(pred.get("losses_p90", 0))
            ploss_pct = float(pred.get("loss_pct", 0.0))
            focus = str(pred.get("focus_target") or "")
            sims = int(b.get("mc_simulations", 0))
            pred_line = (
                f"Predicted: {win_pct:.1f}% WIN ({sims:,} sims)  |  Losses: {l10:,}-{l90:,} (med {l50:,}, ~{ploss_pct:.0f}% pwr)"
                + (f"  |  Focus: {focus}" if focus else "")
            )
            tk.Label(
                card, text=pred_line, bg=t.panel, fg=t.accent_hi, font=("Segoe UI", 8), anchor="w", justify="left",
            ).pack(fill="x", pady=(4, 2))

            p_list = ", ".join(f"{s['slot']} {s['troop']} x{s['count']}" for s in (b.get("player_grid") or ()))
            e_list = ", ".join(f"{s['slot']} {s['troop']} x{s['count']}" for s in (b.get("enemy_grid") or ()))
            tk.Label(
                card, text=f"Your grid: {p_list or 'None'}", bg=t.panel, fg=t.muted, font=("Segoe UI", 8),
                wraplength=690, justify="left", anchor="w",
            ).pack(fill="x")
            tk.Label(
                card, text=f"Enemies:   {e_list or 'None'}", bg=t.panel, fg=t.muted, font=("Segoe UI", 8),
                wraplength=690, justify="left", anchor="w",
            ).pack(fill="x", pady=(1, 0))

            tl = actual.get("timeline") or []
            if len(tl) >= 2:
                first_t, last_t = tl[0], tl[-1]
                tk.Label(
                    card,
                    text=f"Live tracker ({actual.get('metric', 'power')}): You {first_t[1]:,} -> {last_t[1]:,}  |  Enemy {first_t[2]:,} -> {last_t[2]:,}  ({len(tl)} samples)",
                    bg=t.panel, fg=t.text, font=("Segoe UI", 8), anchor="w",
                ).pack(fill="x", pady=(3, 0))

            warns = b.get("warnings") or []
            if warns:
                tk.Label(
                    card, text="Warnings: " + " | ".join(str(w) for w in warns),
                    bg=t.panel, fg=t.gold, font=("Segoe UI", 8), wraplength=690, justify="left", anchor="w",
                ).pack(fill="x", pady=(3, 0))


class KeybindsDialog(tk.Toplevel):
    """Dark Vaal-styled interactive keybind remapper that blocks keys PoE2 normally uses."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: AppTheme,
        current_hotkeys: dict[str, str],
        on_save,
    ):
        super().__init__(parent)
        self.theme = theme
        self._on_save = on_save
        self._draft: dict[str, str] = sanitize_hotkeys(current_hotkeys)
        self._capturing: str | None = None
        self._buttons: dict[str, tk.Button] = {}

        self.title("VaalBattles - Keybinds")
        self.configure(bg=theme.bg)
        self.geometry("540x525")
        self.minsize(480, 470)
        self.transient(parent)
        self.grab_set()
        apply_dark_titlebar(self, theme)

        hdr = tk.Frame(self, bg=theme.panel, padx=16, pady=11)
        hdr.pack(fill="x")
        tk.Label(
            hdr, text=f"{theme.section_glyph}  CUSTOMIZE KEYBINDS",
            bg=theme.panel, fg=theme.accent_hi, font=(theme.title_font, 12, "bold"),
        ).pack(anchor="w")
        tk.Label(
            hdr,
            text="Click any key badge and press a new key or combo (e.g. F6, Numpad1, Alt+Q). Keys PoE2 normally uses are blocked.",
            bg=theme.panel, fg=theme.muted, font=("Segoe UI", 8), wraplength=500, justify="left",
        ).pack(anchor="w", pady=(2, 0))
        build_ornament_rail(self, theme, height=4).pack(fill="x")

        body = tk.Frame(self, bg=theme.bg, padx=14, pady=10)
        body.pack(fill="both", expand=True)

        sections = (
            ("GLOBAL HOTKEYS (ACTIVE ANYWHERE IN POE2)", GLOBAL_HOTKEY_ACTIONS, theme.accent_hi),
            ("BATTLEFIELD CATAPULT SLOTS (PREP ONLY, FLASKS HIDDEN)", CATAPULT_HOTKEY_ACTIONS, "#f5c249"),
        )
        for sec_title, actions, sec_col in sections:
            tk.Label(
                body, text=sec_title, bg=theme.bg, fg=sec_col, font=("Segoe UI", 8, "bold"), anchor="w",
            ).pack(fill="x", pady=(6, 3))
            card = tk.Frame(
                body, bg=theme.panel, highlightthickness=1, highlightbackground=theme.panel_border,
                padx=10, pady=6,
            )
            card.pack(fill="x", pady=(0, 6))
            for act in actions:
                row = tk.Frame(card, bg=theme.panel)
                row.pack(fill="x", pady=3)
                tk.Label(
                    row, text=HOTKEY_LABELS[act], bg=theme.panel, fg=theme.text,
                    font=("Segoe UI", 9, "bold"), anchor="w",
                ).pack(side="left")
                btn = tk.Button(
                    row,
                    text=self._draft[act],
                    command=lambda a=act: self._start_capture(a),
                    bg=theme.panel_3, fg=theme.accent_hi,
                    activebackground=theme.btn_hover, activeforeground=theme.accent_hi,
                    relief="flat", bd=0, highlightthickness=1, highlightbackground=theme.btn_border,
                    width=16, pady=3, font=("Segoe UI", 9, "bold"), cursor="hand2",
                )
                btn.pack(side="right")
                self._buttons[act] = btn

        self.feedback_lbl = tk.Label(
            body,
            text="Protected PoE2 keys (WASD, Q/E/R/T/F, 1–2 flasks on globals, I/P/U/G/C/Z/X, Tab, Space, F1, Ctrl+Q–T, Ctrl+U) cannot be overwritten.",
            bg=theme.panel_2, fg=theme.muted, font=("Segoe UI", 8),
            padx=10, pady=7, wraplength=490, justify="left", anchor="w",
            highlightthickness=1, highlightbackground=theme.line,
        )
        self.feedback_lbl.pack(fill="x", pady=(4, 0))

        ftr = tk.Frame(self, bg=theme.bg, padx=14, pady=10)
        ftr.pack(fill="x")
        styled_button(ftr, "Reset Defaults", self._reset_defaults, theme, padx=12, pady=5).pack(side="left")
        styled_button(ftr, "Save Keybinds", self._save, theme, primary=True, padx=16, pady=5).pack(side="right")
        styled_button(ftr, "Cancel", self.destroy, theme, padx=12, pady=5).pack(side="right", padx=(0, 8))

        self.bind("<KeyPress>", self._on_key_press)

    def _refresh_buttons(self):
        t = self.theme
        for act, btn in self._buttons.items():
            if self._capturing == act:
                btn.configure(
                    text="Press a key... [Esc]",
                    bg=t.primary, fg=t.primary_fg, highlightbackground=t.primary_border,
                )
            else:
                btn.configure(
                    text=self._draft[act],
                    bg=t.panel_3, fg=t.accent_hi, highlightbackground=t.btn_border,
                )

    def _start_capture(self, action: str):
        self._capturing = action
        self._refresh_buttons()
        self.feedback_lbl.configure(
            text=f"Listening for {HOTKEY_LABELS[action]}. Press your desired key or combo (Esc to cancel).",
            fg=self.theme.accent_hi,
        )

    def _on_key_press(self, event):
        if self._capturing is None:
            if getattr(event, "keysym", "") == "Escape":
                self.destroy()
            return
        if getattr(event, "keysym", "") == "Escape":
            self._capturing = None
            self._refresh_buttons()
            self.feedback_lbl.configure(text="Rebind cancelled.", fg=self.theme.muted)
            return "break"

        cand = tk_event_to_hotkey(event)
        if cand is None:
            return "break"  # Wait for non-modifier key

        act = self._capturing
        ok, msg_or_norm = validate_hotkey_binding(cand, action=act, current_hotkeys=self._draft)
        if not ok:
            self.feedback_lbl.configure(text=msg_or_norm, fg=self.theme.red)
            return "break"

        self._draft[act] = msg_or_norm
        self._capturing = None
        self._refresh_buttons()
        self.feedback_lbl.configure(
            text=f"Bound {HOTKEY_LABELS[act]} to {msg_or_norm}.",
            fg=self.theme.green,
        )
        return "break"

    def _reset_defaults(self):
        self._capturing = None
        self._draft = dict(DEFAULT_HOTKEYS)
        self._refresh_buttons()
        self.feedback_lbl.configure(text="Restored default VaalBattles keybinds.", fg=self.theme.green)

    def _save(self):
        self._on_save(dict(self._draft))
        self.destroy()


class TroopPickerDialog(tk.Toplevel):
    """Searchable dark Vaal-styled dialog to select a troop type and squad count for any slot."""

    def __init__(
        self,
        parent: tk.Misc,
        catalog: TroopCatalog,
        theme: AppTheme,
        *,
        title: str,
        initial: Squad | None = None,
        on_confirm=None,
    ):
        super().__init__(parent)
        self.catalog = catalog
        self.theme = theme
        self.on_confirm = on_confirm
        self.selected_troop: Troop | None = initial.troop if initial else None
        self._photos: dict[str, ImageTk.PhotoImage] = {}

        self.title(title)
        self.configure(bg=theme.bg)
        self.geometry("560x580")
        self.transient(parent)
        self.grab_set()
        apply_dark_titlebar(self, theme)

        # Header & search bar
        top = tk.Frame(self, bg=theme.panel, padx=12, pady=10)
        top.pack(fill="x")
        tk.Label(
            top, text=title, bg=theme.panel, fg=theme.accent_hi,
            font=(theme.title_font, 12, "bold"),
        ).pack(anchor="w")

        ctrl = tk.Frame(top, bg=theme.panel)
        ctrl.pack(fill="x", pady=(8, 0))
        tk.Label(ctrl, text="Search:", bg=theme.panel, fg=theme.muted, font=("Segoe UI", 9)).pack(side="left")
        self.search_var = tk.StringVar()
        entry = tk.Entry(
            ctrl, textvariable=self.search_var, bg=theme.panel_2, fg=theme.text,
            insertbackground=theme.accent_hi, relief="flat", highlightthickness=1,
            highlightbackground=theme.panel_border, font=("Segoe UI", 10),
        )
        entry.pack(side="left", fill="x", expand=True, padx=(6, 10), ipady=3)
        entry.focus_set()

        tk.Label(ctrl, text="Faction:", bg=theme.panel, fg=theme.muted, font=("Segoe UI", 9)).pack(side="left")
        self.faction_var = tk.StringVar(value="All")
        factions = ["All", "None", "Ezomyte", "Karui", "Maraketh", "Sanguar"]
        fmenu = tk.OptionMenu(ctrl, self.faction_var, *factions, command=lambda _v: self._refresh_list())
        fmenu.configure(
            bg=theme.panel_3, fg=theme.text, activebackground=theme.btn_hover,
            activeforeground=theme.text, relief="flat", highlightthickness=1,
            highlightbackground=theme.btn_border, font=("Segoe UI", 9),
        )
        fmenu["menu"].configure(bg=theme.panel_2, fg=theme.text)
        fmenu.pack(side="left", padx=(4, 0))

        # Count & action bar
        bar = tk.Frame(self, bg=theme.panel_2, padx=12, pady=8)
        bar.pack(fill="x")
        tk.Label(bar, text="Count:", bg=theme.panel_2, fg=theme.text, font=("Segoe UI", 9, "bold")).pack(side="left")
        self.count_var = tk.StringVar(value=str(initial.count if initial else 20))
        cnt_spin = tk.Spinbox(
            bar, from_=1, to=9999, textvariable=self.count_var, width=7,
            bg=theme.panel_3, fg=theme.accent_hi, buttonbackground=theme.panel_3,
            insertbackground=theme.accent_hi, relief="flat", highlightthickness=1,
            highlightbackground=theme.panel_border, font=("Segoe UI", 10, "bold"),
        )
        cnt_spin.pack(side="left", padx=(6, 14))

        self.sel_label = tk.Label(
            bar, text=(initial.troop.name if initial else "Select a troop below"),
            bg=theme.panel_2, fg=theme.accent_hi, font=("Segoe UI", 9, "bold"),
        )
        self.sel_label.pack(side="left", fill="x", expand=True)

        styled_button(bar, "Clear Slot", self._clear_slot, theme, padx=10, pady=4).pack(side="right", padx=(6, 0))
        styled_button(bar, "Apply", self._apply, theme, primary=True, padx=14, pady=4).pack(side="right")

        # Scrollable troop list
        list_wrap = tk.Frame(self, bg=theme.bg)
        list_wrap.pack(fill="both", expand=True, padx=10, pady=8)
        self.canvas = tk.Canvas(list_wrap, bg=theme.bg, bd=0, highlightthickness=0)
        sb = ttk.Scrollbar(list_wrap, orient="vertical", command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, bg=theme.bg)
        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self._win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._win_id, width=e.width))
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.canvas.bind("<Enter>", lambda _e: self.canvas.bind_all("<MouseWheel>", self._on_wheel))
        self.canvas.bind("<Leave>", lambda _e: self.canvas.unbind_all("<MouseWheel>"))

        self.search_var.trace_add("write", lambda *_a: self._refresh_list())
        self.bind("<Return>", lambda _e: self._apply())
        self.bind("<Escape>", lambda _e: self.destroy())
        self._refresh_list()

    def _on_wheel(self, event):
        if self.canvas.winfo_exists():
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _photo_for(self, troop: Troop) -> ImageTk.PhotoImage:
        ph = self._photos.get(troop.portrait_small)
        if ph is None:
            im = load_portrait_pil(troop.portrait_small, medium=False, size=(40, 40))
            ph = ImageTk.PhotoImage(im, master=self)
            self._photos[troop.portrait_small] = ph
        return ph

    def _refresh_list(self):
        for w in self.inner.winfo_children():
            w.destroy()
        q = self.search_var.get().strip().lower()
        fac = self.faction_var.get()
        t = self.theme
        for tr in self.catalog.troops:
            if fac != "All" and tr.faction != fac:
                continue
            traits_txt = " ".join(tr.short_traits())
            hay = f"{tr.name} {tr.faction} {' '.join(tr.tags)} {traits_txt}".lower()
            if q and q not in hay:
                continue
            selected = self.selected_troop is not None and self.selected_troop.id == tr.id
            row_bg = t.panel_3 if selected else t.panel
            card = tk.Frame(
                self.inner, bg=row_bg, highlightthickness=1,
                highlightbackground=(t.accent if selected else t.line),
                padx=8, pady=5, cursor="hand2",
            )
            card.pack(fill="x", pady=2)

            img_lbl = tk.Label(card, image=self._photo_for(tr), bg=row_bg, cursor="hand2")
            img_lbl.pack(side="left", padx=(0, 8))

            info = tk.Frame(card, bg=row_bg)
            info.pack(side="left", fill="x", expand=True)
            top_line = f"{tr.name}   [{tr.role_label}]   P:{tr.power}  HP:{tr.life}  DMG:{tr.damage}"
            l1 = tk.Label(info, text=top_line, bg=row_bg, fg=t.text, font=("Segoe UI", 9, "bold"), anchor="w")
            l1.pack(fill="x")
            sub = " \u2022 ".join(tr.short_traits()) or (f"Faction: {tr.faction}" if tr.faction != "None" else "Standard unit")
            if tr.resistances:
                sub = f"{sub}  |  {', '.join(tr.resistances)}"
            l2 = tk.Label(info, text=sub, bg=row_bg, fg=t.muted, font=("Segoe UI", 8), anchor="w")
            l2.pack(fill="x")

            def _pick(_e=None, troop=tr):
                self.selected_troop = troop
                self.sel_label.configure(text=f"{troop.name} (P:{troop.power})")
                self._refresh_list()

            def _dbl(_e=None, troop=tr):
                self.selected_troop = troop
                self._apply()

            for wdg in (card, img_lbl, info, l1, l2):
                wdg.bind("<Button-1>", _pick)
                wdg.bind("<Double-Button-1>", _dbl)

    def _clear_slot(self):
        if self.on_confirm:
            self.on_confirm(None)
        self.destroy()

    def _apply(self):
        if self.selected_troop is None:
            self.destroy()
            return
        try:
            cnt = max(1, int(self.count_var.get().strip()))
        except ValueError:
            cnt = 1
        if self.on_confirm:
            self.on_confirm(Squad(troop=self.selected_troop, count=cnt))
        self.destroy()


class VaalBattlesApp:
    """Complete VaalBattles desktop application & live PoE2 overlay coordinator."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.catalog = load_catalog()
        self.scanner = BattlefieldScanner(self.catalog)
        self.settings = _load_settings()
        self.theme: AppTheme = get_theme(self.settings.get("theme"))
        self.overlay = BattlefieldOverlay(self.root, self.theme)
        self.session_log = SessionLogger(
            battle_limit=clamp_battle_log_limit(self.settings.get("battle_log_limit", DEFAULT_BATTLE_LOG_LIMIT)),
            initial_battles=self.settings.get("battle_history"),
        )
        self._crash_log_path: str | None = None
        self._quit_prompt: tk.Toplevel | None = None
        self._active_battle_is_live_scan: bool = False
        self.session_log.record(
            "startup",
            f"VaalBattles v{APP_VERSION} started",
            theme=self.theme.name,
            objective=self.settings.get("objective", OBJECTIVE_PRESERVE),
            mc_simulations=self.settings.get("mc_simulations", DEFAULT_MC_SIMULATIONS),
            saved_pool_count=len(self.settings.get("saved_pool") or ()),
            battle_history_count=len(self.session_log.battles),
            battle_log_limit=self.session_log.battle_limit,
        )

        # State
        self.roster: list[Squad | None] = [None] * NUM_SLOTS
        self.enemy_grid: list[Squad | None] = [None] * NUM_SLOTS
        self.current_player_grid: list[Squad | None] = [None] * NUM_SLOTS
        self.saved_pool: list[Squad] = _deserialize_pool(self.settings.get("saved_pool"), self.catalog)
        self._saved_reserve_rows: list[list[Squad | None]] = _row_cards_from_reserve_squads(
            [s for s in self.saved_pool if s.source == "reserve"]
        )
        self.last_scan: ScanResult | None = None
        self.last_monitor: dict[str, int] | None = None
        self.last_report: SolveReport | None = None
        self.last_loadout: LoadoutRecommendation | None = None
        self.last_required_power: int = 0
        self._last_screen_was_atlas: bool = False
        self.last_solve_ms: float = 0.0
        self.view_mode: str = "optimal"  # "optimal" or "current"
        self._busy = False
        self._watch_reserves_overlay = False
        self._watch_reserves_scan = False
        self._reserves_scan_busy = False
        self._last_reserves_scan_poll_ts = 0.0
        self._last_reserves_scan_scroll_frac = 0.0
        self._last_reserves_scan_sig: tuple | None = None
        self._pending_reserves_scan_sig: tuple | None = None
        self._reserves_watch_busy = False
        self._reserves_screen_open = False
        self._last_reserves_poll_ts = 0.0
        self._last_reserves_x_offset_ref = 0.0
        self._last_reserves_y_offset_ref = 0.0
        self._last_reserves_max_rows = 8
        self._last_reserves_scroll_dy_ref = 0.0
        self._last_reserves_live_sig: tuple | None = None
        self._watch_live_battle = False
        self._live_battle_active = False
        self._live_watch_busy = False
        self._live_sim_busy = False
        self._last_live_poll_ts = 0.0
        self._live_miss_polls = 0
        self._live_start_streak = 0
        self._live_saw_prep = False
        self._live_p_init = 0
        self._live_e_init = 0
        self._live_p_cap = 0
        self._live_p_last = 0
        self._live_e_last = 0
        self._live_metric = "power"
        self.last_live_update: LiveBattleUpdate | None = None
        self._ui_queue: queue.Queue = queue.Queue()
        self._canvas_photos: list[ImageTk.PhotoImage] = []
        self._roster_photos: list[ImageTk.PhotoImage] = []
        self._header_photo: ImageTk.PhotoImage | None = None
        self._logo_photo: ImageTk.PhotoImage | None = None
        self._wordmark_photo: ImageTk.PhotoImage | None = None
        self._logo_item_id: int | None = None
        self._eye_controller: EyeAnimationController | None = None
        self._logo_master: Image.Image | None = None
        self._tray: SystemTrayIcon | None = None
        self._overlay_manual_pin = False

        # Tk variables
        self.theme_var = tk.StringVar(value=self.theme.name)
        self.objective_var = tk.StringVar(value=self.settings.get("objective", OBJECTIVE_PRESERVE))
        self.allow_bench_var = tk.BooleanVar(value=bool(self.settings.get("allow_bench", False)))
        self.siege_weapon_var = tk.BooleanVar(value=False)
        self.siege_slot_var = tk.StringVar(value="Auto")
        self.auto_overlay_var = tk.BooleanVar(value=bool(self.settings.get("auto_show_overlay_on_scan", True)))
        self.live_battle_var = tk.BooleanVar(value=bool(self.settings.get("live_battle_tracker", True)))
        try:
            init_sims = max(MIN_MC_SIMULATIONS, min(MAX_MC_SIMULATIONS, int(self.settings.get("mc_simulations", DEFAULT_MC_SIMULATIONS))))
        except (TypeError, ValueError):
            init_sims = DEFAULT_MC_SIMULATIONS
        self.mc_simulations_var = tk.IntVar(value=init_sims)
        self.mc_slider_var = tk.DoubleVar(value=_sims_to_slider_pos(init_sims))
        self.minimize_to_tray_var = tk.BooleanVar(value=bool(self.settings.get("minimize_to_tray", False)))
        res_n = sum(1 for s in self.saved_pool if s.source == "reserve")
        init_hint = (
            f"Ready ({res_n} Reserves saved). Press F7 on Reserves, a Map/Mission, or a Battlefield."
            if res_n > 0
            else "Ready. Press F7 on your Reserves screen to save troops, then F7 on a Map or Battlefield."
        )
        self.status_var = tk.StringVar(value=init_hint)

        # Configure main window
        self.root.title(f"VaalBattles v{APP_VERSION} - Conquerors of Wraeclast Battle Solver")
        self.root.geometry("1280x840")
        self.root.minsize(1040, 700)
        self.root.configure(bg=self.theme.bg)
        apply_dark_titlebar(self.root, self.theme)
        self._set_window_icon()

        # Hotkeys (validated against PoE2's default controls)
        self.hotkeys = sanitize_hotkeys(self.settings.get("hotkeys"))
        self.hotkey_mgr = GlobalHotkeyManager(self.hotkeys)
        self.hotkey_mgr.start()
        self._digit_watcher = BattlefieldKeyWatcher(self.hotkeys)

        # Build UI + load sample demo battle so the visual board is immediately alive on launch!
        self._build_ui()
        self._load_sample_battle(solve_now=True)

        # Track cursor across main window for animated Vaal eye emblem (never gated on OS visual effects)
        self.root.bind("<Motion>", self._on_window_motion, add="+")
        self.root.bind("<Leave>", self._on_window_leave, add="+")
        self.root.bind("<Unmap>", self._on_root_unmap, add="+")
        self.root.bind("<KeyPress>", self._on_app_key_press, add="+")

        # Start native Windows system tray icon
        if tray_supported():
            logo_asset = f"{ARTWORK_REL}/{self.theme.logo_file}"
            self._tray = SystemTrayIcon(
                icon_asset=logo_asset,
                dispatch=self._ui_queue.put,
                on_open=self._show_main_window,
                on_scan=self.scan_live_game,
                on_toggle_overlay=self.toggle_overlay,
                on_exit=self._request_close,
                get_state=lambda: {"overlay_visible": self.overlay.visible},
            )
            self._tray.start()
            self._update_tray_tooltip()

        # Warm up EasyOCR in background so first F7 live scan is fast!
        self.scanner.warmup_ocr_async()

        # Periodic loop for global hotkeys + foreground overlay auto-visibility
        self.root.protocol("WM_DELETE_WINDOW", self._request_close)
        self.root.after(80, self._tick)

    def _update_tray_tooltip(self):
        if self._tray is not None and self._tray.active:
            self._tray.set_tooltip("VaalBattles - Overlay Active" if self.overlay.visible else "VaalBattles - Ready")

    def _show_main_window(self):
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.focus_force()
            activate_main_window(self.root)
        except tk.TclError:
            pass

    def _hide_to_tray_if_iconic(self):
        if not bool(self.minimize_to_tray_var.get()):
            return
        if self._tray is None or not self._tray.active:
            return
        try:
            if self.root.state() == "iconic":
                self.root.withdraw()
        except tk.TclError:
            pass

    def _on_root_unmap(self, event):
        if event.widget is not self.root or not bool(self.minimize_to_tray_var.get()):
            return
        if self._tray is None or not self._tray.active:
            return
        try:
            if self.root.state() == "iconic":
                self.root.after(10, self._hide_to_tray_if_iconic)
        except tk.TclError:
            pass

    def _render_eye_frame(self, dx: int, dy: int, blink: float):
        if self._logo_master is None or not hasattr(self, "header_canvas") or not self.header_canvas.winfo_exists():
            return
        if self._logo_item_id is None:
            return
        rendered = logo_with_gaze(self._logo_master, dx, dy, blink).resize((54, 54), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(rendered, master=self.root)
        self._logo_photo = photo
        self.header_canvas.itemconfigure(self._logo_item_id, image=photo)

    def _on_window_motion(self, event):
        if self._eye_controller is None:
            return
        try:
            eye_x = self.root.winfo_rootx() + 38
            eye_y = self.root.winfo_rooty() + 37
            dx = event.x_root - eye_x
            dy = event.y_root - eye_y
            dist = max(120.0, (dx * dx + dy * dy) ** 0.5)
            self._eye_controller.set_pointer_gaze(round(12.0 * dx / dist), round(12.0 * dy / dist))
        except Exception:
            pass

    def _on_window_leave(self, _event):
        if self._eye_controller is not None:
            self._eye_controller.set_pointer_gaze(0, 0)

    def _set_window_icon(self):
        logo = load_artwork(self.theme.logo_file)
        if logo is not None:
            try:
                artwork = ImageEnhance.Brightness(logo.convert("RGBA")).enhance(1.20)
                icons = [
                    ImageTk.PhotoImage(artwork.resize((size, size), Image.Resampling.LANCZOS), master=self.root)
                    for size in (16, 24, 32, 48, 64, 128, 256)
                ]
                self.root.iconphoto(True, *icons)
                self.root.iconphoto(False, *icons)
                self._win_icos = icons
            except Exception:
                pass

    def _build_ui(self):
        if self._eye_controller is not None:
            self._eye_controller.stop()
            self._eye_controller = None
        for child in self.root.winfo_children():
            if child is not self.overlay.win:
                child.destroy()

        t = self.theme
        self.root.configure(bg=t.bg)
        self._logo_master = load_artwork(t.logo_file)
        self._logo_item_id = None

        # ── 1. Ornate VaalAuras-Style Header ─────────────────────────────────
        header_h = 74
        self.header_canvas = tk.Canvas(self.root, height=header_h, bg=t.panel, bd=0, highlightthickness=0)
        self.header_canvas.pack(fill="x")

        # Left brand & right action container layered cleanly inside header
        self.header_bar = tk.Frame(self.root, bg=t.panel)
        self._header_state = {"w": 0}

        def _redraw_header(event=None):
            w = max(1, event.width if event else self.header_canvas.winfo_width())
            if w == self._header_state["w"]:
                return
            self._header_state["w"] = w
            self.header_canvas.delete("all")
            bg_img = render_header_backdrop(t, w, header_h)
            self._header_photo = ImageTk.PhotoImage(bg_img, master=self.root)
            self.header_canvas.create_image(0, 0, image=self._header_photo, anchor="nw")

            x_text = 18
            if self._logo_master is not None:
                emblem = self._logo_master.resize((54, 54), Image.Resampling.LANCZOS)
                self._logo_photo = ImageTk.PhotoImage(emblem, master=self.root)
                self._logo_item_id = self.header_canvas.create_image(38, header_h // 2, image=self._logo_photo)
                x_text = 74

            wm = render_uniform_wordmark(t.wordmark_file, target_letter_h=28)
            if wm is not None:
                self._wordmark_photo = ImageTk.PhotoImage(wm, master=self.root)
                self.header_canvas.create_image(x_text, 25, anchor="w", image=self._wordmark_photo)
            else:
                self.header_canvas.create_text(
                    x_text, 25, anchor="w", text="VAALBATTLES",
                    fill=t.accent_hi, font=(t.title_font, 22, "bold"),
                )
            self.header_canvas.create_text(
                x_text + 2, 57, anchor="w", text="Conquerors of Wraeclast Battle Solver",
                fill=t.muted, font=("Segoe UI", 9),
            )

        self.header_canvas.bind("<Configure>", _redraw_header)
        if self._logo_master is not None:
            self._eye_controller = EyeAnimationController(
                self.header_canvas,
                self._render_eye_frame,
                allow_twitch_lock=True,
            )
            self._eye_controller.start()

        # Action toolbar overlaid cleanly on right of header via place()
        hdr_actions = tk.Frame(self.header_canvas, bg=t.panel, padx=8, pady=6, highlightthickness=1, highlightbackground=t.panel_border)
        hdr_actions.place(relx=1.0, rely=0.5, anchor="e", x=-14)

        self.scan_btn = styled_button(
            hdr_actions, f"Scan Live Game [{self.hotkeys['scan']}]", self.scan_live_game, t,
            primary=True, padx=10, pady=5, font_size=9,
        )
        self.scan_btn.pack(side="left", padx=(0, 5))
        styled_button(
            hdr_actions, "Load Screenshot...", self.load_screenshot_file, t, padx=8, pady=5,
        ).pack(side="left", padx=(0, 5))
        self.overlay_btn = styled_button(
            hdr_actions, f"Overlay: OFF [{self.hotkeys['toggle_overlay']}]", self.toggle_overlay, t, padx=8, pady=5,
        )
        self.overlay_btn.pack(side="left", padx=(0, 5))
        styled_button(
            hdr_actions, "Keybinds", self.show_keybinds, t, padx=8, pady=5,
        ).pack(side="left", padx=(0, 5))
        styled_button(
            hdr_actions, "Battle Log", self.show_battle_log, t, padx=8, pady=5,
        ).pack(side="left", padx=(0, 5))
        styled_button(
            hdr_actions, "How to Use", self.show_how_to_use, t, padx=8, pady=5,
        ).pack(side="left", padx=(0, 8))

        tk.Label(hdr_actions, text="Theme:", bg=t.panel, fg=t.muted, font=("Segoe UI", 8)).pack(side="left")
        tmenu = tk.OptionMenu(hdr_actions, self.theme_var, *APP_THEME_NAMES, command=self._on_theme_change)
        tmenu.configure(
            bg=t.panel_3, fg=t.text, activebackground=t.btn_hover, activeforeground=t.text,
            relief="flat", highlightthickness=1, highlightbackground=t.btn_border, font=("Segoe UI", 8),
        )
        tmenu["menu"].configure(bg=t.panel_2, fg=t.text)
        tmenu.pack(side="left", padx=(4, 0))

        # Embossed Vaal ornament rail
        build_ornament_rail(self.root, t, height=6).pack(fill="x")

        # ── 2. Solver Controls & Outcome Summary Strip ───────────────────────
        ctrl_strip = tk.Frame(self.root, bg=t.panel, padx=14, pady=7, highlightthickness=1, highlightbackground=t.line)
        ctrl_strip.pack(fill="x", padx=10, pady=(8, 6))

        ctrl_row1 = tk.Frame(ctrl_strip, bg=t.panel)
        ctrl_row1.pack(fill="x")

        left_ctrl = tk.Frame(ctrl_row1, bg=t.panel)
        left_ctrl.pack(side="left")

        tk.Label(left_ctrl, text="Goal:", bg=t.panel, fg=t.muted, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 6))
        self.btn_preserve = styled_button(
            left_ctrl, "Minimize Losses", lambda: self._set_objective(OBJECTIVE_PRESERVE), t,
            primary=(self.objective_var.get() == OBJECTIVE_PRESERVE), padx=10, pady=3, font_size=8,
        )
        self.btn_preserve.pack(side="left", padx=(0, 4))
        self.btn_maxwin = styled_button(
            left_ctrl, "Max Win Margin", lambda: self._set_objective(OBJECTIVE_MAX_WIN), t,
            primary=(self.objective_var.get() == OBJECTIVE_MAX_WIN), padx=10, pady=3, font_size=8,
        )
        self.btn_maxwin.pack(side="left", padx=(0, 10))

        tk.Checkbutton(
            left_ctrl, text="Allow Benching", variable=self.allow_bench_var,
            command=self._on_option_change,
            bg=t.panel, fg=t.text, selectcolor=t.panel_3, activebackground=t.panel,
            activeforeground=t.text, font=("Segoe UI", 8),
        ).pack(side="left", padx=(0, 6))

        tk.Checkbutton(
            left_ctrl, text="Siege (7+1)", variable=self.siege_weapon_var,
            command=self._on_option_change,
            bg=t.panel, fg="#f5c249", selectcolor=t.panel_3, activebackground=t.panel,
            activeforeground="#f5c249", font=("Segoe UI", 8, "bold"),
        ).pack(side="left", padx=(0, 2))

        tk.Label(left_ctrl, text="Gate:", bg=t.panel, fg=t.muted, font=("Segoe UI", 8)).pack(side="left")
        gmenu = tk.OptionMenu(left_ctrl, self.siege_slot_var, "Auto", "B1", "B2", "B3", "B4", command=lambda _v: self._on_siege_slot_change())
        gmenu.configure(
            bg=t.panel_3, fg="#f5c249", activebackground=t.panel_2, activeforeground="#f5c249",
            highlightthickness=1, highlightbackground=t.btn_border, bd=0, padx=5, pady=1, font=("Segoe UI", 8, "bold"),
        )
        gmenu["menu"].configure(bg=t.panel_2, fg=t.text)
        gmenu.pack(side="left", padx=(2, 6))

        tk.Checkbutton(
            left_ctrl, text="Auto-Overlay on Scan", variable=self.auto_overlay_var,
            command=self._save_prefs,
            bg=t.panel, fg=t.text, selectcolor=t.panel_3, activebackground=t.panel,
            activeforeground=t.text, font=("Segoe UI", 8),
        ).pack(side="left", padx=(0, 6))

        tk.Checkbutton(
            left_ctrl, text="Live Battle Win %", variable=self.live_battle_var,
            command=self._on_live_tracker_toggle,
            bg=t.panel, fg="#3df58b", selectcolor=t.panel_3, activebackground=t.panel,
            activeforeground="#3df58b", font=("Segoe UI", 8, "bold"),
        ).pack(side="left", padx=(0, 6))

        if tray_supported():
            tk.Checkbutton(
                left_ctrl, text="Minimize to tray", variable=self.minimize_to_tray_var,
                command=self._save_prefs,
                bg=t.panel, fg=t.text, selectcolor=t.panel_3, activebackground=t.panel,
                activeforeground=t.text, font=("Segoe UI", 8),
            ).pack(side="left", padx=(0, 8))

        self.btn_view_toggle = styled_button(
            left_ctrl, "Viewing: Optimal", self._toggle_view_mode, t, padx=9, pady=3, font_size=8,
        )
        self.btn_view_toggle.pack(side="left")

        # Right side of row 1: Simulations slider (10,000 -> 1,000,000)
        sim_box = tk.Frame(ctrl_row1, bg=t.panel)
        sim_box.pack(side="right")
        self.sims_lbl = tk.Label(
            sim_box,
            text=f"Simulations: {self.mc_simulations_var.get():,}",
            bg=t.panel, fg=t.accent_hi, font=("Segoe UI", 8, "bold"), width=20, anchor="e",
        )
        self.sims_lbl.pack(side="left", padx=(0, 6))
        self.sims_scale = tk.Scale(
            sim_box,
            from_=0.0, to=100.0, resolution=1.0, orient="horizontal", showvalue=False,
            variable=self.mc_slider_var,
            command=self._on_sims_slide,
            length=150, sliderlength=14, width=10,
            bg=t.panel, fg=t.accent_hi, troughcolor=t.panel_3,
            activebackground=t.accent, highlightthickness=0, bd=0,
        )
        self.sims_scale.pack(side="left")
        self.sims_scale.bind("<ButtonRelease-1>", self._on_sims_commit)

        # Row 2: Full-width outcome & Monte Carlo confidence strip
        self.outcome_frame = tk.Frame(
            ctrl_strip, bg=t.panel_2, padx=12, pady=4, highlightthickness=1, highlightbackground=t.panel_border
        )
        self.outcome_frame.pack(fill="x", pady=(6, 0))
        self.outcome_verdict_lbl = tk.Label(
            self.outcome_frame, text="READY", bg=t.panel_2, fg=t.accent_hi, font=("Segoe UI", 10, "bold"),
        )
        self.outcome_verdict_lbl.pack(side="left", padx=(0, 10))
        self.outcome_stats_lbl = tk.Label(
            self.outcome_frame, text="Click any slot or press F7 on Reserves, Atlas Map, or Battlefield",
            bg=t.panel_2, fg=t.text, font=("Segoe UI", 9),
        )
        self.outcome_stats_lbl.pack(side="left")

        # ── 3. Main Split: Visual Battlefield (Left) + Roster & Guide (Right) ─
        main = tk.Frame(self.root, bg=t.bg)
        main.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        main.columnconfigure(0, weight=13)
        main.columnconfigure(1, weight=6)
        main.rowconfigure(0, weight=1)

        # Left panel: Interactive Diagonal Battlefield Canvas
        board_wrap = tk.Frame(main, bg=t.panel, highlightthickness=1, highlightbackground=t.panel_border)
        board_wrap.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        board_hdr = tk.Frame(board_wrap, bg=t.panel_2, padx=10, pady=5)
        board_hdr.pack(fill="x")
        tk.Label(
            board_hdr, text=f"{t.section_glyph}  BATTLEFIELD DEPLOYMENT MAP",
            bg=t.panel_2, fg=t.accent_hi, font=(t.title_font, 10, "bold"),
        ).pack(side="left")
        tk.Label(
            board_hdr, text="Click any Enemy or Player slot to edit  \u2022  Orange/Blue/Gold dashed lines = Active Allied Buffs",
            bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8),
        ).pack(side="right")

        self.board_canvas = tk.Canvas(board_wrap, bg="#141312", bd=0, highlightthickness=0, cursor="hand2")
        self.board_canvas.pack(fill="both", expand=True)
        self.board_canvas.bind("<Configure>", lambda _e: self._draw_battlefield())
        self.board_canvas.bind("<Button-1>", self._on_board_click)

        # Right panel: Roster Tray + Tactical Breakdown
        side = tk.Frame(main, bg=t.bg)
        side.grid(row=0, column=1, sticky="nsew")
        side.rowconfigure(0, weight=0)
        side.rowconfigure(1, weight=1)
        side.columnconfigure(0, weight=1)

        # Roster Tray card
        roster_card = tk.Frame(side, bg=t.panel, highlightthickness=1, highlightbackground=t.panel_border)
        roster_card.grid(row=0, column=0, sticky="ew", pady=(0, 8))

        rhdr = tk.Frame(roster_card, bg=t.panel_2, padx=10, pady=5)
        rhdr.pack(fill="x")
        tk.Label(
            rhdr, text=f"{t.section_glyph}  YOUR ARMY & RESERVES",
            bg=t.panel_2, fg=t.accent_hi, font=(t.title_font, 10, "bold"),
        ).pack(side="left")
        self.roster_power_lbl = tk.Label(rhdr, text="Power: 0", bg=t.panel_2, fg=t.gold, font=("Segoe UI", 9, "bold"))
        self.roster_power_lbl.pack(side="right")

        res_strip = tk.Frame(roster_card, bg=t.panel_3, padx=10, pady=4)
        res_strip.pack(fill="x")
        self.reserves_badge_lbl = tk.Label(
            res_strip, text="Reserves: Not scanned (F7 on Reserves tab)",
            bg=t.panel_3, fg=t.muted, font=("Segoe UI", 8, "bold"),
        )
        self.reserves_badge_lbl.pack(side="left")
        self.btn_highlight_reserves = styled_button(
            res_strip, "Highlight Reserves", self._preview_reserves_overlay, t, padx=8, pady=2, font_size=7,
        )
        self.btn_highlight_reserves.pack(side="right")

        self.roster_grid_frame = tk.Frame(roster_card, bg=t.panel, padx=8, pady=8)
        self.roster_grid_frame.pack(fill="x")

        r_btns = tk.Frame(roster_card, bg=t.panel, padx=8)
        r_btns.pack(fill="x", pady=(0, 8))
        styled_button(r_btns, "Re-Solve Now", self.run_solver, t, primary=True, padx=10, pady=3, font_size=8).pack(side="left", padx=(0, 6))
        styled_button(r_btns, "Sample Battle", lambda: self._load_sample_battle(solve_now=True), t, padx=8, pady=3, font_size=8).pack(side="left", padx=(0, 6))
        styled_button(r_btns, "Clear All", self._clear_all, t, padx=8, pady=3, font_size=8).pack(side="right")

        # Tactical Placement Breakdown card
        guide_card = tk.Frame(side, bg=t.panel, highlightthickness=1, highlightbackground=t.panel_border)
        guide_card.grid(row=1, column=0, sticky="nsew")

        ghdr = tk.Frame(guide_card, bg=t.panel_2, padx=10, pady=5)
        ghdr.pack(fill="x")
        tk.Label(
            ghdr, text=f"{t.section_glyph}  PLACEMENT GUIDE & MATCHUPS",
            bg=t.panel_2, fg=t.accent_hi, font=(t.title_font, 10, "bold"),
        ).pack(side="left")

        guide_body = tk.Frame(guide_card, bg=t.panel)
        guide_body.pack(fill="both", expand=True, padx=6, pady=6)
        self.guide_canvas = tk.Canvas(guide_body, bg=t.panel, bd=0, highlightthickness=0)
        gsb = ttk.Scrollbar(guide_body, orient="vertical", command=self.guide_canvas.yview)
        self.guide_inner = tk.Frame(self.guide_canvas, bg=t.panel)
        self.guide_inner.bind("<Configure>", lambda _e: self.guide_canvas.configure(scrollregion=self.guide_canvas.bbox("all")))
        self._guide_win = self.guide_canvas.create_window((0, 0), window=self.guide_inner, anchor="nw")
        self.guide_canvas.bind("<Configure>", lambda e: self.guide_canvas.itemconfigure(self._guide_win, width=e.width))
        self.guide_canvas.configure(yscrollcommand=gsb.set)
        self.guide_canvas.pack(side="left", fill="both", expand=True)
        gsb.pack(side="right", fill="y")

        # ── 4. Bottom Status Bar ─────────────────────────────────────────────
        status_bar = tk.Frame(self.root, bg=t.panel_2, padx=12, pady=4, highlightthickness=1, highlightbackground=t.line)
        status_bar.pack(fill="x")
        tk.Label(status_bar, textvariable=self.status_var, bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8)).pack(side="left")
        self.status_hotkeys_lbl = tk.Label(status_bar, text="", bg=t.panel_2, fg=t.accent, font=("Segoe UI", 8, "bold"))
        self.status_hotkeys_lbl.pack(side="right")
        self._refresh_hotkey_labels()

        self._render_all()

    # ── Settings & Controls Callbacks ────────────────────────────────────────

    def _save_prefs(self):
        self.settings["theme"] = self.theme.name
        self.settings["objective"] = self.objective_var.get()
        self.settings["allow_bench"] = bool(self.allow_bench_var.get())
        self.settings["auto_show_overlay_on_scan"] = bool(self.auto_overlay_var.get())
        self.settings["live_battle_tracker"] = bool(self.live_battle_var.get())
        self.settings["minimize_to_tray"] = bool(self.minimize_to_tray_var.get())
        self.settings["mc_simulations"] = int(self.mc_simulations_var.get())
        self.settings["hotkeys"] = dict(self.hotkeys)
        self.settings["saved_pool"] = _serialize_pool(self.saved_pool)
        self.settings["battle_log_limit"] = int(self.session_log.battle_limit)
        self.settings["battle_history"] = self.session_log.get_battles()
        _save_settings(self.settings)

    def _refresh_hotkey_labels(self):
        if hasattr(self, "scan_btn") and self.scan_btn.winfo_exists():
            self.scan_btn.configure(text=f"Scan Live Game [{self.hotkeys['scan']}]")
        self._update_overlay_button()
        if hasattr(self, "status_hotkeys_lbl") and self.status_hotkeys_lbl.winfo_exists():
            cat_h = format_catapult_keys_hint(self.hotkeys)
            hk_txt = (
                f"Hotkeys:  [{self.hotkeys['scan']}] Scan   |   [{cat_h}] Catapult B1\u2013B4   |   "
                f"[{self.hotkeys['toggle_overlay']}] Overlay   |   [{self.hotkeys['show_window']}] Window"
            )
            self.status_hotkeys_lbl.configure(text=hk_txt)

    def show_keybinds(self):
        # Pause Win32 global hotkeys while capturing so currently-bound keys reach the dialog cleanly
        self.hotkey_mgr.stop()
        dlg = KeybindsDialog(self.root, self.theme, self.hotkeys, self._apply_hotkeys)
        dlg.bind("<Destroy>", lambda e: self._resume_hotkeys_after_dialog(e, dlg), add="+")

    def _resume_hotkeys_after_dialog(self, event, dlg):
        if event.widget is dlg:
            self.hotkey_mgr.update_bindings(self.hotkeys)

    def _apply_hotkeys(self, new_hotkeys: dict[str, str]):
        self.hotkeys = sanitize_hotkeys(new_hotkeys)
        self._save_prefs()
        self.hotkey_mgr.update_bindings(self.hotkeys)
        self._digit_watcher.update_bindings(self.hotkeys)
        self._refresh_hotkey_labels()
        if self.overlay.visible:
            self.overlay._last_hotkeys = dict(self.hotkeys)
            self.overlay.show_existing()
        self.status_var.set(
            f"Keybinds updated: [{self.hotkeys['scan']}] Scan, [{format_catapult_keys_hint(self.hotkeys)}] Catapult B1\u2013B4, "
            f"[{self.hotkeys['toggle_overlay']}] Overlay, [{self.hotkeys['show_window']}] Window."
        )

    def _disarm_live_battle(self, *, clear_update: bool = True):
        self._watch_live_battle = False
        self._live_battle_active = False
        self._live_miss_polls = 0
        self._live_start_streak = 0
        self._live_saw_prep = False
        self._live_p_init = 0
        self._live_e_init = 0
        self._live_p_cap = 0
        self._live_p_last = 0
        self._live_e_last = 0
        self._live_metric = "power"
        if clear_update:
            self.last_live_update = None

    def _on_live_tracker_toggle(self):
        self._save_prefs()
        if not bool(self.live_battle_var.get()):
            self._disarm_live_battle(clear_update=True)
            if self.overlay.visible and self.overlay.mode == "live_battle":
                self.overlay.hide()
                self._update_overlay_button()
            self._render_outcome_banner()

    def _on_sims_slide(self, raw_val: str):
        try:
            sims = _slider_pos_to_sims(float(raw_val))
        except (TypeError, ValueError):
            return
        self.mc_simulations_var.set(sims)
        if hasattr(self, "sims_lbl") and self.sims_lbl.winfo_exists():
            self.sims_lbl.configure(text=f"Simulations: {sims:,}")

    def _on_sims_commit(self, _event=None):
        sims = _slider_pos_to_sims(self.mc_slider_var.get())
        self.mc_simulations_var.set(sims)
        if hasattr(self, "sims_lbl") and self.sims_lbl.winfo_exists():
            self.sims_lbl.configure(text=f"Simulations: {sims:,}")
        self._save_prefs()
        if any(self.enemy_grid) and (any(self.roster) or self.saved_pool):
            self.run_solver()

    def _on_theme_change(self, name: str):
        self.theme = get_theme(name)
        self._save_prefs()
        apply_dark_titlebar(self.root, self.theme)
        self._set_window_icon()
        if self._tray is not None and self._tray.active:
            self._tray.set_icon(f"{ARTWORK_REL}/{self.theme.logo_file}")
        self.overlay.set_theme(self.theme)
        self._build_ui()

    def _set_objective(self, obj: str):
        self.objective_var.set(obj)
        self._save_prefs()
        self._refresh_goal_buttons()
        self.run_solver()

    def _refresh_goal_buttons(self):
        t = self.theme
        for btn, active in (
            (self.btn_preserve, self.objective_var.get() == OBJECTIVE_PRESERVE),
            (self.btn_maxwin, self.objective_var.get() == OBJECTIVE_MAX_WIN),
        ):
            bg = t.primary if active else t.panel_3
            fg = t.primary_fg if active else t.text
            border = t.primary_border if active else t.btn_border
            btn.configure(bg=bg, fg=fg, highlightbackground=border, font=("Segoe UI", 8, "bold" if active else "normal"))

    def _locked_siege_slot(self) -> int | None:
        val = self.siege_slot_var.get()
        mapping = {"B1": 4, "B2": 5, "B3": 6, "B4": 7}
        return mapping.get(val)

    def _on_siege_slot_change(self):
        if self._locked_siege_slot() is not None and not bool(self.siege_weapon_var.get()):
            self.siege_weapon_var.set(True)
        self.session_log.record("gate_change", f"Gate dropdown set to {self.siege_slot_var.get()}")
        self.run_solver(
            record_battle=self._active_battle_is_live_scan,
            replace_active_battle=self._active_battle_is_live_scan,
        )

    def _set_catapult_lane(self, digit: int):
        """Map keys 1..4 straight to Siege Weapon slot B1..B4 and immediately re-solve."""
        if digit not in (1, 2, 3, 4) or self._busy:
            return
        target_label = f"B{digit}"
        target_slot = NUM_COLS + (digit - 1)
        if (
            bool(self.siege_weapon_var.get())
            and self.siege_slot_var.get() == target_label
            and self.last_report is not None
            and self.last_report.best.siege_slot == target_slot
        ):
            return
        self.siege_weapon_var.set(True)
        self.siege_slot_var.set(target_label)
        self.session_log.record("gate_override", f"Hotkey mapped Catapult to {target_label}")
        self.status_var.set(f"Catapult mapped to {target_label}. Re-solving around Siege Weapon...")
        self.run_solver(
            show_overlay=self.overlay.visible,
            record_battle=self._active_battle_is_live_scan,
            replace_active_battle=self._active_battle_is_live_scan,
        )

    def _on_app_key_press(self, event):
        # Never hijack typing inside search boxes, spinboxes, or modal dialogs
        w = getattr(event, "widget", None)
        if w is not None:
            if isinstance(w, (tk.Entry, tk.Spinbox, ttk.Entry, ttk.Spinbox, tk.Text)):
                return
            try:
                if w.winfo_toplevel() is not self.root:
                    return
            except Exception:
                return
        if getattr(self, "_live_battle_active", False):
            return
        pressed = tk_event_to_hotkey(event)
        if not pressed:
            return
        for digit, act in enumerate(CATAPULT_HOTKEY_ACTIONS, start=1):
            if self.hotkeys.get(act) == pressed:
                self._set_catapult_lane(digit)
                return

    def _on_option_change(self):
        self._save_prefs()
        self.run_solver()

    def _toggle_view_mode(self):
        if self.view_mode == "optimal" and any(self.current_player_grid):
            self.view_mode = "current"
            self.btn_view_toggle.configure(text="Viewing: Current")
        else:
            self.view_mode = "optimal"
            self.btn_view_toggle.configure(text="Viewing: Optimal")
        self._draw_battlefield()

    def show_how_to_use(self):
        HowToUseDialog(self.root, self.theme, self.hotkeys)

    def show_battle_log(self):
        BattleLogDialog(
            self.root,
            self.theme,
            self.session_log,
            on_limit_change=self._set_battle_log_limit,
            on_save_log=self.save_session_log,
            on_clear_battles=self._clear_battle_history,
        )

    def _set_battle_log_limit(self, limit: int):
        new_lim = self.session_log.set_battle_limit(limit)
        self.session_log.record("settings", f"Battle log retention set to {new_lim}")
        self._save_prefs()

    def _clear_battle_history(self):
        self.session_log.clear_battles()
        self.session_log.record("battle_log", "Cleared player battle history")
        self._save_prefs()

    def save_session_log(self, path=None, *, parent=None, on_error=None) -> Path | None:
        if path is None:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = filedialog.asksaveasfilename(
                parent=parent or self.root,
                title="Save VaalBattles session log",
                initialdir=Path.home(),
                initialfile=f"vaalbattles_session_{stamp}.json",
                defaultextension=".json",
                filetypes=(("VaalBattles session log", "*.json"), ("All files", "*.*")),
            )
            if not path:
                return None
        try:
            crash_log = None
            crash_path = getattr(self, "_crash_log_path", None)
            if crash_path:
                try:
                    with open(crash_path, "r", encoding="utf-8", errors="replace") as handle:
                        crash_log = handle.read(128_000)
                except OSError:
                    pass
            saved = self.session_log.save_session_log(
                path,
                settings=self.settings,
                status=self.status_var.get(),
                crash_log=crash_log,
            )
        except OSError as error:
            self.session_log.record("error", f"Could not save session log: {error}")
            if on_error is not None:
                on_error("Could not save the log. Choose another location or quit without saving.")
            else:
                self.status_var.set(f"Could not save session log: {error}")
            return None
        self.status_var.set(f"Saved session log as {saved.name} ({len(self.session_log.events)} events).")
        return saved

    def _clear_all(self):
        self.roster = [None] * NUM_SLOTS
        self.enemy_grid = [None] * NUM_SLOTS
        self.current_player_grid = [None] * NUM_SLOTS
        self.last_scan = None
        self.last_report = None
        self.last_loadout = None
        self.last_required_power = 0
        self.siege_weapon_var.set(False)
        self.siege_slot_var.set("Auto")
        self._last_screen_was_atlas = False
        self._watch_reserves_overlay = False
        self._active_battle_is_live_scan = False
        self._disarm_live_battle(clear_update=True)
        self.overlay.hide()
        self._update_overlay_button()
        self.status_var.set("Board cleared. Press F7 on Reserves, a Map/Mission, or a Battlefield in PoE2.")
        self._render_all()

    def _load_sample_battle(self, *, solve_now: bool = True):
        """Load a realistic Conquerors of Wraeclast battle so the UI is immediately interactive."""
        def _sq(name: str, count: int, r_idx: int = -1) -> Squad:
            return Squad(troop=self.catalog.get(name), count=count, roster_index=r_idx)

        self.roster = [
            _sq("Azak Shaman", 48, 0),
            _sq("Quadrilla", 19, 1),
            _sq("Cultist Archer", 30, 2),
            _sq("Hedge Knight", 22, 3),
            _sq("Ezomyte Cleaver", 84, 4),
            _sq("Skeleton Spriggan", 56, 5),
            _sq("Faridun Butcher", 10, 6),
            _sq("Cultist Witch", 30, 7),
        ]
        self.enemy_grid = [
            _sq("Skeleton Spriggan", 38),
            _sq("Cultist Witch", 12),
            _sq("Skeleton Spriggan", 33),
            _sq("Quadrilla", 21),
            _sq("Cultist Witch", 14),
            _sq("Cultist Archer", 25),
            _sq("Cultist Archer", 34),
            None,
        ]
        self.current_player_grid = [
            _sq("Hedge Knight", 22, 3),
            _sq("Ezomyte Cleaver", 84, 4),
            _sq("Faridun Butcher", 10, 6),
            _sq("Quadrilla", 19, 1),
            _sq("Cultist Witch", 30, 7),
            _sq("Skeleton Spriggan", 56, 5),
            _sq("Cultist Archer", 30, 2),
            _sq("Azak Shaman", 48, 0),
        ]
        self.last_scan = None
        self.last_loadout = None
        self.last_required_power = 0
        self.siege_weapon_var.set(False)
        self.siege_slot_var.set("Auto")
        self._last_screen_was_atlas = False
        self._watch_reserves_overlay = False
        self._active_battle_is_live_scan = False
        self.view_mode = "optimal"
        if solve_now:
            self.run_solver()
        else:
            self._render_all()

    # ── Scanning & Solving (Async Worker) ────────────────────────────────────

    def scan_live_game(self):
        if self._busy:
            return
        self._busy = True
        self.status_var.set("Capturing PoE2 screen (Reserves, Atlas Map, or Battlefield)...")
        self.root.update_idletasks()
        was_visible = self.overlay.visible
        if was_visible:
            self.overlay.hide()
            self.root.update()

        def _worker():
            t0 = time.perf_counter()
            try:
                frame, mon = capture_game_frame()
                scan = self.scanner.scan_frame(frame)
                self._ui_queue.put(lambda: self._on_scan_complete(scan, mon, time.perf_counter() - t0, show_overlay=self.auto_overlay_var.get()))
            except Exception as exc:
                msg = f"Live scan failed: {exc}"
                self._ui_queue.put(lambda: self._on_worker_error(msg))

        threading.Thread(target=_worker, daemon=True, name="vb-live-scan").start()

    def load_screenshot_file(self):
        if self._busy:
            return
        path = filedialog.askopenfilename(
            title="Select a Path of Exile 2 Battlefield, Reserves, or Atlas Map Screenshot",
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.webp *.bmp"), ("All files", "*.*")],
        )
        if not path:
            return
        self._busy = True
        self.status_var.set(f"Scanning screenshot {Path(path).name}...")

        def _worker():
            t0 = time.perf_counter()
            try:
                scan = self.scanner.scan_file(path)
                self._ui_queue.put(lambda: self._on_scan_complete(scan, None, time.perf_counter() - t0, show_overlay=False))
            except Exception as exc:
                msg = f"Screenshot scan failed: {exc}"
                self._ui_queue.put(lambda: self._on_worker_error(msg))

        threading.Thread(target=_worker, daemon=True, name="vb-file-scan").start()

    def _on_worker_error(self, msg: str):
        self._busy = False
        self.session_log.record("error", msg)
        self.status_var.set(msg)

    def _on_scan_complete(self, scan: ScanResult, monitor: dict[str, int] | None, scan_s: float, *, show_overlay: bool):
        self._busy = False
        self.last_scan = scan
        if monitor is not None:
            self.last_monitor = monitor
        self.session_log.record(
            "scan",
            f"Scanned {scan.screen_type} in {_format_seconds(scan_s)}",
            **serialize_scan_details(scan, elapsed_s=scan_s, monitor=monitor),
        )

        # ── 1. Reserves / Army Management Screen ─────────────────────────────
        if scan.screen_type == "reserves":
            self._disarm_live_battle(clear_update=True)
            self._last_reserves_x_offset_ref = float(getattr(scan, "reserves_x_offset_ref", 0.0))
            self._last_reserves_y_offset_ref = float(getattr(scan, "reserves_y_offset_ref", 0.0))
            self._last_reserves_max_rows = int(getattr(scan, "reserves_max_rows", 8))
            self._last_reserves_scroll_dy_ref = float(getattr(scan, "reserves_scroll_dy_ref", 0.0))
            self._last_reserves_live_sig = None

            full_now = scan.full_pool_squads()
            active_now = [s for s in full_now if s.source == "army"]
            res_now = [s for s in full_now if s.source == "reserve"]
            sb_has = bool(getattr(scan, "reserves_has_scrollbar", False))
            sb_above = bool(getattr(scan, "reserves_scroll_has_above", False))
            sb_below = bool(getattr(scan, "reserves_scroll_has_below", False))
            sb_frac = float(getattr(scan, "reserves_scroll_frac", 0.0))

            should_merge = bool(
                self._watch_reserves_scan
                and self._saved_reserve_rows
                and (sb_above or sb_frac > 0.05 or abs(sb_frac - self._last_reserves_scan_scroll_frac) > 0.04)
            )
            if should_merge:
                self._saved_reserve_rows, merged_res = merge_reserves_rows(
                    self._saved_reserve_rows,
                    res_now,
                    scroll_frac=sb_frac,
                    prev_scroll_frac=self._last_reserves_scan_scroll_frac,
                )
            else:
                self._saved_reserve_rows = _row_cards_from_reserve_squads(res_now)
                _, merged_res = merge_reserves_rows(self._saved_reserve_rows, ())
            self._last_reserves_scan_scroll_frac = sb_frac
            self._last_reserves_scan_sig = (
                round(self._last_reserves_scroll_dy_ref, 1),
                round(sb_frac, 2),
                len(res_now),
            )
            self._pending_reserves_scan_sig = None
            self.saved_pool = active_now + merged_res
            self._save_prefs()
            self.roster = [None] * NUM_SLOTS
            for idx, det in scan.roster_slots.items():
                if 0 <= idx < NUM_SLOTS:
                    self.roster[idx] = Squad(
                        troop=det.troop, count=det.count, roster_index=idx, tier=det.tier, source="army"
                    )
            active_n = len(scan.roster_slots)
            res_n = len(merged_res)

            # If user already scanned an Atlas Map node, immediately recompute & highlight Reserves to take!
            if self._last_screen_was_atlas and any(self.enemy_grid):
                self._reserves_screen_open = True
                self._watch_reserves_scan = False
                self._run_pool_solver(
                    show_overlay=show_overlay,
                    scan_time_s=scan_s,
                    overlay_mode="reserves_highlight",
                )
                return

            # Keep passive scroll-merge armed while Reserves stays open so scrolling down or moving cursor off a tooltip auto-merges!
            self._watch_reserves_scan = True
            scroll_note = " Scroll down to auto-save remaining rows!" if (sb_has and sb_below) else f" Hover or click a Map/Mission & press {self.hotkeys['scan']}!"
            self.status_var.set(
                f"Saved {active_n} Active + {res_n} Reserves ({_format_seconds(scan_s)}).{scroll_note}"
            )
            self._render_all()
            if show_overlay:
                mon = self.last_monitor or get_poe2_monitor_rect()
                self.last_monitor = mon
                self._overlay_manual_pin = not is_poe2_in_foreground()
                self.overlay.render_reserves_saved(
                    active_n, res_n, mon,
                    hotkeys=self.hotkeys,
                    has_scrollbar=sb_has,
                    scroll_has_above=sb_above,
                    scroll_has_below=sb_below,
                )
                self._update_overlay_button()
            return

        # ── 2. Atlas Map Node Preview Screen ─────────────────────────────────
        if scan.screen_type == "atlas_map":
            self._watch_reserves_scan = False
            self._disarm_live_battle(clear_update=True)
            self.enemy_grid = scan.enemy_grid()
            self.current_player_grid = [None] * NUM_SLOTS
            self.last_required_power = scan.required_power or 0
            self.siege_weapon_var.set(bool(scan.requires_siege or scan.has_siege_weapon))
            self.siege_slot_var.set("Auto")
            self._last_screen_was_atlas = True
            self._reserves_screen_open = False
            self.view_mode = "optimal"
            self.btn_view_toggle.configure(text="Viewing: Optimal")
            self._run_pool_solver(
                show_overlay=show_overlay,
                scan_time_s=scan_s,
                overlay_mode="atlas_map",
            )
            return

        # ── 3. Live Battlefield Screen ───────────────────────────────────────
        if not scan.battlefield_detected:
            self.status_var.set(
                f"No Battlefield, Reserves, or Map screen detected ({_format_seconds(scan_s)}). Open one in PoE2 and press {self.hotkeys['scan']}."
            )
            return

        self._last_screen_was_atlas = False
        self._watch_reserves_overlay = False
        self._watch_reserves_scan = False
        self._disarm_live_battle(clear_update=True)
        self.last_loadout = None
        self.last_required_power = 0
        self.siege_weapon_var.set(bool(scan.has_siege_weapon))
        if scan.has_siege_weapon and scan.gate_slot is not None and NUM_COLS <= scan.gate_slot < NUM_SLOTS:
            self.siege_slot_var.set(SHORT_SLOT_LABELS[scan.gate_slot])
        else:
            self.siege_slot_var.set("Auto")

        self.enemy_grid = scan.enemy_grid()
        self.current_player_grid = scan.player_grid()
        self.roster = [None] * NUM_SLOTS
        if scan.roster_slots:
            for idx, det in scan.roster_slots.items():
                if 0 <= idx < NUM_SLOTS:
                    self.roster[idx] = Squad(
                        troop=det.troop, count=det.count, roster_index=idx, tier=det.tier, source="army"
                    )
        else:
            for idx, sq in enumerate(scan.available_player_squads()[:NUM_SLOTS]):
                self.roster[idx] = Squad(
                    troop=sq.troop, count=sq.count, roster_index=idx, tier=sq.tier, source="army"
                )

        self.view_mode = "optimal"
        self.btn_view_toggle.configure(text="Viewing: Optimal")
        self._active_battle_is_live_scan = True
        self.run_solver(show_overlay=show_overlay, scan_time_s=scan_s, record_battle=True, replace_active_battle=False)

    def _run_pool_solver(self, *, show_overlay: bool, scan_time_s: float | None = None, overlay_mode: str = "atlas_map"):
        if self._busy:
            return
        pool = list(self.saved_pool)
        has_reserves = any(s.source == "reserve" for s in pool)
        if not pool:
            pool = [sq for sq in self.roster if sq is not None and sq.count > 0]
        e_grid = list(self.enemy_grid)
        objective = self.objective_var.get()
        allow_bench = bool(self.allow_bench_var.get())
        has_siege = bool(self.siege_weapon_var.get())
        locked_siege = self._locked_siege_slot() if has_siege else None
        mc_sims = int(self.mc_simulations_var.get())
        req_power = int(self.last_required_power)

        self._busy = True
        siege_note = f" (7+1 Siege \u2192 {SHORT_SLOT_LABELS[locked_siege]})" if (has_siege and locked_siege is not None) else (" (7+1 Siege)" if has_siege else "")
        self.status_var.set(f"Selecting best army{siege_note} from {len(pool)} troops + {mc_sims:,} simulations...")

        def _worker():
            t0 = time.perf_counter()
            try:
                rec = select_best_army_from_pool(
                    pool,
                    e_grid,
                    objective=objective,
                    required_power=req_power,
                    allow_bench=allow_bench,
                    has_siege_weapon=has_siege,
                    locked_siege_slot=locked_siege,
                    mc_simulations=mc_sims,
                )
                solve_ms = (time.perf_counter() - t0) * 1000.0
                self._ui_queue.put(
                    lambda: self._on_pool_solve_complete(
                        rec, pool, has_reserves, solve_ms,
                        show_overlay=show_overlay, scan_time_s=scan_time_s, overlay_mode=overlay_mode,
                    )
                )
            except Exception as exc:
                msg = f"Loadout solver error: {exc}"
                self._ui_queue.put(lambda: self._on_worker_error(msg))

        threading.Thread(target=_worker, daemon=True, name="vb-pool-solver").start()

    def _on_pool_solve_complete(
        self,
        rec: LoadoutRecommendation,
        pool: list[Squad],
        has_reserves: bool,
        solve_ms: float,
        *,
        show_overlay: bool,
        scan_time_s: float | None,
        overlay_mode: str,
    ):
        self._busy = False
        self.last_loadout = rec
        self.last_report = rec.report
        self.last_solve_ms = solve_ms

        # Keep active YOUR ARMY roster synced with pool's army slots
        army_in_pool = [sq for sq in pool if sq.source == "army" and 0 <= sq.roster_index < NUM_SLOTS]
        if army_in_pool:
            self.roster = [None] * NUM_SLOTS
            for sq in army_in_pool:
                self.roster[sq.roster_index] = sq

        scan_note = f"Scanned in {_format_seconds(scan_time_s)}  \u2022  " if scan_time_s is not None else ""
        take_n = len(rec.take_reserves)
        if not has_reserves:
            hint = f"Scan your Reserves tab with {self.hotkeys['scan']} to unlock Reserve swap recommendations."
        elif take_n == 0:
            hint = "Current Active Army is already optimal (0 Reserve swaps needed)!"
        else:
            hint = f"Take {take_n} highlighted Reserve card{'s' if take_n != 1 else ''}. Open Reserves to see green and red glows."
        self.status_var.set(f"{scan_note}Loadout solved ({len(pool)} troops) in {_format_seconds(solve_ms / 1000.0)}  \u2022  {hint}")
        mc = rec.report.monte_carlo
        self.session_log.record(
            "pool_solve",
            f"Loadout solved in {_format_seconds(solve_ms / 1000.0)} ({take_n} reserve swaps)",
            pool_size=len(pool),
            take_reserves=len(rec.take_reserves),
            swap_out_army=len(rec.swap_out_army),
            selected_power=int(rec.selected_power),
            required_power=int(rec.required_power),
            pred_win_pct=round(mc.win_rate * 100.0, 1) if mc is not None else (100.0 if rec.report.best.victory else 0.0),
            pred_losses_p50=int(mc.losses_p50) if mc is not None else int(rec.report.best.player_permanent_losses),
        )
        self._render_all()

        # Arm live Reserves watcher whenever we have saved Reserves (dynamically tracks swaps + Inventory shifts!)
        self._watch_reserves_overlay = bool(has_reserves and show_overlay)
        self._last_reserves_live_sig = None

        if show_overlay or self.overlay.visible:
            mon = self.last_monitor or get_poe2_monitor_rect()
            self.last_monitor = mon
            self._overlay_manual_pin = show_overlay and not is_poe2_in_foreground()
            if overlay_mode == "reserves_highlight":
                self.overlay.render_reserves_highlight(
                    rec, pool, mon, hotkeys=self.hotkeys,
                    reserves_x_offset_ref=self._last_reserves_x_offset_ref,
                    reserves_y_offset_ref=self._last_reserves_y_offset_ref,
                    reserves_max_rows=self._last_reserves_max_rows,
                    reserves_scroll_dy_ref=self._last_reserves_scroll_dy_ref,
                )
            else:
                self.overlay.render_atlas_summary(
                    rec, pool, mon, scan=self.last_scan, has_reserves=has_reserves, hotkeys=self.hotkeys
                )
            self._update_overlay_button()

    def _preview_reserves_overlay(self):
        if self.last_loadout is None:
            messagebox.showinfo(
                "VaalBattles - Reserves Highlight",
                f"To highlight troops to take from your Reserves:\n\n"
                f"1. Open your Reserves screen in Path of Exile 2 and press [{self.hotkeys['scan']}].\n"
                f"2. Click a map or mission to see enemies and press [{self.hotkeys['scan']}].\n"
                f"3. Go back to Reserves and your recommended cards will glow automatically.",
                parent=self.root,
            )
            return
        mon = self.last_monitor or get_poe2_monitor_rect()
        self.last_monitor = mon
        self._overlay_manual_pin = not is_poe2_in_foreground()
        self.overlay.render_reserves_highlight(
            self.last_loadout, self.saved_pool, mon, hotkeys=self.hotkeys,
            reserves_x_offset_ref=self._last_reserves_x_offset_ref,
            reserves_y_offset_ref=self._last_reserves_y_offset_ref,
            reserves_max_rows=self._last_reserves_max_rows,
        )
        self._update_overlay_button()

    def run_solver(
        self,
        *,
        show_overlay: bool = False,
        scan_time_s: float | None = None,
        record_battle: bool = False,
        replace_active_battle: bool = False,
    ):
        if self._busy:
            return
        if self._last_screen_was_atlas and self.saved_pool and any(self.enemy_grid):
            self._run_pool_solver(
                show_overlay=(show_overlay or self.overlay.visible),
                scan_time_s=scan_time_s,
                overlay_mode=("reserves_highlight" if self.overlay.mode == "reserves_highlight" else "atlas_map"),
            )
            return
        squads = [sq for sq in self.roster if sq is not None and sq.count > 0]
        e_grid = list(self.enemy_grid)
        baseline = list(self.current_player_grid) if any(self.current_player_grid) else None
        objective = self.objective_var.get()
        allow_bench = bool(self.allow_bench_var.get())
        has_siege = bool(self.siege_weapon_var.get())
        locked_siege = self._locked_siege_slot() if has_siege else None
        mc_sims = int(self.mc_simulations_var.get())

        self._busy = True
        mode_lbl = f"7+1 Siege ({SHORT_SLOT_LABELS[locked_siege]})" if (has_siege and locked_siege is not None) else ("7+1 Siege" if has_siege else "2x4")
        self.status_var.set(f"Solving {mode_lbl} placement + running {mc_sims:,} Monte Carlo simulations...")

        def _worker():
            t0 = time.perf_counter()
            try:
                report = solve_battle(
                    squads,
                    e_grid,
                    objective=objective,
                    baseline_grid=baseline,
                    allow_bench=allow_bench,
                    has_siege_weapon=has_siege,
                    locked_siege_slot=locked_siege,
                    mc_simulations=mc_sims,
                )
                solve_ms = (time.perf_counter() - t0) * 1000.0
                self._ui_queue.put(
                    lambda: self._on_solve_complete(
                        report,
                        solve_ms,
                        show_overlay=show_overlay,
                        scan_time_s=scan_time_s,
                        record_battle=record_battle,
                        replace_active_battle=replace_active_battle,
                    )
                )
            except Exception as exc:
                msg = f"Solver error: {exc}"
                self._ui_queue.put(lambda: self._on_worker_error(msg))

        threading.Thread(target=_worker, daemon=True, name="vb-solver").start()

    def _on_solve_complete(
        self,
        report: SolveReport,
        solve_ms: float,
        *,
        show_overlay: bool,
        scan_time_s: float | None,
        record_battle: bool = False,
        replace_active_battle: bool = False,
    ):
        self._busy = False
        self.last_report = report
        self.last_solve_ms = solve_ms
        scan_note = f"Scanned in {_format_seconds(scan_time_s)}  \u2022  " if scan_time_s is not None else ""
        mode_note = "Exact exhaustive" if report.exhaustive else f"{report.evaluated_total:,} layouts screened + {report.full_sims} full sims"
        mc_note = (
            f"  \u2022  {report.monte_carlo.simulations:,} MC sims ({_format_seconds(report.monte_carlo.elapsed_ms / 1000.0)})"
            if report.monte_carlo is not None
            else ""
        )
        self.status_var.set(f"{scan_note}Solved ({mode_note}) in {_format_seconds(solve_ms / 1000.0)}{mc_note}.")
        deployed_ids = {id(sq) for sq in report.best.player_grid if sq is not None}
        benched_sqs = [sq for sq in self.roster if sq is not None and sq.count > 0 and id(sq) not in deployed_ids]
        entry = build_battle_entry(
            report,
            source=(self.last_scan.screen_type if self.last_scan is not None else "manual"),
            objective=self.objective_var.get(),
            mc_simulations=int(self.mc_simulations_var.get()),
            scan=self.last_scan,
            gate_override=self.siege_slot_var.get(),
            required_power=int(self.last_required_power),
            benched=benched_sqs,
        )
        self.session_log.record(
            "solve",
            f"Solved {entry['source']} ({entry['player_power']:,} vs {entry['enemy_power']:,}) in {_format_seconds(solve_ms / 1000.0)}",
            gate_slot=entry["gate_slot"],
            siege=entry["siege"],
            predicted=entry["predicted"],
            player_grid=entry["player_grid"],
            enemy_grid=entry["enemy_grid"],
            benched=entry["benched"],
            warnings=entry["warnings"],
        )
        if record_battle and any(report.best.enemy_grid) and any(report.best.player_grid):
            self.session_log.add_battle(entry, replace_active=replace_active_battle)
            self._save_prefs()
        self._render_all()

        if show_overlay or self.overlay.visible:
            mon = self.last_monitor or get_poe2_monitor_rect()
            self.last_monitor = mon
            self._overlay_manual_pin = show_overlay and not is_poe2_in_foreground()
            self.overlay.render(report, self.last_scan, mon, hotkeys=self.hotkeys)
            self._update_overlay_button()
            # Arm Battlefield combat watcher on every live Battlefield scan so battle-planning clutter
            # (F1-F4, B1-B4, arrows, gate) always clears the moment START BATTLE disappears!
            if (
                self.last_scan is not None
                and self.last_scan.screen_type == "battlefield"
                and any(report.best.player_grid)
                and any(report.best.enemy_grid)
            ):
                self._watch_live_battle = True
                self._live_battle_active = False
                self._live_miss_polls = 0
                self._live_start_streak = 0
                self._live_saw_prep = False
                self._live_metric = "power"
                self._live_e_init = int(self.last_scan.enemy_total_power or report.best.enemy_initial_power or 0)
                self._live_p_init = int(self.last_scan.player_deployed_power or 0)
                self._live_p_cap = max(
                    int(self.last_scan.roster_total_power or 0),
                    int(report.best.player_initial_power or 0),
                    self._live_p_init,
                )
                self._live_p_last = self._live_p_init
                self._live_e_last = self._live_e_init
                self.last_live_update = None

    def toggle_overlay(self):
        if self.overlay.visible:
            self.overlay.hide()
            self._overlay_manual_pin = False
            self._watch_reserves_overlay = False
            self._disarm_live_battle(clear_update=False)
        else:
            if self.last_loadout is not None and self._last_screen_was_atlas:
                mon = self.last_monitor or get_poe2_monitor_rect()
                self.last_monitor = mon
                self._overlay_manual_pin = not is_poe2_in_foreground()
                has_res = any(s.source == "reserve" for s in self.saved_pool)
                if self._reserves_screen_open:
                    self.overlay.render_reserves_highlight(
            self.last_loadout, self.saved_pool, mon, hotkeys=self.hotkeys,
            reserves_x_offset_ref=self._last_reserves_x_offset_ref,
            reserves_y_offset_ref=self._last_reserves_y_offset_ref,
            reserves_max_rows=self._last_reserves_max_rows,
        )
                else:
                    self.overlay.render_atlas_summary(
                        self.last_loadout, self.saved_pool, mon,
                        scan=self.last_scan, has_reserves=has_res, hotkeys=self.hotkeys,
                    )
                self._watch_reserves_overlay = bool(has_res and self.last_loadout.take_reserves)
            elif self.last_report is None:
                self.run_solver(show_overlay=True)
                return
            else:
                mon = self.last_monitor or get_poe2_monitor_rect()
                self.last_monitor = mon
                self._overlay_manual_pin = not is_poe2_in_foreground()
                self.overlay.render(self.last_report, self.last_scan, mon, hotkeys=self.hotkeys)
        self._update_overlay_button()

    def _update_overlay_button(self):
        if hasattr(self, "overlay_btn") and self.overlay_btn.winfo_exists():
            state = "ON" if self.overlay.visible else "OFF"
            self.overlay_btn.configure(text=f"Overlay: {state} [{self.hotkeys['toggle_overlay']}]")
        self._update_tray_tooltip()

    # ── Interactive Rendering ────────────────────────────────────────────────

    def _render_all(self):
        self._render_outcome_banner()
        self._draw_battlefield()
        self._render_roster_tray()
        self._render_guide()

    def _displayed_battle(self) -> BattleResult | None:
        if self.last_report is None:
            return None
        if self.view_mode == "current" and self.last_report.baseline is not None:
            return self.last_report.baseline
        return self.last_report.best

    def _render_outcome_banner(self):
        t = self.theme
        if self._live_battle_active and self.last_live_update is not None:
            upd = self.last_live_update
            pct = upd.win_rate * 100.0
            if upd.status == "victory":
                self.outcome_verdict_lbl.configure(text="LIVE VICTORY", fg=t.green)
            elif upd.status == "defeat":
                self.outcome_verdict_lbl.configure(text="LIVE DEFEAT", fg=t.red)
            else:
                v_col = t.green if pct >= 85.0 else (t.gold if pct >= 55.0 else t.red)
                self.outcome_verdict_lbl.configure(text=f"LIVE {pct:.1f}% WIN", fg=v_col)
            focus_part = (
                f"   \u2022   \u2316 Focus: E{SHORT_SLOT_LABELS[upd.focus_slot]} {upd.focus_troop_name}"
                if (upd.status == "fighting" and 0 <= upd.focus_slot < NUM_SLOTS and upd.focus_troop_name)
                else ""
            )
            unit_lbl = "Troops" if self._live_metric == "troops" else "Power"
            self.outcome_stats_lbl.configure(
                text=(
                    f"Live {unit_lbl}: YOU {upd.player_power_now:,}/{upd.player_power_init:,} ({upd.player_pct * 100.0:.0f}%)  "
                    f"vs  ENEMY {upd.enemy_power_now:,}/{upd.enemy_power_init:,} ({upd.enemy_pct * 100.0:.0f}%){focus_part}"
                ),
                fg=t.text,
            )
            return

        res = self._displayed_battle()
        if res is None:
            self.outcome_verdict_lbl.configure(text="NO BATTLE", fg=t.muted)
            self.outcome_stats_lbl.configure(text="Add troops or scan a Reserves / Atlas Map / Battlefield screen")
            return

        mc = (
            self.last_report.monte_carlo
            if (self.view_mode == "optimal" and self.last_report is not None)
            else None
        )
        if mc is not None:
            pct = mc.win_rate * 100.0
            v_col = t.green if pct >= 95.0 else (t.gold if pct >= 70.0 else t.red)
            self.outcome_verdict_lbl.configure(text=f"{pct:.1f}% WIN", fg=v_col)
        elif res.victory:
            self.outcome_verdict_lbl.configure(text="VICTORY", fg=t.green)
        else:
            self.outcome_verdict_lbl.configure(text="DEFEAT", fg=t.red)

        delta = ""
        if (
            self.view_mode == "optimal"
            and self.last_report is not None
            and self.last_report.baseline is not None
            and self.last_report.baseline.player_initial_power > 0
        ):
            saved_p = self.last_report.baseline.player_lost_power - res.player_lost_power
            saved_g = self.last_report.baseline.player_lost_gold - res.player_lost_gold
            if saved_p > 0:
                delta = f"   \u2022   Saved +{saved_p:,} Pwr (+{saved_g:,}g) vs Current!"
            elif saved_p == 0 and res.victory:
                delta = "   \u2022   Already optimal!"

        if mc is not None:
            focus_txt = ""
            if 0 <= mc.focus_slot < NUM_SLOTS and mc.focus_troop_name:
                focus_txt = f"   \u2022   \u2316 Focus: E{SHORT_SLOT_LABELS[mc.focus_slot]} {mc.focus_troop_name}"
            txt = (
                f"Power {res.player_initial_power:,} vs {res.enemy_initial_power:,}   \u2022   "
                f"Losses: {mc.losses_p10:,}\u2013{mc.losses_p90:,} (med {mc.losses_p50:,})   \u2022   "
                f"{_format_sims_short(mc.simulations)} sims (\u00b1{mc.ci99_half_width * 100.0:.2f}%){focus_txt}{delta}"
            )
        else:
            txt = (
                f"Power {res.player_initial_power:,} vs {res.enemy_initial_power:,}   \u2022   "
                f"Losses: {res.player_permanent_losses} troops (-{res.player_lost_power:,} Pwr / -{res.player_lost_gold:,}g){delta}"
            )
        self.outcome_stats_lbl.configure(text=txt, fg=t.text)

    def _make_circle_icon(self, filename: str, size: int, ring_hex: str) -> ImageTk.PhotoImage:
        pad = 3
        tot = size + pad * 2
        img = Image.new("RGBA", (tot, tot), (0, 0, 0, 0))
        src = load_portrait_pil(filename, medium=False, size=(size, size))
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((1, 1, size - 2, size - 2), fill=255)
        img.paste(src, (pad, pad), mask)
        dr = ImageDraw.Draw(img)
        r, g, b, _ = hex_to_rgba(ring_hex)
        dr.ellipse((1, 1, tot - 2, tot - 2), outline=(18, 16, 18, 255), width=3)
        dr.ellipse((2, 2, tot - 3, tot - 3), outline=(r, g, b, 255), width=2)
        return ImageTk.PhotoImage(img, master=self.root)

    def _draw_battlefield(self):
        c = self.board_canvas
        if not c.winfo_exists():
            return
        w = max(200, c.winfo_width())
        h = max(200, c.winfo_height())
        c.delete("all")
        self._canvas_photos.clear()
        self._slot_hitboxes: list[tuple[str, int, float, float, float]] = []

        t = self.theme
        # Battlefield atmospheric ground + central diagonal canal separating Your Army (bottom-left) & Enemy (top-right)
        c.create_rectangle(0, 0, w, h, fill="#161813", outline="")

        # Subtle turf/terrain polygons
        c.create_polygon(0, 0, w, 0, w, h * 0.88, w * 0.22, 0, fill="#1a1815", outline="")
        # Diagonal canal (runs top-left to bottom-right between player front and enemy front!)
        c.create_polygon(
            w * 0.16, 0,
            w * 0.28, 0,
            w * 0.94, h,
            w * 0.78, h,
            fill="#142329", outline="#3c4640", width=2,
        )
        # Water shimmer centerline
        c.create_line(w * 0.22, 0, w * 0.86, h, fill="#203942", width=3, dash=(14, 10))

        # Corner side headers
        c.create_text(
            16, h - 18, anchor="sw", text="YOUR DEPLOYMENT (FRONT & BACK)",
            fill=t.accent_hi, font=(t.title_font, 10, "bold"),
        )
        c.create_text(
            w - 16, 16, anchor="ne", text="ENEMY FORMATION (CLICK TO EDIT)",
            fill=t.red, font=(t.title_font, 10, "bold"),
        )

        res = self._displayed_battle()
        p_grid = res.player_grid if res is not None else tuple(self.current_player_grid)
        e_grid = res.enemy_grid if res is not None else tuple(self.enemy_grid)

        p_pts = [(nx * w, ny * h) for nx, ny in _CANVAS_PLAYER_POS]
        e_pts = [(nx * w, ny * h) for nx, ny in _CANVAS_ENEMY_POS]

        # 1. Draw subtle lane connector tracks across the canal (Col 1..4)
        for col in range(NUM_COLS):
            px, py = p_pts[col]
            ex, ey = e_pts[col]
            c.create_line(px, py, ex, ey, fill="#2a2d27", width=1, dash=(3, 5))

        # 2. Draw glowing synergy links on player side (Fire/Lightning Empower, Endurance, Invigorated, Intangible, Inspired)
        for slot, sq in enumerate(p_grid):
            if sq is None:
                continue
            tr = sq.troop
            x0, y0 = p_pts[slot]
            links: list[tuple[int, str]] = []
            if tr.empower_fire:
                for nb in ADJACENT_SLOTS[slot]:
                    if p_grid[nb] is not None and p_grid[nb].troop.is_melee:
                        links.append((nb, "#ff8b3d"))
            if tr.empower_lightning:
                for nb in ADJACENT_SLOTS[slot]:
                    if p_grid[nb] is not None and p_grid[nb].troop.is_melee:
                        links.append((nb, "#58c4ff"))
            if tr.aura_endurance:
                for nb in ADJACENT_SLOTS[slot]:
                    if p_grid[nb] is not None:
                        links.append((nb, "#7ee081"))
            if (tr.aura_invigorated or tr.aura_intangible) and slot >= NUM_COLS:
                if p_grid[slot - NUM_COLS] is not None:
                    links.append((slot - NUM_COLS, "#f7d060"))
            if tr.aura_inspired:
                for al in ALIGNED_SLOTS[slot]:
                    if p_grid[al] is not None:
                        links.append((al, "#d49bff"))
            for dst, col in links:
                x1, y1 = p_pts[dst]
                c.create_line(x0, y0, x1, y1, fill=col, width=3, dash=(6, 4))

        # 3. Draw active counter / daze / block-break attack arrows across the canal!
        if res is not None:
            for col in range(NUM_COLS):
                for p_s in (col, NUM_COLS + col):
                    oc = res.player_outcomes.get(p_s)
                    if oc is None or not oc.matchup_notes:
                        continue
                    note = oc.matchup_notes[0]
                    if "2.0x" in note or "4.0x" in note or "Breaks" in note or "Dazes" in note or "Siphons" in note:
                        tr = oc.squad.troop
                        target_e = (NUM_COLS + col) if (tr.targets_backline and e_grid[NUM_COLS + col]) else (col if e_grid[col] else NUM_COLS + col)
                        if e_grid[target_e] is not None:
                            x0, y0 = p_pts[p_s]
                            x1, y1 = e_pts[target_e]
                            c.create_line(x0, y0, x1, y1, fill="#e8b85c", width=2, arrow=tk.LAST, dash=(5, 4))

        # 4. Draw all 8 Enemy slots + 8 Player slots
        icon_sz = max(36, min(54, int(min(w, h) * 0.085)))
        rad = icon_sz * 0.5 + 4
        focus_enemy_slot = (
            self.last_report.monte_carlo.focus_slot
            if (
                self.view_mode == "optimal"
                and self.last_report is not None
                and self.last_report.monte_carlo is not None
            )
            else -1
        )

        for side_name, grid, pts, outcomes in (
            ("enemy", e_grid, e_pts, res.enemy_outcomes if res else {}),
            ("player", p_grid, p_pts, res.player_outcomes if res else {}),
        ):
            for slot in range(NUM_SLOTS):
                cx, cy = pts[slot]
                sq = grid[slot]
                self._slot_hitboxes.append((side_name, slot, cx, cy, rad + 10))
                slot_code = (f"E{SHORT_SLOT_LABELS[slot]}" if side_name == "enemy" else SHORT_SLOT_LABELS[slot])
                is_focus = (side_name == "enemy" and sq is not None and slot == focus_enemy_slot)
                ring = "#ff3b5c" if is_focus else ("#c95a5a" if side_name == "enemy" else SLOT_COLORS[slot])

                if sq is None:
                    # If this Backline slot is reserved for the Siege Weapon, render a golden Siege badge!
                    if side_name == "player" and res is not None and slot == res.siege_slot:
                        sph = _siege_badge_photo(icon_sz, "#f5c249", self.root)
                        self._canvas_photos.append(sph)
                        c.create_image(cx, cy, image=sph)
                        top_tag = f"{slot_code}  (SIEGE)"
                        tw = max(34, len(top_tag) * 3.6 + 8)
                        ty = cy - rad - 8
                        c.create_rectangle(cx - tw, ty - 8, cx + tw, ty + 8, fill="#1c1408", outline="#f5c249", width=2)
                        c.create_text(cx, ty, text=top_tag, fill="#f5c249", font=("Segoe UI", 8, "bold"))
                        ny = cy + rad + 9
                        c.create_rectangle(cx - 58, ny - 9, cx + 58, ny + 9, fill="#18120a", outline="#f5c249", width=1)
                        c.create_text(cx, ny, text="Siege Weapon", fill="#fff0c4", font=("Segoe UI", 8, "bold"))
                        by = ny + 17
                        c.create_rectangle(cx - 52, by - 7, cx + 52, by + 7, fill="#1c1510", outline="#f5c249", width=1)
                        c.create_text(cx, by, text="Shielded Backline", fill="#f5c249", font=("Segoe UI", 7, "bold"))
                        continue
                    # Empty dashed deployment slot rectangle/circle
                    c.create_oval(cx - rad, cy - rad, cx + rad, cy + rad, fill="#1c1c1a", outline="#4a4842", width=1, dash=(4, 3))
                    c.create_text(cx, cy, text=f"{slot_code}\n+", fill="#706d64", font=("Segoe UI", 8, "bold"), justify="center")
                    continue

                # Portrait circle
                ph = self._make_circle_icon(sq.troop.portrait_small, icon_sz, ring)
                self._canvas_photos.append(ph)
                c.create_image(cx, cy, image=ph)

                # Priority Focus Target crimson crosshair reticle around deadliest enemy squad
                if is_focus:
                    fr = rad + 4
                    c.create_oval(cx - fr, cy - fr, cx + fr, cy + fr, outline="#ff3b5c", width=3)
                    tick = 8
                    c.create_line(cx - fr - tick, cy, cx - fr + 3, cy, fill="#ff3b5c", width=2)
                    c.create_line(cx + fr - 3, cy, cx + fr + tick, cy, fill="#ff3b5c", width=2)
                    c.create_line(cx, cy - fr - tick, cx, cy - fr + 3, fill="#ff3b5c", width=2)
                    c.create_line(cx, cy + fr - 3, cx, cy + fr + tick, fill="#ff3b5c", width=2)

                # Top badge: Slot code + Roster/Reserve source code or inferred "?" marker
                top_tag = slot_code
                if is_focus:
                    top_tag = f"\u2316 FOCUS {slot_code}"
                elif side_name == "player":
                    if sq.source == "reserve" and sq.reserve_index >= 0:
                        rr, cc = divmod(sq.reserve_index, 4)
                        top_tag = f"{slot_code}  (R{rr + 1}-C{cc + 1})"
                    elif 0 <= sq.roster_index < len(_ROSTER_CODES):
                        top_tag = f"{slot_code}  ({_ROSTER_CODES[sq.roster_index]})"
                elif side_name == "enemy" and self.last_scan and slot in self.last_scan.enemy_slots and self.last_scan.enemy_slots[slot].inferred:
                    top_tag = f"{slot_code} ?"

                tw = max(24, len(top_tag) * 3.6 + 8)
                ty = cy - rad - (11 if is_focus else 8)
                c.create_rectangle(
                    cx - tw, ty - 8, cx + tw, ty + 8,
                    fill=("#2a0912" if is_focus else "#121011"),
                    outline=ring, width=(2 if is_focus else 1),
                )
                c.create_text(cx, ty, text=top_tag, fill=("#ff94a6" if is_focus else ring), font=("Segoe UI", 8, "bold"))

                # Bottom nameplate: Troop name + count + surviving count
                oc = outcomes.get(slot)
                disp_name = sq.display_name
                short_name = disp_name if len(disp_name) <= 17 else disp_name[:15] + ".."
                if oc is not None:
                    surv_str = f"{oc.surviving_count:,}/{oc.initial_count:,}"
                    name_line = f"{short_name} ({surv_str})"
                    name_col = t.green if (side_name == "player" and oc.permanent_losses == 0) else (t.red if oc.surviving_count == 0 else t.text)
                else:
                    name_line = f"{short_name} ({sq.count:,})"
                    name_col = t.text

                nw = max(46, len(name_line) * 3.3 + 10)
                ny = cy + rad + 9
                c.create_rectangle(cx - nw, ny - 9, cx + nw, ny + 9, fill="#131012", outline=t.line, width=1)
                c.create_text(cx, ny, text=name_line, fill=name_col, font=("Segoe UI", 8, "bold"))

                # Third compact badge: top buff / matchup / debuff callout
                tag_txt = ""
                tag_fg = t.accent_hi
                if oc is not None:
                    if oc.buff_notes:
                        tag_txt = oc.buff_notes[0]
                        tag_fg = "#ffbe6b"
                    elif oc.matchup_notes:
                        tag_txt = oc.matchup_notes[0]
                        tag_fg = t.green if side_name == "player" else t.red
                    elif oc.debuff_notes:
                        tag_txt = oc.debuff_notes[0]
                        tag_fg = t.red
                if tag_txt:
                    bw = max(40, len(tag_txt) * 3.1 + 8)
                    by = ny + 17
                    c.create_rectangle(cx - bw, by - 7, cx + bw, by + 7, fill="#1c1518", outline=tag_fg, width=1)
                    c.create_text(cx, by, text=tag_txt, fill=tag_fg, font=("Segoe UI", 7, "bold"))

    def _on_board_click(self, event):
        for side_name, slot, cx, cy, r in self._slot_hitboxes:
            if (event.x - cx) ** 2 + (event.y - cy) ** 2 <= r * r:
                if side_name == "enemy":
                    self._edit_enemy_slot(slot)
                else:
                    self._edit_player_slot(slot)
                return

    def _edit_enemy_slot(self, slot: int):
        def _apply(new_sq: Squad | None):
            self.enemy_grid[slot] = new_sq
            self.run_solver()

        TroopPickerDialog(
            self.root, self.catalog, self.theme,
            title=f"Edit Enemy {SLOT_LABELS[slot]}",
            initial=self.enemy_grid[slot],
            on_confirm=_apply,
        )

    def _edit_player_slot(self, slot: int):
        res = self._displayed_battle()
        cur = res.player_grid[slot] if res is not None else self.current_player_grid[slot]
        # Map back to roster index if present so editing updates your roster cleanly
        r_idx = cur.roster_index if (cur is not None and 0 <= cur.roster_index < NUM_SLOTS) else -1
        if r_idx < 0:
            # Find first empty roster slot
            r_idx = next((i for i, sq in enumerate(self.roster) if sq is None), slot)

        def _apply(new_sq: Squad | None):
            self.roster[r_idx] = (
                Squad(troop=new_sq.troop, count=new_sq.count, roster_index=r_idx) if new_sq is not None else None
            )
            self.run_solver()

        TroopPickerDialog(
            self.root, self.catalog, self.theme,
            title=f"Edit Your Squad ({SLOT_LABELS[slot]})",
            initial=cur,
            on_confirm=_apply,
        )

    def _render_roster_tray(self):
        for child in self.roster_grid_frame.winfo_children():
            child.destroy()
        self._roster_photos.clear()
        t = self.theme

        # Map each roster_index -> optimal target slot so every roster card displays "-> F1" in its matching color!
        r_to_target: dict[int, int] = {}
        if self.last_report is not None:
            for slot, sq in enumerate(self.last_report.best.player_grid):
                if sq is not None and sq.roster_index >= 0:
                    r_to_target[sq.roster_index] = slot

        total_power = sum(sq.total_power for sq in self.roster if sq is not None)
        self.roster_power_lbl.configure(text=f"Total Power: {total_power:,}")

        res_squads = [s for s in self.saved_pool if s.source == "reserve"]
        if hasattr(self, "reserves_badge_lbl") and self.reserves_badge_lbl.winfo_exists():
            if res_squads:
                res_pwr = sum(s.total_power for s in res_squads)
                self.reserves_badge_lbl.configure(
                    text=f"Reserves saved: {len(res_squads)} squads ({res_pwr:,} Pwr)",
                    fg="#5ce08a",
                )
            else:
                self.reserves_badge_lbl.configure(
                    text=f"Reserves: Not scanned (press {self.hotkeys['scan']} on Reserves tab)",
                    fg=t.muted,
                )

        for col in range(4):
            self.roster_grid_frame.columnconfigure(col, weight=1)

        for idx in range(NUM_SLOTS):
            row, col = divmod(idx, 4)
            sq = self.roster[idx]
            target_slot = r_to_target.get(idx)
            border_col = SLOT_COLORS[target_slot] if target_slot is not None else t.line

            cell = tk.Frame(
                self.roster_grid_frame, bg=t.panel_2, highlightthickness=1,
                highlightbackground=border_col, padx=4, pady=4, cursor="hand2",
            )
            cell.grid(row=row, column=col, sticky="nsew", padx=3, pady=3)

            if sq is None:
                lbl = tk.Label(
                    cell, text=f"{_ROSTER_CODES[idx]}\n+ Add", bg=t.panel_2, fg=t.muted,
                    font=("Segoe UI", 8), height=4, cursor="hand2",
                )
                lbl.pack(fill="both", expand=True)
                lbl.bind("<Button-1>", lambda _e, i=idx: self._edit_roster_slot(i))
                cell.bind("<Button-1>", lambda _e, i=idx: self._edit_roster_slot(i))
                continue

            # Top strip: roster code + destination pill ("-> F1")
            top = tk.Frame(cell, bg=t.panel_2)
            top.pack(fill="x")
            tk.Label(top, text=_ROSTER_CODES[idx], bg=t.panel_2, fg=t.muted, font=("Segoe UI", 7, "bold")).pack(side="left")
            if self.last_loadout is not None and idx in self.last_loadout.swap_out_army:
                tk.Label(top, text="SWAP OUT", bg="#2c140e", fg="#ff824d", font=("Segoe UI", 7, "bold"), padx=3).pack(side="right")
            elif target_slot is not None:
                tk.Label(
                    top, text=f"\u2192 {SHORT_SLOT_LABELS[target_slot]}",
                    bg=t.panel_3, fg=SLOT_COLORS[target_slot], font=("Segoe UI", 7, "bold"), padx=4,
                ).pack(side="right")
            elif self.last_report is not None:
                tk.Label(top, text="BENCH", bg=t.panel_3, fg=t.muted, font=("Segoe UI", 7, "bold"), padx=3).pack(side="right")

            im = load_portrait_pil(sq.troop.portrait_medium, medium=True, size=(68, 46))
            ph = ImageTk.PhotoImage(im, master=self.root)
            self._roster_photos.append(ph)
            pic = tk.Label(cell, image=ph, bg=t.panel_2, cursor="hand2")
            pic.pack(pady=(2, 1))

            disp_n = sq.display_name
            short_n = disp_n if len(disp_n) <= 13 else disp_n[:11] + ".."
            nlbl = tk.Label(cell, text=f"{short_n}", bg=t.panel_2, fg=t.text, font=("Segoe UI", 7, "bold"))
            nlbl.pack()
            clbl = tk.Label(cell, text=f"x{sq.count:,}  (P:{sq.total_power:,})", bg=t.panel_2, fg=t.accent_hi, font=("Segoe UI", 7))
            clbl.pack()

            for wdg in (cell, top, pic, nlbl, clbl):
                wdg.bind("<Button-1>", lambda _e, i=idx: self._edit_roster_slot(i))

    def _edit_roster_slot(self, r_idx: int):
        def _apply(new_sq: Squad | None):
            self.roster[r_idx] = (
                Squad(troop=new_sq.troop, count=new_sq.count, roster_index=r_idx) if new_sq is not None else None
            )
            self.run_solver()

        TroopPickerDialog(
            self.root, self.catalog, self.theme,
            title=f"Edit Roster Slot {_ROSTER_CODES[r_idx]}",
            initial=self.roster[r_idx],
            on_confirm=_apply,
        )

    def _render_guide(self):
        for child in self.guide_inner.winfo_children():
            child.destroy()
        t = self.theme

        # Show active Atlas Map Reserves Swap plan prominently at top of guide
        if self.last_loadout is not None:
            rec = self.last_loadout
            pool_by_res = {s.reserve_index: s for s in self.saved_pool if s.source == "reserve" and s.reserve_index >= 0}
            pool_by_army = {s.roster_index: s for s in self.saved_pool if s.source == "army" and s.roster_index >= 0}
            box = tk.Frame(self.guide_inner, bg="#102119", highlightthickness=1, highlightbackground="#3df58b", padx=8, pady=6)
            box.pack(fill="x", pady=(0, 6))

            hdr_txt = f"MAP LOADOUT  •  Power {rec.selected_power:,}"
            if rec.required_power > 0:
                hdr_txt += f"  (Req {rec.required_power:,} {'\u2713' if rec.meets_required_power else '\u2717'})"
            tk.Label(box, text=hdr_txt, bg="#102119", fg="#3df58b", font=("Segoe UI", 8, "bold")).pack(anchor="w")

            if rec.has_siege_weapon:
                s_lbl = SHORT_SLOT_LABELS[rec.siege_slot] if 0 <= rec.siege_slot < NUM_SLOTS else "Backline"
                tk.Label(
                    box, text=f"\u2694 Siege Weapon Required  (7 Troops + Siege \u2192 {s_lbl})",
                    bg="#102119", fg="#f5c249", font=("Segoe UI", 8, "bold"),
                ).pack(anchor="w")

            if rec.current_army_report is not None:
                sp = rec.current_army_report.best.player_lost_power - rec.report.best.player_lost_power
                sg = rec.current_army_report.best.player_lost_gold - rec.report.best.player_lost_gold
                if sp > 0:
                    tk.Label(
                        box, text=f"Saves +{sp:,} Power (+{sg:,}g) vs Current Active Army",
                        bg="#102119", fg=t.gold, font=("Segoe UI", 8, "bold"),
                    ).pack(anchor="w")

            if not rec.take_reserves:
                tk.Label(
                    box, text="\u2713 Your current Active Army is already optimal (0 swaps needed).",
                    bg="#102119", fg="#b8ffda", font=("Segoe UI", 8),
                ).pack(anchor="w", pady=(2, 0))
            else:
                tk.Label(
                    box, text=f"TAKE FROM RESERVES ({len(rec.take_reserves)}):",
                    bg="#102119", fg="#3df58b", font=("Segoe UI", 8, "bold"),
                ).pack(anchor="w", pady=(3, 0))
                for r_idx, t_slot in sorted(rec.take_reserves.items()):
                    sq = pool_by_res.get(r_idx)
                    if sq is None:
                        continue
                    rr, cc = divmod(r_idx, 4)
                    dst_a = rec.reserve_to_army_slot.get(r_idx)
                    dst_s = f"\u2192 {_ROSTER_CODES[dst_a]}" if (dst_a is not None and 0 <= dst_a < len(_ROSTER_CODES)) else f"\u2192 {SHORT_SLOT_LABELS[t_slot]}"
                    tk.Label(
                        box, text=f"  • Row {rr + 1}, Col {cc + 1}: {sq.display_name} x{sq.count:,} {dst_s}",
                        bg="#102119", fg="#e6fff0", font=("Segoe UI", 8),
                    ).pack(anchor="w")
                if rec.swap_out_army:
                    tk.Label(
                        box, text=f"SWAP OUT OF YOUR ARMY ({len(rec.swap_out_army)}):",
                        bg="#102119", fg="#ff824d", font=("Segoe UI", 8, "bold"),
                    ).pack(anchor="w", pady=(3, 0))
                    for a_idx in rec.swap_out_army:
                        sq = pool_by_army.get(a_idx)
                        if sq is None:
                            continue
                        tk.Label(
                            box, text=f"  • {_ROSTER_CODES[a_idx]}: {sq.display_name} x{sq.count:,}",
                            bg="#102119", fg="#ffd8c4", font=("Segoe UI", 8),
                        ).pack(anchor="w")

        # Show Monte Carlo Blue/Yellow enemy modifier simulation summary card
        if self.view_mode == "optimal" and self.last_report is not None and self.last_report.monte_carlo is not None:
            mc = self.last_report.monte_carlo
            pct = mc.win_rate * 100.0
            mc_col = t.green if pct >= 95.0 else (t.gold if pct >= 70.0 else t.red)
            mcard = tk.Frame(self.guide_inner, bg=t.panel_2, highlightthickness=1, highlightbackground=mc_col, padx=8, pady=5)
            mcard.pack(fill="x", pady=(0, 6))
            tk.Label(
                mcard,
                text=f"MONTE CARLO ({mc.simulations:,} sims \u2022 {_format_seconds(mc.elapsed_ms / 1000.0)}):  {pct:.1f}% WIN (\u00b1{mc.ci99_half_width * 100.0:.2f}%)",
                bg=t.panel_2, fg=mc_col, font=("Segoe UI", 8, "bold"), anchor="w",
            ).pack(fill="x")
            tk.Label(
                mcard,
                text=f"Blue/Yellow enemy rolls: {mc.losses_p10:,}\u2013{mc.losses_p90:,} losses (med {mc.losses_p50:,})  \u2022  "
                     f"Power: -{mc.lost_power_p50:,} to -{mc.lost_power_p90:,}  \u2022  Gold: -{mc.lost_gold_p50:,}g to -{mc.lost_gold_p90:,}g",
                bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), wraplength=330, justify="left", anchor="w",
            ).pack(fill="x", pady=(2, 0))
            if self.last_report.best.siege_slot >= 0:
                tk.Label(
                    mcard,
                    text=f"Siege Weapon Survival Rate: {mc.siege_safe_rate * 100.0:.1f}% (frontline shields Siege)",
                    bg=t.panel_2, fg="#f5c249", font=("Segoe UI", 8, "bold"), anchor="w",
                ).pack(fill="x", pady=(2, 0))

            # Priority Focus Target callout card: deadliest enemy squad to kill first!
            if 0 <= mc.focus_slot < NUM_SLOTS and mc.focus_troop_name:
                fcard = tk.Frame(self.guide_inner, bg="#260c14", highlightthickness=1, highlightbackground="#ff3b5c", padx=8, pady=5)
                fcard.pack(fill="x", pady=(0, 6))
                tk.Label(
                    fcard,
                    text=f"\u2316 FOCUS FIRST:  E{SHORT_SLOT_LABELS[mc.focus_slot]} {mc.focus_troop_name}",
                    bg="#260c14", fg="#ff7890", font=("Segoe UI", 8, "bold"), anchor="w",
                ).pack(fill="x")
                tk.Label(
                    fcard,
                    text=mc.focus_reason or "Highest threat to your army across simulated modifier rolls.",
                    bg="#260c14", fg="#ffdbe2", font=("Segoe UI", 8), wraplength=330, justify="left", anchor="w",
                ).pack(fill="x", pady=(2, 0))

        # Show any scan warnings prominently at top of guide
        if self.last_scan and self.last_scan.warnings:
            for warn in self.last_scan.warnings:
                wf = tk.Frame(self.guide_inner, bg="#2c1f16", highlightthickness=1, highlightbackground=t.gold, padx=8, pady=5)
                wf.pack(fill="x", pady=(0, 6))
                tk.Label(wf, text=f"\u26a0 {warn}", bg="#2c1f16", fg=t.gold, font=("Segoe UI", 8), wraplength=330, justify="left").pack(anchor="w")

        res = self._displayed_battle()
        if res is None:
            tk.Label(self.guide_inner, text="No placement solved yet.", bg=t.panel, fg=t.muted, font=("Segoe UI", 9)).pack(pady=12)
            return

        for slot in range(NUM_SLOTS):
            sq = res.player_grid[slot]
            oc = res.player_outcomes.get(slot)
            if sq is None and slot == res.siege_slot:
                scard = tk.Frame(self.guide_inner, bg="#1d160c", highlightthickness=1, highlightbackground="#f5c249", padx=8, pady=5)
                scard.pack(fill="x", pady=2)
                shead = tk.Frame(scard, bg="#1d160c")
                shead.pack(fill="x")
                tk.Label(shead, text=f"{SLOT_LABELS[slot]} [SIEGE]:", bg="#1d160c", fg="#f5c249", font=("Segoe UI", 8, "bold")).pack(side="left")
                tk.Label(shead, text=" Siege Weapon (Catapult / Trebuchet)", bg="#1d160c", fg="#fff0c4", font=("Segoe UI", 8, "bold")).pack(side="left")
                f_sq = res.player_grid[slot - NUM_COLS] if slot >= NUM_COLS else None
                shield_txt = f"Protected by {f_sq.display_name} in {SLOT_LABELS[slot - NUM_COLS]}" if f_sq is not None else "Place a tanky defender in front!"
                tk.Label(scard, text=shield_txt, bg="#1d160c", fg=t.muted, font=("Segoe UI", 8)).pack(anchor="w", pady=(2, 0))
                continue
            if sq is None or oc is None:
                continue
            col = SLOT_COLORS[slot]
            card = tk.Frame(self.guide_inner, bg=t.panel_2, highlightthickness=1, highlightbackground=t.line, padx=8, pady=5)
            card.pack(fill="x", pady=2)

            head = tk.Frame(card, bg=t.panel_2)
            head.pack(fill="x")
            if sq.source == "reserve" and sq.reserve_index >= 0:
                rr, cc = divmod(sq.reserve_index, 4)
                src_txt = f" [RES R{rr + 1}-C{cc + 1}]"
            elif 0 <= sq.roster_index < len(_ROSTER_CODES):
                src_txt = f" [{_ROSTER_CODES[sq.roster_index]}]"
            else:
                src_txt = ""
            tk.Label(
                head, text=f"{SLOT_LABELS[slot]}{src_txt}:", bg=t.panel_2, fg=col, font=("Segoe UI", 8, "bold"),
            ).pack(side="left")
            tk.Label(
                head, text=f" {sq.count:,}x {sq.display_name}", bg=t.panel_2, fg=t.text, font=("Segoe UI", 8, "bold"),
            ).pack(side="left")

            surv_col = t.green if oc.permanent_losses == 0 else (t.red if oc.surviving_count == 0 else t.gold)
            tk.Label(
                head, text=f"Surv: {oc.surviving_count:,}/{oc.initial_count:,}", bg=t.panel_2, fg=surv_col, font=("Segoe UI", 8, "bold"),
            ).pack(side="right")

            reasons = list(oc.buff_notes) + list(oc.matchup_notes) + [f"! {d}" for d in oc.debuff_notes]
            detail = "  \u2022  ".join(reasons) if reasons else f"Role: {sq.troop.role_label}  \u2022  Est. DMG: {int(oc.damage_dealt):,}"
            tk.Label(
                card, text=detail, bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), wraplength=330, justify="left",
            ).pack(anchor="w", pady=(2, 0))

    # ── Periodic Event Pump (Hotkeys + Foreground Overlay Hygiene) ───────────

    def _report_tick_exception(self):
        exc_info = sys.exc_info()
        if exc_info[0] is not None and hasattr(self, "session_log"):
            self.session_log.record_exception("UI tick exception", *exc_info)
        report_exc = getattr(getattr(self, "root", None), "report_callback_exception", None)
        if callable(report_exc):
            report_exc(*exc_info)

    def _tick(self):
        try:
            while True:
                try:
                    cb = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    cb()
                except Exception:
                    self._report_tick_exception()
            for action in self.hotkey_mgr.poll():
                try:
                    if action == "scan":
                        self.scan_live_game()
                    elif action == "toggle_overlay":
                        self.toggle_overlay()
                    elif action == "show_window":
                        self._show_main_window()
                except Exception:
                    self._report_tick_exception()

            # Live Reserves watcher: detects Reserves open (with or without Inventory!), scrolling, AND live unit swaps!
            now_ts = time.monotonic()
            if (
                self._watch_reserves_overlay
                and self.last_loadout is not None
                and not self._busy
                and not self._reserves_watch_busy
                and (now_ts - self._last_reserves_poll_ts) >= 0.55
                and is_poe2_in_foreground()
            ):
                self._last_reserves_poll_ts = now_ts
                self._reserves_watch_busy = True
                target_sqs = tuple(sq for sq in self.last_loadout.report.best.player_grid if sq is not None)

                def _poll_reserves():
                    try:
                        frame, mon = capture_game_frame()
                        layout, scroll_dy, sb_info, live_army, live_res = self.scanner.scan_reserves_live_state(
                            frame, target_squads=target_sqs
                        )
                        self._ui_queue.put(
                            lambda: self._on_reserves_watch_result(layout, scroll_dy, sb_info, live_army, live_res, mon)
                        )
                    except Exception:
                        self._ui_queue.put(self._clear_reserves_watch_busy)

                threading.Thread(target=_poll_reserves, daemon=True, name="vb-reserves-watch").start()

            # Passive Reserves scroll-merge watcher: after pressing [F7] on Reserves, scrolling down or moving cursor
            # off a tooltip automatically merges remaining Reserve rows once the scroll animation settles (~250ms)!
            if (
                getattr(self, "_watch_reserves_scan", False)
                and not self._watch_reserves_overlay
                and not self._busy
                and not getattr(self, "_reserves_scan_busy", False)
                and (now_ts - getattr(self, "_last_reserves_scan_poll_ts", 0.0)) >= 0.45
                and is_poe2_in_foreground()
            ):
                self._last_reserves_scan_poll_ts = now_ts
                self._reserves_scan_busy = True
                last_sig = self._last_reserves_scan_sig
                pending_sig = self._pending_reserves_scan_sig

                def _poll_reserves_scroll_scan():
                    try:
                        frame, mon = capture_game_frame()
                        layout = self.scanner.detect_reserves_layout_fast(frame)
                        if layout is None:
                            self._ui_queue.put(lambda: self._on_reserves_scroll_scan_result(None, None, None, mon))
                            return
                        x_off, y_off, max_rows = layout
                        scroll_dy = self.scanner._detect_reserves_scroll_shift(frame, x_off, y_off, max_rows)
                        sb_info = self.scanner._detect_reserves_scrollbar(frame, x_off, y_off, max_rows)
                        # Quick template count of visible non-tooltip-covered reserve cards
                        h, w = frame.shape[:2]
                        r_boxes = reserves_pool_boxes_for_screen(
                            w, h, x_offset_ref=x_off, y_offset_ref=y_off, max_rows=max_rows, scroll_dy_ref=scroll_dy
                        )
                        vis_cnt = sum(1 for b in r_boxes if (self.scanner._match_card_cell(frame, b)[1] >= 0.54))
                        cur_sig = (round(scroll_dy, 1), round(sb_info[3], 2), vis_cnt)
                        if cur_sig != last_sig and cur_sig == pending_sig:
                            # Scroll has settled cleanly on a new view (or uncovered cards): run full Reserves OCR & merge!
                            scan = self.scanner._scan_reserves_screen(frame, h / 1080.0)
                            self._ui_queue.put(lambda: self._on_reserves_scroll_scan_result(layout, cur_sig, scan, mon))
                        else:
                            self._ui_queue.put(lambda: self._on_reserves_scroll_scan_result(layout, cur_sig, None, mon))
                    except Exception:
                        self._ui_queue.put(self._clear_reserves_scan_busy)

                threading.Thread(target=_poll_reserves_scroll_scan, daemon=True, name="vb-reserves-scroll").start()

            # Dynamic Live In-Battle watcher: polls fast (0.50s) during prep so F1-F4/B1-B4 planning clutter
            # disappears as soon as START BATTLE vanishes, then tracks live Win % every 0.90s during combat.
            live_interval = 0.90 if getattr(self, "_live_battle_active", False) else 0.50
            if (
                getattr(self, "_watch_live_battle", False)
                and self.last_report is not None
                and not self._busy
                and not self._live_watch_busy
                and (now_ts - self._last_live_poll_ts) >= live_interval
                and is_poe2_in_foreground()
            ):
                self._last_live_poll_ts = now_ts
                self._live_watch_busy = True

                def _poll_live():
                    try:
                        frame, mon = capture_game_frame()
                        in_prep = self.scanner.is_start_battle_button_visible(frame)
                        hud_ok, p_val, e_val = self.scanner.scan_live_battle_powers(frame)
                        self._ui_queue.put(lambda: self._on_live_poll_result(hud_ok, p_val, e_val, in_prep, mon))
                    except Exception:
                        self._ui_queue.put(self._clear_live_watch_busy)

                threading.Thread(target=_poll_live, daemon=True, name="vb-live-battle").start()

            # Passive 1-4 catapult lane keys during Battlefield setup (never intercepts keys or runs in live combat)
            digit_watcher = getattr(self, "_digit_watcher", None)
            if digit_watcher is not None:
                if (
                    self.overlay.visible
                    and getattr(self.overlay, "mode", None) == "battlefield"
                    and not getattr(self, "_live_battle_active", False)
                    and not getattr(self, "_busy", False)
                    and is_poe2_in_foreground()
                ):
                    digits = digit_watcher.poll()
                    if digits:
                        self._set_catapult_lane(digits[-1])
                else:
                    digit_watcher.reset()

            # Automatically hide overlay (including Win32 Glow 2 cards) when user alt-tabs away from PoE2
            if self.overlay.visible and not self._overlay_manual_pin:
                self.overlay.set_foreground_shown(is_app_or_poe2_in_foreground())
        except Exception:
            self._report_tick_exception()
        finally:
            try:
                if self.root.winfo_exists():
                    self.root.after(100, self._tick)
            except tk.TclError:
                pass

    def _clear_reserves_scan_busy(self):
        self._reserves_scan_busy = False

    def _on_reserves_scroll_scan_result(
        self,
        layout: tuple[float, float, int] | None,
        cur_sig: tuple | None,
        scan: ScanResult | None,
        mon: dict[str, int],
    ):
        self._reserves_scan_busy = False
        if not self._watch_reserves_scan:
            return
        if layout is None:
            self._watch_reserves_scan = False
            self._pending_reserves_scan_sig = None
            return
        if scan is None:
            self._pending_reserves_scan_sig = cur_sig
            return
        self._pending_reserves_scan_sig = None
        self._last_reserves_scan_sig = cur_sig
        full_now = scan.full_pool_squads()
        active_now = [s for s in full_now if s.source == "army"]
        res_now = [s for s in full_now if s.source == "reserve"]
        sb_has = bool(scan.reserves_has_scrollbar)
        sb_above = bool(scan.reserves_scroll_has_above)
        sb_below = bool(scan.reserves_scroll_has_below)
        sb_frac = float(scan.reserves_scroll_frac)

        prev_n = sum(1 for s in self.saved_pool if s.source == "reserve")
        self._saved_reserve_rows, merged_res = merge_reserves_rows(
            self._saved_reserve_rows,
            res_now,
            scroll_frac=sb_frac,
            prev_scroll_frac=self._last_reserves_scan_scroll_frac,
        )
        self._last_reserves_scan_scroll_frac = sb_frac
        self.saved_pool = (active_now or [s for s in self.saved_pool if s.source == "army"]) + merged_res
        self._save_prefs()

        active_n = len(active_now) if active_now else sum(1 for s in self.saved_pool if s.source == "army")
        res_n = len(merged_res)
        if res_n != prev_n:
            self.session_log.record(
                "reserves_scroll_merge",
                f"Auto-merged scrolled Reserves: {prev_n} -> {res_n} squads (scroll_frac={sb_frac:.2f})",
                prev_reserves=prev_n,
                total_reserves=res_n,
                scroll_frac=round(sb_frac, 2),
                scroll_has_below=sb_below,
            )
        scroll_note = " Scroll down to auto-save remaining rows!" if (sb_has and sb_below) else f" All scrolled rows saved! Hover/click a Map & press {self.hotkeys['scan']}."
        self.status_var.set(f"Saved {active_n} Active + {res_n} Reserves.{scroll_note}")
        self._render_all()
        if self.overlay.visible and self.overlay.mode == "reserves_saved":
            self.last_monitor = mon
            self.overlay.render_reserves_saved(
                active_n, res_n, mon,
                hotkeys=self.hotkeys,
                has_scrollbar=sb_has,
                scroll_has_above=sb_above,
                scroll_has_below=sb_below,
            )

    def _clear_reserves_watch_busy(self):
        self._reserves_watch_busy = False

    def _on_reserves_watch_result(
        self,
        layout: tuple[float, float, int] | None,
        scroll_dy_ref: float,
        sb_info: tuple[bool, bool, bool, float],
        live_army: dict[int, tuple[str, int, int | None]],
        live_reserves: dict[int, tuple[str, int, int | None]],
        mon: dict[str, int],
    ):
        self._reserves_watch_busy = False
        if not self._watch_reserves_overlay or self.last_loadout is None:
            return
        if layout is not None:
            x_offset_ref, y_offset_ref, max_rows = layout
            _sb_has, sb_above, sb_below, sb_frac = sb_info
            self._reserves_screen_open = True
            self._last_reserves_x_offset_ref = float(x_offset_ref)
            self._last_reserves_y_offset_ref = float(y_offset_ref)
            self._last_reserves_max_rows = int(max_rows)
            self._last_reserves_scroll_dy_ref = float(scroll_dy_ref)
            live_rec = reconcile_live_reserves(
                self.last_loadout,
                live_army,
                live_reserves,
                scroll_has_above=sb_above,
                scroll_has_below=sb_below,
                scroll_frac=sb_frac,
                saved_pool=self.saved_pool,
            )
            sig = (
                round(float(x_offset_ref), 1),
                round(float(y_offset_ref), 1),
                int(max_rows),
                round(float(scroll_dy_ref), 1),
                tuple(sorted(live_rec.take_reserves.items())),
                tuple(sorted(live_rec.keep_army.items())),
                tuple(live_rec.swap_out_army),
                tuple(sorted(live_rec.reserve_to_army_slot.items())),
                tuple((s.troop.id, s.count) for s in live_rec.offscreen_take_up),
                tuple((s.troop.id, s.count) for s in live_rec.offscreen_take_down),
            )
            if sig != self._last_reserves_live_sig or not self.overlay.visible or self.overlay.mode != "reserves_highlight":
                self._last_reserves_live_sig = sig
                self.last_monitor = mon
                self._overlay_manual_pin = False
                self.overlay.render_reserves_highlight(
                    live_rec,
                    self.saved_pool,
                    mon,
                    hotkeys=self.hotkeys,
                    reserves_x_offset_ref=float(x_offset_ref),
                    reserves_y_offset_ref=float(y_offset_ref),
                    reserves_max_rows=int(max_rows),
                    reserves_scroll_dy_ref=float(scroll_dy_ref),
                )
                self._update_overlay_button()
        elif self._reserves_screen_open:
            self._reserves_screen_open = False
            self._last_reserves_live_sig = None
            if self.overlay.visible and self.overlay.mode == "reserves_highlight":
                self.overlay.hide()
                self._update_overlay_button()

    def _clear_live_watch_busy(self):
        self._live_watch_busy = False

    def _enter_live_battle(
        self,
        mon: dict[str, int],
        *,
        metric: str,
        p_init: int,
        e_init: int,
        p_now: int,
        e_now: int,
    ):
        """Transition out of Battlefield planning (hiding F1-F4 / B1-B4 clutter) into Live Battle mode."""
        self._live_metric = metric
        self._live_p_init = max(1, int(p_init))
        self._live_e_init = max(1, int(e_init))
        self._live_p_last = max(0, min(self._live_p_init, int(p_now)))
        self._live_e_last = max(0, min(self._live_e_init, int(e_now)))
        self._live_battle_active = True
        self._live_miss_polls = 0

        slog = getattr(self, "session_log", None)
        if slog is not None:
            slog.mark_live_battle_start(metric=self._live_metric, p_init=self._live_p_init, e_init=self._live_e_init)
            slog.record(
                "live_battle_start",
                f"Live combat started ({self._live_metric}: {self._live_p_init:,} vs {self._live_e_init:,})",
                metric=self._live_metric, p_init=self._live_p_init, e_init=self._live_e_init,
            )

        live_var = getattr(self, "live_battle_var", None)
        show_live_hud = True if live_var is None else bool(live_var.get())
        if not show_live_hud:
            # User disabled Live Battle Win %, so simply clear all F1-F4 / B1-B4 planning graphics!
            self._watch_live_battle = False
            ov = getattr(self, "overlay", None)
            if ov is not None and getattr(ov, "visible", False) and getattr(ov, "mode", None) == "battlefield":
                ov.hide()
                if hasattr(self, "_update_overlay_button"):
                    self._update_overlay_button()
            return

        # Immediately replace the F1-F4 / B1-B4 planning overlay with the compact Live Battle Win % HUD
        # (zero delay waiting for the async MC sim thread!).
        ov = getattr(self, "overlay", None)
        if ov is not None and self.last_report is not None:
            mc = getattr(self.last_report, "monte_carlo", None)
            init_wr = float(mc.win_rate) if mc is not None else (1.0 if self.last_report.best.victory else 0.0)
            init_ci = float(mc.ci99_half_width) if mc is not None else 0.0
            init_focus_slot = int(mc.focus_slot) if mc is not None else -1
            init_focus_name = str(mc.focus_troop_name) if mc is not None else ""
            init_focus_share = float(mc.focus_kill_share) if mc is not None else 0.0
            init_upd = LiveBattleUpdate(
                player_power_now=self._live_p_last,
                player_power_init=self._live_p_init,
                enemy_power_now=self._live_e_last,
                enemy_power_init=self._live_e_init,
                player_pct=self._live_p_last / float(self._live_p_init),
                enemy_pct=self._live_e_last / float(self._live_e_init),
                win_rate=init_wr,
                ci99_half_width=init_ci,
                focus_slot=init_focus_slot,
                focus_troop_name=init_focus_name,
                focus_kill_share=init_focus_share,
                status="fighting",
                simulations=int(mc.simulations) if mc is not None else 0,
            )
            self.last_live_update = init_upd
            self.last_monitor = mon
            self._overlay_manual_pin = False
            ov.render_live_battle(init_upd, mon, hotkeys=getattr(self, "hotkeys", None))
            if hasattr(self, "_update_overlay_button"):
                self._update_overlay_button()
            if hasattr(self, "_render_outcome_banner"):
                self._render_outcome_banner()

        if self._live_p_last < self._live_p_init or self._live_e_last < self._live_e_init:
            self._run_live_battle_sim(mon)

    def _on_live_poll_result(
        self,
        hud_present: bool,
        p_val: int | None,
        e_val: int | None,
        in_prep: bool,
        mon: dict[str, int],
    ):
        self._live_watch_busy = False
        if not self._watch_live_battle or self.last_report is None:
            return

        if not hud_present and not in_prep:
            # If we already saw START BATTLE with deployed troops and both vanished, combat just began!
            if (
                not self._live_battle_active
                and getattr(self, "_live_saw_prep", False)
                and self._live_p_init > 0
                and self._live_e_init > 0
            ):
                self._live_start_streak += 1
                if self._live_start_streak >= 2:
                    self._enter_live_battle(
                        mon,
                        metric=self._live_metric,
                        p_init=self._live_p_init,
                        e_init=self._live_e_init,
                        p_now=self._live_p_init,
                        e_now=self._live_e_init,
                    )
                return

            self._live_start_streak = 0
            self._live_miss_polls += 1
            miss_limit = 5 if self._live_battle_active else 3
            if self._live_miss_polls >= miss_limit:
                was_active = self._live_battle_active
                slog = getattr(self, "session_log", None)
                if was_active and slog is not None:
                    finished = slog.finish_live_battle()
                    if finished is not None:
                        slog.record(
                            "live_battle_end",
                            f"Live battle ended ({finished.get('actual', {}).get('status')})",
                            actual=finished.get("actual"),
                        )
                        self._save_prefs()
                self._disarm_live_battle(clear_update=True)
                ov = getattr(self, "overlay", None)
                if ov is not None and getattr(ov, "visible", False) and getattr(ov, "mode", None) in ("live_battle", "battlefield"):
                    ov.hide()
                    if hasattr(self, "_update_overlay_button"):
                        self._update_overlay_button()
                if was_active and hasattr(self, "_render_outcome_banner"):
                    self._render_outcome_banner()
            return

        self._live_miss_polls = 0
        best = self.last_report.best
        init_p_troops = sum(sq.count for sq in best.player_grid if sq is not None)
        init_e_troops = sum(sq.count for sq in best.enemy_grid if sq is not None)

        if not self._live_battle_active:
            # Track rising deployed power as the player places squads before clicking START BATTLE
            p_cap = max(self._live_p_cap, best.player_initial_power, 1)
            if p_val is not None and 0 < p_val <= int(p_cap * 1.15):
                self._live_p_init = max(self._live_p_init, p_val)
            if self._live_e_init <= 0 and e_val is not None and e_val > 0:
                self._live_e_init = e_val

            # Never enter live battle while the pre-battle START BATTLE button is still on screen!
            if in_prep:
                self._live_saw_prep = True
                self._live_start_streak = 0
                return

            # Require actual deployed player troops (>0) before combat can begin
            if self._live_p_init <= 0 or self._live_e_init <= 0:
                self._live_start_streak = 0
                return

            # Check Case A: live HUD switched from Army Power to remaining Troop Counts once combat began
            switched_to_troops = (
                p_val is not None
                and e_val is not None
                and init_p_troops > 0
                and init_e_troops > 0
                and self._live_e_init > int(init_e_troops * 1.8)
                and int(init_p_troops * 0.40) <= p_val <= int(init_p_troops * 1.15)
                and int(init_e_troops * 0.40) <= e_val <= int(init_e_troops * 1.15)
            )
            if switched_to_troops:
                self._live_start_streak += 1
                if self._live_start_streak >= 2:
                    self._enter_live_battle(
                        mon,
                        metric="troops",
                        p_init=max(init_p_troops, int(p_val)),
                        e_init=max(init_e_troops, int(e_val)),
                        p_now=int(p_val),
                        e_now=int(e_val),
                    )
                return

            # Check Case B: START BATTLE button disappeared after prep with troops deployed (even before first casualty!)
            # OR Army Power bar actively depletes after START BATTLE disappears.
            p_ok = p_val is not None and (0 < p_val <= int(max(1, self._live_p_init) * 1.15))
            e_ok = e_val is None or (0 <= e_val <= int(max(1, self._live_e_init) * 1.15))
            if p_ok and e_ok:
                p_dropped = p_val < int(self._live_p_init * 0.99)
                e_dropped = e_val is not None and e_val < int(self._live_e_init * 0.99)
                prep_ended = bool(getattr(self, "_live_saw_prep", False))
                if prep_ended or p_dropped or e_dropped:
                    self._live_start_streak += 1
                    if self._live_start_streak >= 2:
                        self._enter_live_battle(
                            mon,
                            metric=self._live_metric,
                            p_init=self._live_p_init,
                            e_init=self._live_e_init,
                            p_now=min(self._live_p_init, p_val),
                            e_now=min(self._live_e_init, e_val if e_val is not None else self._live_e_init),
                        )
                    return
            self._live_start_streak = 0
            return

        # Active combat: clamp monotonically so explosion/flash OCR glitches never spike upward
        new_p = self._live_p_last
        new_e = self._live_e_last
        if p_val is not None and 0 <= p_val <= self._live_p_last:
            new_p = p_val
        if e_val is not None and 0 <= e_val <= self._live_e_last:
            new_e = e_val
        if new_p != self._live_p_last or new_e != self._live_e_last or self.last_live_update is None:
            self._live_p_last = new_p
            self._live_e_last = new_e
            self._run_live_battle_sim(mon)

    def _run_live_battle_sim(self, mon: dict[str, int]):
        if self._live_sim_busy or self.last_report is None:
            return
        self._live_sim_busy = True
        best = self.last_report.best
        p_grid = tuple(best.player_grid)
        e_grid = tuple(best.enemy_grid)
        siege_slot = int(best.siege_slot)
        p_now, p_init = int(self._live_p_last), max(1, int(self._live_p_init))
        e_now, e_init = int(self._live_e_last), max(1, int(self._live_e_init))

        def _worker():
            try:
                upd = simulate_live_battle_state(
                    p_grid,
                    e_grid,
                    player_power_now=p_now,
                    player_power_init=p_init,
                    enemy_power_now=e_now,
                    enemy_power_init=e_init,
                    siege_slot=siege_slot,
                    n_simulations=10_000,
                )
                self._ui_queue.put(lambda: self._on_live_battle_update(upd, mon))
            except Exception:
                self._ui_queue.put(self._clear_live_sim_busy)

        threading.Thread(target=_worker, daemon=True, name="vb-live-sim").start()

    def _clear_live_sim_busy(self):
        self._live_sim_busy = False

    def _on_live_battle_update(self, update: LiveBattleUpdate, mon: dict[str, int]):
        self._live_sim_busy = False
        if not self._live_battle_active:
            return
        self.last_live_update = update
        self.last_monitor = mon
        self._overlay_manual_pin = False
        self.overlay.render_live_battle(update, mon, hotkeys=self.hotkeys)
        self._update_overlay_button()
        self._render_outcome_banner()
        slog = getattr(self, "session_log", None)
        if slog is not None:
            slog.update_live_battle(update, metric=self._live_metric)
        if update.status in ("victory", "defeat"):
            # Stop polling once the fight ends; keep final result pill on screen until dismissed or next scan
            self._watch_live_battle = False
            if slog is not None:
                finished = slog.finish_live_battle(status=update.status)
                slog.record(
                    "live_battle_end",
                    f"Live battle finished: {update.status.upper()} ({update.player_power_now:,}/{update.player_power_init:,} vs {update.enemy_power_now:,}/{update.enemy_power_init:,})",
                    status=update.status,
                    actual=(finished or {}).get("actual"),
                )
                self._save_prefs()

    def _request_close(self):
        existing = getattr(self, "_quit_prompt", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.lift()
                    return
            except tk.TclError:
                pass
            self._quit_prompt = None
        try:
            if self.root.state() in ("iconic", "withdrawn"):
                self._show_main_window()
        except tk.TclError:
            pass
        t = self.theme
        win = self._quit_prompt = tk.Toplevel(self.root, bg=t.panel)
        win.withdraw()
        win.transient(self.root)
        win.title("Exit VaalBattles")
        win.resizable(False, False)

        def cancel():
            self._quit_prompt = None
            win.destroy()

        def quit_app():
            cancel()
            self._on_close()

        def save_and_quit():
            notice.configure(text="")
            if self.save_session_log(parent=win, on_error=lambda text: notice.configure(text=text)) is not None:
                quit_app()

        win.protocol("WM_DELETE_WINDOW", cancel)
        win.bind("<Escape>", lambda _e: cancel())
        body = tk.Frame(win, bg=t.panel, padx=16, pady=14)
        body.pack(fill="both", expand=True)
        tk.Label(
            body, text="Do you wish to save the log?", bg=t.panel, fg=t.accent_hi,
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w")
        notice = tk.Label(
            body, text="", bg=t.panel, fg=t.red, font=("Segoe UI", 9),
            wraplength=320, justify="left",
        )
        notice.pack(anchor="w")
        actions = tk.Frame(body, bg=t.panel)
        actions.pack(fill="x", pady=(8, 0))
        last_btn = None
        for label, command, primary in (
            ("Cancel", cancel, False),
            ("Quit without saving", quit_app, False),
            ("Save log and quit", save_and_quit, True),
        ):
            btn = styled_button(actions, label, command, t, primary=primary, padx=10, pady=4, font_size=9)
            btn.configure(takefocus=True)
            btn.bind("<Return>", lambda _e, target=btn: target.invoke())
            btn.pack(side="left", padx=(0, 6))
            last_btn = btn
        win.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - win.winfo_reqheight()) // 2
        win.geometry(f"{x:+d}{y:+d}")
        apply_dark_titlebar(win, t)
        win.deiconify()
        win.grab_set()
        if last_btn is not None:
            last_btn.focus_set()

    def _on_close(self):
        self._save_prefs()
        if self._eye_controller is not None:
            self._eye_controller.stop()
            self._eye_controller = None
        if self._tray is not None:
            self._tray.stop()
            self._tray = None
        guard = getattr(self, "_instance_guard", None)
        if guard is not None:
            guard.release()
        self.hotkey_mgr.stop()
        self.overlay.destroy()
        self.root.destroy()
