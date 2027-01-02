"""VaalBattles themes, VaalAuras ornate chrome, header banners, and dark window styling."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from functools import lru_cache
import sys
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageDraw, ImageOps, ImageTk

from vb_assets import open_asset_image, resolve_asset
from vb_config import APP_DIR, DATA_DIR
from vb_troops import ARTWORK_REL

TRANSPARENT_KEY = "#010203"
APP_THEME_NAMES: tuple[str, ...] = ("Vaal", "Divinity", "Abyssal", "Kalguuran", "Modern")
DEFAULT_APP_THEME = "Vaal"


@dataclass(frozen=True)
class AppTheme:
    """Color palette and brand asset configuration ported from VaalAuras."""

    name: str
    bg: str
    panel: str
    panel_2: str
    panel_3: str
    line: str
    panel_border: str
    panel_glow: str
    text: str
    muted: str
    accent: str
    accent_hi: str
    primary: str
    primary_hover: str
    primary_border: str
    primary_fg: str
    btn_hover: str
    btn_border: str
    green: str
    red: str
    blue: str
    gold: str
    ink: str
    rail_bar: str
    rail_edge: str
    section_glyph: str
    title_font: str
    logo_file: str
    wordmark_file: str
    header_file: str | None
    ornament_atlas: str | None = None
    ornament_row: int = 0
    header_tile_start: float = 0.42


APP_THEMES: dict[str, AppTheme] = {
    "Vaal": AppTheme(
        name="Vaal",
        bg="#100d0e",
        panel="#1b1516",
        panel_2="#231a1b",
        panel_3="#302224",
        line="#423034",
        panel_border="#5a3b3f",
        panel_glow="#9a4147",
        text="#f4e7d8",
        muted="#bba7a0",
        accent="#c6a373",
        accent_hi="#ebc896",
        primary="#792d35",
        primary_hover="#9a4147",
        primary_border="#b55d59",
        primary_fg="#f4e7d8",
        btn_hover="#493337",
        btn_border="#4c3539",
        green="#8bc29e",
        red="#ec847c",
        blue="#7eabef",
        gold="#f0c869",
        ink="#110d0f",
        rail_bar="#792d35",
        rail_edge="#c6a373",
        section_glyph="\u25c6",
        title_font="Georgia",
        logo_file="vaalauras_logo.png",
        wordmark_file="vaalbattles_wordmark.png",
        header_file="vaalauras_header_vaal.png",
        ornament_atlas="vaalauras_overlay_ornaments.png",
        ornament_row=0,
        header_tile_start=1020.5 / 1411.0,
    ),
    "Divinity": AppTheme(
        name="Divinity",
        bg="#120d08",
        panel="#1d150e",
        panel_2="#261c13",
        panel_3="#36271a",
        line="#5e4428",
        panel_border="#8a6539",
        panel_glow="#f0cf82",
        text="#fdf4df",
        muted="#cbb592",
        accent="#e3bc68",
        accent_hi="#fff0c4",
        primary="#7c5210",
        primary_hover="#996719",
        primary_border="#f0cf82",
        primary_fg="#fffbf0",
        btn_hover="#4a3622",
        btn_border="#705232",
        green="#9bd190",
        red="#ea806d",
        blue="#8ebfe8",
        gold="#ffe082",
        ink="#110c07",
        rail_bar="#966a22",
        rail_edge="#fae3b2",
        section_glyph="\u2726",
        title_font="Georgia",
        logo_file="vaalauras_logo_divinity.png",
        wordmark_file="vaalbattles_wordmark_divinity.png",
        header_file="vaalauras_header_divinity.png",
        ornament_atlas="vaalauras_overlay_ornaments.png",
        ornament_row=1,
    ),
    "Abyssal": AppTheme(
        name="Abyssal",
        bg="#0a0d08",
        panel="#12170e",
        panel_2="#192114",
        panel_3="#232f1c",
        line="#384d27",
        panel_border="#557d33",
        panel_glow="#8fe640",
        text="#edf6e2",
        muted="#9db38a",
        accent="#93e03f",
        accent_hi="#d8ff96",
        primary="#245210",
        primary_hover="#337018",
        primary_border="#8ee040",
        primary_fg="#f4fce8",
        btn_hover="#2e4124",
        btn_border="#466131",
        green="#9ce868",
        red="#eb7c70",
        blue="#7ac4d9",
        gold="#d6f067",
        ink="#090d07",
        rail_bar="#316318",
        rail_edge="#c8f288",
        section_glyph="\u2756",
        title_font="Georgia",
        logo_file="vaalauras_logo_abyssal.png",
        wordmark_file="vaalbattles_wordmark_abyssal.png",
        header_file="vaalauras_header_abyssal.png",
        ornament_atlas="vaalauras_abyssal_kalguuran_ornaments.png",
        ornament_row=0,
    ),
    "Kalguuran": AppTheme(
        name="Kalguuran",
        bg="#090c11",
        panel="#10151e",
        panel_2="#161d29",
        panel_3="#1f293a",
        line="#2e4461",
        panel_border="#456f9e",
        panel_glow="#5cc8ff",
        text="#eaf4ff",
        muted="#93abc4",
        accent="#62c6ff",
        accent_hi="#cef0ff",
        primary="#184f86",
        primary_hover="#2268ad",
        primary_border="#66ccff",
        primary_fg="#f2f9ff",
        btn_hover="#293a54",
        btn_border="#3a577a",
        green="#74d4aa",
        red="#ec8080",
        blue="#72c6ff",
        gold="#a5deff",
        ink="#080b10",
        rail_bar="#184f86",
        rail_edge="#bce8ff",
        section_glyph="\u25c8",
        title_font="Georgia",
        logo_file="vaalauras_logo_kalguuran.png",
        wordmark_file="vaalbattles_wordmark_kalguuran.png",
        header_file="vaalauras_header_kalguuran.png",
        ornament_atlas="vaalauras_abyssal_kalguuran_ornaments.png",
        ornament_row=1,
    ),
    "Modern": AppTheme(
        name="Modern",
        bg="#0b0c0f",
        panel="#111317",
        panel_2="#16181e",
        panel_3="#1e2028",
        line="#252730",
        panel_border="#2c2e38",
        panel_glow="#d63846",
        text="#f2f3f6",
        muted="#8d929e",
        accent="#ea5462",
        accent_hi="#ff8a94",
        primary="#a92332",
        primary_hover="#c93142",
        primary_border="#f26371",
        primary_fg="#fff7f8",
        btn_hover="#282b35",
        btn_border="#333642",
        green="#5cd69a",
        red="#f26874",
        blue="#6ba8f5",
        gold="#f5c66b",
        ink="#090a0d",
        rail_bar="#c93142",
        rail_edge="#ff808c",
        section_glyph="\u25aa",
        title_font="Segoe UI",
        logo_file="vaalauras_logo_modern.png",
        wordmark_file="vaalbattles_wordmark_modern.png",
        header_file=None,
        ornament_atlas=None,
    ),
}


def get_theme(name: str | None) -> AppTheme:
    return APP_THEMES.get(name or DEFAULT_APP_THEME, APP_THEMES[DEFAULT_APP_THEME])


def hex_to_rgba(hex_color: str, alpha: int = 255) -> tuple[int, int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha)


def apply_ttk_theme(widget: tk.Misc, theme: AppTheme) -> None:
    """Style ttk scrollbars with the active theme (matching VaalAuras) instead of native Windows white."""
    try:
        style = ttk.Style(widget)
        if style.theme_use() != "clam":
            style.theme_use("clam")
        for style_name in ("VaalBattles.Vertical.TScrollbar", "Vertical.TScrollbar"):
            style.layout(
                style_name,
                [
                    (
                        "Vertical.Scrollbar.trough",
                        {
                            "sticky": "ns",
                            "children": [
                                ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"}),
                            ],
                        },
                    )
                ],
            )
            style.configure(
                style_name,
                background=theme.panel_3,
                troughcolor=theme.panel,
                arrowcolor=theme.accent,
                bordercolor=theme.panel_border,
                lightcolor=theme.panel_border,
                darkcolor=theme.panel_border,
                gripcount=0,
                width=9,
                relief="flat",
            )
            style.map(
                style_name,
                background=[("pressed", theme.accent_hi), ("active", theme.panel_border)],
            )
    except Exception:
        pass


def optimize_window_resize(window: tk.Misc) -> None:
    """Clear Win32 CS_HREDRAW|CS_VREDRAW on Tk window classes so live resizing only paints exposed strips."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            get_cls = user32.GetClassLongPtrW
            set_cls = user32.SetClassLongPtrW
            get_cls.restype = ctypes.c_size_t
            set_cls.restype = ctypes.c_size_t
            get_cls.argtypes = [ctypes.c_void_p, ctypes.c_int]
            set_cls.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]
        else:
            get_cls = user32.GetClassLongW
            set_cls = user32.SetClassLongW
            get_cls.restype = ctypes.c_uint32
            set_cls.restype = ctypes.c_uint32
            get_cls.argtypes = [ctypes.c_void_p, ctypes.c_int]
            set_cls.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32]
        hwnds: list[int] = []
        try:
            frame_id = window.wm_frame()
            if frame_id:
                hwnds.append(int(frame_id, 16))
        except Exception:
            pass
        root_id = window.winfo_id()
        if root_id:
            hwnds.append(int(root_id))
            parent_id = user32.GetParent(root_id)
            if parent_id and parent_id not in hwnds:
                hwnds.append(int(parent_id))
        for child in window.winfo_children():
            if child.winfo_exists():
                cid = child.winfo_id()
                if cid:
                    hwnds.append(int(cid))
                    break
        gcl_style = -26
        redraw_bits = 0x0003  # CS_VREDRAW | CS_HREDRAW
        for hw in hwnds:
            style = get_cls(hw, gcl_style)
            if style & redraw_bits:
                set_cls(hw, gcl_style, style & ~redraw_bits)
    except Exception:
        pass


def apply_dark_titlebar(window: tk.Misc, theme: AppTheme):
    """Apply Windows 11 dark titlebar + matching caption/border color and fast Win32 resize flags."""
    if sys.platform != "win32":
        return
    try:
        window.update_idletasks()
        optimize_window_resize(window)
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        dwmapi = ctypes.windll.dwmapi
        dark = ctypes.c_int(1)
        for attr in (20, 19):
            dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark))
        r, g, b, _ = hex_to_rgba(theme.bg)
        colorref = ctypes.c_uint32(r | (g << 8) | (b << 16))
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(colorref), ctypes.sizeof(colorref))
    except Exception:
        pass


@lru_cache(maxsize=24)
def load_artwork(filename: str) -> Image.Image | None:
    asset = resolve_asset(f"{ARTWORK_REL}/{filename}", APP_DIR, DATA_DIR)
    if not asset:
        return None
    try:
        with open_asset_image(asset) as im:
            return im.convert("RGBA")
    except OSError:
        return None


@lru_cache(maxsize=16)
def render_uniform_wordmark(filename: str, target_letter_h: int = 28) -> Image.Image | None:
    """Crop transparent margins and scale every theme's wordmark to an identical visible letter height."""
    wm = load_artwork(filename)
    if wm is None:
        return None
    rgba = wm.convert("RGBA")
    bb_any = rgba.getbbox()
    if bb_any is None:
        return rgba
    trimmed = rgba.crop(bb_any)
    # Measure solid glyph stroke height (alpha >= 96) so soft outer glows never shrink one theme vs another
    bb_core = rgba.getchannel("A").point(lambda p: 255 if p >= 96 else 0).getbbox()
    core_h = (bb_core[3] - bb_core[1]) if bb_core is not None else trimmed.height
    scale = float(target_letter_h) / max(1.0, float(core_h))
    out_w = max(1, int(round(trimmed.width * scale)))
    out_h = max(1, int(round(trimmed.height * scale)))
    return trimmed.resize((out_w, out_h), Image.Resampling.LANCZOS)


def render_header_backdrop(theme: AppTheme, width: int, height: int) -> Image.Image:
    """Render a clean themed dark header backdrop stretched smoothly to (width, height)."""
    base = Image.new("RGBA", (max(1, width), max(1, height)), hex_to_rgba(theme.panel))
    if not theme.header_file:
        # Sleek gradient for Modern theme
        draw = ImageDraw.Draw(base)
        r0, g0, b0, _ = hex_to_rgba(theme.panel_2)
        r1, g1, b1, _ = hex_to_rgba(theme.bg)
        for y in range(height):
            t = y / max(1, height - 1)
            col = (int(r0 + (r1 - r0) * t), int(g0 + (g1 - g0) * t), int(b0 + (b1 - b0) * t), 255)
            draw.line([(0, y), (width, y)], fill=col)
        return base

    master = load_artwork(theme.header_file)
    if master is None:
        return base
    # Crop the ornate atmospheric tail beyond the VaalAuras wordmark so we paint our own crisp VaalBattles title!
    tail_x = max(1, min(master.width - 64, int(round(master.width * theme.header_tile_start))))
    tail = master.crop((tail_x, 0, master.width, master.height))
    scaled_w = max(1, int(round(tail.width * height / max(1, tail.height))))
    tile = tail.resize((scaled_w, height), Image.Resampling.LANCZOS)
    tile_mirror = ImageOps.mirror(tile)
    cursor = 0
    flip = False
    while cursor < width:
        chunk = tile_mirror if flip else tile
        base.paste(chunk, (cursor, 0))
        cursor += chunk.width
        flip = not flip
    # Smooth left-side dark scrim behind title/subtitle + general atmospheric vignette (1D row stretched vertically).
    # Clamp scrim_end in absolute px so pre-rendering at 2560px doesn't darken the entire default window.
    scrim_end = min(max(1, int(width * 0.44)), 520)
    row_alpha = bytearray(width * 4)
    for x in range(width):
        a = int(round(178 - 72 * (x / float(scrim_end)))) if x < scrim_end else 106
        row_alpha[x * 4 + 3] = a
    shade_row = Image.frombytes("RGBA", (width, 1), bytes(row_alpha))
    shade = shade_row.resize((width, height), Image.Resampling.NEAREST)
    return Image.alpha_composite(base, shade)


def build_ornament_rail(parent: tk.Misc, theme: AppTheme, *, height: int = 6) -> tk.Widget:
    """Create a themed embossed metal ornament rail (quiet 1px hairline for Modern)."""
    if not theme.ornament_atlas:
        return tk.Frame(parent, bg=theme.line, height=1)

    atlas = load_artwork(theme.ornament_atlas)
    if atlas is None:
        return tk.Frame(parent, bg=theme.rail_bar, height=max(3, height // 2))

    canvas = tk.Canvas(parent, height=height, bg=theme.rail_bar, bd=0, highlightthickness=0)
    size = atlas.height // 2
    tile_src = atlas.crop((0, size * theme.ornament_row, size, size * theme.ornament_row + size // 4))
    state = {"w": 0, "photo": None}

    def _redraw(event=None):
        w = max(1, event.width if event else canvas.winfo_width())
        # Pre-render horizontally tiled metal rail wide once so resizing never re-runs PIL.
        if w <= state["w"]:
            return
        target_w = max(w, 2560)
        state["w"] = target_w
        canvas.delete("all")
        tw = max(1, int(round(tile_src.width * height / max(1, tile_src.height))))
        tile = tile_src.resize((tw, height), Image.Resampling.LANCZOS)
        strip = Image.new("RGBA", (target_w, height), hex_to_rgba(theme.rail_bar))
        x = 0
        while x < target_w:
            strip.paste(tile, (x, 0))
            x += tw
        photo = ImageTk.PhotoImage(strip, master=canvas)
        state["photo"] = photo
        canvas._rail_photo = photo
        canvas.create_image(0, 0, image=photo, anchor="nw")

    canvas.bind("<Configure>", _redraw)
    return canvas


def styled_button(
    parent: tk.Misc,
    text: str,
    command,
    theme: AppTheme,
    *,
    primary: bool = False,
    padx: int = 12,
    pady: int = 5,
    font_size: int = 9,
) -> tk.Button:
    """Create a crisp VaalAuras-themed flat button with hover feedback."""
    bg = theme.primary if primary else theme.panel_3
    fg = theme.primary_fg if primary else theme.text
    hover = theme.primary_hover if primary else theme.btn_hover
    border = theme.primary_border if primary else theme.btn_border
    btn = tk.Button(
        parent,
        text=text,
        command=command,
        bg=bg,
        fg=fg,
        activebackground=hover,
        activeforeground=fg,
        relief="flat",
        bd=0,
        highlightthickness=1,
        highlightbackground=border,
        highlightcolor=theme.accent,
        padx=padx,
        pady=pady,
        cursor="hand2",
        font=("Segoe UI", font_size, "bold" if primary else "normal"),
    )
    btn.bind("<Enter>", lambda _e: btn.configure(bg=hover))
    btn.bind("<Leave>", lambda _e: btn.configure(bg=bg))
    return btn
