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
from tkinter import filedialog, font as tkfont, ttk

from PIL import Image, ImageDraw, ImageEnhance, ImageTk

from vb_assets import open_asset_image, resolve_asset
from vb_brand import EYE_CENTER, EyeAnimationController, logo_with_gaze
from vb_config import APP_DIR, APP_USER_MODEL_ID, APP_VERSION, DATA_DIR, SETTINGS_PATH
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
    apply_ttk_theme,
    build_ornament_rail,
    get_theme,
    hex_to_rgba,
    load_artwork,
    render_header_backdrop,
    render_uniform_wordmark,
    styled_button,
)
from vb_tray import (
    SystemTrayIcon,
    apply_window_taskbar_identity,
    clear_window_taskbar_identity,
    default_relaunch_command,
    tray_supported,
)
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
    flush_dwm,
    format_catapult_keys_hint,
    get_poe2_monitor_rect,
    is_app_or_poe2_in_foreground,
    is_poe2_in_foreground,
    lower_current_thread_priority,
    sanitize_hotkeys,
    tk_event_to_hotkey,
    validate_hotkey_binding,
)

# Visual diagonal layout normalized coordinates inside the planner battlefield canvas (mirrors in-game PoE2,
# balanced zoom with roomy edge margins so EB1/B4/EB4 never clip, zero nodes overlap, and zero nameplates
# cross the diagonal river x = 0.335 + 0.28 * y).
_CANVAS_PLAYER_POS: tuple[tuple[float, float], ...] = (
    (0.242, 0.190), (0.296, 0.380), (0.350, 0.570), (0.402, 0.758),  # F1..F4 cleanly left of river (>=14.4% margin)
    (0.082, 0.258), (0.136, 0.446), (0.190, 0.634), (0.244, 0.816),  # B1..B4 behind F1..F4 with roomy bottom inset
)
_CANVAS_ENEMY_POS: tuple[tuple[float, float], ...] = (
    (0.525, 0.228), (0.578, 0.416), (0.630, 0.604), (0.682, 0.790),  # EF1..EF4 clearly right of river (>=12.5% margin)
    (0.692, 0.162), (0.744, 0.348), (0.796, 0.534), (0.848, 0.720),  # EB1..EB4 behind EF1..EF4 with roomy top/right inset
)
_ROSTER_CODES: tuple[str, ...] = ("I-1", "I-2", "I-3", "I-4", "II-1", "II-2", "II-3", "II-4")

from vb_ui_kit import (
    RoundedButton,
    RoundedDropdown,
    RoundedFrame,
    RoundedPillLabel,
    RoundedSlider,
    SegmentedControl,
    TearFreeCanvasScroller,
    ThemeSwatchStrip,
    ToggleRow,
    draw_canvas_crosshair,
    draw_canvas_rounded_rect,
    fmt_win_pct,
    freeze_redraw,
    get_ui_corners,
    is_rounded_ui,
    make_keycap,
    make_rounded_pill_label,
    mix_hex,
    refresh_ui_corners,
    render_crosshair_icon,
    render_vector_icon,
    set_ui_corners,
    ui_radius,
)


def _short_troop_label(name: str, limit: int = 16) -> str:
    """Display clean troop names with zero ugly '...' truncation."""
    if len(name) <= limit:
        return name
    for full, short in (
        ("Azak Spearfighter", "Spearfighter"),
        ("Azak Throatcutter", "Throatcutter"),
        ("Azak Shaman", "Azak Shaman"),
        ("Skeleton Spriggan", "Skel. Spriggan"),
        ("Skeleton ", "Skel. "),
        ("Cultist ", "Cult. "),
        ("Faridun ", "Far. "),
        ("Ezomyte ", "Ezo. "),
        ("Twilight ", "Twil. "),
        ("Ancestral ", "Anc. "),
        ("Gemling ", "Gem. "),
        ("Azak ", ""),
    ):
        if name == full or name.startswith(full):
            cand = short if name == full else (short + name[len(full):])
            if len(cand) <= limit:
                return cand
    parts = name.split()
    if len(parts) >= 2 and len(parts[-1]) <= limit:
        return parts[-1]
    return name[:limit].rstrip()


def _short_matchup_tag(note: str) -> str:
    """Condense matchup notes cleanly so battlefield counter pills NEVER truncate with '...'."""
    s = str(note or "").strip()
    s = s.replace("2.0x DMG vs ", "2× vs ").replace("4.0x DMG vs ", "4× vs ")
    s = s.replace("Weak to ", "2× weak vs ")
    # Strip trailing parentheticals or multi-word qualifiers like "Hedge Knight (x2)"
    if "(" in s:
        s = s.split("(", 1)[0].strip()
    for full, abbr in (
        ("Hedge Knight", "Knight"),
        ("Ezomyte Cleaver", "Cleaver"),
        ("Skeleton Spriggan", "Spriggan"),
        ("Faridun Butcher", "Butcher"),
        ("Cultist Archer", "Archer"),
        ("Cultist Witch", "Witch"),
        ("Azak Spearfighter", "Spearfighter"),
        ("Azak Throatcutter", "Throatcutter"),
        ("Azak Shaman", "Shaman"),
    ):
        s = s.replace(full, abbr)
    # Remove any lingering ellipsis or extra second target after comma/slash
    for sep in (",", "/"):
        if sep in s and len(s) > 20:
            s = s.split(sep, 1)[0].strip()
    return s.rstrip(".… ")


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


def _default_log_dir() -> Path:
    docs = Path.home() / "Documents"
    return (docs if docs.is_dir() else Path.home()) / "VaalBattles Logs"


def _load_settings() -> dict:
    path = _settings_path()
    defaults = {
        "settings_version": 2,
        "theme": DEFAULT_APP_THEME,
        "ui_corners": "rounded",
        "objective": OBJECTIVE_PRESERVE,
        "allow_bench": True,
        "auto_siege": True,
        "auto_show_overlay_on_scan": True,
        "live_battle_tracker": True,
        "minimize_to_tray": False,
        "auto_save_logs": False,
        "auto_save_log_dir": "",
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
            old_ver = int(raw.get("settings_version", 1)) if isinstance(raw.get("settings_version", 1), int) else 1
            defaults.update(raw)
            if old_ver < 2:
                # One-time upgrade: enable Allow Benching and Auto-detect Siege by default for existing installs.
                defaults["allow_bench"] = True
                defaults["auto_siege"] = True
            defaults["settings_version"] = 2
    except Exception:
        pass
    defaults["ui_corners"] = "square" if str(defaults.get("ui_corners", "rounded")).strip().lower() == "square" else "rounded"
    defaults["allow_bench"] = bool(defaults.get("allow_bench", True))
    defaults["auto_siege"] = bool(defaults.get("auto_siege", True))
    defaults["minimize_to_tray"] = bool(defaults.get("minimize_to_tray", False))
    defaults["auto_save_logs"] = bool(defaults.get("auto_save_logs", False))
    raw_dir = defaults.get("auto_save_log_dir", "")
    defaults["auto_save_log_dir"] = raw_dir.strip() if isinstance(raw_dir, str) else ""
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
        self.withdraw()
        self.theme = theme
        hk_scan = hotkeys.get("scan", "F7")
        hk_ov = hotkeys.get("toggle_overlay", "F8")
        hk_edit = hotkeys.get("edit_overlay", "F6")
        hk_win = hotkeys.get("show_window", "F9")
        hk_cat = format_catapult_keys_hint(hotkeys)
        hk_b1 = hotkeys.get("catapult_b1", "1")
        hk_b2 = hotkeys.get("catapult_b2", "2")
        hk_b3 = hotkeys.get("catapult_b3", "3")
        hk_b4 = hotkeys.get("catapult_b4", "4")

        self.title("How to Use VaalBattles")
        self.configure(bg=theme.bg)
        self.transient(parent)

        hdr = tk.Frame(self, bg=theme.panel, padx=16, pady=12)
        hdr.pack(fill="x")
        title_row = tk.Frame(hdr, bg=theme.panel)
        title_row.pack(fill="x")
        tk.Label(title_row, text="●", bg=theme.panel, fg=theme.red, font=("Segoe UI", 9), padx=0, bd=0).pack(side="left", padx=(0, 6))
        tk.Label(
            title_row, text="How to use VaalBattles",
            bg=theme.panel, fg=theme.text, font=("Segoe UI", 14, "bold"), padx=0, bd=0,
        ).pack(side="left")
        tk.Label(
            hdr, text="Four quick steps to pick your best troops and placements in Path of Exile 2.",
            bg=theme.panel, fg=theme.muted, font=("Segoe UI", 9),
        ).pack(anchor="w", pady=(2, 0))
        tk.Frame(self, bg=theme.line, height=1).pack(fill="x")

        # Pack footer first so the Got It button is always visible even on compact or high-DPI screens
        ftr = tk.Frame(self, bg=theme.panel, padx=14, pady=10)
        ftr.pack(side="bottom", fill="x")
        RoundedButton(ftr, "Got It", self.destroy, theme, primary=True, padx=18, pady=5, outer_bg=theme.panel).pack(side="right")

        body = tk.Frame(self, bg=theme.bg, padx=14, pady=10)
        body.pack(fill="both", expand=True)

        steps = (
            (
                "1",
                "Scan Your Reserves",
                hk_scan,
                "#3df58b",
                f"Open your Reserves screen in Campaign or Endgame (works even with Inventory open) and press {hk_scan}. "
                "If your Reserves list has a scrollbar, scroll down and VaalBattles automatically merges and saves the rest of your troops. "
                f"Press {hk_scan} again whenever you recruit or lose troops.",
            ),
            (
                "2",
                "Scan a Map or Mission",
                hk_scan,
                "#6eb5ff",
                f"Hover or click any mission or Atlas map to show the enemy troops, then press {hk_scan}. "
                "VaalBattles reads the enemies, Required Power, and Siege Weapon needs, then picks your strongest army.",
            ),
            (
                "3",
                "Swap Your Glowing Troops in Reserves",
                "",
                "#b388ff",
                "Open Reserves again and swap your troops (hold Ctrl + Click in PoE2 to quick-move cards). "
                "Green glowing cards in Reserves are the ones to take, red reverse-glowing cards in Your Army are the ones to swap out, "
                "and completed slots flip to green \u2713 CORRECT automatically.",
            ),
            (
                "4",
                "Place Your Army & Catapult on the Battlefield",
                f"{hk_scan} / {hk_cat}",
                "#f5c249",
                f"Enter the battle and press {hk_scan} before starting. VaalBattles shows where to place each squad, "
                "marks the deadliest enemy to focus first, and lines up your Catapult with the Gate. "
                f"In case of VaalBattles not recognizing correctly where to place the Catapult, press [{hk_b1}], [{hk_b2}], [{hk_b3}] or [{hk_b4}] to move it to B1, B2, B3 or B4 anytime. "
                "Once the fight begins, the overlay switches to a live Win % tracker.",
            ),
        )

        wrap_w = 605
        for num, title, kbd_hint, accent, desc in steps:
            card = RoundedFrame(
                body, bg=theme.panel, border=theme.panel_border, outer_bg=theme.bg,
                radius=9, padx=12, pady=8,
            )
            card.pack(fill="x", pady=4)

            top = tk.Frame(card, bg=theme.panel)
            top.pack(fill="x")
            make_rounded_pill_label(
                top, f"STEP {num}",
                bg=mix_hex(theme.panel, accent, 0.18), fg=accent, border=mix_hex(theme.panel, accent, 0.50),
                outer_bg=theme.panel, font_size=7, bold=True, padx=7, pady=1, radius=5,
            ).pack(side="left")
            tk.Label(
                top, text=title, bg=theme.panel, fg=theme.text,
                font=("Segoe UI", 10, "bold"), padx=0, bd=0,
            ).pack(side="left", padx=(8, 0))
            if kbd_hint:
                make_rounded_pill_label(
                    top, kbd_hint,
                    bg=theme.panel_3, fg=theme.accent_hi, border=theme.line,
                    outer_bg=theme.panel, font_size=7, bold=True, padx=7, pady=1, radius=5,
                ).pack(side="right")

            tk.Label(
                card, text=desc, bg=theme.panel, fg=theme.muted,
                font=("Segoe UI", 9), wraplength=wrap_w, justify="left", anchor="w",
            ).pack(fill="x", pady=(4, 0))

        # Hotkeys & quick tips strip (styled keycap chips + hanging-indent tips)
        tips = RoundedFrame(
            body, bg=theme.panel_2, border=theme.line, outer_bg=theme.bg,
            radius=9, padx=12, pady=8,
        )
        tips.pack(fill="x", pady=(6, 0))
        hk_bar = tk.Frame(tips, bg=theme.panel_2)
        hk_bar.pack(fill="x", pady=(0, 6))
        tk.Label(hk_bar, text="HOTKEYS", bg=theme.panel_2, fg=theme.muted, font=("Segoe UI", 7, "bold"), padx=0, bd=0).pack(side="left", padx=(0, 8))
        for k_txt, k_lbl in (
            (hk_scan, "Scan"),
            (hk_cat, "Catapult"),
            (hk_ov, "Overlay"),
            (hk_edit, "Edit"),
            (hk_win, "Window"),
        ):
            make_rounded_pill_label(
                hk_bar, k_txt,
                bg=theme.panel_3, fg=theme.text, border=theme.panel_border,
                outer_bg=theme.panel_2, font_size=7, bold=True, padx=6, pady=1, radius=4,
            ).pack(side="left", padx=(0, 4))
            tk.Label(hk_bar, text=k_lbl, bg=theme.panel_2, fg=theme.muted, font=("Segoe UI", 8), padx=0, bd=0).pack(side="left", padx=(0, 10))

        tk.Frame(tips, bg=theme.line, height=1).pack(fill="x", pady=(0, 6))
        tip_items = (
            "Allow Benching lets VaalBattles leave a fragile or costly squad out of the battle if sitting it out saves troops and still wins.",
            "Monte Carlo runs thousands of simulated fights with random blue and yellow enemy modifiers to estimate your real Win % and losses.",
            "Open Settings in the top bar to change themes and customize keybinds (keys PoE2 normally uses are protected).",
            "Use Minimize losses to save gold and power, or Max win margin for close fights, and adjust the Simulations slider (10k to 1M).",
        )
        for tip_txt in tip_items:
            trow = tk.Frame(tips, bg=theme.panel_2)
            trow.pack(fill="x", pady=1)
            tk.Label(trow, text="•", bg=theme.panel_2, fg=theme.accent, font=("Segoe UI", 8, "bold"), padx=0, bd=0).pack(side="left", anchor="n", padx=(2, 6))
            tk.Label(
                trow, text=tip_txt, bg=theme.panel_2, fg=theme.muted,
                font=("Segoe UI", 8), wraplength=wrap_w - 22, justify="left", anchor="w", padx=0, bd=0,
            ).pack(side="left", fill="x", expand=True)

        self.update_idletasks()
        win_w = max(668, self.winfo_reqwidth() + 12)
        req_h = max(560, self.winfo_reqheight() + 14)
        max_h = max(560, int(self.winfo_screenheight() * 0.90))
        final_h = min(req_h, max_h)
        px = parent.winfo_rootx() + max(0, (parent.winfo_width() - win_w) // 2)
        py = parent.winfo_rooty() + max(0, (parent.winfo_height() - final_h) // 2)
        self.geometry(f"{win_w}x{final_h}+{px}+{py}")
        self.minsize(min(win_w, 640), min(final_h, 620))
        apply_dark_titlebar(self, theme)
        self.deiconify()
        self.lift()
        self.grab_set()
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
        scan_hotkey: str = "F7",
    ):
        super().__init__(parent)
        self.withdraw()
        self.theme = theme
        self.session_log = session_log
        self._on_limit_change = on_limit_change
        self._on_save_log = on_save_log
        self._on_clear_battles = on_clear_battles
        self._scan_hotkey = str(scan_hotkey or "F7")

        self.title("Battle Log & Logging")
        self.configure(bg=theme.bg)
        self.resizable(True, True)
        self.transient(parent)
        self._crosshair_photo = ImageTk.PhotoImage(render_crosshair_icon(14, "#ff7b8f"), master=self)
        apply_ttk_theme(self, theme)

        hdr = tk.Frame(self, bg=theme.panel, padx=16, pady=12)
        hdr.pack(fill="x")
        top_row = tk.Frame(hdr, bg=theme.panel)
        top_row.pack(fill="x")
        tk.Label(top_row, text="●", bg=theme.panel, fg=theme.red, font=("Segoe UI", 9)).pack(side="left", padx=(0, 6))
        tk.Label(
            top_row, text="Battle Log & Logging", bg=theme.panel, fg=theme.text,
            font=("Segoe UI", 14, "bold"),
        ).pack(side="left")

        controls = tk.Frame(top_row, bg=theme.panel)
        controls.pack(side="right")
        self.limit_var = tk.StringVar(value=str(session_log.battle_limit))
        limit_choices = tuple(str(n) for n in range(MIN_BATTLE_LOG_LIMIT, MAX_BATTLE_LOG_LIMIT + 1))
        RoundedDropdown(
            controls, self.limit_var, limit_choices, theme,
            prefix="Keep last: ", command=self._handle_limit, outer_bg=theme.panel,
        ).pack(side="left", padx=(0, 8))
        RoundedButton(
            controls, "Export session log", self._handle_save, theme,
            primary=True, compact=True, padx=11, pady=4, font_size=8, outer_bg=theme.panel,
        ).pack(side="left", padx=(0, 6))
        RoundedButton(
            controls, "Clear", self._handle_clear, theme,
            compact=True, padx=10, pady=4, font_size=8, outer_bg=theme.panel,
            bg_color=mix_hex(theme.panel, theme.red, 0.14),
            border_color=mix_hex(theme.panel, theme.red, 0.55),
            fg_color=theme.red,
        ).pack(side="left")

        self.sub_lbl = tk.Label(
            hdr, text="", bg=theme.panel, fg=theme.muted, font=("Segoe UI", 8), anchor="w", justify="left",
        )
        self.sub_lbl.pack(fill="x", pady=(6, 0))
        tk.Frame(self, bg=theme.line, height=1).pack(fill="x")

        wrap = tk.Frame(self, bg=theme.bg, padx=12, pady=10)
        wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(wrap, bg=theme.bg, highlightthickness=0, bd=0)
        self._sb = ttk.Scrollbar(wrap, orient="vertical", style="VaalBattles.Vertical.TScrollbar", command=self.canvas.yview)
        self._scroller = TearFreeCanvasScroller(self.canvas, self._sb, wheel_units=2)
        self._sb_packed = False
        self._bl_content_h = 0
        self._bl_last_w = 0
        self._bl_last_h = 0
        self.inner = tk.Frame(self.canvas, bg=theme.bg)
        self._inner_win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")

        def _toggle_bl_sb(view_h: int | None = None):
            if not self.canvas.winfo_exists():
                return
            vh = self.canvas.winfo_height() if view_h is None else view_h
            need = self._bl_content_h > max(10, vh + 2)
            if need and not self._sb_packed:
                self._sb.pack(side="right", fill="y")
                self._sb_packed = True
            elif not need and self._sb_packed:
                self._sb.pack_forget()
                self._sb_packed = False

        def _sync_bl_sb(_e=None):
            if not self.canvas.winfo_exists():
                return
            bbox = self.canvas.bbox("all")
            if bbox:
                self.canvas.configure(scrollregion=bbox)
                self._bl_content_h = bbox[3] - bbox[1]
                _toggle_bl_sb()

        self._bl_resize_job = None

        def _flush_bl_w():
            self._bl_resize_job = None
            if self.canvas.winfo_exists() and self._bl_last_w > 0:
                self.canvas.itemconfigure(self._inner_win, width=self._bl_last_w)

        def _on_bl_cfg(e):
            if e.width != self._bl_last_w:
                first = self._bl_last_w == 0
                self._bl_last_w = e.width
                if first or not self.canvas.winfo_viewable():
                    self.canvas.itemconfigure(self._inner_win, width=e.width)
                else:
                    if self._bl_resize_job is not None:
                        try:
                            self.canvas.after_cancel(self._bl_resize_job)
                        except tk.TclError:
                            pass
                    self._bl_resize_job = self.canvas.after(70, _flush_bl_w)
            if e.height != self._bl_last_h:
                self._bl_last_h = e.height
                if self._bl_content_h > 0:
                    _toggle_bl_sb(e.height)
                else:
                    _sync_bl_sb()

        def _sync_bl_w(_e=None):
            if self.canvas.winfo_exists() and self.inner.winfo_exists():
                w = self.canvas.winfo_width()
                if w > 1 and (w != self._bl_last_w or self.inner.winfo_width() != w):
                    self._bl_last_w = w
                    self.canvas.itemconfigure(self._inner_win, width=w)

        self.inner.bind("<Configure>", _sync_bl_sb)
        self.inner.bind("<Map>", _sync_bl_w, add="+")
        self.canvas.bind("<Configure>", _on_bl_cfg)
        self.canvas.bind("<Map>", _sync_bl_w, add="+")
        self.canvas.configure(yscrollcommand=self._sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.bind("<MouseWheel>", lambda e: self._scroller.wheel(e, enabled=self._sb_packed))

        self._render_battles()
        self.update_idletasks()
        bw, bh = 780, 600
        px = parent.winfo_rootx() + max(0, (parent.winfo_width() - bw) // 2)
        py = parent.winfo_rooty() + max(0, (parent.winfo_height() - bh) // 2)
        self.geometry(f"{bw}x{bh}+{px}+{py}")
        self.minsize(660, 460)
        apply_dark_titlebar(self, theme)
        self.deiconify()
        self.lift()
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
                f"Showing {len(battles)} of last {self.session_log.battle_limit} battles · "
                f"{len(self.session_log.events)} session events recorded for logging"
            )
        )
        if not battles:
            tk.Label(
                self.inner,
                text=f"No battles logged yet.\nScan a Battlefield with {self._scan_hotkey} to record predicted vs actual results here.",
                bg=t.bg, fg=t.muted, font=("Segoe UI", 10), justify="center", pady=48,
            ).pack(fill="x")
            return

        for idx, b in enumerate(battles, start=1):
            card = RoundedFrame(
                self.inner, bg=t.panel, border=t.line, outer_bg=t.bg,
                radius=10, padx=14, pady=12,
            )
            card.pack(fill="x", pady=(0, 10))

            pred = b.get("predicted") or {}
            actual = b.get("actual") or {}
            ts = b.get("timestamp", "")
            mission = str(b.get("mission_name") or "").strip()
            p_pwr = int(b.get("player_power", 0))
            e_pwr = int(b.get("enemy_power", 0))
            gate = b.get("gate_slot")

            head = tk.Frame(card, bg=t.panel)
            head.pack(fill="x")
            tk.Label(head, text=f"#{idx}", bg=t.panel, fg=t.accent_hi, font=("Segoe UI", 9, "bold")).pack(side="left")
            if mission:
                tk.Label(head, text=f"  {mission}", bg=t.panel, fg=t.text, font=("Segoe UI", 9, "bold")).pack(side="left")
            if ts:
                tk.Label(head, text=f"  ·  {ts}", bg=t.panel, fg=t.muted, font=("Segoe UI", 8)).pack(side="left")
            if b.get("siege"):
                s_txt = f"Siege · {gate}" if gate else "Siege"
                make_rounded_pill_label(
                    head, s_txt,
                    bg=mix_hex(t.panel, t.gold, 0.20), fg=t.gold, border=mix_hex(t.panel, t.gold, 0.55),
                    outer_bg=t.panel, font_size=7, bold=True, padx=7, pady=1, capsule=True,
                ).pack(side="left", padx=(8, 0))

            act_status = str(actual.get("status") or "not_tracked")
            act_loss = actual.get("player_loss_pct")
            if act_status == "victory":
                badge_txt = f"VICTORY · {act_loss:.1f}% lost" if act_loss is not None else "VICTORY"
                badge_fg = t.green if (act_loss is None or act_loss < 40.0) else t.gold
            elif act_status == "defeat":
                badge_txt = f"DEFEAT · {act_loss:.1f}% lost" if act_loss is not None else "DEFEAT"
                badge_fg = t.red
            elif act_status in ("fighting", "ended"):
                badge_txt = f"{act_status.upper()} · {act_loss:.1f}% lost" if act_loss is not None else act_status.upper()
                badge_fg = t.gold
            else:
                badge_txt = "NOT TRACKED"
                badge_fg = t.muted
            make_rounded_pill_label(
                head, badge_txt,
                bg=mix_hex(t.panel, badge_fg, 0.20), fg=badge_fg, border=mix_hex(t.panel, badge_fg, 0.55),
                outer_bg=t.panel, font_size=7, bold=True, padx=9, pady=2, capsule=True,
            ).pack(side="right")

            win_pct = float(pred.get("win_pct", 0.0))
            win_str = fmt_win_pct(win_pct, is_fraction=False)
            l10 = int(pred.get("losses_p10", 0))
            l50 = int(pred.get("losses_p50", 0))
            l90 = int(pred.get("losses_p90", 0))
            focus = str(pred.get("focus_target") or "")
            sims = int(b.get("mc_simulations", 0))
            win_col = t.green if win_pct >= 95.0 else (t.gold if win_pct >= 70.0 else t.red)

            # 3-column rounded KPI sub-card (matching vb_dialogs_after.png!)
            kpi = RoundedFrame(
                card, bg=t.panel_2, border=t.line, outer_bg=t.panel,
                radius=8, padx=12, pady=8,
            )
            kpi.pack(fill="x", pady=(8, 8))
            for c_idx in range(3):
                kpi.columnconfigure(c_idx, weight=1)

            c0 = tk.Frame(kpi, bg=t.panel_2)
            c0.grid(row=0, column=0, sticky="w")
            tk.Label(c0, text="POWER BALANCE", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 7, "bold"), padx=0, bd=0).pack(anchor="w")
            p_row = tk.Frame(c0, bg=t.panel_2)
            p_row.pack(anchor="w", pady=(2, 0))
            tk.Label(p_row, text=f"{p_pwr:,}", bg=t.panel_2, fg=t.text, font=("Segoe UI", 9, "bold"), padx=0, bd=0).pack(side="left", anchor="s")
            tk.Label(p_row, text=" vs ", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), padx=0, bd=0).pack(side="left", anchor="s")
            tk.Label(p_row, text=f"{e_pwr:,}", bg=t.panel_2, fg=t.red, font=("Segoe UI", 9, "bold"), padx=0, bd=0).pack(side="left", anchor="s")
            lost_p50 = pred.get("lost_power_p50")
            if p_pwr > 0 and lost_p50 is not None:
                surv_pwr = max(0, p_pwr - int(lost_p50))
                tk.Label(p_row, text=f" → {surv_pwr:,} left", bg=t.panel_2, fg=t.green, font=("Segoe UI", 8, "bold"), padx=0, bd=0).pack(side="left", anchor="s")

            c1 = tk.Frame(kpi, bg=t.panel_2)
            c1.grid(row=0, column=1, sticky="w", padx=(12, 0))
            tk.Label(c1, text=f"PREDICTED ({_format_sims_short(sims).upper()} SIMS)" if sims else "PREDICTED", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 7, "bold"), padx=0, bd=0).pack(anchor="w")
            pr_row = tk.Frame(c1, bg=t.panel_2)
            pr_row.pack(anchor="w", pady=(2, 0))
            tk.Label(pr_row, text=f"{win_str} win", bg=t.panel_2, fg=win_col, font=("Segoe UI", 9, "bold"), padx=0, bd=0).pack(side="left", anchor="s")
            tk.Label(pr_row, text=f" · Est. {l10:,}-{l90:,} (med {l50:,})", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), padx=0, bd=0).pack(side="left", anchor="s")

            c2 = tk.Frame(kpi, bg=t.panel_2)
            c2.grid(row=0, column=2, sticky="w", padx=(12, 0))
            tk.Label(c2, text="FOCUS TARGET", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 7, "bold"), padx=0, bd=0).pack(anchor="w")
            f_row = tk.Frame(c2, bg=t.panel_2)
            f_row.pack(anchor="w", pady=(2, 0))
            if focus:
                tk.Label(f_row, image=self._crosshair_photo, bg=t.panel_2, bd=0).pack(side="left", padx=(0, 4))
                tk.Label(f_row, text=focus, bg=t.panel_2, fg="#ff859a", font=("Segoe UI", 8, "bold"), padx=0, bd=0).pack(side="left")
            else:
                tk.Label(f_row, text="None", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), padx=0, bd=0).pack(side="left")

            # Calm rounded unit pills: subtle neutral borders, color focused into slot prefix tags (gold vs coral)
            for tag_lbl, grid_items, is_enemy in (
                ("YOURS", b.get("player_grid") or (), False),
                ("ENEMY", b.get("enemy_grid") or (), True),
            ):
                s_row = tk.Frame(card, bg=t.panel)
                s_row.pack(fill="x", pady=(3, 2))
                tk.Label(
                    s_row, text=tag_lbl, bg=t.panel,
                    fg=("#ff859a" if is_enemy else t.gold),
                    font=("Segoe UI", 7, "bold"), width=7, anchor="w",
                ).pack(side="left", anchor="n", pady=4)
                pills_box = tk.Frame(s_row, bg=t.panel)
                pills_box.pack(side="left", fill="x", expand=True)
                line_f = tk.Frame(pills_box, bg=t.panel)
                line_f.pack(fill="x", pady=(0, 4))
                cur_w = 0
                if not grid_items:
                    tk.Label(line_f, text="None", bg=t.panel, fg=t.muted, font=("Segoe UI", 8)).pack(side="left")
                pill_bg = mix_hex(t.panel_2, t.red, 0.06) if is_enemy else t.panel_2
                pill_rim = t.line
                slot_fg = "#ff859a" if is_enemy else t.gold
                for s in grid_items:
                    slot_p = str(s["slot"])
                    body_p = f"{_short_troop_label(str(s['troop']), 16)} ×{s['count']}"
                    ew = (len(slot_p) + len(body_p) + 1) * 6 + 22
                    if cur_w > 0 and cur_w + ew > 610:
                        line_f = tk.Frame(pills_box, bg=t.panel)
                        line_f.pack(fill="x", pady=(0, 4))
                        cur_w = 0
                    make_rounded_pill_label(
                        line_f, body_p,
                        bg=pill_bg, fg=t.text,
                        border=pill_rim, outer_bg=t.panel,
                        font_size=7, bold=True, padx=7, pady=2, radius=5,
                        prefix_text=slot_p, prefix_fg=slot_fg,
                    ).pack(side="left", padx=(0, 5))
                    cur_w += ew + 5

            tl = actual.get("timeline") or []
            if len(tl) >= 2:
                first_t, last_t = tl[0], tl[-1]
                tk.Label(
                    card,
                    text=f"Live tracker ({actual.get('metric', 'power')}): You {first_t[1]:,} -> {last_t[1]:,} · Enemy {first_t[2]:,} -> {last_t[2]:,} ({len(tl)} samples)",
                    bg=t.panel, fg=t.text, font=("Segoe UI", 8), anchor="w",
                ).pack(fill="x", pady=(4, 0))

            warns = b.get("warnings") or []
            if warns:
                tk.Label(
                    card, text="Warnings: " + " · ".join(str(w) for w in warns),
                    bg=t.panel, fg=t.gold, font=("Segoe UI", 8), wraplength=690, justify="left", anchor="w",
                ).pack(fill="x", pady=(4, 0))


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
        self.withdraw()
        self.catalog = catalog
        self.theme = theme
        self.on_confirm = on_confirm
        self.selected_troop: Troop | None = initial.troop if initial else None
        self._photos: dict[str, ImageTk.PhotoImage] = {}

        self.title(title)
        self.configure(bg=theme.bg)
        self.transient(parent)
        apply_ttk_theme(self, theme)

        # Clean search bar with magnifying glass + placeholder & crimson-active faction pills (matching vb_dialogs_after.png)
        top = tk.Frame(self, bg=theme.panel, padx=14, pady=12)
        top.pack(fill="x")

        search_box = RoundedFrame(
            top, bg=theme.panel_2, border=theme.line, outer_bg=theme.panel,
            radius=8, padx=10, pady=5,
        )
        search_box.pack(fill="x", pady=(0, 8))
        self._search_ico = ImageTk.PhotoImage(render_vector_icon("search", 14, theme.muted), master=self)
        tk.Label(search_box, image=self._search_ico, bg=theme.panel_2, bd=0).pack(side="left", padx=(0, 8))
        self.search_var = tk.StringVar()
        self._placeholder = "Search troops, traits, or counters..."
        self._showing_ph = True
        entry = tk.Entry(
            search_box, textvariable=self.search_var, bg=theme.panel_2, fg=theme.muted,
            insertbackground=theme.accent_hi, relief="flat", bd=0, highlightthickness=0, font=("Segoe UI", 10),
        )
        entry.insert(0, self._placeholder)

        def _on_focus_in(_e):
            if self._showing_ph:
                self._showing_ph = False
                entry.delete(0, "end")
                entry.configure(fg=theme.text)

        def _on_focus_out(_e):
            if not entry.get().strip():
                self._showing_ph = True
                entry.configure(fg=theme.muted)
                entry.insert(0, self._placeholder)

        entry.bind("<FocusIn>", _on_focus_in)
        entry.bind("<FocusOut>", _on_focus_out)
        entry.pack(side="left", fill="x", expand=True)

        self.faction_var = tk.StringVar(value="All")
        factions = (("All", "All"), ("Ezomyte", "Ezomyte"), ("Karui", "Karui"), ("Maraketh", "Maraketh"), ("Sanguar", "Sanguar"), ("None", "None"))
        SegmentedControl(
            top, self.faction_var, factions, theme,
            command=self._refresh_list, compact=True, primary_active=True,
            bg=theme.panel_2, outer_bg=theme.panel,
        ).pack(fill="x")
        tk.Frame(self, bg=theme.line, height=1).pack(fill="x")

        # Sticky bottom confirmation bar with rounded [- | count | +] stepper & bold gold total power!
        bar = tk.Frame(self, bg=theme.panel, padx=14, pady=10, highlightthickness=1, highlightbackground=theme.line)
        bar.pack(side="bottom", fill="x")
        tk.Label(bar, text="Count", bg=theme.panel, fg=theme.muted, font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 8))
        self.count_var = tk.StringVar(value=str(initial.count if initial else 20))
        stepper = RoundedFrame(bar, bg=theme.panel_2, border=theme.panel_border, outer_bg=theme.panel, radius=7, padx=4, pady=2)
        stepper.pack(side="left", padx=(0, 12))

        def _step_count(delta: int):
            try:
                cur = int(self.count_var.get().strip())
            except ValueError:
                cur = 1
            self.count_var.set(str(max(1, min(9999, cur + delta))))
            self._update_total_pwr()

        RoundedButton(stepper, "−", lambda: _step_count(-1), theme, ghost=True, compact=True, fg_color=theme.text, padx=6, pady=1, font_size=9, outer_bg=theme.panel_2).pack(side="left")
        tk.Frame(stepper, bg=theme.line, width=1, height=18).pack(side="left", padx=2)
        cnt_ent = tk.Entry(
            stepper, textvariable=self.count_var, width=5, justify="center",
            bg=theme.panel_2, fg=theme.text, insertbackground=theme.accent_hi,
            relief="flat", bd=0, highlightthickness=0, font=("Segoe UI", 9, "bold"),
        )
        cnt_ent.pack(side="left", padx=2)
        tk.Frame(stepper, bg=theme.line, width=1, height=18).pack(side="left", padx=2)
        RoundedButton(stepper, "+", lambda: _step_count(1), theme, ghost=True, compact=True, fg_color=theme.text, padx=6, pady=1, font_size=9, outer_bg=theme.panel_2).pack(side="left")

        self.sel_label = tk.Label(
            bar, text=(initial.troop.name if initial else "Select a troop"),
            bg=theme.panel, fg=theme.text, font=("Segoe UI", 9, "bold"), anchor="w", padx=0, bd=0,
        )
        self.sel_label.pack(side="left")
        self.total_pwr_lbl = tk.Label(
            bar, text="", bg=theme.panel, fg=theme.gold, font=("Segoe UI", 9, "bold"), anchor="w", padx=0, bd=0,
        )
        self.total_pwr_lbl.pack(side="left")
        self.count_var.trace_add("write", lambda *_: self._update_total_pwr())
        self._update_total_pwr()

        RoundedButton(bar, "Apply", self._apply, theme, primary=True, compact=True, padx=16, pady=5, outer_bg=theme.panel).pack(side="right")
        RoundedButton(bar, "Clear slot", self._clear_slot, theme, compact=True, fg_color=theme.muted, padx=10, pady=5, outer_bg=theme.panel).pack(side="right", padx=(0, 8))

        # Scrollable troop list with auto-hiding scrollbar
        list_wrap = tk.Frame(self, bg=theme.bg)
        list_wrap.pack(fill="both", expand=True, padx=12, pady=8)
        self.canvas = tk.Canvas(list_wrap, bg=theme.bg, bd=0, highlightthickness=0)
        self._sb = ttk.Scrollbar(list_wrap, orient="vertical", style="VaalBattles.Vertical.TScrollbar", command=self.canvas.yview)
        self._scroller = TearFreeCanvasScroller(self.canvas, self._sb, wheel_units=2)
        self._sb_packed = False
        self._tp_content_h = 0
        self._tp_last_w = 0
        self._tp_last_h = 0
        self.inner = tk.Frame(self.canvas, bg=theme.bg)
        self._win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")

        def _toggle_tp_sb(view_h: int | None = None):
            if not self.canvas.winfo_exists():
                return
            vh = self.canvas.winfo_height() if view_h is None else view_h
            need = self._tp_content_h > max(10, vh + 2)
            if need and not self._sb_packed:
                self._sb.pack(side="right", fill="y")
                self._sb_packed = True
            elif not need and self._sb_packed:
                self._sb.pack_forget()
                self._sb_packed = False

        def _sync_tp_sb(_e=None):
            if not self.canvas.winfo_exists():
                return
            bbox = self.canvas.bbox("all")
            if bbox:
                self.canvas.configure(scrollregion=bbox)
                self._tp_content_h = bbox[3] - bbox[1]
                _toggle_tp_sb()

        self._tp_resize_job = None

        def _flush_tp_w():
            self._tp_resize_job = None
            if self.canvas.winfo_exists() and self._tp_last_w > 0:
                self.canvas.itemconfigure(self._win_id, width=self._tp_last_w)

        def _on_tp_cfg(e):
            if e.width != self._tp_last_w:
                first = self._tp_last_w == 0
                self._tp_last_w = e.width
                if first or not self.canvas.winfo_viewable():
                    self.canvas.itemconfigure(self._win_id, width=e.width)
                else:
                    if self._tp_resize_job is not None:
                        try:
                            self.canvas.after_cancel(self._tp_resize_job)
                        except tk.TclError:
                            pass
                    self._tp_resize_job = self.canvas.after(70, _flush_tp_w)
            if e.height != self._tp_last_h:
                self._tp_last_h = e.height
                if self._tp_content_h > 0:
                    _toggle_tp_sb(e.height)
                else:
                    _sync_tp_sb()

        def _sync_tp_w(_e=None):
            if self.canvas.winfo_exists() and self.inner.winfo_exists():
                w = self.canvas.winfo_width()
                if w > 1 and (w != self._tp_last_w or self.inner.winfo_width() != w):
                    self._tp_last_w = w
                    self.canvas.itemconfigure(self._win_id, width=w)

        self.inner.bind("<Configure>", _sync_tp_sb)
        self.inner.bind("<Map>", _sync_tp_w, add="+")
        self.canvas.bind("<Configure>", _on_tp_cfg)
        self.canvas.bind("<Map>", _sync_tp_w, add="+")
        self.canvas.configure(yscrollcommand=self._sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)

        self.bind("<MouseWheel>", self._on_wheel)

        self.search_var.trace_add("write", lambda *_a: self._refresh_list() if not getattr(self, "_showing_ph", False) else None)
        self.bind("<Return>", lambda _e: self._apply())
        self.bind("<Escape>", lambda _e: self.destroy())
        self._refresh_list()
        self.update_idletasks()
        pw, ph = 620, 610
        px = parent.winfo_rootx() + max(0, (parent.winfo_width() - pw) // 2)
        py = parent.winfo_rooty() + max(0, (parent.winfo_height() - ph) // 2)
        self.geometry(f"{pw}x{ph}+{px}+{py}")
        apply_dark_titlebar(self, theme)
        self.deiconify()
        self.lift()
        self.grab_set()

    def _update_total_pwr(self):
        if not hasattr(self, "total_pwr_lbl") or not self.total_pwr_lbl.winfo_exists():
            return
        if self.selected_troop is None:
            self.total_pwr_lbl.configure(text="")
            return
        try:
            cnt = max(1, int(self.count_var.get().strip()))
        except ValueError:
            cnt = 1
        self.total_pwr_lbl.configure(text=f" · {self.selected_troop.power * cnt:,} Pwr")

    def _on_wheel(self, event):
        self._scroller.wheel(event, enabled=self._sb_packed)

    def _photo_for(self, troop: Troop) -> ImageTk.PhotoImage:
        ph = self._photos.get(troop.portrait_medium)
        if ph is None:
            raw = load_portrait_pil(troop.portrait_medium, medium=True)
            side = min(raw.size)
            x0, y0 = (raw.width - side) // 2, (raw.height - side) // 2
            im = raw.crop((x0, y0, x0 + side, y0 + side)).resize((40, 40), Image.Resampling.LANCZOS).convert("RGBA")
            rad = ui_radius(7)
            if rad > 0:
                mask = Image.new("L", (40, 40), 0)
                ImageDraw.Draw(mask).rounded_rectangle((0, 0, 39, 39), radius=rad, fill=255)
                out = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
                out.paste(im, (0, 0), mask)
            else:
                out = im
            ph = ImageTk.PhotoImage(out, master=self)
            self._photos[troop.portrait_medium] = ph
        return ph

    def _refresh_list(self):
        for w in self.inner.winfo_children():
            w.destroy()
        q = "" if getattr(self, "_showing_ph", False) else self.search_var.get().strip().lower()
        fac = self.faction_var.get()
        t = self.theme
        selected_card_ref = None
        for tr in self.catalog.troops:
            if fac != "All" and tr.faction != fac:
                continue
            traits_txt = " ".join(tr.short_traits())
            hay = f"{tr.name} {tr.faction} {' '.join(tr.tags)} {traits_txt}".lower()
            if q and q not in hay:
                continue
            selected = self.selected_troop is not None and self.selected_troop.id == tr.id
            row_bg = mix_hex(t.panel, t.primary, 0.22) if selected else t.panel
            row_rim = mix_hex(t.line, t.primary_border, 0.55) if selected else t.line
            card = RoundedFrame(
                self.inner, bg=row_bg, border=row_rim, outer_bg=t.bg,
                radius=9, border_w=1, padx=10, pady=7, cursor="hand2",
            )
            card.pack(fill="x", pady=3)
            if selected:
                selected_card_ref = card
                tk.Frame(card, bg=t.primary_hover, width=4).pack(side="left", fill="y", padx=(0, 8))

            img_lbl = tk.Label(card, image=self._photo_for(tr), bg=row_bg, cursor="hand2")
            img_lbl.pack(side="left", padx=(0, 10))

            # Unified rounded 3-column stat pill (gold PWR, crisp white HP / DMG with commas)
            stat_pill = RoundedFrame(
                card, bg=t.panel_2, border=t.line, outer_bg=row_bg,
                radius=7, padx=8, pady=3, cursor="hand2",
            )
            stat_pill.pack(side="right", padx=(10, 0))
            stat_widgets = [stat_pill]
            for s_idx, (st_lbl, st_val, st_fg) in enumerate((
                ("PWR", f"{tr.power:,}", t.gold),
                ("HP", f"{tr.life:,}", t.text),
                ("DMG", f"{tr.damage:,}", t.text),
            )):
                if s_idx > 0:
                    div = tk.Frame(stat_pill, bg=t.line, width=1, height=22)
                    div.pack(side="left", padx=6)
                    stat_widgets.append(div)
                scol = tk.Frame(stat_pill, bg=t.panel_2, cursor="hand2")
                scol.pack(side="left")
                sl1 = tk.Label(scol, text=st_lbl, bg=t.panel_2, fg=t.muted, font=("Segoe UI", 6, "bold"), width=5, cursor="hand2")
                sl1.pack()
                sl2 = tk.Label(scol, text=st_val, bg=t.panel_2, fg=st_fg, font=("Segoe UI", 8, "bold"), width=6, cursor="hand2")
                sl2.pack()
                stat_widgets.extend((scol, sl1, sl2))

            info = tk.Frame(card, bg=row_bg, cursor="hand2")
            info.pack(side="left", fill="x", expand=True)
            title_row = tk.Frame(info, bg=row_bg, cursor="hand2")
            title_row.pack(fill="x")
            l1 = tk.Label(title_row, text=tr.name, bg=row_bg, fg=t.text, font=("Segoe UI", 9, "bold"), anchor="w", cursor="hand2")
            l1.pack(side="left")
            role_pill = make_rounded_pill_label(
                title_row, tr.role_label,
                bg=t.panel_3, fg=t.text, border=t.panel_border, outer_bg=row_bg,
                font_size=7, bold=True, padx=7, pady=1, radius=5,
            )
            role_pill.pack(side="left", padx=(6, 0))
            sub = " · ".join(tr.short_traits()) or (f"Faction: {tr.faction}" if tr.faction != "None" else "Standard unit")
            if tr.resistances:
                sub = f"{sub} · {', '.join(tr.resistances)}"
            l2 = tk.Label(info, text=sub, bg=row_bg, fg=t.muted, font=("Segoe UI", 8), anchor="w", cursor="hand2")
            l2.pack(fill="x", pady=(2, 0))

            def _pick(_e=None, troop=tr):
                self.selected_troop = troop
                self.sel_label.configure(text=troop.name)
                self._update_total_pwr()
                self._refresh_list()

            def _dbl(_e=None, troop=tr):
                self.selected_troop = troop
                self._apply()

            for wdg in (card, img_lbl, info, title_row, l1, role_pill, l2, *stat_widgets):
                wdg.bind("<Button-1>", _pick)
                wdg.bind("<Double-Button-1>", _dbl)

        if selected_card_ref is not None:
            def _scroll_selected_into_view(c_ref=selected_card_ref):
                if not self.canvas.winfo_exists() or not c_ref.winfo_exists():
                    return
                self.canvas.update_idletasks()
                bbox = self.canvas.bbox("all")
                if not bbox:
                    return
                total_h = max(1, bbox[3] - bbox[1])
                view_h = max(1, self.canvas.winfo_height())
                if total_h <= view_h:
                    return
                y_pos = c_ref.winfo_y() - max(0, (view_h - c_ref.winfo_height()) // 3)
                frac = max(0.0, min(1.0, y_pos / float(total_h)))
                self.canvas.yview_moveto(frac)
            self.after_idle(_scroll_selected_into_view)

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
            init = getattr(self, "initial", None)
            tier = init.tier if (init is not None and init.troop.id == self.selected_troop.id) else 0
            self.on_confirm(Squad(troop=self.selected_troop, count=cnt, tier=tier))
        self.destroy()


class VaalBattlesApp:
    """Complete VaalBattles desktop application & live PoE2 overlay coordinator."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.catalog = load_catalog()
        self.scanner = BattlefieldScanner(self.catalog)
        self.settings = _load_settings()
        set_ui_corners(self.settings.get("ui_corners", "rounded"))
        self.theme: AppTheme = get_theme(self.settings.get("theme"))
        self.overlay = BattlefieldOverlay(
            self.root,
            self.theme,
            positions=self.settings.get("overlay_positions"),
            on_positions_changed=self._on_overlay_positions_changed,
        )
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
        self._last_live_sim_ts = 0.0
        self._last_live_sim_ratios: tuple[float, float] | None = None
        self._live_miss_polls = 0
        self._live_start_streak = 0
        self._live_p_drop_streak = 0
        self._live_e_drop_streak = 0
        self._live_saw_prep = False
        self._last_atlas_enemy_slots: dict[int, object] = {}
        self._last_atlas_enemy_power: int | None = None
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
        self._circle_photo_cache: dict[tuple, ImageTk.PhotoImage] = {}
        self._card_photo_cache: dict[tuple, ImageTk.PhotoImage] = {}
        self._hover_slot: tuple[str, int] | None = None
        self._hover_ring_id: int | None = None
        self._header_photo: ImageTk.PhotoImage | None = None
        self._logo_photo: ImageTk.PhotoImage | None = None
        self._wordmark_photo: ImageTk.PhotoImage | None = None
        self._logo_item_id: int | None = None
        self._eye_controller: EyeAnimationController | None = None
        self._logo_master: Image.Image | None = None
        self._tray: SystemTrayIcon | None = None
        self._overlay_manual_pin = False
        self._settings_window: tk.Toplevel | None = None
        self._capturing_keybind: str | None = None
        self._keybind_buttons: dict[str, tk.Button] = {}

        # Tk variables
        self.current_mission_name: str = ""
        self.theme_var = tk.StringVar(value=self.theme.name)
        self.ui_corners_var = tk.StringVar(value=get_ui_corners())
        self.view_mode_var = tk.StringVar(value="optimal")
        self.objective_var = tk.StringVar(value=self.settings.get("objective", OBJECTIVE_PRESERVE))
        self.allow_bench_var = tk.BooleanVar(value=bool(self.settings.get("allow_bench", True)))
        self.auto_siege_var = tk.BooleanVar(value=bool(self.settings.get("auto_siege", True)))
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
        self.minimize_mode_var = tk.StringVar(value="tray" if self.minimize_to_tray_var.get() else "taskbar")
        self.auto_save_logs_var = tk.BooleanVar(value=bool(self.settings.get("auto_save_logs", False)))
        self.auto_save_log_dir_var = tk.StringVar(value=str(self.settings.get("auto_save_log_dir", "") or ""))
        self.hotkeys = sanitize_hotkeys(self.settings.get("hotkeys"))
        hk_scan = self.hotkeys["scan"]
        res_n = sum(1 for s in self.saved_pool if s.source == "reserve")
        init_hint = (
            f"Ready ({res_n} Reserves saved). Press {hk_scan} on Reserves, a Map/Mission, or a Battlefield."
            if res_n > 0
            else f"Ready. Press {hk_scan} on your Reserves screen to save troops, then {hk_scan} on a Map or Battlefield."
        )
        self.status_var = tk.StringVar(value=init_hint)

        # Configure main window
        self.root.title(f"VaalBattles v{APP_VERSION} - Conquerors of Wraeclast Battle Solver")
        self.root.geometry("1280x840")
        self.root.minsize(1040, 700)
        self.root.configure(bg=self.theme.bg)
        apply_ttk_theme(self.root, self.theme)
        apply_dark_titlebar(self.root, self.theme)
        self._set_window_icon()

        # Hotkeys (validated against PoE2's default controls)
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
                get_state=lambda: {
                    "overlay_visible": self.overlay.visible,
                    "scan_hotkey": self.hotkeys["scan"],
                    "overlay_hotkey": self.hotkeys["toggle_overlay"],
                },
            )
            self._tray.start()
            self._update_tray_tooltip()

        # Warm up EasyOCR in background so first F7 live scan is fast!
        self.scanner.warmup_ocr_async()

        # Periodic loop for global hotkeys + foreground overlay auto-visibility
        self.root.protocol("WM_DELETE_WINDOW", self._request_close)
        self._tick_job = self.root.after(80, self._tick)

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
            if getattr(self, "last_live_update", None) is not None and hasattr(self, "_render_outcome_banner"):
                self._render_outcome_banner()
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
        artwork = None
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
        if self._tray is not None and self._tray.active:
            self._tray.set_icon(f"{ARTWORK_REL}/{self.theme.logo_file}")
        apply_window_taskbar_identity(
            self.root,
            app_id=APP_USER_MODEL_ID,
            display_name="VaalBattles",
            relaunch_command=default_relaunch_command(
                APP_DIR, os.path.join("vb_source", "vb_battles.py"), "import vb_battles; vb_battles.main()",
            ),
            icon_image=artwork,
            app_folder="VaalBattles",
            theme_name=self.theme.name,
            fallback_ico=os.path.join(os.path.dirname(APP_DIR), "vaalbattles.ico"),
        )

    def _build_ui(self):
        self._cancel_keybind_capture()
        self._settings_window = None
        old_scroller = getattr(self, "_army_scroller", None)
        if old_scroller is not None:
            old_scroller.cancel()
        if self._eye_controller is not None:
            self._eye_controller.stop()
            self._eye_controller = None
        for job_attr in ("_board_resize_job", "_army_resize_job"):
            job = getattr(self, job_attr, None)
            if job is not None:
                setattr(self, job_attr, None)
                try:
                    self.root.after_cancel(job)
                except tk.TclError:
                    pass
        keep_overlay = {
            getattr(self.overlay, "win", None),
            getattr(self.overlay, "_hud_win", None),
            getattr(self.overlay, "_edit_bar", None),
            *(getattr(c, "win", None) for c in getattr(self.overlay, "_edit_cards", {}).values()),
        }
        for child in self.root.winfo_children():
            if child not in keep_overlay:
                child.destroy()

        t = self.theme
        self.root.configure(bg=t.bg)
        self._logo_master = load_artwork(t.logo_file)
        self._logo_item_id = None

        # 1. Clean Unboxed Header
        header_h = 68
        self.header_canvas = tk.Canvas(self.root, height=header_h, bg=t.panel, bd=0, highlightthickness=0)
        self.header_canvas.pack(fill="x")

        self.header_bar = tk.Frame(self.root, bg=t.panel)
        self._header_state = {"w": 0, "art": None, "last_layout_w": 0, "recomp_job": None, "bg_item": None, "static_built": False}

        # Direct backdrop-composited rounded/square header controls (zero opaque corner cutouts on every theme!)
        self.scan_btn = RoundedButton(
            self.header_canvas, "Scan live game", self.scan_live_game, t,
            primary=True, icon="crosshair", kbd=self.hotkeys["scan"],
            radius=8, padx=12, pady=5, font_size=9, outer_bg=t.bg,
        )
        self.overlay_btn = RoundedButton(
            self.header_canvas, "Overlay", self.toggle_overlay, t,
            dot_color=t.green if self.overlay.visible else t.muted,
            kbd=self.hotkeys["toggle_overlay"],
            radius=8, padx=11, pady=5, font_size=9, outer_bg=t.bg,
        )
        self._hdr_log_btn = RoundedButton(
            self.header_canvas, "Battle log", self.show_battle_log, t,
            icon="log", icon_color=t.muted, radius=8, padx=11, pady=5, font_size=9, outer_bg=t.bg,
        )
        self._hdr_guide_btn = RoundedButton(
            self.header_canvas, "Guide", self.show_how_to_use, t,
            icon="book", icon_color=t.muted, radius=8, padx=11, pady=5, font_size=9, outer_bg=t.bg,
        )
        self._hdr_settings_btn = RoundedButton(
            self.header_canvas, "Settings", self.show_settings, t,
            icon="settings", icon_color=t.muted, radius=8, padx=11, pady=5, font_size=9, outer_bg=t.bg,
        )
        hdr_btn_order = (
            (self._hdr_settings_btn, 8),
            (self._hdr_guide_btn, 8),
            (self._hdr_log_btn, 18),
            (self.overlay_btn, 8),
            (self.scan_btn, 0),
        )
        hdr_win_items = [
            (self.header_canvas.create_window(0, header_h // 2, window=btn, anchor="e"), btn, gap_after)
            for btn, gap_after in hdr_btn_order
        ]
        hdr_div_line = self.header_canvas.create_line(0, 0, 0, 0, fill=t.panel_border, width=1)

        def _recomposite_header_buttons():
            self._header_state["recomp_job"] = None
            bg_img = self._header_state.get("art")
            if bg_img is None or not self.header_canvas.winfo_exists():
                return
            aw, ah = bg_img.size
            if aw <= 1 or ah <= 1:
                return
            for win_id, btn, _ in hdr_win_items:
                coords = self.header_canvas.coords(win_id)
                if len(coords) < 2:
                    continue
                rx = coords[0]
                bw = max(int(btn["width"]), btn.winfo_reqwidth())
                bh = max(int(btn["height"]), btn.winfo_reqheight())
                cx0 = max(0, min(aw - 1, int(rx - bw)))
                cy0 = max(0, min(ah - 1, (header_h - bh) // 2))
                cx1 = max(cx0 + 1, min(aw, cx0 + bw))
                cy1 = max(cy0 + 1, min(ah, cy0 + bh))
                btn.set_backdrop_crop(bg_img.crop((cx0, cy0, cx1, cy1)))

        def _schedule_header_recomp():
            prev = self._header_state.get("recomp_job")
            if prev is not None:
                try:
                    self.header_canvas.after_cancel(prev)
                except tk.TclError:
                    pass
            self._header_state["recomp_job"] = self.header_canvas.after(65, _recomposite_header_buttons)

        def _layout_header_buttons(w: int, *, immediate_recomposite: bool = True):
            cursor_x = max(18, w - 14)
            for win_id, btn, gap_after in hdr_win_items:
                bw = max(int(btn["width"]), btn.winfo_reqwidth())
                self.header_canvas.coords(win_id, cursor_x, header_h // 2)
                if btn is self._hdr_log_btn:
                    div_x = cursor_x - bw - 9
                    self.header_canvas.coords(hdr_div_line, div_x, header_h // 2 - 11, div_x, header_h // 2 + 11)
                    self.header_canvas.tag_raise(hdr_div_line)
                cursor_x -= bw + gap_after
            if immediate_recomposite or not self.header_canvas.winfo_viewable():
                _recomposite_header_buttons()
            else:
                _schedule_header_recomp()

        self._recomposite_header_buttons = _recomposite_header_buttons

        def _redraw_header(event=None):
            w = max(1, event.width if event else self.header_canvas.winfo_width())
            first_paint = self._header_state["w"] == 0
            # Pre-render header art wide enough for 1440p/4K once so resizing never re-runs PIL.
            if w > self._header_state["w"]:
                target_w = max(w, 2560)
                self._header_state["w"] = target_w
                bg_img = render_header_backdrop(t, target_w, header_h)
                self._header_state["art"] = bg_img
                self._header_photo = ImageTk.PhotoImage(bg_img, master=self.root)
                bg_id = self._header_state.get("bg_item")
                if bg_id is None:
                    bg_id = self.header_canvas.create_image(0, 0, image=self._header_photo, anchor="nw", tags=("hdr_art",))
                    self._header_state["bg_item"] = bg_id
                else:
                    self.header_canvas.itemconfigure(bg_id, image=self._header_photo)
                self.header_canvas.tag_lower(bg_id)
            if not self._header_state["static_built"]:
                self._header_state["static_built"] = True
                x_text = 18
                if self._logo_master is not None:
                    emblem = self._logo_master.resize((54, 54), Image.Resampling.LANCZOS)
                    self._logo_photo = ImageTk.PhotoImage(emblem, master=self.root)
                    self._logo_item_id = self.header_canvas.create_image(36, header_h // 2, image=self._logo_photo, tags=("hdr_art",))
                    x_text = 68
                wm = render_uniform_wordmark(t.wordmark_file, target_letter_h=24)
                if wm is not None:
                    self._wordmark_photo = ImageTk.PhotoImage(wm, master=self.root)
                    self.header_canvas.create_image(x_text, 24, anchor="w", image=self._wordmark_photo, tags=("hdr_art",))
                else:
                    self.header_canvas.create_text(
                        x_text, 24, anchor="w", text="VAALBATTLES",
                        fill=t.accent_hi, font=(t.title_font, 20, "bold"), tags=("hdr_art",),
                    )
                self.header_canvas.create_text(
                    x_text + 1, 51, anchor="w", text="Conquerors of Wraeclast Battle Solver",
                    fill=t.muted, font=("Segoe UI", 8), tags=("hdr_art",),
                )
            if w != self._header_state["last_layout_w"] or first_paint:
                self._header_state["last_layout_w"] = w
                _layout_header_buttons(w, immediate_recomposite=first_paint)

        self.header_canvas.bind("<Configure>", _redraw_header)
        if self._logo_master is not None:
            self._eye_controller = EyeAnimationController(
                self.header_canvas,
                self._render_eye_frame,
                allow_twitch_lock=True,
            )
            self._eye_controller.start()

        build_ornament_rail(self.root, t, height=4).pack(fill="x")

        # 2. Unified Rounded Command & Hero Verdict Deck (matching vaalbattles_after.png)
        ctrl_strip = RoundedFrame(
            self.root, bg=t.panel, border=t.panel_border, outer_bg=t.bg,
            radius=10, padx=14, pady=10,
        )
        ctrl_strip.pack(fill="x", padx=12, pady=(8, 8))

        ctrl_row1 = tk.Frame(ctrl_strip, bg=t.panel)
        ctrl_row1.pack(fill="x")

        left_ctrl = tk.Frame(ctrl_row1, bg=t.panel)
        left_ctrl.pack(side="left")

        tk.Label(left_ctrl, text="Goal", bg=t.panel, fg=t.muted, font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 6))
        self._goal_seg = SegmentedControl(
            left_ctrl,
            self.objective_var,
            ((OBJECTIVE_PRESERVE, "Minimize losses"), (OBJECTIVE_MAX_WIN, "Max win margin")),
            t,
            command=lambda: self._set_objective(self.objective_var.get()),
            compact=True,
            equal_width=False,
            primary_active=True,
            bg=t.panel_2,
            outer_bg=t.panel,
        )
        self._goal_seg.pack(side="left", padx=(0, 14))
        self.btn_preserve = self._goal_seg._buttons[OBJECTIVE_PRESERVE]
        self.btn_maxwin = self._goal_seg._buttons[OBJECTIVE_MAX_WIN]

        tk.Label(left_ctrl, text="Siege gate", bg=t.panel, fg=t.muted, font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 6))
        RoundedDropdown(
            left_ctrl, self.siege_slot_var, ("Auto", "B1", "B2", "B3", "B4"), t,
            command=lambda _v: self._on_siege_slot_change(), fg=t.gold, bg=t.panel_2, outer_bg=t.panel,
        ).pack(side="left", padx=(0, 14))

        tk.Label(left_ctrl, text="View", bg=t.panel, fg=t.muted, font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 6))
        self.view_mode_var.set(self.view_mode)
        self._view_seg = SegmentedControl(
            left_ctrl,
            self.view_mode_var,
            (("optimal", "Optimal"), ("current", "Current")),
            t,
            command=self._on_view_mode_seg,
            compact=True,
            equal_width=False,
            bg=t.panel_2,
            outer_bg=t.panel,
        )
        self._view_seg.pack(side="left")
        self.btn_view_toggle = self._view_seg._buttons["optimal"]

        # Right side of row 1: Custom smooth RoundedSlider + rounded tabular chip
        sim_box = tk.Frame(ctrl_row1, bg=t.panel)
        sim_box.pack(side="right")
        tk.Label(sim_box, text="Simulations", bg=t.panel, fg=t.muted, font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 8))
        self.sims_scale = RoundedSlider(
            sim_box, self.mc_slider_var, t,
            from_=0.0, to=100.0, length=126,
            command=self._on_sims_slide, on_release=self._on_sims_commit, bg=t.panel,
        )
        self.sims_scale.pack(side="left", padx=(0, 8))
        self.sims_lbl = make_rounded_pill_label(
            sim_box, f"{self.mc_simulations_var.get():,}",
            bg=t.panel_2, fg=t.accent_hi, border=t.line, outer_bg=t.panel,
            font_size=8, bold=True, padx=9, pady=3, radius=6,
        )
        self.sims_lbl.pack(side="left")

        # Center of row 1: compact hotkey hints (Catapult / Edit / Window) in the open gap
        keys_slot = tk.Frame(ctrl_row1, bg=t.panel)
        keys_slot.pack(side="left", fill="x", expand=True, padx=10)
        self._ctrl_keys_frame = tk.Frame(keys_slot, bg=t.panel)
        self._ctrl_keys_frame.pack(anchor="center")

        # Row 2: Scannable Hero Verdict KPI Strip (matching vaalbattles_after.png!)
        self.outcome_frame = RoundedFrame(
            ctrl_strip, bg=t.panel_2, border=t.line, outer_bg=t.panel,
            radius=8, padx=12, pady=8,
        )
        self.outcome_frame.pack(fill="x", pady=(8, 0))

        self.outcome_verdict_lbl = make_rounded_pill_label(
            self.outcome_frame, "READY",
            bg=t.panel_3, fg=t.accent_hi, border=t.panel_border, outer_bg=t.panel_2,
            font_size=9, bold=True, padx=10, pady=3, capsule=True, icon="check",
        )
        self.outcome_verdict_lbl.pack(side="left")
        self._verdict_ci_lbl = tk.Label(self.outcome_frame, text="", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), padx=0, bd=0)
        self._verdict_ci_lbl.pack(side="left", padx=(6, 12))
        tk.Frame(self.outcome_frame, bg=t.line, width=1, height=24).pack(side="left", padx=(0, 14))

        # Power balance column: "2,062 Pwr" (left) and "vs 1,205" (right) aligned flush over 136px ratio bar
        pwr_col = tk.Frame(self.outcome_frame, bg=t.panel_2)
        pwr_col.pack(side="left", padx=(0, 18))
        pwr_top = tk.Frame(pwr_col, bg=t.panel_2)
        pwr_top.pack(fill="x")
        self._pwr_ally_lbl = tk.Label(pwr_top, text="0 Pwr", bg=t.panel_2, fg=t.text, font=("Segoe UI", 8, "bold"), padx=0, bd=0)
        self._pwr_ally_lbl.pack(side="left")
        self._pwr_enemy_lbl = tk.Label(pwr_top, text="0", bg=t.panel_2, fg=t.red, font=("Segoe UI", 8, "bold"), padx=0, bd=0)
        self._pwr_enemy_lbl.pack(side="right")
        tk.Label(pwr_top, text="vs ", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), padx=0, bd=0).pack(side="right")
        self._power_bar_canvas = tk.Canvas(pwr_col, width=136, height=9, bg=t.panel_2, bd=0, highlightthickness=0)
        self._power_bar_canvas.pack(fill="x", pady=(3, 0))

        # Two-line micro-header KPI columns (EST. LOSSES | EXPECTED COST) with tight baseline-matched runs
        loss_col = tk.Frame(self.outcome_frame, bg=t.panel_2)
        loss_col.pack(side="left", padx=(0, 18))
        tk.Label(loss_col, text="EST. LOSSES", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 7, "bold"), padx=0, bd=0).pack(anchor="w")
        loss_val_row = tk.Frame(loss_col, bg=t.panel_2)
        loss_val_row.pack(anchor="w")
        self._kpi_losses_lbl = tk.Label(loss_val_row, text="--", bg=t.panel_2, fg=t.text, font=("Segoe UI", 9, "bold"), padx=0, bd=0)
        self._kpi_losses_lbl.pack(side="left", anchor="s")
        self._kpi_losses_sub_lbl = tk.Label(loss_val_row, text="", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), padx=0, bd=0)
        self._kpi_losses_sub_lbl.pack(side="left", anchor="s")

        cost_col = tk.Frame(self.outcome_frame, bg=t.panel_2)
        cost_col.pack(side="left", padx=(0, 12))
        tk.Label(cost_col, text="EXPECTED COST", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 7, "bold"), padx=0, bd=0).pack(anchor="w")
        cost_val_row = tk.Frame(cost_col, bg=t.panel_2)
        cost_val_row.pack(anchor="w")
        self._kpi_cost_lbl = tk.Label(cost_val_row, text="--", bg=t.panel_2, fg=t.text, font=("Segoe UI", 9, "bold"), padx=0, bd=0)
        self._kpi_cost_lbl.pack(side="left", anchor="s")
        self._kpi_cost_sub_lbl = tk.Label(cost_val_row, text="", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), padx=0, bd=0)
        self._kpi_cost_sub_lbl.pack(side="left", anchor="s")

        self.outcome_stats_lbl = tk.Label(self.outcome_frame, text="", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), anchor="w")

        self.outcome_saved_lbl = make_rounded_pill_label(
            self.outcome_frame, "",
            bg=mix_hex(t.panel_2, t.green, 0.20), fg=t.green, border=mix_hex(t.panel_2, t.green, 0.55),
            outer_bg=t.panel_2, font_size=8, bold=True, padx=10, pady=3, capsule=True, icon="trend_up",
        )

        # 3. Main Split: Visual Battlefield (Left) + Direct Priority Target & Army/Reserves (Right)
        main = tk.Frame(self.root, bg=t.bg)
        main.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        main.columnconfigure(0, weight=12)
        main.columnconfigure(1, weight=7)
        main.rowconfigure(0, weight=1)

        # Left rounded panel: Interactive Diagonal Battlefield Canvas
        board_wrap = RoundedFrame(
            main, bg=t.panel, border=t.panel_border, outer_bg=t.bg,
            radius=10, padx=10, pady=8,
        )
        board_wrap.grid(row=0, column=0, sticky="nsew", padx=(0, 10))

        board_hdr = tk.Frame(board_wrap, bg=t.panel)
        board_hdr.pack(fill="x", pady=(0, 6))
        tk.Label(board_hdr, text="●", bg=t.panel, fg=t.red, font=("Segoe UI", 8)).pack(side="left", padx=(0, 6))
        self._board_title_lbl = tk.Label(
            board_hdr, text="Battlefield deployment",
            bg=t.panel, fg=t.text, font=("Segoe UI", 11, "bold"),
        )
        self._board_title_lbl.pack(side="left")
        self._board_mission_lbl = tk.Label(
            board_hdr, text="",
            bg=t.panel, fg=t.muted, font=("Segoe UI", 10),
        )
        self._board_mission_lbl.pack(side="left")

        leg = tk.Frame(board_hdr, bg=t.panel)
        leg.pack(side="right")
        for l_col, l_txt in (("#ff9c47", "Allied buff"), ("#56e391", "2× counter"), ("#ff4d6a", "Focus target")):
            tk.Label(leg, text="●", bg=t.panel, fg=l_col, font=("Segoe UI", 7)).pack(side="left", padx=(10, 3))
            tk.Label(leg, text=l_txt, bg=t.panel, fg=t.muted, font=("Segoe UI", 8)).pack(side="left")
        tk.Frame(board_wrap, bg=t.line, height=1).pack(fill="x", pady=(0, 6))

        # Clipping host keeps board_canvas pinned at (0,0) during live window resize so
        # Tk's Canvas ConfigureNotify never triggers full battlefield redraws mid-drag.
        self._board_host = tk.Frame(board_wrap, bg=t.ink, bd=0, highlightthickness=0)
        self._board_host.pack(fill="both", expand=True)
        self.board_canvas = tk.Canvas(self._board_host, bg=t.ink, bd=0, highlightthickness=0)
        self.board_canvas.place(x=0, y=0, anchor="nw", width=200, height=200)
        self._board_last_size = (0, 0)
        self._board_applied_size = (0, 0)
        self._board_resize_job = None

        def _apply_board_viewport(bw: int, bh: int) -> None:
            if not self.board_canvas.winfo_exists():
                return
            w_i, h_i = max(2, int(bw)), max(2, int(bh))
            if self._board_applied_size != (w_i, h_i):
                self._board_applied_size = (w_i, h_i)
                self.board_canvas.place_configure(width=w_i, height=h_i)

        self._apply_board_viewport = _apply_board_viewport

        def _flush_board_resize():
            self._board_resize_job = None
            if not self._board_host.winfo_exists():
                return
            bw, bh = self._board_host.winfo_width(), self._board_host.winfo_height()
            if bw >= 2 and bh >= 2:
                _apply_board_viewport(bw, bh)
                self._draw_battlefield()

        def _on_board_host_cfg(event):
            sz = (event.width, event.height)
            if sz == self._board_last_size:
                return
            old_w, old_h = self._board_last_size
            self._board_last_size = sz
            if old_w <= 0 or old_h <= 0 or not self._board_host.winfo_viewable():
                _apply_board_viewport(*sz)
                self._draw_battlefield()
                return
            prev_job = self._board_resize_job
            if prev_job is not None:
                try:
                    self._board_host.after_cancel(prev_job)
                except tk.TclError:
                    pass
            self._board_resize_job = self._board_host.after(80, _flush_board_resize)

        self._board_host.bind("<Configure>", _on_board_host_cfg)
        self.board_canvas.bind("<Button-1>", self._on_board_click)
        self.board_canvas.bind("<Motion>", self._on_board_motion)
        self.board_canvas.bind("<Leave>", self._on_board_leave)

        # Right panel: Direct non-nested Focus First card (top) + Army & Reserves (bottom)
        side = tk.Frame(main, bg=t.bg)
        side.grid(row=0, column=1, sticky="nsew")
        side.rowconfigure(0, weight=0)
        side.rowconfigure(1, weight=1)
        side.columnconfigure(0, weight=1)

        self.guide_inner = tk.Frame(side, bg=t.bg)
        self.guide_inner.grid(row=0, column=0, sticky="ew", pady=(0, 8))

        roster_card = RoundedFrame(
            side, bg=t.panel, border=t.panel_border, outer_bg=t.bg,
            radius=10, padx=10, pady=8,
        )
        roster_card.grid(row=1, column=0, sticky="nsew")

        rhdr = tk.Frame(roster_card, bg=t.panel)
        rhdr.pack(fill="x", pady=(0, 6))
        tk.Label(rhdr, text="●", bg=t.panel, fg=t.red, font=("Segoe UI", 8)).pack(side="left", padx=(0, 6))
        tk.Label(
            rhdr, text="Your army & reserves",
            bg=t.panel, fg=t.text, font=("Segoe UI", 11, "bold"),
        ).pack(side="left")
        pwr_hdr = tk.Frame(rhdr, bg=t.panel)
        pwr_hdr.pack(side="right")
        self.roster_power_lbl = tk.Label(pwr_hdr, text="0 active", bg=t.panel, fg=t.gold, font=("Segoe UI", 8, "bold"), padx=0, bd=0)
        self.roster_power_lbl.pack(side="left")
        self.roster_total_lbl = tk.Label(pwr_hdr, text="", bg=t.panel, fg=t.muted, font=("Segoe UI", 8), padx=0, bd=0)
        self.roster_total_lbl.pack(side="left")
        tk.Frame(roster_card, bg=t.line, height=1).pack(fill="x", pady=(0, 6))

        r_btns = tk.Frame(roster_card, bg=t.panel)
        r_btns.pack(fill="x", pady=(0, 6))
        RoundedButton(r_btns, "Re-solve", self.run_solver, t, primary=True, compact=True, padx=11, pady=4, font_size=8, outer_bg=t.panel).pack(side="left", padx=(0, 6))
        self.btn_highlight_reserves = RoundedButton(
            r_btns, "Highlight reserves", self._preview_reserves_overlay, t,
            compact=True, padx=9, pady=4, font_size=8, outer_bg=t.panel,
        )
        self.btn_highlight_reserves.pack(side="left", padx=(0, 6))
        RoundedButton(
            r_btns, "Sample", lambda: self._load_sample_battle(solve_now=True), t,
            compact=True, padx=9, pady=4, font_size=8, outer_bg=t.panel,
            bg_color=t.panel_2, border_color=t.line, fg_color=t.text,
        ).pack(side="left", padx=(0, 4))
        RoundedButton(
            r_btns, "Clear", self._clear_all, t,
            compact=True, padx=10, pady=4, font_size=8, outer_bg=t.panel,
            bg_color=mix_hex(t.panel, t.red, 0.14), border_color=mix_hex(t.panel, t.red, 0.55), fg_color=t.red,
        ).pack(side="right")

        army_body = tk.Frame(roster_card, bg=t.panel)
        army_body.pack(fill="both", expand=True)
        self.army_canvas = tk.Canvas(army_body, bg=t.panel, bd=0, highlightthickness=0)
        asb = ttk.Scrollbar(army_body, orient="vertical", style="VaalBattles.Vertical.TScrollbar", command=self.army_canvas.yview)
        self._army_sb = asb
        self._army_scroller = TearFreeCanvasScroller(self.army_canvas, asb, wheel_units=2)
        self._army_sb_packed = False
        self._army_content_h = 0
        self._army_last_w = 0
        self._army_last_h = 0
        self.army_inner = tk.Frame(self.army_canvas, bg=t.panel)
        self._army_win = self.army_canvas.create_window((0, 0), window=self.army_inner, anchor="nw")

        def _toggle_army_sb(view_h: int | None = None):
            if not self.army_canvas.winfo_exists():
                return
            vh = self.army_canvas.winfo_height() if view_h is None else view_h
            need = self._army_content_h > max(10, vh + 2)
            if need and not self._army_sb_packed:
                asb.pack(side="right", fill="y")
                self._army_sb_packed = True
            elif not need and self._army_sb_packed:
                asb.pack_forget()
                self._army_sb_packed = False

        def _sync_army_sb(_e=None):
            if not self.army_canvas.winfo_exists():
                return
            bbox = self.army_canvas.bbox("all")
            if bbox:
                self.army_canvas.configure(scrollregion=bbox)
                self._army_content_h = bbox[3] - bbox[1]
                _toggle_army_sb()

        self._army_resize_job = None

        def _flush_army_w():
            self._army_resize_job = None
            if self.army_canvas.winfo_exists() and self._army_last_w > 0:
                self.army_canvas.itemconfigure(self._army_win, width=self._army_last_w)

        def _on_army_cfg(e):
            if e.width != self._army_last_w:
                first = self._army_last_w == 0
                self._army_last_w = e.width
                if first or not self.army_canvas.winfo_viewable():
                    self.army_canvas.itemconfigure(self._army_win, width=e.width)
                else:
                    if self._army_resize_job is not None:
                        try:
                            self.army_canvas.after_cancel(self._army_resize_job)
                        except tk.TclError:
                            pass
                    self._army_resize_job = self.army_canvas.after(70, _flush_army_w)
            if e.height != self._army_last_h:
                self._army_last_h = e.height
                if self._army_content_h > 0:
                    _toggle_army_sb(e.height)
                else:
                    _sync_army_sb()

        def _sync_army_w(_e=None):
            if self.army_canvas.winfo_exists() and self.army_inner.winfo_exists():
                w = self.army_canvas.winfo_width()
                if w > 1 and (w != self._army_last_w or self.army_inner.winfo_width() != w):
                    self._army_last_w = w
                    self.army_canvas.itemconfigure(self._army_win, width=w)

        self.army_inner.bind("<Configure>", _sync_army_sb)
        self.army_inner.bind("<Map>", _sync_army_w, add="+")
        self.army_canvas.bind("<Configure>", _on_army_cfg)
        self.army_canvas.bind("<Map>", _sync_army_w, add="+")
        self.army_canvas.configure(yscrollcommand=asb.set)
        self.army_canvas.pack(side="left", fill="both", expand=True)

        def _on_army_wheel(event):
            self._army_scroller.wheel(event, enabled=self._army_sb_packed)

        self._on_army_wheel = _on_army_wheel
        self.army_canvas.bind("<Enter>", lambda _e: self.root.bind_all("<MouseWheel>", _on_army_wheel))
        self.army_canvas.bind("<Leave>", lambda _e: self.root.unbind_all("<MouseWheel>"))

        act_hdr = tk.Frame(self.army_inner, bg=t.panel)
        act_hdr.pack(fill="x", pady=(0, 5))
        self._active_army_title_lbl = tk.Label(
            act_hdr, text="ACTIVE ARMY (8)",
            bg=t.panel, fg=t.muted, font=("Segoe UI", 8, "bold"), anchor="w",
        )
        self._active_army_title_lbl.pack(side="left")
        tk.Label(
            act_hdr, text="Click slot to edit",
            bg=t.panel, fg=mix_hex(t.muted, t.text, 0.32), font=("Segoe UI", 8, "bold"),
            padx=0, bd=0,
        ).pack(side="right")

        self.roster_grid_frame = tk.Frame(self.army_inner, bg=t.panel)
        self.roster_grid_frame.pack(fill="x", pady=(0, 8))

        res_hdr = tk.Frame(self.army_inner, bg=t.panel)
        res_hdr.pack(fill="x", pady=(2, 4))
        tk.Label(
            res_hdr, text="DETECTED RESERVES",
            bg=t.panel, fg=t.muted, font=("Segoe UI", 7, "bold"), anchor="w",
        ).pack(side="left")
        self.reserves_badge_lbl = make_rounded_pill_label(
            res_hdr, f"Not scanned ({self.hotkeys['scan']})",
            bg=t.panel_2, fg=t.muted, border=t.line, outer_bg=t.panel,
            font_size=7, bold=True, padx=8, pady=1, capsule=True,
        )
        self.reserves_badge_lbl.pack(side="right")

        self.reserves_grid_frame = tk.Frame(self.army_inner, bg=t.panel)
        self.reserves_grid_frame.pack(fill="x", pady=(0, 4))

        # 4. Clean Bottom Footer with status + GGG disclaimer
        status_bar = tk.Frame(self.root, bg=t.panel, padx=12, pady=5, highlightthickness=1, highlightbackground=t.line)
        status_bar.pack(fill="x")
        tk.Label(status_bar, textvariable=self.status_var, bg=t.panel, fg=t.muted, font=("Segoe UI", 8)).pack(side="left")
        tk.Label(
            status_bar,
            text="VaalBattles is not affiliated with or endorsed by Grinding Gear Games.",
            bg=t.panel, fg=mix_hex(t.muted, t.text, 0.16), font=("Segoe UI", 8, "bold"),
        ).pack(side="right")
        self.status_hotkeys_lbl = tk.Label(status_bar, text="", bg=t.panel, fg=t.muted, font=("Segoe UI", 8))
        self._refresh_hotkey_labels()

        self._render_all()

    def _show_themed_info(self, title: str, heading: str, message: str) -> tk.Toplevel:
        """Display a themed modal info dialog matching the active VaalBattles app theme."""
        t = self.theme
        win = tk.Toplevel(self.root, bg=t.bg)
        win.withdraw()
        win.title(title)
        win.transient(self.root)
        win.resizable(False, False)

        hdr = tk.Frame(win, bg=t.panel, padx=16, pady=10)
        hdr.pack(fill="x")
        tk.Label(
            hdr, text=f"{t.section_glyph}  {heading.upper()}",
            bg=t.panel, fg=t.accent_hi, font=(t.title_font, 11, "bold"), anchor="w",
        ).pack(anchor="w")
        build_ornament_rail(win, t, height=4).pack(fill="x")

        body = tk.Frame(win, bg=t.bg, padx=16, pady=12)
        body.pack(fill="both", expand=True)
        card = RoundedFrame(
            body, bg=t.panel_2, border=t.line, outer_bg=t.bg,
            radius=8, padx=12, pady=10,
        )
        card.pack(fill="x")
        tk.Label(
            card, text=message, bg=t.panel_2, fg=t.text,
            font=("Segoe UI", 9), wraplength=420, justify="left", anchor="w",
        ).pack(fill="x")

        ftr = tk.Frame(win, bg=t.bg, padx=16)
        ftr.pack(fill="x", pady=(0, 12))
        ok_btn = RoundedButton(ftr, "OK", win.destroy, t, primary=True, compact=False, padx=18, pady=4, font_size=9, outer_bg=t.bg)
        ok_btn.pack(side="right")

        win.protocol("WM_DELETE_WINDOW", win.destroy)
        win.bind("<Escape>", lambda _e: win.destroy())
        win.bind("<Return>", lambda _e: win.destroy())
        win.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - win.winfo_reqwidth()) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - win.winfo_reqheight()) // 2)
        win.geometry(f"{x:+d}{y:+d}")
        apply_dark_titlebar(win, t)
        win.deiconify()
        win.grab_set()
        ok_btn.focus_set()
        return win

    def show_settings(self) -> tk.Toplevel:
        existing = getattr(self, "_settings_window", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.lift()
                    existing.focus_force()
                    return existing
            except tk.TclError:
                pass
            self._settings_window = None

        t = self.theme
        win = self._settings_window = tk.Toplevel(self.root, bg=t.bg)
        win.withdraw()
        win.title("VaalBattles - Settings")
        win.transient(self.root)
        win.minsize(820, 480)

        hdr = tk.Frame(win, bg=t.panel, padx=18, pady=12)
        hdr.pack(fill="x")
        dot_c = tk.Canvas(hdr, width=10, height=10, bg=t.panel, bd=0, highlightthickness=0)
        dot_c.create_oval(1, 1, 9, 9, fill=t.accent, outline="")
        dot_c.pack(side="left", padx=(0, 8))
        tk.Label(
            hdr, text="Settings",
            bg=t.panel, fg=t.text, font=("Segoe UI", 14, "bold"),
        ).pack(side="left")
        tk.Frame(win, bg=mix_hex(t.line, t.primary, 0.72), height=2).pack(fill="x")

        self._build_settings_content(win)

        def _close(_e=None):
            self._cancel_keybind_capture()
            self._settings_window = None
            if win.winfo_exists():
                win.destroy()

        def _on_key(event):
            if self._capturing_keybind is not None:
                return self._handle_keybind_capture_event(event)
            if getattr(event, "keysym", "") == "Escape":
                _close()
                return "break"
            return None

        tk.Frame(win, bg=t.line, height=1).pack(fill="x")
        ftr = tk.Frame(win, bg=t.panel, padx=18, pady=10)
        ftr.pack(fill="x")
        tk.Label(ftr, text="Changes save automatically", bg=t.panel, fg=t.muted, font=("Segoe UI", 8)).pack(side="left")
        RoundedButton(ftr, "Done", _close, t, primary=True, compact=False, padx=18, pady=5, font_size=9, outer_bg=t.panel).pack(side="right")

        win.protocol("WM_DELETE_WINDOW", _close)
        win.bind("<KeyPress>", _on_key)
        win.update_idletasks()
        w = max(920, win.winfo_reqwidth())
        h = max(590, win.winfo_reqheight())
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 2)
        win.geometry(f"{w}x{h}+{x}+{y}")
        apply_dark_titlebar(win, t)
        win.deiconify()
        win.grab_set()
        return win

    def _build_settings_content(self, parent: tk.Misc):
        t = self.theme
        self._keybind_buttons = {}

        wrap = tk.Frame(parent, bg=t.bg, padx=16, pady=14)
        wrap.pack(fill="both", expand=True)
        wrap.columnconfigure(0, weight=11, uniform="settings_col")
        wrap.columnconfigure(1, weight=10, uniform="settings_col")
        wrap.rowconfigure(0, weight=1)

        # Flat non-nested left column: 3 calm rounded cards (matching vb_settings_after.png!)
        left_col = tk.Frame(wrap, bg=t.bg)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 10))

        # Card 1: APPEARANCE & THEME (5 static eye-logo horizontal pills + global Rounded/Square corners)
        c1 = RoundedFrame(left_col, bg=t.panel, border=t.panel_border, outer_bg=t.bg, radius=10, padx=14, pady=12)
        c1.pack(fill="x", pady=(0, 10))
        tk.Label(c1, text="APPEARANCE & THEME", bg=t.panel, fg=t.muted, font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(0, 8))
        ThemeSwatchStrip(c1, self.theme_var, t, command=self._on_theme_change, bg=t.panel, horizontal=True).pack(fill="x")
        corners_row = tk.Frame(c1, bg=t.panel)
        corners_row.pack(fill="x", pady=(10, 0))
        tk.Label(corners_row, text="Corner style", bg=t.panel, fg=t.text, font=("Segoe UI", 9, "bold")).pack(side="left")
        self.ui_corners_var.set(get_ui_corners())
        SegmentedControl(
            corners_row,
            self.ui_corners_var,
            (("rounded", "Rounded corners"), ("square", "Square corners")),
            t,
            command=self._on_corners_change,
            compact=False,
            equal_width=False,
            bg=t.panel_2,
            outer_bg=t.panel,
        ).pack(side="right")

        # Card 2: BATTLE & OVERLAY (all 4 toggles with calm explanatory subtitles)
        c2 = RoundedFrame(left_col, bg=t.panel, border=t.panel_border, outer_bg=t.bg, radius=10, padx=14, pady=12)
        c2.pack(fill="x", pady=(0, 10))
        tk.Label(c2, text="BATTLE & OVERLAY", bg=t.panel, fg=t.muted, font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(0, 6))
        ToggleRow(
            c2, "Allow benching", self.allow_bench_var, t,
            command=self._on_option_change,
            subtitle="Leave weak squads out to save losses",
            bg=t.panel,
        ).pack(fill="x", pady=4)
        ToggleRow(
            c2, "Auto-detect Siege (7+1)", self.auto_siege_var, t,
            command=self._on_auto_siege_toggle,
            subtitle="Automatically reserve a backline slot for the catapult",
            tag="Siege", tag_color=t.gold,
            bg=t.panel,
        ).pack(fill="x", pady=4)
        ToggleRow(
            c2, "Auto-overlay on scan", self.auto_overlay_var, t,
            command=self._save_prefs,
            subtitle=f"Show the in-game HUD immediately after pressing {self.hotkeys['scan']}",
            bg=t.panel,
        ).pack(fill="x", pady=4)
        ToggleRow(
            c2, "Live battle win %", self.live_battle_var, t,
            command=self._on_live_tracker_toggle,
            subtitle="Track live combat win rate while armies fight",
            tag="HUD", tag_color=t.green,
            bg=t.panel,
        ).pack(fill="x", pady=4)

        pos_row = tk.Frame(c2, bg=t.panel)
        pos_row.pack(fill="x", pady=(12, 0))
        self.edit_overlay_btn = RoundedButton(
            pos_row, "Edit overlay", self.toggle_edit_overlay, t,
            kbd=self.hotkeys["edit_overlay"], compact=True, padx=10, pady=4, font_size=8, outer_bg=t.panel,
        )
        self.edit_overlay_btn.pack(side="left", padx=(0, 8))
        RoundedButton(
            pos_row, "Reset overlay positions", self._reset_overlay_positions, t,
            compact=True, padx=10, pady=4, font_size=8, outer_bg=t.panel,
        ).pack(side="left")

        # Card 3: WINDOW & SESSION LOGS (inline minimize mode + clean log path)
        c3 = RoundedFrame(left_col, bg=t.panel, border=t.panel_border, outer_bg=t.bg, radius=10, padx=14, pady=12)
        c3.pack(fill="x")
        tk.Label(c3, text="WINDOW & SESSION LOGS", bg=t.panel, fg=t.muted, font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(0, 8))

        min_row = tk.Frame(c3, bg=t.panel)
        min_row.pack(fill="x", pady=(0, 8))
        tk.Label(min_row, text="When minimizing", bg=t.panel, fg=t.text, font=("Segoe UI", 9, "bold")).pack(side="left")
        self.minimize_mode_var.set("tray" if bool(self.minimize_to_tray_var.get()) else "taskbar")
        SegmentedControl(
            min_row,
            self.minimize_mode_var,
            (("taskbar", "Taskbar"), ("tray", "System tray")),
            t,
            command=self._on_minimize_mode_change,
            disabled_values=frozenset() if tray_supported() else frozenset({"tray"}),
            compact=False,
            equal_width=True,
            bg=t.panel_2,
            outer_bg=t.panel,
        ).pack(side="right")

        ToggleRow(
            c3, "Auto-save session logs on exit", self.auto_save_logs_var, t,
            command=self._on_auto_save_logs_change,
            subtitle="Writes the session log automatically without a pop-up",
            bg=t.panel,
        ).pack(fill="x", pady=(0, 8))

        folder_row = tk.Frame(c3, bg=t.panel)
        folder_row.pack(fill="x")
        dir_pill = RoundedFrame(folder_row, bg=t.panel_2, border=t.line, outer_bg=t.panel, radius=6, padx=9, pady=5)
        dir_pill.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.log_folder_lbl = tk.Label(
            dir_pill, text=self._effective_log_dir_display(),
            bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), anchor="w",
        )
        self.log_folder_lbl.pack(fill="x")
        RoundedButton(
            folder_row, "Browse...", lambda: self._choose_log_folder(parent=parent), t,
            compact=True, padx=11, pady=4, font_size=8, outer_bg=t.panel,
        ).pack(side="right")

        # Right column: single clean rounded card for Global Hotkeys & Catapult Slots
        kb_card = RoundedFrame(wrap, bg=t.panel, border=t.panel_border, outer_bg=t.bg, radius=10, padx=14, pady=12)
        kb_card.grid(row=0, column=1, sticky="nsew", padx=(10, 0))

        kh1 = tk.Frame(kb_card, bg=t.panel)
        kh1.pack(fill="x", pady=(0, 8))
        tk.Label(kh1, text="GLOBAL HOTKEYS", bg=t.panel, fg=t.muted, font=("Segoe UI", 8, "bold")).pack(side="left")
        RoundedButton(kh1, "Reset defaults", self._reset_keybinds_default, t, ghost=True, compact=True, padx=6, pady=1, font_size=8, outer_bg=t.panel).pack(side="right")

        _FRIENDLY_HOTKEY_DESC = {
            "scan": "Smart scan (Reserves / Map / Battle)",
            "toggle_overlay": "Toggle in-game overlay",
            "edit_overlay": "Edit overlay card layout",
            "show_window": "Show / focus VaalBattles window",
            "catapult_b1": "Move catapult to B1",
            "catapult_b2": "Move catapult to B2",
            "catapult_b3": "Move catapult to B3",
            "catapult_b4": "Move catapult to B4",
        }
        for act in GLOBAL_HOTKEY_ACTIONS:
            row = RoundedFrame(kb_card, bg=t.panel_2, border=t.line, outer_bg=t.panel, radius=7, padx=10, pady=6)
            row.pack(fill="x", pady=(0, 5))
            tk.Label(row, text=_FRIENDLY_HOTKEY_DESC.get(act, HOTKEY_LABELS[act]), bg=t.panel_2, fg=t.text, font=("Segoe UI", 9), anchor="w").pack(side="left")
            btn = RoundedButton(
                row, self.hotkeys[act], lambda a=act: self._start_keybind_capture(a), t,
                compact=True, padx=10, pady=2, font_size=8, min_width=48,
                bg_color=t.panel_3, border_color=t.panel_border, outer_bg=t.panel_2,
            )
            btn.pack(side="right")
            self._keybind_buttons[act] = btn

        tk.Label(
            kb_card, text="CATAPULT BACKLINE SLOTS (PREP ONLY)",
            bg=t.panel, fg=t.gold, font=("Segoe UI", 8, "bold"), anchor="w",
        ).pack(fill="x", pady=(10, 6))
        for act in CATAPULT_HOTKEY_ACTIONS:
            row = RoundedFrame(kb_card, bg=t.panel_2, border=t.line, outer_bg=t.panel, radius=7, padx=10, pady=6)
            row.pack(fill="x", pady=(0, 5))
            tk.Label(row, text=_FRIENDLY_HOTKEY_DESC.get(act, HOTKEY_LABELS[act]), bg=t.panel_2, fg=t.text, font=("Segoe UI", 9), anchor="w").pack(side="left")
            btn = RoundedButton(
                row, self.hotkeys[act], lambda a=act: self._start_keybind_capture(a), t,
                compact=True, padx=10, pady=2, font_size=8, min_width=42,
                bg_color=t.panel_3, outer_bg=t.panel_2, border_color=mix_hex(t.panel_2, t.gold, 0.62),
            )
            btn.pack(side="right")
            self._keybind_buttons[act] = btn

        self.keybind_feedback_lbl = tk.Label(
            kb_card,
            text="Click any keycap to rebind. Default PoE2 keys (WASD, Q/E/R/T/F, flasks, Tab, Space, F1) are protected.",
            bg=t.panel, fg=t.muted, font=("Segoe UI", 8),
            wraplength=390, justify="left", anchor="w",
        )
        self.keybind_feedback_lbl.pack(fill="x", pady=(8, 0))

    def _effective_log_dir(self) -> Path:
        raw = self.auto_save_log_dir_var.get().strip() if hasattr(self, "auto_save_log_dir_var") else str(self.settings.get("auto_save_log_dir", "") or "").strip()
        return Path(raw) if raw else _default_log_dir()

    def _effective_log_dir_display(self) -> str:
        raw = self.auto_save_log_dir_var.get().strip() if hasattr(self, "auto_save_log_dir_var") else ""
        if raw:
            return raw
        d = _default_log_dir()
        try:
            rel = d.relative_to(Path.home())
            return f"{rel} (default)"
        except ValueError:
            return f"{d} (default)"

    def _on_minimize_mode_change(self):
        use_tray = self.minimize_mode_var.get() == "tray" and tray_supported()
        self.minimize_to_tray_var.set(use_tray)
        self._save_prefs()

    def _on_auto_save_logs_change(self):
        self._save_prefs()

    def _choose_log_folder(self, parent=None):
        initial = self._effective_log_dir()
        if not initial.exists():
            initial = Path.home()
        chosen = filedialog.askdirectory(
            parent=parent or self.root,
            title="Select folder for auto-saved VaalBattles session logs",
            initialdir=str(initial),
        )
        if not chosen:
            return
        self.auto_save_log_dir_var.set(chosen)
        if hasattr(self, "log_folder_lbl") and self.log_folder_lbl.winfo_exists():
            self.log_folder_lbl.configure(text=self._effective_log_dir_display())
        self._save_prefs()
        self.status_var.set(f"Session log folder set to {chosen}")

    def _handle_keybind_capture_event(self, event):
        if getattr(event, "keysym", "") == "Escape":
            self._cancel_keybind_capture(message="Rebind cancelled.")
            return "break"
        cand = tk_event_to_hotkey(event)
        if cand is None:
            return "break"
        act = self._capturing_keybind
        assert act is not None
        ok, msg_or_norm = validate_hotkey_binding(cand, action=act, current_hotkeys=self.hotkeys)
        if not ok:
            if hasattr(self, "keybind_feedback_lbl") and self.keybind_feedback_lbl.winfo_exists():
                self.keybind_feedback_lbl.configure(text=msg_or_norm, fg=self.theme.red)
            return "break"
        if msg_or_norm == self.hotkeys.get(act):
            self._capturing_keybind = None
            self.hotkey_mgr.update_bindings(self.hotkeys)
            self._refresh_keybind_buttons()
            if hasattr(self, "keybind_feedback_lbl") and self.keybind_feedback_lbl.winfo_exists():
                self.keybind_feedback_lbl.configure(
                    text=f"Kept {HOTKEY_LABELS[act]} on {msg_or_norm}.",
                    fg=self.theme.muted,
                )
            return "break"
        updated = dict(self.hotkeys)
        updated[act] = msg_or_norm
        self._capturing_keybind = None
        self._apply_hotkeys(updated)
        if hasattr(self, "keybind_feedback_lbl") and self.keybind_feedback_lbl.winfo_exists():
            self.keybind_feedback_lbl.configure(
                text=f"Bound {HOTKEY_LABELS[act]} to {msg_or_norm}.",
                fg=self.theme.green,
            )
        return "break"

    def _refresh_keybind_buttons(self):
        for act, btn in self._keybind_buttons.items():
            if not btn.winfo_exists():
                continue
            if self._capturing_keybind == act:
                btn.configure(text="Press key...")
            else:
                btn.configure(text=self.hotkeys[act])

    def _start_keybind_capture(self, action: str):
        if self._capturing_keybind is None:
            self.hotkey_mgr.stop()
        self._capturing_keybind = action
        self._refresh_keybind_buttons()
        if hasattr(self, "keybind_feedback_lbl") and self.keybind_feedback_lbl.winfo_exists():
            self.keybind_feedback_lbl.configure(
                text=f"Listening for {HOTKEY_LABELS[action]}. Press your desired key or combo (Esc to cancel).",
                fg=self.theme.accent_hi,
            )

    def _cancel_keybind_capture(self, *, message: str | None = None):
        if self._capturing_keybind is None:
            return
        self._capturing_keybind = None
        self.hotkey_mgr.update_bindings(self.hotkeys)
        self._refresh_keybind_buttons()
        if message and hasattr(self, "keybind_feedback_lbl") and self.keybind_feedback_lbl.winfo_exists():
            self.keybind_feedback_lbl.configure(text=message, fg=self.theme.muted)

    def _reset_keybinds_default(self):
        self._capturing_keybind = None
        self._apply_hotkeys(dict(DEFAULT_HOTKEYS))
        self._refresh_keybind_buttons()
        if hasattr(self, "keybind_feedback_lbl") and self.keybind_feedback_lbl.winfo_exists():
            self.keybind_feedback_lbl.configure(text="Restored default VaalBattles keybinds.", fg=self.theme.green)

    # ── Settings & Controls Callbacks ────────────────────────────────────────

    def _save_prefs(self):
        self.settings["settings_version"] = 2
        self.settings["theme"] = self.theme.name
        self.settings["ui_corners"] = self.ui_corners_var.get() if hasattr(self, "ui_corners_var") else get_ui_corners()
        self.settings["objective"] = self.objective_var.get()
        self.settings["allow_bench"] = bool(self.allow_bench_var.get())
        self.settings["auto_siege"] = bool(self.auto_siege_var.get())
        self.settings["auto_show_overlay_on_scan"] = bool(self.auto_overlay_var.get())
        self.settings["live_battle_tracker"] = bool(self.live_battle_var.get())
        self.settings["minimize_to_tray"] = bool(self.minimize_to_tray_var.get())
        self.settings["auto_save_logs"] = bool(self.auto_save_logs_var.get())
        self.settings["auto_save_log_dir"] = self.auto_save_log_dir_var.get().strip()
        self.settings["mc_simulations"] = int(self.mc_simulations_var.get())
        self.settings["hotkeys"] = dict(self.hotkeys)
        self.settings["overlay_positions"] = self.overlay.get_positions()
        self.settings["saved_pool"] = _serialize_pool(self.saved_pool)
        self.settings["battle_log_limit"] = int(self.session_log.battle_limit)
        self.settings["battle_history"] = self.session_log.get_battles()
        _save_settings(self.settings)

    def _on_overlay_positions_changed(self, positions: dict[str, list[float]]):
        self.settings["overlay_positions"] = dict(positions)
        self._save_prefs()

    def _reset_overlay_positions(self):
        self.overlay.reset_positions()
        self.status_var.set("Restored default overlay card positions.")

    def _refresh_hotkey_labels(self):
        if hasattr(self, "scan_btn") and self.scan_btn.winfo_exists():
            self.scan_btn.configure(text="Scan live game", kbd=self.hotkeys["scan"])
        self._update_overlay_button()
        if hasattr(self, "edit_overlay_btn") and self.edit_overlay_btn.winfo_exists():
            self.edit_overlay_btn.configure(text="Edit overlay", kbd=self.hotkeys["edit_overlay"])
        cat_h = format_catapult_keys_hint(self.hotkeys)
        if hasattr(self, "_ctrl_keys_frame") and self._ctrl_keys_frame.winfo_exists():
            for w in self._ctrl_keys_frame.winfo_children():
                w.destroy()
            t = self.theme
            for idx, (key_txt, lbl_txt) in enumerate((
                (cat_h, "Catapult"),
                (self.hotkeys["edit_overlay"], "Edit"),
                (self.hotkeys["show_window"], "Window"),
            )):
                make_keycap(self._ctrl_keys_frame, key_txt, t, bg=t.panel_3, border=t.panel_border).pack(
                    side="left", padx=(0 if idx == 0 else 10, 4),
                )
                tk.Label(self._ctrl_keys_frame, text=lbl_txt, bg=t.panel, fg=t.muted, font=("Segoe UI", 8)).pack(side="left")
        if hasattr(self, "status_hotkeys_lbl") and self.status_hotkeys_lbl.winfo_exists():
            hk_txt = f"{cat_h} Catapult · {self.hotkeys['edit_overlay']} Edit · {self.hotkeys['show_window']} Window"
            self.status_hotkeys_lbl.configure(text=hk_txt)
        self._refresh_keybind_buttons()

    def show_keybinds(self):
        self.show_settings()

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
            f"[{self.hotkeys['toggle_overlay']}] Overlay, [{self.hotkeys['edit_overlay']}] Edit, [{self.hotkeys['show_window']}] Window."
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
        self._last_live_sim_ts = 0.0
        self._last_live_sim_ratios = None
        if hasattr(self, "scanner") and hasattr(self.scanner, "reset_live_ocr_cache"):
            self.scanner.reset_live_ocr_cache()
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
            self.sims_lbl.configure(text=f"{sims:,}")

    def _on_sims_commit(self, _event=None):
        sims = _slider_pos_to_sims(self.mc_slider_var.get())
        self.mc_simulations_var.set(sims)
        if hasattr(self, "sims_lbl") and self.sims_lbl.winfo_exists():
            self.sims_lbl.configure(text=f"{sims:,}")
        self._save_prefs()
        if any(self.enemy_grid) and (any(self.roster) or self.saved_pool):
            self.run_solver()

    def _on_corners_change(self):
        mode = "square" if self.ui_corners_var.get() == "square" else "rounded"
        set_ui_corners(mode)
        self.ui_corners_var.set(mode)
        self._circle_photo_cache.clear()
        self._card_photo_cache.clear()
        self._save_prefs()
        # Instant in-place repaint across main window + any open dialogs (keeps Settings pill glide intact).
        refresh_ui_corners(self.root)
        self._render_all()
        if self.overlay.edit_mode:
            self.overlay.refresh_edit_mode()
        elif self.overlay.visible:
            self.overlay.show_existing()

    def _on_theme_change(self, name: str):
        settings_open = False
        existing = getattr(self, "_settings_window", None)
        if existing is not None:
            try:
                settings_open = bool(existing.winfo_exists())
            except tk.TclError:
                settings_open = False
        self.theme = get_theme(name)
        self.theme_var.set(self.theme.name)
        self._circle_photo_cache.clear()
        self._card_photo_cache.clear()
        self._save_prefs()
        apply_ttk_theme(self.root, self.theme)
        apply_dark_titlebar(self.root, self.theme)
        self.overlay.set_theme(self.theme)
        with freeze_redraw(self.root):
            self._build_ui()
            try:
                self.root.update_idletasks()
            except tk.TclError:
                pass
        # Update taskbar & tray icon after unfreezing redraw so Explorer refreshes cleanly.
        self._set_window_icon()
        if settings_open:
            self.show_settings()

    def _set_objective(self, obj: str):
        if self.objective_var.get() != obj:
            self.objective_var.set(obj)
        self._save_prefs()
        self.run_solver()

    def _refresh_goal_buttons(self):
        seg = getattr(self, "_goal_seg", None)
        if seg is not None and seg.winfo_exists():
            seg._sync()

    def _locked_siege_slot(self) -> int | None:
        val = self.siege_slot_var.get()
        mapping = {"B1": 4, "B2": 5, "B3": 6, "B4": 7}
        return mapping.get(val)

    def _on_auto_siege_toggle(self):
        self._save_prefs()
        prev_siege = bool(self.siege_weapon_var.get())
        if not bool(self.auto_siege_var.get()):
            if self._locked_siege_slot() is None:
                self.siege_weapon_var.set(False)
        elif self.last_scan is not None:
            detected = bool(self.last_scan.has_siege_weapon or self.last_scan.requires_siege)
            self.siege_weapon_var.set(detected)
        if bool(self.siege_weapon_var.get()) != prev_siege:
            self.run_solver()

    def _on_siege_slot_change(self):
        locked = self._locked_siege_slot()
        if locked is not None:
            self.siege_weapon_var.set(True)
        else:
            detected = (
                bool(self.last_scan.has_siege_weapon or self.last_scan.requires_siege)
                if (self.last_scan is not None and bool(self.auto_siege_var.get()))
                else False
            )
            self.siege_weapon_var.set(detected)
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
        if self._capturing_keybind is not None:
            return self._handle_keybind_capture_event(event)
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

    def _on_view_mode_seg(self):
        want = self.view_mode_var.get()
        if want == "current" and not any(self.current_player_grid):
            self.view_mode_var.set("optimal")
            self.view_mode = "optimal"
        else:
            self.view_mode = want
        self._render_all()

    def _toggle_view_mode(self):
        if self.view_mode == "optimal" and any(self.current_player_grid):
            self.view_mode = "current"
        else:
            self.view_mode = "optimal"
        self.view_mode_var.set(self.view_mode)
        self._render_all()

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
            scan_hotkey=self.hotkeys["scan"],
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
            pref_dir = self._effective_log_dir()
            init_dir = pref_dir if pref_dir.is_dir() else Path.home()
            path = filedialog.asksaveasfilename(
                parent=parent or self.root,
                title="Save VaalBattles session log",
                initialdir=init_dir,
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
        self.current_mission_name = ""
        self.siege_weapon_var.set(False)
        self.siege_slot_var.set("Auto")
        self._last_screen_was_atlas = False
        self._watch_reserves_overlay = False
        self._active_battle_is_live_scan = False
        self._disarm_live_battle(clear_update=True)
        self.overlay.hide()
        self._update_overlay_button()
        self.status_var.set(f"Board cleared. Press {self.hotkeys['scan']} on Reserves, a Map/Mission, or a Battlefield in PoE2.")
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
        self.current_mission_name = "Vulnerable Colony"
        self.siege_weapon_var.set(False)
        self.siege_slot_var.set("Auto")
        self._last_screen_was_atlas = False
        self._watch_reserves_overlay = False
        self._active_battle_is_live_scan = False
        self.view_mode = "optimal"
        self.view_mode_var.set("optimal")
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
        if self.overlay.edit_mode:
            self.overlay.exit_edit_mode(restore_previous=False)
            self.root.update()
            flush_dwm()
        was_visible = self.overlay.visible
        if was_visible:
            self.overlay.hide()
            self.root.update()
            flush_dwm()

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
        self._pending_resolve = None
        self.session_log.record("error", msg)
        self.status_var.set(msg)

    def _on_scan_complete(self, scan: ScanResult, monitor: dict[str, int] | None, scan_s: float, *, show_overlay: bool):
        self._busy = False
        self.last_scan = scan
        if monitor is not None:
            self.last_monitor = monitor
        if scan.battlefield_detected:
            self._apply_atlas_eb1_memory(scan)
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
            if hasattr(self, "scanner") and hasattr(self.scanner, "reset_reserves_watch_cache"):
                self.scanner.reset_reserves_watch_cache("reserves_scroll")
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
            self._last_atlas_enemy_slots = dict(scan.enemy_slots)
            self._last_atlas_enemy_power = scan.enemy_total_power
            self.current_mission_name = getattr(scan, "mission_name", "") or ""
            self.enemy_grid = scan.enemy_grid()
            self.current_player_grid = [None] * NUM_SLOTS
            self.last_required_power = scan.required_power or 0
            auto_siege = bool(self.auto_siege_var.get()) if hasattr(self, "auto_siege_var") else True
            self.siege_weapon_var.set(bool(auto_siege and (scan.requires_siege or scan.has_siege_weapon)))
            self.siege_slot_var.set("Auto")
            self._last_screen_was_atlas = True
            self._reserves_screen_open = False
            self.view_mode = "optimal"
            self.view_mode_var.set("optimal")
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
        auto_siege = bool(self.auto_siege_var.get()) if hasattr(self, "auto_siege_var") else True
        detected_siege = bool(auto_siege and scan.has_siege_weapon)
        self.siege_weapon_var.set(detected_siege)
        if detected_siege and scan.gate_slot is not None and NUM_COLS <= scan.gate_slot < NUM_SLOTS:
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
        self.view_mode_var.set("optimal")
        self._active_battle_is_live_scan = True
        self.run_solver(show_overlay=show_overlay, scan_time_s=scan_s, record_battle=True, replace_active_battle=False)

    def _apply_atlas_eb1_memory(self, scan: ScanResult) -> bool:
        """Carry over exact EB1 (slot 4) troop from the matching Atlas Map scan when hidden under the BATTLEFIELD banner."""
        prev_slots = getattr(self, "_last_atlas_enemy_slots", None)
        if not prev_slots or 4 not in scan.enemy_slots or 4 not in prev_slots:
            return False
        bf_eb1 = scan.enemy_slots[4]
        at_eb1 = prev_slots[4]
        if not getattr(bf_eb1, "inferred", False) or getattr(at_eb1, "inferred", False):
            return False
        same_troop_slots = sum(
            1 for idx in range(NUM_SLOTS)
            if idx != 4 and idx in scan.enemy_slots and idx in prev_slots
            and scan.enemy_slots[idx].troop.id == prev_slots[idx].troop.id
        )
        non_eb1_count = sum(1 for idx in scan.enemy_slots if idx != 4)
        min_match = min(5, max(3, non_eb1_count))
        if same_troop_slots < min_match:
            return False
        prev_pwr = getattr(self, "_last_atlas_enemy_power", None)
        same_total = bool(prev_pwr and scan.enemy_total_power and int(prev_pwr) == int(scan.enemy_total_power))
        same_count = int(at_eb1.count) == int(bf_eb1.count)
        if not (same_total or same_count):
            return False
        bf_eb1.troop = at_eb1.troop
        bf_eb1.confidence = at_eb1.confidence
        bf_eb1.inferred = False
        scan.warnings = [w for w in scan.warnings if "Enemy Back 1" not in w]
        return True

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
            lower_current_thread_priority()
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
        if hasattr(self, "scanner") and hasattr(self.scanner, "reset_reserves_watch_cache"):
            self.scanner.reset_reserves_watch_cache("reserves_watch")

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
        pending = getattr(self, "_pending_resolve", None)
        if pending is not None:
            self._pending_resolve = None
            self.run_solver(**pending)

    def _preview_reserves_overlay(self):
        if self.last_loadout is None:
            self._show_themed_info(
                "VaalBattles - Reserves Highlight",
                "Reserves Highlight",
                f"To highlight troops to take from your Reserves:\n\n"
                f"1. Open your Reserves screen in Path of Exile 2 and press [{self.hotkeys['scan']}].\n"
                f"2. Click a map or mission to see enemies and press [{self.hotkeys['scan']}].\n"
                f"3. Go back to Reserves and your recommended cards will glow automatically.",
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
            reserves_scroll_dy_ref=self._last_reserves_scroll_dy_ref,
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
            self._pending_resolve = {
                "show_overlay": show_overlay,
                "scan_time_s": scan_time_s,
                "record_battle": record_battle,
                "replace_active_battle": replace_active_battle,
            }
            return
        self._pending_resolve = None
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
            lower_current_thread_priority()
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
        scan_note = f"Scanned in {_format_seconds(scan_time_s)} · " if scan_time_s is not None else ""
        mc_note = (
            f" · {report.monte_carlo.simulations:,} Monte Carlo sims ({_format_seconds(report.monte_carlo.elapsed_ms / 1000.0)})"
            if report.monte_carlo is not None
            else ""
        )
        self.status_var.set(f"{scan_note}Solved {report.evaluated_total:,} layouts in {_format_seconds(solve_ms / 1000.0)}{mc_note}")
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
            mission_name=self.current_mission_name,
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
        pending = getattr(self, "_pending_resolve", None)
        if pending is not None:
            self._pending_resolve = None
            self.run_solver(**pending)
            return

        if show_overlay or self.overlay.visible:
            mon = self.last_monitor or get_poe2_monitor_rect()
            self.last_monitor = mon
            self._overlay_manual_pin = show_overlay and not is_poe2_in_foreground()
            self.overlay.render(report, self.last_scan, mon, hotkeys=self.hotkeys)
            self._update_overlay_button()
        # Arm Battlefield combat watcher on every live Battlefield scan (even when Auto-overlay is off)
        # so Live Battle Win %, Battle Log Actual outcomes, and overlay cleanup all stay accurate.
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
                        reserves_scroll_dy_ref=self._last_reserves_scroll_dy_ref,
                    )
                else:
                    self.overlay.render_atlas_summary(
                        self.last_loadout, self.saved_pool, mon,
                        scan=self.last_scan, has_reserves=has_res, hotkeys=self.hotkeys,
                    )
                self._watch_reserves_overlay = bool(has_res)
            elif self.last_report is None:
                self.run_solver(show_overlay=True)
                return
            else:
                mon = self.last_monitor or get_poe2_monitor_rect()
                self.last_monitor = mon
                self._overlay_manual_pin = not is_poe2_in_foreground()
                self.overlay.render(self.last_report, self.last_scan, mon, hotkeys=self.hotkeys)
        self._update_overlay_button()

    def toggle_edit_overlay(self):
        if self.overlay.edit_mode:
            self.overlay.exit_edit_mode(restore_previous=True)
            self.status_var.set("Saved overlay layout and exited Edit Mode.")
            self._update_overlay_button()
            return
        mon = self.last_monitor or get_poe2_monitor_rect()
        self.last_monitor = mon
        self._overlay_manual_pin = not is_poe2_in_foreground()
        self.overlay.enter_edit_mode(
            mon,
            hotkeys=self.hotkeys,
            on_done=lambda: (self.status_var.set("Saved overlay layout and exited Edit Mode."), self._update_overlay_button()),
        )
        self.status_var.set(
            f"Overlay Edit Mode active: drag cards to move, drag edges or corners to resize, press {self.hotkeys['edit_overlay']} when done."
        )
        self._update_overlay_button()

    def _update_overlay_button(self):
        if hasattr(self, "overlay_btn") and self.overlay_btn.winfo_exists():
            t = self.theme
            self.overlay_btn.configure(
                text="Overlay",
                dot_color=t.green if self.overlay.visible else t.muted,
                kbd=self.hotkeys["toggle_overlay"],
            )
        self._update_tray_tooltip()

    # Interactive rendering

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

    def _draw_power_balance_bar(self, player_val: int, enemy_val: int):
        c = getattr(self, "_power_bar_canvas", None)
        if c is None or not c.winfo_exists():
            return
        c.delete("all")
        t = self.theme
        w, h = 136, 9
        total = max(1, int(player_val) + int(enemy_val))
        frac = max(0.0, min(1.0, float(player_val) / total))
        if hasattr(self, "_pwr_ally_lbl") and self._pwr_ally_lbl.winfo_exists():
            self._pwr_ally_lbl.configure(text=f"{int(player_val):,} Pwr")
            self._pwr_enemy_lbl.configure(text=f"{int(enemy_val):,}")
        draw_canvas_rounded_rect(c, 0, 1, w - 1, h - 1, radius=4, fill=t.panel, outline=t.line, width=1)
        pw = int(round((w - 2) * frac))
        if pw > 4:
            draw_canvas_rounded_rect(c, 1, 2, 1 + pw, h - 2, radius=3, fill=t.green, outline="")
        if pw < (w - 6):
            draw_canvas_rounded_rect(c, 1 + pw, 2, w - 1, h - 2, radius=3, fill=t.red, outline="")

    def _render_outcome_banner(self):
        t = self.theme
        m_name = getattr(self, "current_mission_name", "").strip()
        if hasattr(self, "_board_mission_lbl") and self._board_mission_lbl.winfo_exists():
            self._board_mission_lbl.configure(text=f"  ·  {m_name}" if m_name else "")
        elif hasattr(self, "_board_title_lbl") and self._board_title_lbl.winfo_exists():
            self._board_title_lbl.configure(
                text=f"Battlefield deployment · {m_name}" if m_name else "Battlefield deployment"
            )
        if hasattr(self, "outcome_saved_lbl") and self.outcome_saved_lbl.winfo_exists():
            self.outcome_saved_lbl.pack_forget()

        def _set_verdict(text: str, col: str, ci_txt: str = "", show_check: bool = True):
            self.outcome_verdict_lbl.configure(
                text=text, fg=col,
                bg=mix_hex(t.panel_2, col, 0.22),
                border=mix_hex(t.panel_2, col, 0.60),
                icon="check" if show_check else None,
            )
            if hasattr(self, "_verdict_ci_lbl") and self._verdict_ci_lbl.winfo_exists():
                self._verdict_ci_lbl.configure(text=ci_txt)

        def _set_kpis(loss_main: str, loss_sub: str, cost_main: str, cost_sub: str):
            if hasattr(self, "_kpi_losses_lbl") and self._kpi_losses_lbl.winfo_exists():
                self._kpi_losses_lbl.configure(text=loss_main)
            if hasattr(self, "_kpi_losses_sub_lbl") and self._kpi_losses_sub_lbl.winfo_exists():
                self._kpi_losses_sub_lbl.configure(text=loss_sub)
            if hasattr(self, "_kpi_cost_lbl") and self._kpi_cost_lbl.winfo_exists():
                self._kpi_cost_lbl.configure(text=cost_main)
            if hasattr(self, "_kpi_cost_sub_lbl") and self._kpi_cost_sub_lbl.winfo_exists():
                self._kpi_cost_sub_lbl.configure(text=cost_sub)

        if self._live_battle_active and self.last_live_update is not None:
            upd = self.last_live_update
            pct = upd.win_rate * 100.0
            if upd.status == "victory":
                _set_verdict("LIVE VICTORY", t.green)
            elif upd.status == "defeat":
                _set_verdict("LIVE DEFEAT", t.red, show_check=False)
            else:
                v_col = t.green if pct >= 85.0 else (t.gold if pct >= 55.0 else t.red)
                _set_verdict(f"LIVE {fmt_win_pct(upd.win_rate)} WIN", v_col)
            self._draw_power_balance_bar(upd.player_power_now, upd.enemy_power_now)
            focus_txt = f"Focus: E{SHORT_SLOT_LABELS[upd.focus_slot]} {upd.focus_troop_name}" if (0 <= upd.focus_slot < NUM_SLOTS and upd.focus_troop_name) else "Tracking live"
            _set_kpis(f"YOU {upd.player_pct * 100:.0f}% vs EN {upd.enemy_pct * 100:.0f}%", "", focus_txt, "")
            return

        res = self._displayed_battle()
        if res is None:
            _set_verdict("NO BATTLE", t.muted, show_check=False)
            self._draw_power_balance_bar(0, 0)
            _set_kpis(f"Press {self.hotkeys['scan']} to scan", "", "--", "")
            return

        self._draw_power_balance_bar(res.player_initial_power, res.enemy_initial_power)
        mc = (
            self.last_report.monte_carlo
            if (self.view_mode == "optimal" and self.last_report is not None)
            else None
        )
        if mc is not None:
            pct = mc.win_rate * 100.0
            v_col = t.green if pct >= 95.0 else (t.gold if pct >= 70.0 else t.red)
            _set_verdict(f"{fmt_win_pct(mc.win_rate)} WIN", v_col, f"±{mc.ci99_half_width * 100.0:.2f}%", show_check=(pct >= 70.0))
        elif res.victory:
            _set_verdict("VICTORY", t.green)
        else:
            _set_verdict("DEFEAT", t.red, show_check=False)

        if (
            self.view_mode == "optimal"
            and self.last_report is not None
            and self.last_report.baseline is not None
            and self.last_report.baseline.player_initial_power > 0
            and hasattr(self, "outcome_saved_lbl")
        ):
            saved_p = self.last_report.baseline.player_lost_power - res.player_lost_power
            saved_g = self.last_report.baseline.player_lost_gold - res.player_lost_gold
            if saved_p > 0:
                self.outcome_saved_lbl.configure(text=f"Saved +{saved_p:,} Pwr (+{saved_g:,}g)")
                self.outcome_saved_lbl.pack(side="right", padx=(8, 0))
            elif saved_p == 0 and res.victory:
                self.outcome_saved_lbl.configure(text="Already optimal")
                self.outcome_saved_lbl.pack(side="right", padx=(8, 0))

        if mc is not None:
            l_main = f"{abs(int(mc.losses_p10)):,}\u2013{abs(int(mc.losses_p90)):,}"
            l_sub = f" (med {abs(int(mc.losses_p50)):,})"
            abs_g = abs(int(mc.lost_gold_p50))
            g_str = f"-{abs_g / 1000.0:.1f}k g" if abs_g >= 1000 else f"-{abs_g:,}g"
            abs_p50 = abs(int(mc.lost_power_p50))
            abs_p90 = abs(int(getattr(mc, "lost_power_p90", abs_p50)))
            p_range = f"-{abs_p50:,} to -{abs_p90:,} pwr" if abs_p90 > abs_p50 else f"-{abs_p50:,} pwr"
            _set_kpis(l_main, l_sub, p_range, f" · {g_str}")
        else:
            abs_p = abs(int(res.player_lost_power))
            abs_g = abs(int(res.player_lost_gold))
            _set_kpis(f"{abs(int(res.player_permanent_losses)):,} troops", "", f"-{abs_p:,} pwr", f" · -{abs_g:,}g")

    def _make_circle_icon(self, filename: str, size: int, ring_hex: str) -> ImageTk.PhotoImage:
        cache = getattr(self, "_circle_photo_cache", None)
        rounded = is_rounded_ui()
        key = (filename, int(size), ring_hex, rounded)
        if cache is not None and key in cache:
            return cache[key]
        pad = 3
        tot = size + pad * 2
        img = Image.new("RGBA", (tot, tot), (0, 0, 0, 0))
        src = load_portrait_pil(filename, medium=False, size=(size, size))
        dr = ImageDraw.Draw(img)
        r, g, b, _ = hex_to_rgba(ring_hex)
        if rounded:
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse((1, 1, size - 2, size - 2), fill=255)
            img.paste(src, (pad, pad), mask)
            dr.ellipse((1, 1, tot - 2, tot - 2), outline=(14, 12, 14, 255), width=3)
            dr.ellipse((2, 2, tot - 3, tot - 3), outline=(r, g, b, 255), width=2)
        else:
            img.paste(src, (pad, pad))
            dr.rectangle((1, 1, tot - 2, tot - 2), outline=(14, 12, 14, 255), width=3)
            dr.rectangle((2, 2, tot - 3, tot - 3), outline=(r, g, b, 255), width=2)
        ph = ImageTk.PhotoImage(img, master=self.root)
        if cache is not None:
            if len(cache) >= 180:
                cache.clear()
            cache[key] = ph
        return ph

    def _get_card_photo(self, filename: str, size: int = 46, bg_hex: str | None = None) -> ImageTk.PhotoImage:
        cache = getattr(self, "_card_photo_cache", None)
        corners = get_ui_corners()
        bg_key = bg_hex or self.theme.panel_2
        key = (filename, int(size), bg_key, corners)
        if cache is not None and key in cache:
            return cache[key]
        raw = load_portrait_pil(filename, medium=True)
        iw, ih = raw.size
        side = min(iw, ih)
        x0 = (iw - side) // 2
        y0 = (ih - side) // 2
        im = raw.crop((x0, y0, x0 + side, y0 + side)).resize((size, size), Image.Resampling.LANCZOS).convert("RGBA")
        rad = ui_radius(8)
        if rad > 0:
            aa = 4
            sw = size * aa
            mask = Image.new("L", (sw, sw), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, sw - 1, sw - 1), radius=rad * aa, fill=255)
            mask_sm = mask.resize((size, size), Image.Resampling.LANCZOS)
            out = Image.new("RGBA", (size, size), hex_to_rgba(bg_key, 255))
            out.paste(im, (0, 0), mask_sm)
            im = out
        ph = ImageTk.PhotoImage(im, master=self.root)
        if cache is not None:
            if len(cache) >= 180:
                cache.clear()
            cache[key] = ph
        return ph

    def _draw_battlefield(self):
        c = self.board_canvas
        if not c.winfo_exists():
            return
        host = getattr(self, "_board_host", None)
        if host is not None and host.winfo_exists():
            hw, hh = host.winfo_width(), host.winfo_height()
            if hw >= 2 and hh >= 2 and getattr(self, "_board_resize_job", None) is None:
                apply_vp = getattr(self, "_apply_board_viewport", None)
                if callable(apply_vp):
                    apply_vp(hw, hh)
                w, h = max(200, hw), max(200, hh)
            else:
                aw, ah = getattr(self, "_board_applied_size", (0, 0))
                w = max(200, aw if aw >= 2 else c.winfo_width())
                h = max(200, ah if ah >= 2 else c.winfo_height())
        else:
            w = max(200, c.winfo_width())
            h = max(200, c.winfo_height())
        c.delete("all")
        self._canvas_photos.clear()
        self._slot_hitboxes: list[tuple[str, int, float, float, float]] = []
        self._hover_slot = None
        self._hover_ring_id = None

        t = self.theme
        rounded = is_rounded_ui()
        # Battlefield atmospheric ground + subtle tactical grid + wider blue diagonal river separating Allies & Enemies
        ally_floor = mix_hex(t.ink, "#161c17", 0.45)
        enemy_floor = mix_hex(t.ink, "#211518", 0.55)
        c.create_rectangle(0, 0, w, h, fill=ally_floor, outline="")
        c.create_polygon(w * 0.335, 0, w, 0, w, h, w * 0.615, h, fill=enemy_floor, outline="")

        grid_col = mix_hex(t.ink, t.line, 0.22)
        for gx in range(36, w, 40):
            c.create_line(gx, 0, gx, h, fill=grid_col, width=1)
        for gy in range(36, h, 40):
            c.create_line(0, gy, w, gy, fill=grid_col, width=1)

        # Translucent blue diagonal river (centerline x = 0.335 + 0.28 * y)
        c.create_polygon(
            w * 0.312, 0,
            w * 0.358, 0,
            w * 0.638, h,
            w * 0.592, h,
            fill="#112734", outline="#285870", width=1.4,
        )
        c.create_line(w * 0.335, 0, w * 0.615, h, fill="#266482", width=2, dash=(14, 10))

        # Calm rounded/square territory pills (matching vaalbattles_after.png!)
        draw_canvas_rounded_rect(c, 14, h - 34, 142, h - 12, radius=9, fill=t.panel, outline=t.line, width=1)
        c.create_text(78, h - 23, text="YOUR DEPLOYMENT", fill=t.muted, font=("Segoe UI", 7, "bold"))
        draw_canvas_rounded_rect(
            c, w - 142, 12, w - 14, 34, radius=9,
            fill=mix_hex(t.panel, t.red, 0.14), outline=mix_hex(t.line, t.red, 0.45), width=1,
        )
        c.create_text(w - 78, 23, text="ENEMY FORMATION", fill=mix_hex(t.muted, t.red, 0.68), font=("Segoe UI", 7, "bold"))

        res = self._displayed_battle()
        p_grid = res.player_grid if res is not None else tuple(self.current_player_grid)
        e_grid = res.enemy_grid if res is not None else tuple(self.enemy_grid)

        p_pts = [(nx * w, ny * h) for nx, ny in _CANVAS_PLAYER_POS]
        e_pts = [(nx * w, ny * h) for nx, ny in _CANVAS_ENEMY_POS]

        # Generous zoomed-in portraits with clean vertical breathing room
        icon_sz = max(42, min(52, int(min(w, h) * 0.084)))
        rad = icon_sz * 0.5 + 3

        # 1. Subtle lane connector tracks across the river (Col 1..4)
        for col in range(NUM_COLS):
            px, py = p_pts[col]
            ex, ey = e_pts[col]
            c.create_line(px, py, ex, ey, fill=mix_hex(t.ink, t.line, 0.48), width=1, dash=(3, 6))

        # 2. Glowing bowed allied buff / synergy dashed links on player side (route cleanly around pills & labels!)
        for slot, sq in enumerate(p_grid):
            if sq is None:
                continue
            tr = sq.troop
            x0, y0 = p_pts[slot]
            links: list[tuple[int, str]] = []
            if tr.empower_fire:
                for nb in ADJACENT_SLOTS[slot]:
                    if p_grid[nb] is not None and p_grid[nb].troop.is_melee:
                        links.append((nb, "#ff9c47"))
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
                same_line = (slot < NUM_COLS) == (dst < NUM_COLS)
                if same_line:
                    # Bow well clear of the slot pill & nameplate into the open corridor left of the line
                    mx = min(x0, x1) - 52.0
                    my = (y0 + y1) * 0.5
                    c.create_line(x0 - rad * 0.65, y0, mx, my, x1 - rad * 0.65, y1, fill=col, width=2.4, dash=(6, 4), smooth=True)
                else:
                    mx = (x0 + x1) * 0.5
                    my = (y0 + y1) * 0.5 - 24.0
                    c.create_line(x0, y0, mx, my, x1, y1, fill=col, width=2.4, dash=(6, 4), smooth=True)

        # 3. Clean arrowless curved dashed counter lines across the river (matching vaalbattles_after.png)
        if res is not None:
            curve_idx = 0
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
                            dx, dy = x1 - x0, y1 - y0
                            dist = max(1.0, math.hypot(dx, dy))
                            ux, uy = dx / dist, dy / dist
                            sx, sy = x0 + ux * (rad + 4), y0 + uy * (rad + 4)
                            ex_t, ey_t = x1 - ux * (rad + 4), y1 - uy * (rad + 4)
                            px_n, py_n = -uy, ux
                            bow = (20.0 if (curve_idx % 2 == 0) else -20.0)
                            if p_s >= NUM_COLS:
                                # Bow backline cross-river lines gracefully downward beneath the frontline nameplate
                                bow = 82.0
                            mx = (sx + ex_t) * 0.5 + px_n * bow
                            my = (sy + ey_t) * 0.5 + py_n * bow
                            arr_col = "#56e391" if ("2.0x" in note or "4.0x" in note) else "#e8b85c"
                            c.create_line(
                                sx, sy, mx, my, ex_t, ey_t,
                                fill=arr_col, width=2.2, dash=(6, 4), smooth=True,
                            )
                            curve_idx += 1

        # 4. Draw all 8 Enemy slots + 8 Player slots (bold portraits, tucked capsules, 4px rounded HP bars)
        focus_enemy_slot = (
            self.last_report.monte_carlo.focus_slot
            if (
                self.view_mode == "optimal"
                and self.last_report is not None
                and self.last_report.monte_carlo is not None
            )
            else -1
        )
        name_font = tkfont.Font(family="Segoe UI", size=8, weight="bold")
        tag_font = tkfont.Font(family="Segoe UI", size=7, weight="bold")
        cap_font = tkfont.Font(family="Segoe UI", size=7, weight="bold")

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
                ring = "#ff3b5c" if is_focus else ("#d05e64" if side_name == "enemy" else SLOT_COLORS[slot])

                if sq is None:
                    if side_name == "player" and res is not None and slot == res.siege_slot:
                        sph = _siege_badge_photo(icon_sz, "#f5c249", self.root)
                        self._canvas_photos.append(sph)
                        c.create_image(cx, cy, image=sph)
                        top_tag = f"{slot_code} · SIEGE"
                        tw = max(32, cap_font.measure(top_tag) * 0.5 + 8)
                        ty = cy - rad - 3
                        draw_canvas_rounded_rect(c, cx - tw, ty - 7, cx + tw, ty + 7, radius=6, fill="#1c1408", outline="#f5c249", width=1.2)
                        c.create_text(cx, ty, text=top_tag, fill="#f5c249", font=("Segoe UI", 7, "bold"))
                        ny = cy + rad + 10
                        draw_canvas_rounded_rect(c, cx - 50, ny - 9, cx + 50, ny + 9, radius=6, fill="#18120a", outline="#f5c249", width=1.2)
                        c.create_text(cx, ny, text="Siege Weapon", fill="#fff0c4", font=("Segoe UI", 8, "bold"))
                        continue
                    empty_fill = mix_hex(t.panel, t.ink, 0.35)
                    if rounded:
                        c.create_oval(cx - rad, cy - rad, cx + rad, cy + rad, fill=empty_fill, outline=t.panel_border, width=1.4, dash=(4, 3))
                    else:
                        c.create_rectangle(cx - rad, cy - rad, cx + rad, cy + rad, fill=empty_fill, outline=t.panel_border, width=1.4, dash=(4, 3))
                    c.create_text(cx, cy, text=f"{slot_code}\n+", fill=mix_hex(t.muted, t.text, 0.35), font=("Segoe UI", 8, "bold"), justify="center")
                    continue

                if is_focus:
                    # Glowing concentric crimson aura behind focus portrait
                    fr_out = rad + 7
                    fr_mid = rad + 3
                    aura_col = mix_hex(t.ink, "#ff3b5c", 0.38)
                    if rounded:
                        c.create_oval(cx - fr_out, cy - fr_out, cx + fr_out, cy + fr_out, outline=aura_col, width=2.4)
                        c.create_oval(cx - fr_mid, cy - fr_mid, cx + fr_mid, cy + fr_mid, outline="#ff3b5c", width=2.2)
                    else:
                        c.create_rectangle(cx - fr_out, cy - fr_out, cx + fr_out, cy + fr_out, outline=aura_col, width=2.4)
                        c.create_rectangle(cx - fr_mid, cy - fr_mid, cx + fr_mid, cy + fr_mid, outline="#ff3b5c", width=2.2)

                ph = self._make_circle_icon(sq.troop.portrait_small, icon_sz, ring)
                self._canvas_photos.append(ph)
                c.create_image(cx, cy, image=ph)

                # Compact top slot capsule tucked snugly onto upper rim
                top_tag = slot_code
                if is_focus:
                    top_tag = f"FOCUS {slot_code}"
                elif side_name == "player":
                    if sq.source == "reserve" and sq.reserve_index >= 0:
                        rr, cc = divmod(sq.reserve_index, 4)
                        top_tag = f"{slot_code} · R{rr + 1}-C{cc + 1}"
                    elif 0 <= sq.roster_index < len(_ROSTER_CODES):
                        top_tag = f"{slot_code} · {_ROSTER_CODES[sq.roster_index]}"
                elif side_name == "enemy" and self.last_scan and slot in self.last_scan.enemy_slots and self.last_scan.enemy_slots[slot].inferred:
                    top_tag = f"{slot_code} ?"

                tw = max(20, cap_font.measure(top_tag) * 0.5 + (14 if is_focus else 8))
                ty = cy - rad - (11 if is_focus else 7)
                draw_canvas_rounded_rect(
                    c, cx - tw, ty - 6.5, cx + tw, ty + 6.5, radius=6,
                    fill=("#320b15" if is_focus else t.panel),
                    outline=ring, width=(1.6 if is_focus else 1.2),
                )
                if is_focus:
                    draw_canvas_crosshair(c, cx - tw + 8, ty, 3.0, "#ff859a", width=1.2)
                    c.create_text(cx + 5, ty, text=top_tag, fill="#ff9eb0", font=("Segoe UI", 7, "bold"))
                else:
                    c.create_text(cx, ty, text=top_tag, fill=ring, font=("Segoe UI", 7, "bold"))

                # Crisp readable nameplate (white unit name + status-colored count) + 4px rounded HP bar cleanly below descenders
                oc = outcomes.get(slot)
                short_name = _short_troop_label(sq.display_name, 14)
                if oc is not None:
                    cnt_str = f" {oc.surviving_count:,}/{oc.initial_count:,}"
                    surv_frac = max(0.0, min(1.0, oc.surviving_count / max(1, oc.initial_count)))
                    cnt_col = t.green if (side_name == "player" and oc.permanent_losses == 0) else (t.red if oc.surviving_count == 0 else (t.gold if surv_frac < 0.75 else t.green))
                    bar_col = t.green if surv_frac >= 0.75 else (t.gold if surv_frac >= 0.35 else t.red)
                else:
                    cnt_str = f" ({sq.count:,})"
                    surv_frac = 1.0
                    cnt_col = t.accent_hi
                    bar_col = t.accent

                name_w = name_font.measure(short_name)
                cnt_w = name_font.measure(cnt_str)
                tot_txt_w = name_w + cnt_w
                nw = max(46, min(78, tot_txt_w * 0.5 + 8))
                ny = cy + rad + 11
                # Measure river at the narrowest edge of the nameplate so ZERO corner ever grazes the river bank
                river_y_check = (ny - 9) if side_name == "player" else (ny + 14)
                river_x = (0.335 + 0.28 * (river_y_check / max(1.0, float(h)))) * w
                river_half = w * 0.025 + 12.0
                nx_c = cx
                if side_name == "player":
                    max_rx = river_x - river_half
                    if nx_c + nw > max_rx:
                        nx_c = max(nw + 6, max_rx - nw)
                else:
                    min_lx = river_x + river_half
                    if nx_c - nw < min_lx:
                        nx_c = min(w - nw - 6, min_lx + nw)
                draw_canvas_rounded_rect(c, nx_c - nw, ny - 9, nx_c + nw, ny + 14, radius=6, fill=t.panel, outline=t.line, width=1)
                tx_start = nx_c - tot_txt_w * 0.5
                c.create_text(tx_start, ny - 3, text=short_name, fill=t.text, font=("Segoe UI", 8, "bold"), anchor="w")
                c.create_text(tx_start + name_w, ny - 3, text=cnt_str, fill=cnt_col, font=("Segoe UI", 8, "bold"), anchor="w")
                bx0, bx1 = nx_c - nw + 5, nx_c + nw - 5
                draw_canvas_rounded_rect(c, bx0, ny + 7, bx1, ny + 11, radius=2, fill=t.panel_3, outline="")
                if surv_frac > 0.0:
                    fill_x1 = max(bx0 + 4, bx0 + (bx1 - bx0) * surv_frac)
                    draw_canvas_rounded_rect(c, bx0, ny + 7, fill_x1, ny + 11, radius=2, fill=bar_col, outline="")

                # Crisp buff / matchup chip dynamically sized with zero river crossing and clean gap above next slot
                tag_txt = ""
                tag_fg = t.accent_hi
                if oc is not None:
                    if oc.buff_notes:
                        tag_txt = oc.buff_notes[0]
                        tag_fg = "#ffbe6b"
                    elif oc.matchup_notes:
                        tag_txt = _short_matchup_tag(oc.matchup_notes[0])
                        tag_fg = t.green if side_name == "player" else t.red
                    elif oc.debuff_notes:
                        tag_txt = _short_matchup_tag(oc.debuff_notes[0])
                        tag_fg = t.red
                if tag_txt:
                    bw = max(38, tag_font.measure(tag_txt) * 0.5 + 8)
                    bx_c = cx
                    by = ny + 21
                    river_x_b = (0.335 + 0.28 * ((by - 6 if side_name == "player" else by + 6) / max(1.0, float(h)))) * w
                    if side_name == "player":
                        max_rx_b = river_x_b - river_half
                        if bx_c + bw > max_rx_b:
                            bx_c = max(bw + 6, max_rx_b - bw)
                    else:
                        min_lx_b = river_x_b + river_half
                        if bx_c - bw < min_lx_b:
                            bx_c = min(w - bw - 6, min_lx_b + bw)
                    draw_canvas_rounded_rect(
                        c, bx_c - bw, by - 5.5, bx_c + bw, by + 5.5, radius=5,
                        fill=mix_hex(t.panel_2, tag_fg, 0.16), outline=mix_hex(t.panel_2, tag_fg, 0.62), width=1,
                    )
                    c.create_text(bx_c, by, text=tag_txt, fill=tag_fg, font=("Segoe UI", 7, "bold"))

    def _on_board_motion(self, event):
        hit = None
        for side_name, slot, cx, cy, r in getattr(self, "_slot_hitboxes", ()):
            if (event.x - cx) ** 2 + (event.y - cy) ** 2 <= r * r:
                hit = (side_name, slot, cx, cy, r - 6)
                break
        key = (hit[0], hit[1]) if hit is not None else None
        if key == self._hover_slot:
            return
        self._hover_slot = key
        c = self.board_canvas
        if self._hover_ring_id is not None:
            try:
                c.delete(self._hover_ring_id)
            except tk.TclError:
                pass
            self._hover_ring_id = None
        if hit is not None:
            c.configure(cursor="hand2")
            _, _, cx, cy, hr = hit
            col = self.theme.accent_hi
            if is_rounded_ui():
                self._hover_ring_id = c.create_oval(cx - hr, cy - hr, cx + hr, cy + hr, outline=col, width=2, dash=(4, 3))
            else:
                self._hover_ring_id = c.create_rectangle(cx - hr, cy - hr, cx + hr, cy + hr, outline=col, width=2, dash=(4, 3))
        else:
            c.configure(cursor="")

    def _on_board_leave(self, _event=None):
        self._hover_slot = None
        c = self.board_canvas
        if self._hover_ring_id is not None:
            try:
                c.delete(self._hover_ring_id)
            except tk.TclError:
                pass
            self._hover_ring_id = None
        try:
            c.configure(cursor="")
        except tk.TclError:
            pass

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
                Squad(troop=new_sq.troop, count=new_sq.count, tier=new_sq.tier, roster_index=r_idx) if new_sq is not None else None
            )
            self.run_solver()

        TroopPickerDialog(
            self.root, self.catalog, self.theme,
            title=f"Edit Your Squad ({SLOT_LABELS[slot]})",
            initial=cur,
            on_confirm=_apply,
        )

    def _render_roster_tray(self):
        with freeze_redraw(getattr(self, "army_canvas", None)):
            self._render_roster_tray_body()

    def _render_roster_tray_body(self):
        for child in self.roster_grid_frame.winfo_children():
            child.destroy()
        if hasattr(self, "reserves_grid_frame") and self.reserves_grid_frame.winfo_exists():
            for child in self.reserves_grid_frame.winfo_children():
                child.destroy()
        self._roster_photos.clear()
        t = self.theme

        # Map each roster_index -> displayed slot (optimal target or current slot) so badges match the active View.
        r_to_target: dict[int, int] = {}
        displayed = self._displayed_battle()
        if displayed is not None:
            for slot, sq in enumerate(displayed.player_grid):
                if sq is not None and sq.roster_index >= 0:
                    r_to_target[sq.roster_index] = slot

        active_count = sum(1 for sq in self.roster if sq is not None and sq.count > 0)
        active_power = sum(sq.total_power for sq in self.roster if sq is not None)
        res_squads = sorted(
            [s for s in self.saved_pool if s.source == "reserve" and s.count > 0],
            key=lambda s: (s.reserve_index if s.reserve_index >= 0 else 9999, -s.total_power),
        )
        res_pwr = sum(s.total_power for s in res_squads)
        total_army_pwr = active_power + res_pwr

        if hasattr(self, "_active_army_title_lbl") and self._active_army_title_lbl.winfo_exists():
            self._active_army_title_lbl.configure(text=f"ACTIVE ARMY ({active_count})")

        self.roster_power_lbl.configure(text=f"{active_power:,} active")
        if hasattr(self, "roster_total_lbl") and self.roster_total_lbl.winfo_exists():
            self.roster_total_lbl.configure(text=f" · {total_army_pwr:,} total" if res_squads else "")

        if hasattr(self, "reserves_badge_lbl") and self.reserves_badge_lbl.winfo_exists():
            if res_squads:
                self.reserves_badge_lbl.configure(
                    text=f"{len(res_squads)} squads · {res_pwr:,} Pwr",
                    fg="#5ce08a",
                    bg=mix_hex(t.panel, t.green, 0.18),
                    border=mix_hex(t.panel, t.green, 0.50),
                )
            else:
                self.reserves_badge_lbl.configure(
                    text=f"Not scanned ({self.hotkeys['scan']} on Reserves)",
                    fg=t.muted,
                    bg=t.panel_2,
                    border=t.line,
                )

        def _tier_tag(tier: int) -> tuple[str, str]:
            if tier == 2:
                return "ELITE", "#f5c249"
            if tier == 1:
                return "VET", "#6eb5ff"
            return "", t.muted

        for col in range(4):
            self.roster_grid_frame.columnconfigure(col, weight=1, uniform="army_col")

        for idx in range(NUM_SLOTS):
            row, col = divmod(idx, 4)
            sq = self.roster[idx]
            target_slot = r_to_target.get(idx)
            is_swap_out = self.last_loadout is not None and idx in self.last_loadout.swap_out_army
            border_col = "#ff824d" if is_swap_out else t.line

            cell = RoundedFrame(
                self.roster_grid_frame, bg=t.panel_2, border=border_col, outer_bg=t.panel,
                radius=8, padx=5, pady=5, cursor="hand2",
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

            top = tk.Frame(cell, bg=t.panel_2)
            top.pack(fill="x")
            tk.Label(top, text=_ROSTER_CODES[idx], bg=t.panel_2, fg=t.muted, font=("Segoe UI", 7, "bold")).pack(side="left")
            if is_swap_out:
                make_rounded_pill_label(
                    top, "SWAP",
                    bg=mix_hex(t.panel_2, "#ff824d", 0.24), fg="#ff824d",
                    border=mix_hex(t.panel_2, "#ff824d", 0.55), outer_bg=t.panel_2,
                    font_size=7, bold=True, padx=5, pady=0, radius=4,
                ).pack(side="right")
            elif target_slot is not None:
                scol = SLOT_COLORS[target_slot]
                make_rounded_pill_label(
                    top, f"\u2192 {SHORT_SLOT_LABELS[target_slot]}",
                    bg=mix_hex(t.panel_2, scol, 0.22), fg=scol,
                    border=mix_hex(t.panel_2, scol, 0.55), outer_bg=t.panel_2,
                    font_size=7, bold=True, padx=5, pady=0, radius=4,
                ).pack(side="right")
            elif self.last_report is not None:
                make_rounded_pill_label(
                    top, "BENCH", bg=t.panel_3, fg=t.muted, border=t.line, outer_bg=t.panel_2,
                    font_size=7, bold=True, padx=5, pady=0, radius=4,
                ).pack(side="right")

            ph = self._get_card_photo(sq.troop.portrait_medium, 46, bg_hex=t.panel_2)
            self._roster_photos.append(ph)
            pic = tk.Label(cell, image=ph, bg=t.panel_2, cursor="hand2")
            pic.pack(pady=(3, 2))

            short_n = _short_troop_label(sq.troop.name, 16)
            nlbl = tk.Label(cell, text=short_n, bg=t.panel_2, fg=t.text, font=("Segoe UI", 8, "bold"))
            nlbl.pack()
            t_txt, t_col = _tier_tag(sq.tier)
            stat_row = tk.Frame(cell, bg=t.panel_2, cursor="hand2")
            stat_row.pack()
            s1 = tk.Label(stat_row, text=f"×{sq.count:,}", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 7), padx=0, bd=0, cursor="hand2")
            s1.pack(side="left")
            sdot = tk.Label(stat_row, text=" · ", bg=t.panel_2, fg=t.muted, font=("Segoe UI", 7), padx=0, bd=0, cursor="hand2")
            sdot.pack(side="left")
            s2 = tk.Label(
                stat_row,
                text=(t_txt if t_txt else f"{sq.total_power:,}"),
                bg=t.panel_2, fg=(t_col if t_txt else t.text), font=("Segoe UI", 7, "bold"), padx=0, bd=0, cursor="hand2",
            )
            s2.pack(side="left")

            for wdg in (cell, top, pic, nlbl, stat_row, s1, sdot, s2):
                wdg.bind("<Button-1>", lambda _e, i=idx: self._edit_roster_slot(i))

        # Render ALL detected Reserves squads in a 4-column grid below Active Army
        if not hasattr(self, "reserves_grid_frame") or not self.reserves_grid_frame.winfo_exists():
            return
        if not res_squads:
            empty = RoundedFrame(
                self.reserves_grid_frame, bg=t.panel_2, border=t.line, outer_bg=t.panel,
                radius=8, padx=12, pady=14,
            )
            empty.pack(fill="x", padx=2, pady=2)
            tk.Label(
                empty,
                text=(
                    f"No Reserves scanned yet ({active_count} active squads shown above).\n"
                    f"Open your Reserves screen in Path of Exile 2 and press [{self.hotkeys['scan']}] to see your whole army here."
                ),
                bg=t.panel_2, fg=t.muted, font=("Segoe UI", 8), justify="center", wraplength=350,
            ).pack()
            return

        for col in range(4):
            self.reserves_grid_frame.columnconfigure(col, weight=1, uniform="res_col")

        take_map = self.last_loadout.take_reserves if self.last_loadout is not None else {}
        res_to_army = self.last_loadout.reserve_to_army_slot if self.last_loadout is not None else {}

        for i, sq in enumerate(res_squads):
            row, col = divmod(i, 4)
            is_take = sq.reserve_index in take_map
            bg_col = "#102119" if is_take else t.panel_2
            border_col = "#3df58b" if is_take else mix_hex(t.line, t.panel_border, 0.55)

            cell = RoundedFrame(
                self.reserves_grid_frame, bg=bg_col, border=border_col, outer_bg=t.panel,
                radius=8, border_w=2 if is_take else 1, padx=5, pady=4,
            )
            cell.grid(row=row, column=col, sticky="nsew", padx=3, pady=3)

            top = tk.Frame(cell, bg=bg_col)
            top.pack(fill="x")
            if sq.reserve_index >= 0:
                rr, cc = divmod(sq.reserve_index, 4)
                pos_lbl = f"R{rr + 1}-C{cc + 1}"
            else:
                pos_lbl = f"#{i + 1}"
            tk.Label(top, text=pos_lbl, bg=bg_col, fg=("#b8ffda" if is_take else t.muted), font=("Segoe UI", 7, "bold")).pack(side="left")
            if is_take:
                dst_a = res_to_army.get(sq.reserve_index)
                t_slot = take_map[sq.reserve_index]
                badge_txt = (
                    f"TAKE \u2192 {_ROSTER_CODES[dst_a]}"
                    if (dst_a is not None and 0 <= dst_a < len(_ROSTER_CODES))
                    else f"TAKE \u2192 {SHORT_SLOT_LABELS[t_slot]}"
                )
                make_rounded_pill_label(top, badge_txt, bg="#19442e", fg="#3df58b", border="#3df58b", outer_bg=bg_col, font_size=6, bold=True, padx=4, pady=0, radius=4).pack(side="right")
            else:
                t_txt, t_col = _tier_tag(sq.tier)
                if t_txt:
                    make_rounded_pill_label(top, t_txt, bg=t.panel_3, fg=t_col, border=t.line, outer_bg=bg_col, font_size=6, bold=True, padx=4, pady=0, radius=4).pack(side="right")

            ph = self._get_card_photo(sq.troop.portrait_medium, 46, bg_hex=bg_col)
            self._roster_photos.append(ph)
            tk.Label(cell, image=ph, bg=bg_col).pack(pady=(3, 2))

            short_n = _short_troop_label(sq.troop.name, 16)
            tk.Label(cell, text=short_n, bg=bg_col, fg=("#e6fff0" if is_take else t.text), font=("Segoe UI", 8, "bold")).pack()
            r_stat = tk.Frame(cell, bg=bg_col)
            r_stat.pack()
            tk.Label(r_stat, text=f"×{sq.count:,}", bg=bg_col, fg=("#8cd9ae" if is_take else t.muted), font=("Segoe UI", 7), padx=0, bd=0).pack(side="left")
            tk.Label(r_stat, text=" · ", bg=bg_col, fg=("#8cd9ae" if is_take else t.muted), font=("Segoe UI", 7), padx=0, bd=0).pack(side="left")
            tk.Label(
                r_stat, text=f"{sq.total_power:,}",
                bg=bg_col, fg=("#5ce08a" if is_take else t.text), font=("Segoe UI", 7, "bold"), padx=0, bd=0,
            ).pack(side="left")

    def _edit_roster_slot(self, r_idx: int):
        def _apply(new_sq: Squad | None):
            self.roster[r_idx] = (
                Squad(troop=new_sq.troop, count=new_sq.count, tier=new_sq.tier, roster_index=r_idx) if new_sq is not None else None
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
        self._guide_photos = []
        t = self.theme
        has_any = False

        # Single direct non-nested Priority Target card (matching vaalbattles_after.png, saves ~45px vertically!)
        if self.view_mode == "optimal" and self.last_report is not None and self.last_report.monte_carlo is not None:
            mc = self.last_report.monte_carlo
            if 0 <= mc.focus_slot < NUM_SLOTS and mc.focus_troop_name:
                fbg = mix_hex(t.panel, "#ff3b5c", 0.14)
                fborder = mix_hex(t.panel, "#ff3b5c", 0.56)
                fcard = RoundedFrame(
                    self.guide_inner, bg=fbg, border=fborder, outer_bg=t.bg,
                    radius=10, padx=12, pady=9,
                )
                fcard.pack(fill="x")

                e_sq = self.last_report.best.enemy_grid[mc.focus_slot]
                if e_sq is not None:
                    eph = self._make_circle_icon(e_sq.troop.portrait_small, 38, "#ff4d6a")
                    self._guide_photos.append(eph)
                    tk.Label(fcard, image=eph, bg=fbg).pack(side="left", padx=(0, 10))

                if mc.focus_kill_share > 0.01:
                    sbg = mix_hex(fbg, "#ff3b5c", 0.24)
                    share_box = RoundedFrame(
                        fcard, bg=sbg, border=fborder, outer_bg=fbg,
                        radius=7, padx=9, pady=4,
                    )
                    share_box.pack(side="right", padx=(8, 0))
                    tk.Label(share_box, text=f"{mc.focus_kill_share * 100:.0f}%", bg=sbg, fg="#ff94a6",
                             font=("Segoe UI", 10, "bold")).pack()
                    tk.Label(share_box, text="of losses", bg=sbg, fg="#ffd0d9",
                             font=("Segoe UI", 7)).pack()

                mid_col = tk.Frame(fcard, bg=fbg)
                mid_col.pack(side="left", fill="x", expand=True)
                top_row = tk.Frame(mid_col, bg=fbg)
                top_row.pack(fill="x")
                ch_ph = ImageTk.PhotoImage(render_crosshair_icon(12, "#ff7890"), master=self.root)
                self._guide_photos.append(ch_ph)
                tk.Label(top_row, image=ch_ph, bg=fbg).pack(side="left", padx=(0, 5))
                tk.Label(
                    top_row,
                    text=f"FOCUS FIRST · E{SHORT_SLOT_LABELS[mc.focus_slot]}",
                    bg=fbg, fg="#ff859a", font=("Segoe UI", 7, "bold"), anchor="w",
                ).pack(side="left")
                tk.Label(
                    mid_col, text=mc.focus_troop_name,
                    bg=fbg, fg=t.text, font=("Segoe UI", 10, "bold"), anchor="w",
                ).pack(fill="x")
                top_prob = getattr(mc, "focus_top_killer_prob", 0.0) or 0.0
                focus_sub = (
                    f"#1 threat in {top_prob * 100:.0f}% of simulated modifier rolls"
                    if top_prob > 0.01
                    else (mc.focus_reason or "Highest threat across simulated modifier rolls")
                )
                tk.Label(
                    mid_col,
                    text=focus_sub,
                    bg=fbg, fg=t.muted, font=("Segoe UI", 8), wraplength=260, justify="left", anchor="w",
                ).pack(fill="x")
                has_any = True

        # Concise Reserve swap summary tip
        if self.last_loadout is not None:
            rec = self.last_loadout
            rbg = mix_hex(t.panel_2, "#3df58b", 0.12)
            rborder = mix_hex(t.panel_2, "#3df58b", 0.50)
            box = RoundedFrame(
                self.guide_inner, bg=rbg, border=rborder, outer_bg=t.bg,
                radius=8, padx=9, pady=6,
            )
            box.pack(fill="x", pady=(6 if has_any else 0, 0))
            req_part = ""
            if rec.required_power > 0:
                req_part = f" (Req {rec.required_power:,} {'\u2713' if rec.meets_required_power else '\u2717'})"
            if not rec.take_reserves:
                swap_txt = f"Reserve loadout{req_part}: Active army is optimal (0 swaps)."
            else:
                save_part = ""
                if rec.current_army_report is not None:
                    sp = rec.current_army_report.best.player_lost_power - rec.report.best.player_lost_power
                    sg = rec.current_army_report.best.player_lost_gold - rec.report.best.player_lost_gold
                    if sp > 0:
                        save_part = f" · Saves +{sp:,} Pwr (+{sg:,}g)"
                swap_txt = f"Reserve loadout{req_part}: Swap in {len(rec.take_reserves)} green TAKE card{'s' if len(rec.take_reserves) != 1 else ''} below{save_part}."
            tk.Label(
                box, text=swap_txt, bg=rbg, fg="#5ce08a",
                font=("Segoe UI", 8, "bold"), wraplength=360, justify="left", anchor="w",
            ).pack(fill="x")
            has_any = True

        if self.last_scan and self.last_scan.warnings:
            for warn in self.last_scan.warnings:
                wbg = mix_hex(t.panel_2, t.gold, 0.14)
                wf = RoundedFrame(
                    self.guide_inner, bg=wbg, border=t.gold, outer_bg=t.bg,
                    radius=8, padx=9, pady=5,
                )
                wf.pack(fill="x", pady=(6 if has_any else 0, 0))
                tk.Label(wf, text=f"\u26a0 {warn}", bg=wbg, fg=t.gold, font=("Segoe UI", 8), wraplength=360, justify="left").pack(anchor="w")
                has_any = True

        if not has_any:
            tk.Label(
                self.guide_inner,
                text=f"Press Re-solve or press {self.hotkeys['scan']} in Path of Exile 2 to identify the deadliest enemy to focus first.",
                bg=t.panel, fg=t.muted, font=("Segoe UI", 8), wraplength=360, justify="left", anchor="w",
            ).pack(fill="x", pady=2)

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
                    elif action == "edit_overlay":
                        self.toggle_edit_overlay()
                    elif action == "show_window":
                        self._show_main_window()
                except Exception:
                    self._report_tick_exception()

            # Live Reserves watcher: grabs only the Reserves modal ROI and skips scanning when unchanged!
            now_ts = time.monotonic()
            if (
                self._watch_reserves_overlay
                and self.last_loadout is not None
                and not self._busy
                and not self._reserves_watch_busy
                and not getattr(self.overlay, "edit_mode", False)
                and (now_ts - self._last_reserves_poll_ts) >= 0.70
                and is_poe2_in_foreground()
            ):
                self._last_reserves_poll_ts = now_ts
                self._reserves_watch_busy = True
                target_sqs = tuple(sq for sq in self.last_loadout.report.best.player_grid if sq is not None)

                def _poll_reserves():
                    lower_current_thread_priority()
                    try:
                        mon = get_poe2_monitor_rect()
                        frame = self.scanner.capture_reserves_frame_if_changed(
                            mon, key="reserves_watch", prefer_window_capture=True
                        )
                        if frame is None:
                            self._ui_queue.put(self._clear_reserves_watch_busy)
                            return
                        layout, scroll_dy, sb_info, live_army, live_res = self.scanner.scan_reserves_live_state(
                            frame, target_squads=target_sqs
                        )
                        occluded_army = getattr(self.scanner, "_last_reserves_occluded_army", frozenset())
                        self._ui_queue.put(
                            lambda: self._on_reserves_watch_result(
                                layout, scroll_dy, sb_info, live_army, live_res, mon, occluded_army=occluded_army
                            )
                        )
                    except Exception:
                        self._ui_queue.put(self._clear_reserves_watch_busy)

                threading.Thread(target=_poll_reserves, daemon=True, name="vb-reserves-watch").start()

            # Passive Reserves scroll-merge watcher: after pressing [F7] on Reserves, scrolling down or moving cursor
            # off a tooltip automatically merges remaining Reserve rows once the scroll animation settles!
            if (
                getattr(self, "_watch_reserves_scan", False)
                and not self._watch_reserves_overlay
                and not self._busy
                and not getattr(self, "_reserves_scan_busy", False)
                and not getattr(self.overlay, "edit_mode", False)
                and (now_ts - getattr(self, "_last_reserves_scan_poll_ts", 0.0)) >= 0.55
                and is_poe2_in_foreground()
            ):
                self._last_reserves_scan_poll_ts = now_ts
                self._reserves_scan_busy = True
                last_sig = self._last_reserves_scan_sig
                pending_sig = self._pending_reserves_scan_sig

                def _poll_reserves_scroll_scan():
                    lower_current_thread_priority()
                    try:
                        mon = get_poe2_monitor_rect()
                        frame = self.scanner.capture_reserves_frame_if_changed(
                            mon, key="reserves_scroll", prefer_window_capture=True
                        )
                        if frame is None:
                            # Pixels held steady since previous poll: if a scroll change was pending, settle & OCR now!
                            cached_buf = getattr(self.scanner, "_reserves_frame_buf", None)
                            if pending_sig is not None and pending_sig != last_sig and cached_buf is not None:
                                layout = self.scanner.detect_reserves_layout_fast(cached_buf)
                                if layout is not None:
                                    h = cached_buf.shape[0]
                                    scan = self.scanner._scan_reserves_screen(cached_buf, h / 1080.0)
                                    self._ui_queue.put(lambda: self._on_reserves_scroll_scan_result(layout, pending_sig, scan, mon))
                                    return
                            self._ui_queue.put(self._clear_reserves_scan_busy)
                            return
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
            # disappears as soon as START BATTLE vanishes, then tracks live Win % every 1.25s via tiny ROI grabs.
            live_active = bool(getattr(self, "_live_battle_active", False))
            live_interval = 1.25 if live_active else 0.50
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
                    lower_current_thread_priority()
                    try:
                        mon = get_poe2_monitor_rect()
                        hud_ok, p_val, e_val, in_prep = self.scanner.scan_live_battle_roi(
                            mon, check_prep=not live_active
                        )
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

            # Automatically hide overlay (including Win32 Glow 2 cards & Edit Mode) when user alt-tabs away from PoE2
            if (self.overlay.visible or getattr(self.overlay, "edit_mode", False)) and not self._overlay_manual_pin:
                self.overlay.set_foreground_shown(is_app_or_poe2_in_foreground())
        except Exception:
            self._report_tick_exception()
        finally:
            try:
                if self.root.winfo_exists():
                    active_poll = bool(
                        getattr(self.overlay, "visible", False)
                        or getattr(self, "_watch_reserves_overlay", False)
                        or getattr(self, "_watch_reserves_scan", False)
                        or getattr(self, "_watch_live_battle", False)
                    )
                    self._tick_job = self.root.after(100 if active_poll else 150, self._tick)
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
            if self.overlay.visible and self.overlay.mode == "reserves_saved":
                self.overlay.hide()
                self._update_overlay_button()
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
        *,
        occluded_army: frozenset[int] = frozenset(),
    ):
        self._reserves_watch_busy = False
        if not self._watch_reserves_overlay or self.last_loadout is None:
            return
        if layout is not None:
            x_offset_ref, y_offset_ref, max_rows = layout
            _sb_has, sb_above, sb_below, sb_frac = sb_info
            # Preserve tooltip-occluded YOUR ARMY cards from the same open Reserves layout so hovering
            # a card tooltip never makes the overlay flicker or flip SWAP OUT / TAKE labels.
            prev_layout = getattr(self, "_cached_reserves_layout", None)
            prev_army: dict[int, tuple[str, int, int | None]] = (
                dict(getattr(self, "_cached_reserves_live_army", {})) if prev_layout == layout else {}
            )
            merged_army = dict(live_army)
            for idx in occluded_army:
                if idx not in merged_army and idx in prev_army:
                    merged_army[idx] = prev_army[idx]
            self._cached_reserves_layout = layout
            self._cached_reserves_live_army = dict(merged_army)

            self._reserves_screen_open = True
            self._last_reserves_x_offset_ref = float(x_offset_ref)
            self._last_reserves_y_offset_ref = float(y_offset_ref)
            self._last_reserves_max_rows = int(max_rows)
            self._last_reserves_scroll_dy_ref = float(scroll_dy_ref)
            live_rec = reconcile_live_reserves(
                self.last_loadout,
                merged_army,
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
            self._cached_reserves_layout = None
            self._cached_reserves_live_army = {}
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
        self._live_p_drop_streak = 0
        self._live_e_drop_streak = 0
        self._live_p_rise_streak = 0
        self._live_p_rise_prev = 0
        self._live_e_rise_streak = 0
        self._live_e_rise_prev = 0
        self._last_live_sim_ts = 0.0
        self._last_live_sim_ratios = None
        if hasattr(self, "scanner") and hasattr(self.scanner, "reset_live_ocr_cache"):
            self.scanner.reset_live_ocr_cache()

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
            # User disabled Live Battle Win %, so clear planning graphics without leaving battle state stuck.
            self._watch_live_battle = False
            self._live_battle_active = False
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
            miss_limit = 2 if self._live_battle_active else 3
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
                        # Guard against 1-frame fade/overlay occlusion misreads (e.g. 1,788 -> 656 at t=0.1s)
                        init_p_now = min(self._live_p_init, p_val)
                        if init_p_now < int(self._live_p_init * 0.55):
                            init_p_now = self._live_p_init
                        raw_e_now = min(self._live_e_init, e_val if e_val is not None else self._live_e_init)
                        if raw_e_now < int(self._live_e_init * 0.55):
                            raw_e_now = self._live_e_init
                        self._enter_live_battle(
                            mon,
                            metric=self._live_metric,
                            p_init=self._live_p_init,
                            e_init=self._live_e_init,
                            p_now=init_p_now,
                            e_now=raw_e_now,
                        )
                    return
            self._live_start_streak = 0
            return

        # Active combat: detect retreat/return to pre-battle prep (START BATTLE reappeared or 0 player vs full enemy reset)
        returned_to_prep = bool(in_prep) or (
            p_val == 0
            and e_val is not None
            and e_val > self._live_e_last
            and self._live_e_last < int(self._live_e_init * 0.85)
            and e_val >= int(self._live_e_init * 0.90)
        )
        if returned_to_prep:
            slog = getattr(self, "session_log", None)
            if slog is not None:
                finished = slog.finish_live_battle(status="ended")
                if finished is not None:
                    slog.record(
                        "live_battle_end",
                        "Live battle ended (returned to prep)",
                        actual=finished.get("actual"),
                    )
                    self._save_prefs()
            self._disarm_live_battle(clear_update=True)
            ov = getattr(self, "overlay", None)
            if ov is not None and getattr(ov, "visible", False) and getattr(ov, "mode", None) == "live_battle":
                ov.hide()
                if hasattr(self, "_update_overlay_button"):
                    self._update_overlay_button()
            if hasattr(self, "_render_outcome_banner"):
                self._render_outcome_banner()
            return

        # Active combat: track drops monotonically (2-poll guard on huge drops) AND allow 2-poll corroborated
        # upward recovery when in-combat buffs raise player power or an earlier low OCR outlier latched too low.
        new_p = self._live_p_last
        new_e = self._live_e_last
        p_init_safe = max(1, int(self._live_p_init))
        e_init_safe = max(1, int(self._live_e_init))
        p_upper = int(max(p_init_safe, getattr(self, "_live_p_cap", 0)) * 1.18)
        e_upper = int(e_init_safe * 1.15)
        if p_val is not None and 0 <= p_val <= self._live_p_last:
            self._live_p_rise_streak = 0
            self._live_p_rise_prev = 0
            huge_p_drop = (p_val == 0 and self._live_p_last > 0) or ((self._live_p_last - p_val) > p_init_safe * 0.45)
            if huge_p_drop:
                self._live_p_drop_streak = getattr(self, "_live_p_drop_streak", 0) + 1
                if self._live_p_drop_streak >= 2:
                    new_p = p_val
                    self._live_p_drop_streak = 0
            else:
                self._live_p_drop_streak = 0
                new_p = p_val
        elif p_val is not None and self._live_p_last < p_val <= p_upper:
            self._live_p_drop_streak = 0
            prev_r = getattr(self, "_live_p_rise_prev", 0)
            if prev_r > 0 and abs(p_val - prev_r) <= max(50, int(p_init_safe * 0.10)):
                self._live_p_rise_streak = getattr(self, "_live_p_rise_streak", 0) + 1
            else:
                self._live_p_rise_streak = 1
            self._live_p_rise_prev = p_val
            if self._live_p_rise_streak >= 2:
                if p_val > self._live_p_init:
                    self._live_p_init = p_val
                new_p = p_val
                self._live_p_rise_streak = 0
                self._live_p_rise_prev = 0
        else:
            self._live_p_drop_streak = 0
            self._live_p_rise_streak = 0
            self._live_p_rise_prev = 0
        if e_val is not None and 0 <= e_val <= self._live_e_last:
            self._live_e_rise_streak = 0
            self._live_e_rise_prev = 0
            huge_e_drop = (e_val == 0 and self._live_e_last > e_init_safe * 0.45) or ((self._live_e_last - e_val) > e_init_safe * 0.45)
            if huge_e_drop:
                self._live_e_drop_streak = getattr(self, "_live_e_drop_streak", 0) + 1
                if self._live_e_drop_streak >= 2:
                    new_e = e_val
                    self._live_e_drop_streak = 0
            else:
                self._live_e_drop_streak = 0
                new_e = e_val
        elif e_val is not None and self._live_e_last < e_val <= e_upper:
            self._live_e_drop_streak = 0
            prev_r = getattr(self, "_live_e_rise_prev", 0)
            if prev_r > 0 and abs(e_val - prev_r) <= max(50, int(e_init_safe * 0.10)):
                self._live_e_rise_streak = getattr(self, "_live_e_rise_streak", 0) + 1
            else:
                self._live_e_rise_streak = 1
            self._live_e_rise_prev = e_val
            if self._live_e_rise_streak >= 2:
                if e_val > self._live_e_init:
                    self._live_e_init = e_val
                new_e = e_val
                self._live_e_rise_streak = 0
                self._live_e_rise_prev = 0
        else:
            self._live_e_drop_streak = 0
            self._live_e_rise_streak = 0
            self._live_e_rise_prev = 0
        if new_p != self._live_p_last or new_e != self._live_e_last or self.last_live_update is None:
            self._live_p_last = new_p
            self._live_e_last = new_e
            self._run_live_battle_sim(mon)

    def _run_live_battle_sim(self, mon: dict[str, int]):
        if self._live_sim_busy or self.last_report is None:
            return
        best = self.last_report.best
        p_grid = tuple(best.player_grid)
        e_grid = tuple(best.enemy_grid)
        siege_slot = int(best.siege_slot)
        p_now, p_init = int(self._live_p_last), max(1, int(self._live_p_init))
        e_now, e_init = int(self._live_e_last), max(1, int(self._live_e_init))
        p_ratio = p_now / float(p_init)
        e_ratio = e_now / float(e_init)
        now_ts = time.monotonic()
        prev_ratios = getattr(self, "_last_live_sim_ratios", None)
        if (
            self.last_live_update is not None
            and p_now > 0
            and e_now > 0
            and prev_ratios is not None
            and abs(p_ratio - prev_ratios[0]) < 0.01
            and abs(e_ratio - prev_ratios[1]) < 0.01
            and (now_ts - getattr(self, "_last_live_sim_ts", 0.0)) < 2.5
        ):
            return
        self._last_live_sim_ts = now_ts
        self._last_live_sim_ratios = (p_ratio, e_ratio)
        self._live_sim_busy = True

        def _worker():
            lower_current_thread_priority()
            try:
                upd = simulate_live_battle_state(
                    p_grid,
                    e_grid,
                    player_power_now=p_now,
                    player_power_init=p_init,
                    enemy_power_now=e_now,
                    enemy_power_init=e_init,
                    siege_slot=siege_slot,
                    n_simulations=3_000,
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
        try:
            if self.root.winfo_viewable():
                self._render_outcome_banner()
        except Exception:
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
        self._cancel_keybind_capture()
        auto_save = (
            bool(self.auto_save_logs_var.get())
            if hasattr(self, "auto_save_logs_var")
            else bool(self.settings.get("auto_save_logs", False))
        )
        auto_save_error = ""
        if auto_save:
            try:
                target_dir = self._effective_log_dir()
                target_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                target_path = target_dir / f"vaalbattles_session_{stamp}.json"
                if self.save_session_log(path=target_path) is not None:
                    self._on_close()
                    return
                auto_save_error = "Auto-save failed. Choose another folder or quit without saving."
            except OSError:
                auto_save_error = "Auto-save folder could not be created. Choose another location or quit without saving."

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
            body, text=auto_save_error, bg=t.panel, fg=t.red, font=("Segoe UI", 9),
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
            btn = RoundedButton(
                actions, label, command, t, primary=primary, compact=True,
                radius=7, font_size=9, padx=10, pady=4, outer_bg=actions.cget("bg"),
            )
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
        tick_job = getattr(self, "_tick_job", None)
        if tick_job is not None:
            self._tick_job = None
            try:
                self.root.after_cancel(tick_job)
            except tk.TclError:
                pass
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
        self._circle_photo_cache.clear()
        self._card_photo_cache.clear()
        self._canvas_photos.clear()
        self._roster_photos.clear()
        self.overlay.destroy()
        clear_window_taskbar_identity(self.root)
        self.root.destroy()
