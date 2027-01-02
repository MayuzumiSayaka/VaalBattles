"""Reusable Vaal design-system primitives for VaalBattles (Tkinter + 4x PIL + zero-alloc 60fps + zero-tear)."""

from __future__ import annotations

from contextlib import contextmanager
import atexit
import ctypes
from functools import lru_cache
import math
import sys
import time
import tkinter as tk
from tkinter import font as tkfont

try:
    import _tkinter
except ImportError:
    _tkinter = None

from PIL import Image, ImageDraw

from vb_assets import open_asset_image, resolve_asset
from vb_config import APP_DIR, DATA_DIR
from vb_theme import APP_THEMES, APP_THEME_NAMES, AppTheme, hex_to_rgba
from vb_troops import ARTWORK_REL

try:
    from PIL import ImageTk
except ImportError:
    ImageTk = None

_HIRES_TIMER_REFS: int = 0


def acquire_hires_timer() -> bool:
    """Ref-counted Windows 1ms timer resolution so 8ms/120fps animations don't quantize to 32fps."""
    global _HIRES_TIMER_REFS
    if sys.platform != "win32":
        return False
    if _HIRES_TIMER_REFS == 0:
        try:
            if ctypes.windll.winmm.timeBeginPeriod(1) != 0:
                return False
        except Exception:
            return False
    _HIRES_TIMER_REFS += 1
    return True


def release_hires_timer() -> None:
    """Release one reference to Windows 1ms timer resolution."""
    global _HIRES_TIMER_REFS
    if sys.platform != "win32" or _HIRES_TIMER_REFS <= 0:
        return
    _HIRES_TIMER_REFS -= 1
    if _HIRES_TIMER_REFS == 0:
        try:
            ctypes.windll.winmm.timeEndPeriod(1)
        except Exception:
            pass


if sys.platform == "win32":
    def _cleanup_hires_timer():
        global _HIRES_TIMER_REFS
        if _HIRES_TIMER_REFS > 0:
            _HIRES_TIMER_REFS = 0
            try:
                ctypes.windll.winmm.timeEndPeriod(1)
            except Exception:
                pass

    atexit.register(_cleanup_hires_timer)
    try:
        _WIN32_REDRAW_WINDOW = ctypes.windll.user32.RedrawWindow
        _WIN32_REDRAW_WINDOW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
        _WIN32_REDRAW_WINDOW.restype = ctypes.c_int
    except Exception:
        _WIN32_REDRAW_WINDOW = None
else:
    _WIN32_REDRAW_WINDOW = None

_UI_CORNERS = "rounded"  # "rounded" | "square"
_FONT_CACHE: dict[tuple[int, str, int, str], tkfont.Font] = {}
_CORNER_PHOTO_CACHE: dict[tuple, tuple] = {}
_ROOT_CLEANUP_BOUND: set[int] = set()
_FROZEN_HWNDS: dict[int, int] = {}
_FROZEN_ROOTS: dict[int, int] = {}

_WM_SETREDRAW = 0x000B
_RDW_INVALIDATE = 0x0001
_RDW_ERASE = 0x0004
_RDW_ALLCHILDREN = 0x0080
_RDW_UPDATENOW = 0x0100


def set_ui_corners(mode: str | None) -> str:
    """Set global corner mode ('rounded' or 'square') applied across every widget, frame, icon, and overlay."""
    global _UI_CORNERS
    _UI_CORNERS = "square" if str(mode or "").strip().lower() == "square" else "rounded"
    return _UI_CORNERS


def get_ui_corners() -> str:
    return _UI_CORNERS


def is_rounded_ui() -> bool:
    return _UI_CORNERS != "square"


def ui_radius(radius: int | float, *, capsule: bool = False) -> int:
    """Resolve effective corner radius respecting global rounded/square corner mode."""
    if _UI_CORNERS == "square":
        return 0
    return max(0, int(round(radius)))


def _resolve_root(master: tk.Misc | None = None):
    top = None
    if master is not None and hasattr(master, "tk"):
        try:
            if master.winfo_exists():
                top = master.winfo_toplevel()
                while top is not None and getattr(top, "master", None) is not None:
                    top = top.master
        except Exception:
            top = None
    return top if top is not None else getattr(tk, "_default_root", None)


def _bind_root_cache_cleanup(top) -> int:
    if top is None:
        return 0
    rid = id(top)
    if rid not in _ROOT_CLEANUP_BOUND:
        _ROOT_CLEANUP_BOUND.add(rid)

        def _cleanup(ev, target_id=rid):
            if ev.widget is top:
                _ROOT_CLEANUP_BOUND.discard(target_id)
                for k in [k for k in _FONT_CACHE if k[0] == target_id]:
                    _FONT_CACHE.pop(k, None)
                for k in [k for k in _CORNER_PHOTO_CACHE if k[0] == target_id]:
                    _CORNER_PHOTO_CACHE.pop(k, None)

        try:
            top.bind("<Destroy>", _cleanup, add="+")
        except tk.TclError:
            _ROOT_CLEANUP_BOUND.discard(rid)
    return rid


def _get_font(family: str, size: int, weight: str = "normal", master: tk.Misc | None = None) -> tkfont.Font:
    top = _resolve_root(master)
    rid = _bind_root_cache_cleanup(top)
    key = (rid, family, int(size), weight)
    f = _FONT_CACHE.get(key)
    if f is not None:
        try:
            f.measure("A")
            return f
        except tk.TclError:
            _FONT_CACHE.pop(key, None)
    if len(_FONT_CACHE) > 96:
        _FONT_CACHE.clear()
    f = tkfont.Font(root=top, family=family, size=int(size), weight=weight)
    _FONT_CACHE[key] = f
    return f


@contextmanager
def freeze_redraw(widget: tk.Misc | None):
    """Re-entrant Win32 WM_SETREDRAW guard for atomic bulk widget updates without partial-paint flashes."""
    if sys.platform != "win32" or widget is None:
        yield
        return
    hwnd = 0
    top_id = 0
    is_top = False
    try:
        if widget.winfo_exists() and widget.winfo_viewable():
            hwnd = int(widget.winfo_id())
            top = widget.winfo_toplevel()
            top_id = id(top)
            is_top = (widget is top)
    except Exception:
        hwnd = 0
    if not hwnd:
        yield
        return
    if (not is_top and _FROZEN_ROOTS.get(top_id, 0) > 0) or _FROZEN_HWNDS.get(hwnd, 0) > 0:
        _FROZEN_HWNDS[hwnd] = _FROZEN_HWNDS.get(hwnd, 0) + 1
        try:
            yield
        finally:
            rem = _FROZEN_HWNDS.get(hwnd, 1) - 1
            if rem <= 0:
                _FROZEN_HWNDS.pop(hwnd, None)
            else:
                _FROZEN_HWNDS[hwnd] = rem
        return
    user32 = ctypes.windll.user32
    _FROZEN_HWNDS[hwnd] = 1
    if is_top:
        _FROZEN_ROOTS[top_id] = _FROZEN_ROOTS.get(top_id, 0) + 1
    try:
        user32.SendMessageW(hwnd, _WM_SETREDRAW, 0, 0)
    except Exception:
        _FROZEN_HWNDS.pop(hwnd, None)
        if is_top:
            rem_r = _FROZEN_ROOTS.get(top_id, 1) - 1
            if rem_r <= 0:
                _FROZEN_ROOTS.pop(top_id, None)
            else:
                _FROZEN_ROOTS[top_id] = rem_r
        yield
        return
    try:
        yield
    finally:
        _FROZEN_HWNDS.pop(hwnd, None)
        if is_top:
            rem_r = _FROZEN_ROOTS.get(top_id, 1) - 1
            if rem_r <= 0:
                _FROZEN_ROOTS.pop(top_id, None)
            else:
                _FROZEN_ROOTS[top_id] = rem_r
        try:
            if widget.winfo_exists():
                widget.update_idletasks()
            user32.SendMessageW(hwnd, _WM_SETREDRAW, 1, 0)
            user32.RedrawWindow(
                hwnd, None, None,
                _RDW_ERASE | _RDW_INVALIDATE | _RDW_ALLCHILDREN | _RDW_UPDATENOW,
            )
        except Exception:
            try:
                user32.SendMessageW(hwnd, _WM_SETREDRAW, 1, 0)
            except Exception:
                pass


class TearFreeCanvasScroller:
    """High-FPS smooth-gliding Canvas vertical scroller with targeted Win32 dirty-strip paint (zero tearing)."""

    def __init__(self, canvas: tk.Canvas, scrollbar: tk.Widget | None = None, *, wheel_units: int = 2, frame_ms: int = 8):
        self.canvas = canvas
        self.scrollbar = scrollbar
        self._wheel_units = max(1, int(wheel_units))
        self._frame_ms = max(1, int(frame_ms))
        self._orig_yview = canvas.yview
        self._pending_moveto = None
        self._pending_units = 0
        self._pending_pages = 0
        self._flushing = False
        self._job = None
        self._glide_job = None
        self._glide_target: float | None = None
        self._glide_last_t = 0.0
        self._glide_hires = False
        self._in_glide_step = False
        self._last_paint = 0.0
        canvas.yview = self.yview
        if scrollbar is not None:
            try:
                scrollbar.configure(command=self.yview)
            except tk.TclError:
                pass
        canvas.bind("<Destroy>", self._on_destroy, add="+")

    def _on_destroy(self, event):
        if event.widget is self.canvas:
            self.cancel()
            self._orig_yview = None

    def _set_glide_hires(self, active: bool):
        if active == self._glide_hires:
            return
        self._glide_hires = active
        if active:
            acquire_hires_timer()
        else:
            release_hires_timer()

    def _cancel_glide(self):
        job = self._glide_job
        self._glide_job = None
        self._glide_target = None
        self._set_glide_hires(False)
        if job is not None:
            try:
                self.canvas.after_cancel(job)
            except tk.TclError:
                pass

    def cancel(self):
        self._cancel_glide()
        job = self._job
        self._job = None
        self._pending_moveto = None
        self._pending_units = 0
        self._pending_pages = 0
        if job is not None:
            try:
                self.canvas.after_cancel(job)
            except tk.TclError:
                pass

    def _has_pending(self) -> bool:
        return self._pending_moveto is not None or bool(self._pending_units) or bool(self._pending_pages)

    def _sync_windows_paint(self):
        if _WIN32_REDRAW_WINDOW is None or _tkinter is None:
            return
        if not self.canvas.winfo_exists() or not self.canvas.winfo_viewable():
            return
        _WIN32_REDRAW_WINDOW(self.canvas.winfo_id(), None, None, _RDW_UPDATENOW | _RDW_ALLCHILDREN)
        tk_app = self.canvas.tk
        flags = _tkinter.WINDOW_EVENTS | _tkinter.DONT_WAIT
        for _ in range(256):
            if not tk_app.dooneevent(flags):
                break
        if self.canvas.winfo_exists():
            self.canvas.update_idletasks()

    def _flush(self, *, _from_timer: bool = False):
        job = self._job
        self._job = None
        if job is not None and not _from_timer:
            try:
                self.canvas.after_cancel(job)
            except tk.TclError:
                pass
        if self._flushing or self._orig_yview is None or not self.canvas.winfo_exists():
            return
        moveto = self._pending_moveto
        units = self._pending_units
        pages = self._pending_pages
        self._pending_moveto = None
        self._pending_units = 0
        self._pending_pages = 0
        if moveto is None and not units and not pages:
            return
        started = time.perf_counter()
        self._flushing = True
        try:
            if moveto is not None:
                self._orig_yview("moveto", moveto)
            if pages:
                self._orig_yview("scroll", pages, "pages")
            if units:
                self._orig_yview("scroll", units, "units")
            self.canvas.update_idletasks()
            self._sync_windows_paint()
        except tk.TclError:
            return
        finally:
            self._last_paint = time.perf_counter()
            self._flushing = False
        if self._has_pending() and self._job is None and self.canvas.winfo_exists():
            paint_ms = (self._last_paint - started) * 1000.0
            delay = max(1, int(round(self._frame_ms - paint_ms)))
            self._job = self.canvas.after(delay, self._flush_from_timer)

    def _flush_from_timer(self):
        self._flush(_from_timer=True)

    def yview(self, *args):
        if self._orig_yview is None:
            return None
        if not args:
            return self._orig_yview()
        if not self.canvas.winfo_exists():
            return None
        if not self._in_glide_step:
            self._cancel_glide()
        cmd = args[0]
        if cmd == "moveto" and len(args) >= 2:
            self._pending_moveto = args[1]
            self._pending_units = 0
            self._pending_pages = 0
        elif cmd == "scroll" and len(args) >= 3:
            delta = int(args[1])
            if args[2] == "pages":
                self._pending_pages += delta
            else:
                self._pending_units += delta
        else:
            return self._orig_yview(*args)
        if self._flushing:
            return None
        elapsed_ms = (time.perf_counter() - self._last_paint) * 1000.0
        if elapsed_ms >= self._frame_ms and self._job is None:
            self._flush()
        elif self._job is None and self.canvas.winfo_exists():
            wait = max(1, int(round(self._frame_ms - elapsed_ms)))
            self._job = self.canvas.after(wait, self._flush_from_timer)
        return None

    _atomic_yview = yview

    def _step_glide(self, *, first_tick: bool = False):
        self._glide_job = None
        if self._orig_yview is None or not self.canvas.winfo_exists() or self._glide_target is None:
            self._glide_target = None
            self._set_glide_hires(False)
            return
        try:
            lo, hi = self._orig_yview()
        except tk.TclError:
            self._glide_target = None
            self._set_glide_hires(False)
            return
        total_h = getattr(self, "_glide_total_h", 0.0)
        if first_tick or total_h <= 1.0:
            bbox = self.canvas.bbox("all")
            total_h = max(1.0, float(bbox[3] - bbox[1])) if bbox else 1000.0
            self._glide_total_h = total_h
        max_lo = max(0.0, 1.0 - (hi - lo))
        target = max(0.0, min(max_lo, self._glide_target))
        self._glide_target = target
        diff = target - lo
        now = time.perf_counter()
        if abs(diff) * total_h <= 1.25:
            next_pos = target
            done = True
        else:
            dt = max(0.004, min(0.04, now - self._glide_last_t))
            alpha = 0.30 if first_tick else (1.0 - math.exp(-dt * 26.0))
            step = diff * min(1.0, max(0.20, alpha))
            min_step = 1.0 / total_h
            if abs(step) < min_step:
                step = min_step if diff > 0 else -min_step
            next_pos = lo + step
            if (diff > 0 and next_pos >= target) or (diff < 0 and next_pos <= target):
                next_pos = target
                done = True
            else:
                done = False
        self._glide_last_t = now
        self._in_glide_step = True
        try:
            self.yview("moveto", next_pos)
        finally:
            self._in_glide_step = False
        if done:
            self._glide_target = None
            self._set_glide_hires(False)
        elif self.canvas.winfo_exists():
            self._glide_job = self.canvas.after(8, self._step_glide)
        else:
            self._set_glide_hires(False)

    def wheel(self, event, *, enabled: bool = True):
        if not enabled or self._orig_yview is None or not self.canvas.winfo_exists():
            return
        delta = getattr(event, "delta", 0)
        if not delta:
            return
        direction = -1 if delta > 0 else 1
        if self.canvas.winfo_viewable():
            try:
                lo, hi = self._orig_yview()
            except tk.TclError:
                return
            max_lo = max(0.0, 1.0 - (hi - lo))
            if max_lo <= 0.0001:
                return
            bbox = self.canvas.bbox("all")
            total_h = max(1.0, float(bbox[3] - bbox[1])) if bbox else 1000.0
            px = float(direction) * max(48.0, float(self._wheel_units) * 34.0)
            base = self._glide_target if self._glide_target is not None else lo
            self._glide_target = max(0.0, min(max_lo, base + px / total_h))
            if self._glide_job is None:
                self._set_glide_hires(True)
                self._glide_last_t = time.perf_counter()
                self._step_glide(first_tick=True)
            return
        self._cancel_glide()
        self.yview("scroll", direction * self._wheel_units, "units")


def ease_out_cubic(t: float) -> float:
    x = max(0.0, min(1.0, float(t)))
    return 1.0 - (1.0 - x) ** 3


def mix_hex(color_a: str, color_b: str, weight: float) -> str:
    """Linearly blend two #rrggbb colors; weight=0 returns color_a, weight=1 returns color_b."""
    t = max(0.0, min(1.0, float(weight)))
    ra, ga, ba, _ = hex_to_rgba(color_a)
    rb, gb, bb, _ = hex_to_rgba(color_b)
    r = round(ra + (rb - ra) * t)
    g = round(ga + (gb - ga) * t)
    b = round(ba + (bb - ba) * t)
    return f"#{r:02x}{g:02x}{b:02x}"


def fmt_win_pct(value: float, *, is_fraction: bool = True) -> str:
    """Format win percentage cleanly: 100% and 0% without .0, one decimal strictly between 0.1% and 99.9%."""
    pct = max(0.0, min(100.0, float(value) * (100.0 if is_fraction else 1.0)))
    rounded = round(pct, 1)
    if rounded >= 100.0:
        return "100%"
    if rounded <= 0.0:
        return "0%"
    return f"{rounded:.1f}%"


@lru_cache(maxsize=32)
def load_theme_logo_icon(theme_name: str, size: int) -> Image.Image | None:
    """Load the static transparent eye/emblem PNG for a theme (no animation, crisp LANCZOS)."""
    spec = APP_THEMES.get(theme_name)
    if spec is None or not spec.logo_file:
        return None
    rel = f"{ARTWORK_REL}/{spec.logo_file}"
    path = resolve_asset(rel, DATA_DIR, APP_DIR)
    if not path:
        return None
    try:
        with open_asset_image(path) as src:
            img = src.convert("RGBA")
        bbox = img.getbbox()
        if bbox:
            img = img.crop(bbox)
        if theme_name == "Modern":
            from PIL import ImageEnhance
            img = ImageEnhance.Brightness(img).enhance(1.22)
        return img.resize((size, size), Image.Resampling.LANCZOS)
    except Exception:
        return None


@lru_cache(maxsize=160)
def render_vector_icon(name: str, size: int, color: str) -> Image.Image:
    """Render a crisp 4x-supersampled transparent RGBA vector icon."""
    aa = 4
    s = max(12, int(size)) * aa
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    ink = hex_to_rgba(color, 255)
    cx = s / 2.0
    cy = s / 2.0
    w = max(3, round(s * 0.095))
    if name == "crosshair":
        r = s * 0.30
        tick_in = r * 0.55
        tick_out = s * 0.45
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=ink, width=w)
        draw.line([(cx - tick_out, cy), (cx - tick_in, cy)], fill=ink, width=w)
        draw.line([(cx + tick_in, cy), (cx + tick_out, cy)], fill=ink, width=w)
        draw.line([(cx, cy - tick_out), (cx, cy - tick_in)], fill=ink, width=w)
        draw.line([(cx, cy + tick_in), (cx, cy + tick_out)], fill=ink, width=w)
        dot_r = max(2, round(s * 0.065))
        draw.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=ink)
    elif name == "settings":
        r_out = s * 0.34
        r_in = s * 0.24
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            tx = cx + math.cos(rad) * r_out
            ty = cy + math.sin(rad) * r_out
            tr = s * 0.085
            draw.ellipse((tx - tr, ty - tr, tx + tr, ty + tr), fill=ink)
        draw.ellipse((cx - r_in, cy - r_in, cx + r_in, cy + r_in), outline=ink, width=w)
        r_core = s * 0.11
        draw.ellipse((cx - r_core, cy - r_core, cx + r_core, cy + r_core), fill=(0, 0, 0, 0))
    elif name == "log":
        # Crisp battle log scroll/list document icon
        pad_x = s * 0.18
        pad_y = s * 0.14
        draw.rounded_rectangle(
            (pad_x, pad_y, s - pad_x, s - pad_y),
            radius=max(2, round(s * 0.09)),
            outline=ink,
            width=w,
        )
        lx0, lx1 = s * 0.33, s * 0.67
        lw = max(2, round(s * 0.08))
        for fy in (0.37, 0.52, 0.67):
            y = s * fy
            draw.line([(lx0, y), (lx1 if fy < 0.65 else s * 0.57, y)], fill=ink, width=lw)
    elif name == "book":
        # Crisp open guide book icon (left page + right page + center spine)
        lw = max(2, round(s * 0.085))
        draw.line([(cx, s * 0.27), (cx, s * 0.78)], fill=ink, width=lw)
        draw.line([(s * 0.16, s * 0.24), (cx, s * 0.30), (s * 0.84, s * 0.24)], fill=ink, width=lw, joint="curve")
        draw.line([(s * 0.16, s * 0.72), (cx, s * 0.78), (s * 0.84, s * 0.72)], fill=ink, width=lw, joint="curve")
        draw.line([(s * 0.16, s * 0.24), (s * 0.16, s * 0.72)], fill=ink, width=lw)
        draw.line([(s * 0.84, s * 0.24), (s * 0.84, s * 0.72)], fill=ink, width=lw)
    elif name == "search":
        r = s * 0.27
        ox, oy = s * 0.43, s * 0.43
        draw.ellipse((ox - r, oy - r, ox + r, oy + r), outline=ink, width=w)
        draw.line([(ox + r * 0.72, oy + r * 0.72), (s * 0.84, s * 0.84)], fill=ink, width=w)
    elif name == "check":
        draw.line([(s * 0.20, s * 0.52), (s * 0.42, s * 0.74), (s * 0.80, s * 0.26)], fill=ink, width=w, joint="curve")
    elif name == "trend_up":
        draw.line([(s * 0.22, s * 0.76), (s * 0.78, s * 0.24)], fill=ink, width=w)
        draw.line([(s * 0.46, s * 0.24), (s * 0.78, s * 0.24), (s * 0.78, s * 0.56)], fill=ink, width=w, joint="curve")
    elif name == "chevron_down":
        draw.line([(s * 0.24, s * 0.38), (cx, s * 0.64), (s * 0.76, s * 0.38)], fill=ink, width=w, joint="curve")
    return img.resize((size, size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=64)
def render_crosshair_icon(size: int, color: str) -> Image.Image:
    """Render a crisp 4x-supersampled vector target crosshair (never uses missing Segoe UI \\u2316 glyph)."""
    return render_vector_icon("crosshair", size, color)


def draw_canvas_crosshair(
    canvas: tk.Canvas,
    cx: float,
    cy: float,
    radius: float,
    color: str,
    *,
    width: float = 1.6,
    tags=(),
) -> list[int]:
    """Draw a crisp vector target crosshair directly on a Tk Canvas (zero Unicode tofu)."""
    r = max(3.0, float(radius))
    tick = max(2.0, r * 0.48)
    return [
        canvas.create_oval(cx - r, cy - r, cx + r, cy + r, outline=color, width=width, tags=tags),
        canvas.create_line(cx - r - tick, cy, cx - r * 0.45, cy, fill=color, width=width, tags=tags),
        canvas.create_line(cx + r * 0.45, cy, cx + r + tick, cy, fill=color, width=width, tags=tags),
        canvas.create_line(cx, cy - r - tick, cx, cy - r * 0.45, fill=color, width=width, tags=tags),
        canvas.create_line(cx, cy + r * 0.45, cx, cy + r + tick, fill=color, width=width, tags=tags),
        canvas.create_oval(cx - 1.4, cy - 1.4, cx + 1.4, cy + 1.4, fill=color, outline="", tags=tags),
    ]


def rounded_rect_points(
    x0: float, y0: float, x1: float, y1: float, radius: float = 6.0, steps: int = 5,
) -> list[float]:
    """Exact circular-arc polygon vertices (or sharp square vertices when global corners='square')."""
    if _UI_CORNERS == "square" or float(radius) <= 0.25:
        return [float(x0), float(y0), float(x1), float(y0), float(x1), float(y1), float(x0), float(y1)]
    w = max(0.0, float(x1) - float(x0))
    h = max(0.0, float(y1) - float(y0))
    r = max(0.5, min(float(radius), w * 0.5, h * 0.5))
    pts: list[float] = []
    corners = (
        (x1 - r, y0 + r, -math.pi * 0.5, 0.0),
        (x1 - r, y1 - r, 0.0, math.pi * 0.5),
        (x0 + r, y1 - r, math.pi * 0.5, math.pi),
        (x0 + r, y0 + r, math.pi, math.pi * 1.5),
    )
    for cx, cy, a0, a1 in corners:
        for i in range(steps + 1):
            ang = a0 + (a1 - a0) * (i / steps)
            pts.append(cx + r * math.cos(ang))
            pts.append(cy + r * math.sin(ang))
    return pts


def draw_canvas_rounded_rect(
    canvas: tk.Canvas,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    radius: float = 6.0,
    *,
    fill: str = "",
    outline: str = "",
    width: float = 1.0,
    tags=(),
) -> int:
    """Draw a smooth circular-corner rounded rectangle (or sharp square) directly on a Tk Canvas."""
    pts = rounded_rect_points(x0, y0, x1, y1, radius=radius)
    return canvas.create_polygon(pts, smooth=False, fill=fill, outline=outline, width=width, tags=tags)


def render_rounded_pill_on_backdrop(
    w: int,
    h: int,
    fill_hex: str,
    border_hex: str,
    backdrop_crop: Image.Image | None,
    *,
    outer_bg: str = "#09080a",
    alpha: int = 232,
    radius: int = 8,
    border_w: int = 1,
    grad_top: str = "",
) -> Image.Image:
    """Composite a translucent rounded/square pill seamlessly over an exact crop of header backdrop artwork."""
    w = max(4, int(w))
    h = max(4, int(h))
    aa = 2
    sw, sh = w * aa, h * aa
    if backdrop_crop is not None:
        base = backdrop_crop.convert("RGBA").resize((sw, sh), Image.Resampling.LANCZOS)
    else:
        base = Image.new("RGBA", (sw, sh), hex_to_rgba(outer_bg, 255))
    overlay = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    eff_r = ui_radius(radius)
    rad = min(eff_r * aa, min(sw, sh) // 2)
    pad = max(1, (border_w * aa) // 2)
    if grad_top:
        mask = Image.new("L", (sw, sh), 0)
        md = ImageDraw.Draw(mask)
        if rad > 0:
            md.rounded_rectangle((pad, pad, sw - pad - 1, sh - pad - 1), radius=rad, fill=255)
        else:
            md.rectangle((pad, pad, sw - pad - 1, sh - pad - 1), fill=255)
        grad = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
        gd = ImageDraw.Draw(grad)
        r0, g0, b0, _ = hex_to_rgba(grad_top, 255)
        r1, g1, b1, _ = hex_to_rgba(fill_hex, 255)
        for y in range(sh):
            t = y / max(1, sh - 1)
            gd.line(
                [(0, y), (sw, y)],
                fill=(int(r0 + (r1 - r0) * t), int(g0 + (g1 - g0) * t), int(b0 + (b1 - b0) * t), alpha),
            )
        overlay.paste(grad, (0, 0), mask)
        if rad > 0:
            draw.rounded_rectangle(
                (pad, pad, sw - pad - 1, sh - pad - 1), radius=rad,
                outline=hex_to_rgba(border_hex, 255), width=max(1, border_w * aa),
            )
        else:
            draw.rectangle(
                (pad, pad, sw - pad - 1, sh - pad - 1),
                outline=hex_to_rgba(border_hex, 255), width=max(1, border_w * aa),
            )
    else:
        if rad > 0:
            draw.rounded_rectangle(
                (pad, pad, sw - pad - 1, sh - pad - 1),
                radius=rad,
                fill=hex_to_rgba(fill_hex, alpha),
                outline=hex_to_rgba(border_hex, 255),
                width=max(1, border_w * aa),
            )
        else:
            draw.rectangle(
                (pad, pad, sw - pad - 1, sh - pad - 1),
                fill=hex_to_rgba(fill_hex, alpha),
                outline=hex_to_rgba(border_hex, 255),
                width=max(1, border_w * aa),
            )
    out = Image.alpha_composite(base, overlay)
    return out.resize((w, h), Image.Resampling.LANCZOS)


@lru_cache(maxsize=256)
def _render_rounded_corners_sheet(
    rad: int, border_w: int, outer_bg: str, fill_hex: str, border_hex: str,
) -> tuple[Image.Image, int]:
    """Render a tiny 4x-supersampled corner sheet aligned flush to pixel 0 for seamless 9-slice borders."""
    r = max(1, int(rad))
    bw = max(1, int(border_w))
    corner = r + bw + 1
    sz = corner * 2 + 2
    aa = 4
    ssz = sz * aa
    img = Image.new("RGBA", (ssz, ssz), hex_to_rgba(outer_bg, 255))
    ImageDraw.Draw(img).rounded_rectangle(
        (0, 0, ssz - 1, ssz - 1),
        radius=r * aa,
        fill=hex_to_rgba(fill_hex, 255),
        outline=hex_to_rgba(border_hex, 255),
        width=bw * aa,
    )
    return img.resize((sz, sz), Image.Resampling.BOX), corner


@lru_cache(maxsize=512)
def _render_rounded_box_cached(
    w: int, h: int, outer_bg: str, fill_hex: str, border_hex: str, radius: int, border_w: int = 1,
    grad_top: str = "",
) -> Image.Image:
    w_i, h_i = max(2, int(w)), max(2, int(h))
    bw_i = max(1, int(border_w))
    rad_i = min(max(0, int(radius)), min(w_i, h_i) // 2)

    if not grad_top:
        fill_rgba = hex_to_rgba(fill_hex, 255)
        rim_rgba = hex_to_rgba(border_hex, 255)
        if rad_i == 0:
            img = Image.new("RGBA", (w_i, h_i), fill_rgba)
            ImageDraw.Draw(img).rectangle((0, 0, w_i - 1, h_i - 1), outline=rim_rgba, width=bw_i)
            return img
        corner = rad_i + bw_i + 1
        if w_i > corner * 2 and h_i > corner * 2:
            sheet, c = _render_rounded_corners_sheet(rad_i, bw_i, outer_bg, fill_hex, border_hex)
            sw_s = sheet.width
            img = Image.new("RGBA", (w_i, h_i), fill_rgba)
            draw = ImageDraw.Draw(img)
            for i in range(bw_i):
                draw.line([(c, i), (w_i - c - 1, i)], fill=rim_rgba)
                draw.line([(c, h_i - 1 - i), (w_i - c - 1, h_i - 1 - i)], fill=rim_rgba)
                draw.line([(i, c), (i, h_i - c - 1)], fill=rim_rgba)
                draw.line([(w_i - 1 - i, c), (w_i - 1 - i, h_i - c - 1)], fill=rim_rgba)
            img.paste(sheet.crop((0, 0, c, c)), (0, 0))
            img.paste(sheet.crop((sw_s - c, 0, sw_s, c)), (w_i - c, 0))
            img.paste(sheet.crop((0, sw_s - c, c, sw_s)), (0, h_i - c))
            img.paste(sheet.crop((sw_s - c, sw_s - c, sw_s, sw_s)), (w_i - c, h_i - c))
            return img

    aa = 4 if (w_i * h_i <= 40000) else 2
    sw, sh = w_i * aa, h_i * aa
    img = Image.new("RGBA", (sw, sh), hex_to_rgba(outer_bg, 255))
    draw = ImageDraw.Draw(img)
    pad = max(1, (bw_i * aa) // 2)
    rad = min(rad_i * aa, min(sw, sh) // 2)
    bw = max(1, bw_i * aa)
    if grad_top:
        mask = Image.new("L", (sw, sh), 0)
        md = ImageDraw.Draw(mask)
        if rad > 0:
            md.rounded_rectangle((pad, pad, sw - pad - 1, sh - pad - 1), radius=rad, fill=255)
        else:
            md.rectangle((pad, pad, sw - pad - 1, sh - pad - 1), fill=255)
        grad = Image.new("RGBA", (sw, sh), (0, 0, 0, 255))
        gd = ImageDraw.Draw(grad)
        r0, g0, b0, _ = hex_to_rgba(grad_top, 255)
        r1, g1, b1, _ = hex_to_rgba(fill_hex, 255)
        for y in range(sh):
            t = y / max(1, sh - 1)
            gd.line([(0, y), (sw, y)], fill=(int(r0 + (r1 - r0) * t), int(g0 + (g1 - g0) * t), int(b0 + (b1 - b0) * t), 255))
        img.paste(grad, (0, 0), mask)
        if rad > 0:
            draw.rounded_rectangle((pad, pad, sw - pad - 1, sh - pad - 1), radius=rad, outline=hex_to_rgba(border_hex, 255), width=bw)
        else:
            draw.rectangle((pad, pad, sw - pad - 1, sh - pad - 1), outline=hex_to_rgba(border_hex, 255), width=bw)
    else:
        if rad > 0:
            draw.rounded_rectangle((pad, pad, sw - pad - 1, sh - pad - 1), radius=rad, fill=hex_to_rgba(fill_hex, 255), outline=hex_to_rgba(border_hex, 255), width=bw)
        else:
            draw.rectangle((pad, pad, sw - pad - 1, sh - pad - 1), fill=hex_to_rgba(fill_hex, 255), outline=hex_to_rgba(border_hex, 255), width=bw)
    return img.resize((w_i, h_i), Image.Resampling.LANCZOS)


def _render_rounded_box_img(
    w: int, h: int, outer_bg: str, fill_hex: str, border_hex: str, radius: int, border_w: int = 1,
    grad_top: str = "",
) -> Image.Image:
    return _render_rounded_box_cached(w, h, outer_bg, fill_hex, border_hex, ui_radius(radius), border_w, grad_top)


def _get_corner_photos(
    master: tk.Misc, rad: int, border_w: int, outer_bg: str, fill_hex: str, border_hex: str,
) -> tuple[object, object, object, object, int]:
    """Cached 4x-supersampled tiny corner PhotoImages shared by all RoundedFrames of the same style."""
    top = _resolve_root(master)
    root_id = _bind_root_cache_cleanup(top)
    key = (root_id, int(rad), int(border_w), outer_bg, fill_hex, border_hex)
    cached = _CORNER_PHOTO_CACHE.get(key)
    if cached is not None:
        return cached
    sheet, c = _render_rounded_corners_sheet(rad, border_w, outer_bg, fill_hex, border_hex)
    sw = sheet.width
    owner = top if top is not None else master
    tl = ImageTk.PhotoImage(sheet.crop((0, 0, c, c)), master=owner)
    tr = ImageTk.PhotoImage(sheet.crop((sw - c, 0, sw, c)), master=owner)
    bl = ImageTk.PhotoImage(sheet.crop((0, sw - c, c, sw)), master=owner)
    br = ImageTk.PhotoImage(sheet.crop((sw - c, sw - c, sw, sw)), master=owner)
    res = (tl, tr, bl, br, c)
    if len(_CORNER_PHOTO_CACHE) > 256:
        _CORNER_PHOTO_CACHE.clear()
    _CORNER_PHOTO_CACHE[key] = res
    return res


class RoundedFrame(tk.Frame):
    """Real Tk Frame with native pack/grid auto-sizing AND 0-alloc 9-slice rounded/square borders."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        bg: str,
        border: str,
        outer_bg: str | None = None,
        radius: int = 9,
        border_w: int = 1,
        padx: int = 12,
        pady: int = 10,
        cursor: str = "",
    ):
        self._outer_bg = outer_bg or parent.cget("bg")
        self._fill_bg = bg
        self._border_col = border
        self._radius = int(radius)
        self._border_w = int(border_w)
        self._padx = int(padx)
        self._pady = int(pady)
        self._bg_photo = None
        self._last_size = (0, 0)
        self._painted_corners: str | None = None
        self._painted_style: tuple | None = None
        self._c_items_built = False
        super().__init__(parent, bg=self._fill_bg, padx=padx, pady=pady, bd=0, highlightthickness=0, cursor=cursor)
        self._bg_lbl = tk.Canvas(self, bg=self._fill_bg, bd=0, highlightthickness=0, cursor=cursor)
        self._bg_lbl.place(
            x=-self._padx, y=-self._pady,
            relwidth=1.0, relheight=1.0,
            width=self._padx * 2, height=self._pady * 2,
        )
        tk.Misc.lower(self._bg_lbl)
        self.bind("<Configure>", self._on_resize, add="+")
        self.bind("<Map>", self._on_map, add="+")

    def cget(self, key: str):
        if key in ("bg", "background"):
            return self._fill_bg
        return super().cget(key)

    def __getitem__(self, key: str):
        return self.cget(key)

    def _on_map(self, _event=None):
        if not self.winfo_exists() or not self._bg_lbl.winfo_exists():
            return
        if self._painted_corners != _UI_CORNERS:
            w, h = self.winfo_width(), self.winfo_height()
            if w >= 4 and h >= 4:
                self._last_size = (w, h)
                self._paint(w, h)

    def _on_resize(self, event=None):
        if not self.winfo_exists() or not self._bg_lbl.winfo_exists():
            return
        w = event.width if event is not None else self.winfo_width()
        h = event.height if event is not None else self.winfo_height()
        if w < 4 or h < 4 or ((w, h) == self._last_size and self._painted_corners == _UI_CORNERS):
            return
        self._last_size = (w, h)
        self._paint(w, h)

    def _ensure_items(self):
        if self._c_items_built:
            return
        self._c_items_built = True
        c = self._bg_lbl
        bc = self._border_col
        self._e_top = c.create_rectangle(0, 0, 1, 1, fill=bc, outline="")
        self._e_bot = c.create_rectangle(0, 0, 1, 1, fill=bc, outline="")
        self._e_lft = c.create_rectangle(0, 0, 1, 1, fill=bc, outline="")
        self._e_rgt = c.create_rectangle(0, 0, 1, 1, fill=bc, outline="")
        self._c_tl = c.create_image(0, 0, anchor="nw", state="hidden")
        self._c_tr = c.create_image(0, 0, anchor="ne", state="hidden")
        self._c_bl = c.create_image(0, 0, anchor="sw", state="hidden")
        self._c_br = c.create_image(0, 0, anchor="se", state="hidden")

    def _paint(self, w: int, h: int):
        if not self.winfo_exists() or not self._bg_lbl.winfo_exists():
            return
        try:
            self._painted_corners = _UI_CORNERS
            self._ensure_items()
            cv = self._bg_lbl
            bw = max(1, self._border_w)
            rad = ui_radius(self._radius)
            bc = self._border_col

            if ImageTk is not None and rad > 0:
                tl, tr, bl, br, c = _get_corner_photos(self, rad, bw, self._outer_bg, self._fill_bg, bc)
                if w > c * 2 and h > c * 2:
                    self._bg_photo = (tl, tr, bl, br)
                    style_sig = ("rounded", rad, bw, self._outer_bg, self._fill_bg, bc)
                    cv.coords(self._e_top, c, 0, w - c, bw)
                    cv.coords(self._e_bot, c, h - bw, w - c, h)
                    cv.coords(self._e_lft, 0, c, bw, h - c)
                    cv.coords(self._e_rgt, w - bw, c, w, h - c)
                    cv.coords(self._c_tr, w, 0)
                    cv.coords(self._c_bl, 0, h)
                    cv.coords(self._c_br, w, h)
                    if self._painted_style != style_sig:
                        self._painted_style = style_sig
                        for eid in (self._e_top, self._e_bot, self._e_lft, self._e_rgt):
                            cv.itemconfigure(eid, fill=bc, state="normal")
                        cv.coords(self._c_tl, 0, 0)
                        cv.itemconfigure(self._c_tl, image=tl, state="normal")
                        cv.itemconfigure(self._c_tr, image=tr, state="normal")
                        cv.itemconfigure(self._c_bl, image=bl, state="normal")
                        cv.itemconfigure(self._c_br, image=br, state="normal")
                    return

            style_sig = ("square", bw, bc)
            cv.coords(self._e_top, 0, 0, w, bw)
            cv.coords(self._e_bot, 0, h - bw, w, h)
            cv.coords(self._e_lft, 0, 0, bw, h)
            cv.coords(self._e_rgt, w - bw, 0, w, h)
            if self._painted_style != style_sig:
                self._painted_style = style_sig
                for cid in (self._c_tl, self._c_tr, self._c_bl, self._c_br):
                    cv.itemconfigure(cid, state="hidden")
                for eid in (self._e_top, self._e_bot, self._e_lft, self._e_rgt):
                    cv.itemconfigure(eid, fill=bc, state="normal")
        except tk.TclError:
            return

    def refresh_corners(self):
        self._painted_corners = None
        self._painted_style = None
        if not self.winfo_exists() or not self.winfo_ismapped():
            return
        w, h = self.winfo_width(), self.winfo_height()
        if w >= 4 and h >= 4:
            self._last_size = (w, h)
            self._paint(w, h)

    def set_style(self, *, bg: str | None = None, border: str | None = None, outer_bg: str | None = None, border_w: int | None = None):
        changed = False
        if bg is not None and bg != self._fill_bg:
            self._fill_bg = bg
            super().configure(bg=bg)
            self._bg_lbl.configure(bg=bg)
            changed = True
        if border is not None and border != self._border_col:
            self._border_col = border
            changed = True
        if outer_bg is not None and outer_bg != self._outer_bg:
            self._outer_bg = outer_bg
            changed = True
        if border_w is not None and border_w != self._border_w:
            self._border_w = border_w
            changed = True
        if changed:
            self._painted_style = None
            w, h = self.winfo_width(), self.winfo_height()
            if w >= 4 and h >= 4:
                self._paint(w, h)


class RoundedButton(tk.Canvas):
    """Zero-alloc cached 4x-supersampled button (obeys rounded/square corners) with icon, dot, and inset <kbd> chip."""

    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command,
        theme: AppTheme,
        *,
        primary: bool = False,
        compact: bool = False,
        ghost: bool = False,
        icon: str | Image.Image | None = None,
        icon_color: str | None = None,
        fg_color: str | None = None,
        bg_color: str | None = None,
        kbd: str | None = None,
        dot_color: str | None = None,
        radius: int = 7,
        capsule: bool = False,
        font_size: int = 9,
        padx: int | None = None,
        pady: int | None = None,
        min_width: int = 0,
        outer_bg: str | None = None,
        border_color: str | None = None,
        backdrop_crop: Image.Image | None = None,
    ):
        self._theme = theme
        self._text = str(text)
        self._command = command
        self._primary = bool(primary)
        self._compact = bool(compact)
        self._ghost = bool(ghost)
        self._icon = icon
        self._icon_color = icon_color
        self._fg_color = fg_color
        self._bg_color = bg_color
        self._kbd = kbd
        self._dot_color = dot_color
        self._radius = int(radius)
        self._capsule = bool(capsule)
        self._font_size = int(font_size)
        self._padx = padx if padx is not None else (10 if compact else 12)
        self._pady = pady if pady is not None else (4 if compact else 6)
        self._min_width = int(min_width)
        self._outer_bg = outer_bg or parent.cget("bg")
        self._border_color = border_color
        self._backdrop_crop = backdrop_crop
        self._state = "normal"
        self._hovered = False
        self._bg_photos: dict[str, object] = {}
        self._icon_photos: dict[str, object] = {}
        self._bg_item = None
        self._icon_item = None
        self._text_item = None
        self._kbd_text_item = None
        self._last_size = (0, 0)

        w, h = self._measure(parent)
        super().__init__(
            parent, width=w, height=h, bg=self._outer_bg,
            bd=0, highlightthickness=0, cursor="hand2", takefocus=True,
        )
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", self._on_click)
        self.bind("<Return>", self._on_click)
        self.bind("<space>", self._on_click)
        self.bind("<Configure>", self._on_configure)
        self._rebuild()

    def _palette(self):
        t = self._theme
        if self._ghost:
            n_fg = self._fg_color or t.muted
            return (self._outer_bg, t.panel_3, self._outer_bg, t.line, n_fg, t.text)
        if self._primary:
            n_rim = self._border_color or mix_hex(t.primary, t.primary_border, 0.72)
            return (t.primary, t.primary_hover, n_rim, t.primary_border, t.primary_fg, t.primary_fg)
        n_bg = self._bg_color or t.panel_3
        h_bg = mix_hex(n_bg, t.btn_hover, 0.70) if self._bg_color else t.btn_hover
        n_fg = self._fg_color or t.text
        n_rim = self._border_color or t.btn_border
        h_rim = mix_hex(n_rim, t.accent_hi, 0.40) if self._border_color else t.panel_border
        return (n_bg, h_bg, n_rim, h_rim, n_fg, n_fg)

    def set_backdrop_crop(self, crop: Image.Image | None):
        self._backdrop_crop = crop
        self._rebuild()

    def _measure(self, master: tk.Misc | None = None) -> tuple[int, int]:
        m = master if master is not None else self
        f = _get_font("Segoe UI", self._font_size, "bold", master=m)
        tw = f.measure(self._text) if self._text else 0
        th = f.metrics("linespace")
        w = self._padx * 2 + tw
        if self._dot_color:
            w += 13
        if self._icon is not None:
            w += 19 if self._text else 16
        if self._kbd:
            kf = _get_font("Segoe UI", max(7, self._font_size - 1), "bold", master=m)
            w += kf.measure(self._kbd) + 18
        h = max(26 if self._compact else 32, th + self._pady * 2)
        return max(self._min_width, w), h

    def _set_hover(self, hovered: bool):
        want = bool(hovered and self._state != "disabled")
        if self._hovered != want:
            self._hovered = want
            self._apply_state()

    def _on_configure(self, event=None):
        w = max(int(self["width"]), event.width if event is not None else self.winfo_width())
        h = max(int(self["height"]), event.height if event is not None else self.winfo_height())
        if (w, h) != self._last_size:
            self._rebuild(w, h)

    def _on_click(self, event=None):
        if self._state == "disabled":
            return "break"
        if event is not None and event.type == tk.EventType.ButtonRelease:
            if not (0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height()):
                return "break"
        if callable(self._command):
            self._command()
        return "break"

    def invoke(self):
        if self._state != "disabled" and callable(self._command):
            return self._command()
        return None

    def _build_bg_photo(
        self, w: int, h: int, fill: str, rim: str, rad: int, cx: float, cy: float, grad_top: str = "",
        kbd_box: tuple[int, int, int, int, str, str] | None = None,
    ):
        if self._backdrop_crop is not None:
            box = render_rounded_pill_on_backdrop(
                w, h, fill, rim, self._backdrop_crop,
                outer_bg=self._outer_bg, alpha=238 if self._primary else 224, radius=rad, grad_top=grad_top,
            ).convert("RGBA")
        else:
            box = _render_rounded_box_img(w, h, self._outer_bg, fill, rim, rad, 1, grad_top=grad_top).convert("RGBA")
        if self._dot_color:
            dot_d = 8
            aa = 4
            ds = dot_d * aa
            dot_im = Image.new("RGBA", (ds, ds), (0, 0, 0, 0))
            ImageDraw.Draw(dot_im).ellipse((aa // 2, aa // 2, ds - aa // 2 - 1, ds - aa // 2 - 1), fill=hex_to_rgba(self._dot_color, 255))
            box.alpha_composite(dot_im.resize((dot_d, dot_d), Image.Resampling.LANCZOS), (round(cx), round(cy - dot_d / 2.0)))
        if kbd_box is not None:
            kx0, ky0, kw, kh, kbd_bg, kbd_rim = kbd_box
            aa = 4
            ksw, ksh = max(4, kw) * aa, max(4, kh) * aa
            k_im = Image.new("RGBA", (ksw, ksh), (0, 0, 0, 0))
            kd = ImageDraw.Draw(k_im)
            kr = min(ui_radius(4) * aa, min(ksw, ksh) // 2)
            pad = max(1, aa // 2)
            if kr > 0:
                kd.rounded_rectangle(
                    (pad, pad, ksw - pad - 1, ksh - pad - 1),
                    radius=kr, fill=hex_to_rgba(kbd_bg, 255), outline=hex_to_rgba(kbd_rim, 255), width=aa,
                )
            else:
                kd.rectangle(
                    (pad, pad, ksw - pad - 1, ksh - pad - 1),
                    fill=hex_to_rgba(kbd_bg, 255), outline=hex_to_rgba(kbd_rim, 255), width=aa,
                )
            box.alpha_composite(k_im.resize((kw, kh), Image.Resampling.LANCZOS), (kx0, ky0))
        return ImageTk.PhotoImage(box, master=self)

    def _rebuild(self, w: int | None = None, h: int | None = None):
        if not self.winfo_exists():
            return
        w = w or max(int(self["width"]), self.winfo_width() if self.winfo_width() > 2 else int(self["width"]))
        h = h or max(int(self["height"]), self.winfo_height() if self.winfo_height() > 2 else int(self["height"]))
        self._last_size = (w, h)
        self.delete("all")
        self._bg_photos.clear()
        self._icon_photos.clear()

        t = self._theme
        n_bg, h_bg, n_rim, h_rim, n_fg, h_fg = self._palette()
        rad = ui_radius((h // 2) if self._capsule else self._radius)
        f = _get_font("Segoe UI", self._font_size, "bold", master=self)
        tw = f.measure(self._text) if self._text else 0
        kf = _get_font("Segoe UI", max(7, self._font_size - 1), "bold", master=self)
        kw = (kf.measure(self._kbd) + 12) if self._kbd else 0
        content_w = tw + (13 if self._dot_color else 0) + (14 + (6 if self._text else 0) if self._icon is not None else 0) + ((kw + 8) if self._kbd else 0)
        cx = max(self._padx, (w - content_w) / 2.0)
        cy = h / 2.0

        # Precompute kbd rect so its transparent-exterior rounded pill composites seamlessly over vertical gradients
        kbd_pos = None
        if self._kbd:
            kx_start = cx + (13 if self._dot_color else 0) + ((14 + (6 if self._text else 0)) if (self._icon is not None and ImageTk is not None) else 0) + tw + 8
            kh = min(h - 10, 18)
            kbd_pos = (round(kx_start), round(cy - kh / 2.0), kw, kh)

        n_gt = mix_hex(t.primary_hover, "#ffffff", 0.08) if self._primary else ""
        h_gt = mix_hex(t.primary_hover, "#ffffff", 0.16) if self._primary else ""
        states = {
            "normal": (n_bg, n_rim, n_fg, n_gt),
            "hover": (h_bg, h_rim, h_fg, h_gt),
            "disabled": (t.panel_2, t.line, t.muted, ""),
        }
        if ImageTk is not None:
            for key, (bg_c, rim_c, _fg_c, gt) in states.items():
                kbox = None
                if kbd_pos is not None:
                    kx0, ky0, kw_i, kh_i = kbd_pos
                    kbd_bg = mix_hex(bg_c, "#000000", 0.34) if self._primary else t.panel_2
                    kbd_rim = mix_hex(rim_c, "#ffffff", 0.14) if self._primary else t.line
                    kbox = (kx0, ky0, kw_i, kh_i, kbd_bg, kbd_rim)
                self._bg_photos[key] = self._build_bg_photo(w, h, bg_c, rim_c, rad, cx, cy, grad_top=gt, kbd_box=kbox)
            self._bg_item = self.create_image(0, 0, image=self._bg_photos["normal"], anchor="nw")
        else:
            self._bg_item = self.create_rectangle(1, 1, w - 2, h - 2, fill=n_bg, outline=n_rim)

        if self._dot_color:
            cx += 13
        if self._icon is not None and ImageTk is not None:
            for key, (_bg_c, _rim_c, fg_c, _gt) in states.items():
                ic_col = self._icon_color if (self._icon_color and key == "normal") else fg_c
                ic_img = render_vector_icon(self._icon, 14, ic_col) if isinstance(self._icon, str) else self._icon
                self._icon_photos[key] = ImageTk.PhotoImage(ic_img, master=self)
            self._icon_item = self.create_image(round(cx), round(cy), image=self._icon_photos["normal"], anchor="w")
            cx += 14 + (6 if self._text else 0)
        else:
            self._icon_item = None

        if self._text:
            self._text_item = self.create_text(round(cx), round(cy), text=self._text, fill=n_fg, font=("Segoe UI", self._font_size, "bold"), anchor="w")
            cx += tw
        else:
            self._text_item = None

        if kbd_pos is not None:
            kx0, ky0, kw_i, kh_i = kbd_pos
            kbd_fg = mix_hex(n_fg, "#ffffff", 0.10) if self._primary else t.muted
            self._kbd_text_item = self.create_text(
                kx0 + kw_i / 2.0, cy, text=self._kbd, fill=kbd_fg,
                font=("Segoe UI", max(7, self._font_size - 1), "bold"),
            )
        else:
            self._kbd_text_item = None

        self._apply_state()

    def _apply_state(self):
        if not self.winfo_exists() or self._bg_item is None:
            return
        key = "disabled" if self._state == "disabled" else ("hover" if self._hovered else "normal")
        n_bg, h_bg, n_rim, h_rim, n_fg, h_fg = self._palette()
        fg = self._theme.muted if key == "disabled" else (h_fg if key == "hover" else n_fg)
        if key in self._bg_photos:
            self.itemconfigure(self._bg_item, image=self._bg_photos[key])
        if self._icon_item is not None and key in self._icon_photos:
            self.itemconfigure(self._icon_item, image=self._icon_photos[key])
        if self._text_item is not None:
            self.itemconfigure(self._text_item, fill=fg)
        if self._kbd_text_item is not None:
            kbd_fg = mix_hex(fg, "#ffffff", 0.10) if self._primary else (self._theme.text if key == "hover" else self._theme.muted)
            self.itemconfigure(self._kbd_text_item, fill=kbd_fg)

    def refresh_corners(self):
        if self.winfo_exists():
            self._rebuild()

    def configure(self, cnf=None, **kw):
        needs_measure = needs_rebuild = False
        if "text" in kw:
            self._text = str(kw.pop("text"))
            needs_measure = needs_rebuild = True
        if "command" in kw:
            self._command = kw.pop("command")
        if "state" in kw:
            self._state = str(kw.pop("state"))
            super().configure(cursor="" if self._state == "disabled" else "hand2")
            if self._state == "disabled":
                self._hovered = False
            self._apply_state()
        if "kbd" in kw:
            self._kbd = kw.pop("kbd")
            needs_measure = needs_rebuild = True
        if "dot_color" in kw:
            self._dot_color = kw.pop("dot_color")
            needs_measure = needs_rebuild = True
        if "fg" in kw:
            self._fg_color = kw.pop("fg")
            needs_rebuild = True
        if "bg" in kw:
            kw.pop("bg")
            needs_rebuild = True
        if needs_measure:
            mw, mh = self._measure()
            kw.setdefault("width", mw)
            kw.setdefault("height", mh)
        res = super().configure(cnf, **kw) if (cnf or kw) else None
        if needs_rebuild:
            self._rebuild()
        return res

    config = configure


class RoundedSlider(tk.Canvas):
    """Zero-flicker persistent-item rounded/square filled-track slider (zero PIL allocs during drag!)."""

    def __init__(
        self,
        parent: tk.Misc,
        variable: tk.DoubleVar,
        theme: AppTheme,
        *,
        from_: float = 0.0,
        to: float = 100.0,
        length: int = 136,
        command=None,
        on_release=None,
        bg: str | None = None,
    ):
        self._theme = theme
        self._var = variable
        self._from = float(from_)
        self._to = float(to)
        self._command = command
        self._on_release = on_release
        self._bg = bg or parent.cget("bg")
        self._hovered = False
        self._dragging = False
        self._track_id = None
        self._fill_id = None
        self._thumb_id = None
        super().__init__(
            parent, width=int(length), height=22, bg=self._bg,
            bd=0, highlightthickness=0, cursor="hand2", takefocus=True,
        )
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self._last_cfg_size = (0, 0)
        self.bind("<Configure>", self._on_configure)
        self._trace_id = self._var.trace_add("write", lambda *_: self._render())
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._render()

    def _on_configure(self, event=None):
        sz = (event.width, event.height) if event is not None else (self.winfo_width(), self.winfo_height())
        if sz != self._last_cfg_size:
            self._last_cfg_size = sz
            self._render()

    def refresh_corners(self):
        if not self.winfo_exists():
            return
        self.delete("all")
        self._track_id = None
        self._fill_id = None
        self._thumb_id = None
        self._render()

    def _on_destroy(self, event):
        if event.widget is self and self._trace_id:
            try:
                self._var.trace_remove("write", self._trace_id)
            except tk.TclError:
                pass
            self._trace_id = None

    def _set_hover(self, hovered: bool):
        if self._hovered != hovered:
            self._hovered = hovered
            self._render()

    def _value_from_x(self, x: float) -> float:
        w = max(24, self.winfo_width() if self.winfo_width() > 4 else int(self["width"]))
        pad = 9.0
        frac = max(0.0, min(1.0, (x - pad) / max(1.0, w - pad * 2.0)))
        return self._from + frac * (self._to - self._from)

    def _update_from_x(self, x: float):
        val = self._value_from_x(x)
        self._var.set(val)
        if callable(self._command):
            self._command(str(val))
        self._render()

    def _press(self, event):
        self._dragging = True
        self._update_from_x(event.x)

    def _drag(self, event):
        if self._dragging:
            self._update_from_x(event.x)

    def _release(self, event):
        if self._dragging:
            self._dragging = False
            self._render()
            if callable(self._on_release):
                self._on_release(event)

    def _render(self):
        if not self.winfo_exists():
            return
        w = max(24, self.winfo_width() if self.winfo_width() > 4 else int(self["width"]))
        h = 22
        try:
            cur = float(self._var.get())
        except (TypeError, ValueError, tk.TclError):
            cur = self._from
        span = max(1e-6, self._to - self._from)
        frac = max(0.0, min(1.0, (cur - self._from) / span))
        t = self._theme
        pad = 9.0
        cy = h / 2.0
        th = 2.5
        tx = pad + frac * (w - pad * 2.0)
        active = self._hovered or self._dragging
        fill_col = t.primary_hover if active else t.primary
        ring_col = t.accent_hi if active else t.primary_border
        r = 6.5 if active else 5.5

        track_pts = rounded_rect_points(pad, cy - th, w - pad, cy + th, radius=2.5)
        fill_pts = rounded_rect_points(pad, cy - th, max(pad + 1.0, tx), cy + th, radius=2.5)

        if self._track_id is None:
            self._track_id = self.create_polygon(track_pts, fill=t.panel_3, outline="")
            self._fill_id = self.create_polygon(fill_pts, fill=fill_col, outline="")
            if is_rounded_ui():
                self._thumb_id = self.create_oval(tx - r, cy - r, tx + r, cy + r, fill="#ffffff", outline=ring_col, width=1.8)
            else:
                self._thumb_id = self.create_rectangle(tx - r, cy - r, tx + r, cy + r, fill="#ffffff", outline=ring_col, width=1.8)
        else:
            self.coords(self._track_id, *track_pts)
            self.coords(self._fill_id, *fill_pts)
            self.itemconfigure(self._fill_id, fill=fill_col)
            self.coords(self._thumb_id, tx - r, cy - r, tx + r, cy + r)
            self.itemconfigure(self._thumb_id, outline=ring_col)


class RoundedDropdown(tk.Canvas):
    """Crisp rounded/square dropdown with instant borderless dark popup (zero white OS border, zero slow fade)."""

    def __init__(
        self,
        parent: tk.Misc,
        variable: tk.StringVar,
        choices: tuple[str, ...],
        theme: AppTheme,
        *,
        prefix: str = "",
        command=None,
        fg: str | None = None,
        bg: str | None = None,
        outer_bg: str | None = None,
        font_size: int = 8,
    ):
        self._theme = theme
        self._var = variable
        self._choices = tuple(choices)
        self._prefix = prefix
        self._command = command
        self._fg = fg or theme.text
        self._fill_bg = bg or theme.panel_2
        self._outer_bg = outer_bg or parent.cget("bg")
        self._font_size = font_size
        self._hovered = False
        self._popup: tk.Toplevel | None = None
        self._popup_anim_job = None
        self._popup_hires = False
        self._photo = None
        self._chev_photo = None

        w, h = self._measure(parent)
        super().__init__(
            parent, width=w, height=h, bg=self._outer_bg,
            bd=0, highlightthickness=0, cursor="hand2", takefocus=True,
        )
        self.bind("<Button-1>", self._open_menu)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self._trace_id = self._var.trace_add("write", lambda *_: self._refresh_size())
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._render()

    def _display_text(self) -> str:
        val = str(self._var.get())
        return f"{self._prefix}{val}" if self._prefix else val

    def _measure(self, master: tk.Misc | None = None) -> tuple[int, int]:
        f = _get_font("Segoe UI", self._font_size, "bold", master=master if master is not None else self)
        max_w = max((f.measure(f"{self._prefix}{c}") for c in self._choices), default=f.measure(self._display_text()))
        return max_w + 30, 28

    def _refresh_size(self):
        if not self.winfo_exists():
            return
        self._render()

    def _stop_popup_anim(self):
        if self._popup_anim_job is not None:
            try:
                self.after_cancel(self._popup_anim_job)
            except tk.TclError:
                pass
            self._popup_anim_job = None
        if self._popup_hires:
            self._popup_hires = False
            release_hires_timer()

    def _close_popup(self):
        self._stop_popup_anim()
        pop = self._popup
        self._popup = None
        if pop is not None:
            try:
                pop.grab_release()
            except tk.TclError:
                pass
            try:
                if pop.winfo_exists():
                    pop.destroy()
            except tk.TclError:
                pass

    def _on_destroy(self, event):
        if event.widget is self:
            self._close_popup()
            if self._trace_id:
                try:
                    self._var.trace_remove("write", self._trace_id)
                except tk.TclError:
                    pass
                self._trace_id = None

    def _set_hover(self, hovered: bool):
        if self._hovered != hovered:
            self._hovered = hovered
            self._render()

    def _open_menu(self, _event=None):
        if self._popup is not None and self._popup.winfo_exists():
            self._close_popup()
            return
        t = self._theme
        top = tk.Toplevel(self)
        top.withdraw()
        top.overrideredirect(True)
        try:
            top.attributes("-topmost", True)
        except tk.TclError:
            pass
        top.configure(bg=t.panel_border)
        self._popup = top

        inner = RoundedFrame(
            top, bg=t.panel_2, border=t.panel_border, outer_bg=t.panel_border,
            radius=7, padx=4, pady=4,
        )
        inner.pack(fill="both", expand=True)

        cur_val = str(self._var.get())
        f = _get_font("Segoe UI", 9, "bold", master=self)
        min_w = max(self.winfo_width(), int(self["width"]), max((f.measure(str(c)) + 34 for c in self._choices), default=96))
        for ch in self._choices:
            is_sel = str(ch) == cur_val
            row_bg = mix_hex(t.panel_2, t.primary, 0.34) if is_sel else t.panel_2
            row_fg = t.accent_hi if is_sel else t.text
            row = tk.Frame(inner, bg=row_bg, cursor="hand2")
            row.pack(fill="x", pady=1)
            lbl = tk.Label(
                row, text=str(ch), bg=row_bg, fg=row_fg,
                font=("Segoe UI", 9, "bold" if is_sel else "normal"),
                anchor="w", padx=10, pady=4, cursor="hand2",
            )
            lbl.pack(side="left", fill="x", expand=True)
            if is_sel:
                chk = tk.Label(row, text="✓", bg=row_bg, fg=t.accent_hi, font=("Segoe UI", 8, "bold"), padx=6)
                chk.pack(side="right")
            else:
                chk = None

            def _enter(_e, r=row, l=lbl, c_w=chk, sel=is_sel):
                bg_h = t.primary if sel else t.panel_3
                r.configure(bg=bg_h)
                l.configure(bg=bg_h, fg=t.primary_fg if sel else t.text)
                if c_w is not None:
                    c_w.configure(bg=bg_h)

            def _leave(_e, r=row, l=lbl, c_w=chk, bg0=row_bg, fg0=row_fg):
                r.configure(bg=bg0)
                l.configure(bg=bg0, fg=fg0)
                if c_w is not None:
                    c_w.configure(bg=bg0)

            def _choose(_e, v=ch):
                self._close_popup()
                self._pick(v)

            for wdg in (row, lbl) + ((chk,) if chk is not None else ()):
                wdg.bind("<Enter>", _enter)
                wdg.bind("<Leave>", _leave)
                wdg.bind("<ButtonRelease-1>", _choose)

        top.update_idletasks()
        pop_w = max(min_w, top.winfo_reqwidth())
        pop_h = top.winfo_reqheight()
        x = self.winfo_rootx()
        y = self.winfo_rooty() + self.winfo_height() + 3
        sh = self.winfo_screenheight()
        drop_up = False
        if y + pop_h > sh - 16:
            y = max(8, self.winfo_rooty() - pop_h - 3)
            drop_up = True

        if self.winfo_viewable() and pop_h > 36:
            start_h = max(18, pop_h // 4)
            sy = (y + pop_h - start_h) if drop_up else y
            top.geometry(f"{pop_w}x{start_h}+{x}+{sy}")
            top.deiconify()
            top.lift()
            acquire_hires_timer()
            self._popup_hires = True
            t0 = time.perf_counter()
            dur = 0.095

            def _slide_pop():
                self._popup_anim_job = None
                if self._popup is not top or not top.winfo_exists():
                    self._stop_popup_anim()
                    return
                u = min(1.0, (time.perf_counter() - t0) / dur)
                eased = 1.0 - (1.0 - u) ** 4
                cur_h = max(start_h, round(start_h + (pop_h - start_h) * eased))
                cy = (y + pop_h - cur_h) if drop_up else y
                try:
                    top.geometry(f"{pop_w}x{cur_h}+{x}+{cy}")
                except tk.TclError:
                    self._stop_popup_anim()
                    return
                if u < 1.0:
                    self._popup_anim_job = self.after(8, _slide_pop)
                else:
                    self._stop_popup_anim()

            self._popup_anim_job = self.after(8, _slide_pop)
        else:
            top.geometry(f"{pop_w}x{pop_h}+{x}+{y}")
            top.deiconify()
            top.lift()
        top.bind("<Escape>", lambda _e: self._close_popup())
        top.bind("<FocusOut>", lambda _e: self.after(10, self._check_focus_close))

        def _click_outside(ev):
            if not top.winfo_exists():
                return
            rx, ry = ev.x_root, ev.y_root
            tx, ty = top.winfo_rootx(), top.winfo_rooty()
            if not (tx <= rx <= tx + top.winfo_width() and ty <= ry <= ty + top.winfo_height()):
                self._close_popup()

        top.bind("<Button-1>", _click_outside)
        try:
            top.grab_set()
        except tk.TclError:
            pass
        top.focus_set()

    def _check_focus_close(self):
        pop = self._popup
        if pop is None or not pop.winfo_exists():
            return
        try:
            focused = pop.focus_get()
            if focused is None or focused.winfo_toplevel() is not pop:
                self._close_popup()
        except tk.TclError:
            self._close_popup()

    def _pick(self, val: str):
        if self._var.get() != val:
            self._var.set(val)
        if callable(self._command):
            self._command(val)
        self._render()

    def refresh_corners(self):
        if self.winfo_exists():
            self._render()

    def _render(self):
        if not self.winfo_exists():
            return
        w = max(int(self["width"]), self.winfo_width() if self.winfo_width() > 2 else int(self["width"]))
        h = int(self["height"])
        t = self._theme
        fill = t.panel_3 if self._hovered else self._fill_bg
        rim = t.panel_border if self._hovered else t.line
        self.delete("all")
        if ImageTk is not None:
            ph = ImageTk.PhotoImage(_render_rounded_box_img(w, h, self._outer_bg, fill, rim, 7, 1), master=self)
            self._photo = ph
            self.create_image(0, 0, image=ph, anchor="nw")
            cph = ImageTk.PhotoImage(render_vector_icon("chevron_down", 11, t.muted), master=self)
            self._chev_photo = cph
            self.create_image(w - 11, h // 2, image=cph, anchor="center")
        self.create_text(10, h / 2.0, text=self._display_text(), fill=self._fg, font=("Segoe UI", self._font_size, "bold"), anchor="w")


@lru_cache(maxsize=512)
def _toggle_pill_frame(
    w: int, h: int, bg: str, track_hex: str, rim_hex: str, knob_hex: str, pos_q: int, rounded: bool,
) -> Image.Image:
    aa = 4
    sw, sh = w * aa, h * aa
    img = Image.new("RGBA", (sw, sh), hex_to_rgba(bg, 255))
    draw = ImageDraw.Draw(img)
    pad = aa // 2
    rad = (sh // 2) if rounded else 0
    if rad > 0:
        draw.rounded_rectangle(
            (pad, pad, sw - pad - 1, sh - pad - 1),
            radius=rad, fill=hex_to_rgba(track_hex, 255), outline=hex_to_rgba(rim_hex, 255), width=aa,
        )
    else:
        draw.rectangle(
            (pad, pad, sw - pad - 1, sh - pad - 1),
            fill=hex_to_rgba(track_hex, 255), outline=hex_to_rgba(rim_hex, 255), width=aa,
        )
    p = pos_q / 8.0
    knob_d = sh - 8 * aa
    ky0 = (sh - knob_d) // 2
    kx0 = round(4 * aa + p * (sw - knob_d - 8 * aa))
    if rounded:
        draw.ellipse((kx0, ky0, kx0 + knob_d, ky0 + knob_d), fill=hex_to_rgba(knob_hex, 255))
    else:
        draw.rectangle((kx0, ky0, kx0 + knob_d, ky0 + knob_d), fill=hex_to_rgba(knob_hex, 255))
    return img.resize((w, h), Image.Resampling.LANCZOS)


class TogglePill(tk.Canvas):
    """Zero-alloc 9-frame cached 60fps pill/square switch bound to a tk.BooleanVar."""

    def __init__(
        self,
        parent: tk.Misc,
        variable: tk.BooleanVar,
        theme: AppTheme,
        *,
        command=None,
        bg: str | None = None,
        width: int = 36,
        height: int = 20,
    ):
        self._theme = theme
        self._bg = bg or parent.cget("bg")
        self._var = variable
        self._command = command
        self._pill_w = int(width)
        self._pill_h = int(height)
        self._pos = 1.0 if bool(variable.get()) else 0.0
        self._target_pos = self._pos
        self._hovered = False
        self._disabled = False
        self._anim_job = None
        self._hires = False
        self._last_t = 0.0
        self._frames: dict[tuple[int, bool, bool], object] = {}
        self._img_item = None
        super().__init__(
            parent, width=self._pill_w, height=self._pill_h, bg=self._bg,
            bd=0, highlightthickness=0, cursor="hand2", takefocus=True,
        )
        self.bind("<Button-1>", self._toggle)
        self.bind("<space>", self._toggle)
        self.bind("<Return>", self._toggle)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self._trace_id = self._var.trace_add("write", lambda *_: self._on_var_changed())
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._render()

    def _set_hires(self, active: bool):
        if active == self._hires:
            return
        self._hires = active
        if active:
            acquire_hires_timer()
        else:
            release_hires_timer()

    def _on_destroy(self, event):
        if event.widget is self:
            if self._anim_job is not None:
                try:
                    self.after_cancel(self._anim_job)
                except tk.TclError:
                    pass
                self._anim_job = None
            self._set_hires(False)
            if self._trace_id:
                try:
                    self._var.trace_remove("write", self._trace_id)
                except tk.TclError:
                    pass
                self._trace_id = None

    def refresh_corners(self):
        self._frames.clear()
        if self.winfo_exists():
            self._render()

    def set_disabled(self, disabled: bool):
        self._disabled = bool(disabled)
        self.configure(cursor="" if self._disabled else "hand2")
        self._render()

    def _set_hover(self, hovered: bool):
        want = bool(hovered and not self._disabled)
        if self._hovered != want:
            self._hovered = want
            self._render()

    def _on_var_changed(self):
        self._target_pos = 1.0 if bool(self._var.get()) else 0.0
        if not self.winfo_exists():
            return
        if not self.winfo_ismapped():
            self._pos = self._target_pos
            self._render()
            return
        self._kick_anim()

    def _kick_anim(self):
        if not self.winfo_exists():
            return
        if not self.winfo_ismapped():
            self._pos = self._target_pos
            self._render()
            return
        if self._anim_job is None:
            self._set_hires(True)
            self._last_t = time.perf_counter()
            self._anim_job = self.after(8, self._step_anim)

    def _step_anim(self):
        self._anim_job = None
        if not self.winfo_exists():
            self._set_hires(False)
            return
        now = time.perf_counter()
        dt = max(0.004, min(0.05, now - self._last_t))
        self._last_t = now
        dp = dt / 0.135
        self._pos = min(self._target_pos, self._pos + dp) if self._pos < self._target_pos else max(self._target_pos, self._pos - dp)
        self._render()
        if abs(self._pos - self._target_pos) > 0.005:
            self._anim_job = self.after(8, self._step_anim)
        else:
            self._set_hires(False)

    def _toggle(self, _event=None):
        if self._disabled:
            return "break"
        self._var.set(not bool(self._var.get()))
        if callable(self._command):
            self._command()
        return "break"

    def _get_frame(self, pos_q: int, hovered: bool, disabled: bool):
        key = (pos_q, hovered, disabled)
        ph = self._frames.get(key)
        if ph is not None:
            return ph
        p = pos_q / 8.0
        t = self._theme
        if disabled:
            track_hex, rim_hex, knob_hex = t.panel_2, t.line, mix_hex(t.panel_2, t.muted, 0.55)
        else:
            h = 1.0 if hovered else 0.0
            track_hex = mix_hex(mix_hex(t.panel_3, t.btn_hover, h), mix_hex(t.primary, t.primary_hover, h), p)
            off_rim = mix_hex(t.line, t.muted, 0.35)
            on_rim = mix_hex(t.primary, "#ffffff", 0.14 if hovered else 0.04)
            rim_hex = mix_hex(mix_hex(off_rim, t.panel_border, h), on_rim, p)
            off_knob = mix_hex(t.muted, t.text, 0.42)
            knob_hex = mix_hex(mix_hex(off_knob, t.text, 0.5 * h), t.primary_fg, p)
        im = _toggle_pill_frame(self._pill_w, self._pill_h, self._bg, track_hex, rim_hex, knob_hex, pos_q, is_rounded_ui())
        ph = ImageTk.PhotoImage(im, master=self)
        self._frames[key] = ph
        return ph

    def _render(self):
        if not self.winfo_exists():
            return
        p = ease_out_cubic(self._pos) if self._target_pos > 0.5 else 1.0 - ease_out_cubic(1.0 - self._pos)
        if ImageTk is None:
            self.delete("all")
            self.create_rectangle(1, 1, self._pill_w - 1, self._pill_h - 1, fill=mix_hex(self._theme.panel_3, self._theme.primary, p))
            return
        pos_q = max(0, min(8, int(round(p * 8.0))))
        ph = self._get_frame(pos_q, self._hovered, self._disabled)
        if self._img_item is None:
            self._img_item = self.create_image(0, 0, image=ph, anchor="nw")
        else:
            self.itemconfigure(self._img_item, image=ph)


class ToggleRow(tk.Frame):
    """Full-width settings row with optional rounded tag pill, subtitle, and animated pill toggle."""

    def __init__(
        self,
        parent: tk.Misc,
        label: str,
        variable: tk.BooleanVar,
        theme: AppTheme,
        *,
        command=None,
        subtitle: str = "",
        tag: str = "",
        tag_color: str = "",
        bg: str | None = None,
    ):
        row_bg = bg or parent.cget("bg")
        super().__init__(parent, bg=row_bg, cursor="hand2")
        self._theme = theme
        self.pill = TogglePill(self, variable, theme, command=command, bg=row_bg)
        self.pill.pack(side="right", padx=(10, 0))

        left = tk.Frame(self, bg=row_bg, cursor="hand2")
        left.pack(side="left", fill="x", expand=True)
        top = tk.Frame(left, bg=row_bg, cursor="hand2")
        top.pack(fill="x")
        self.label = tk.Label(
            top, text=label, bg=row_bg, fg=theme.text,
            font=("Segoe UI", 9, "bold"), anchor="w", justify="left", cursor="hand2",
        )
        self.label.pack(side="left")
        widgets = [self, left, top, self.label]
        if tag:
            tc = tag_color or theme.accent_hi
            pill_lbl = make_rounded_pill_label(
                top, tag,
                bg=mix_hex(row_bg, tc, 0.22), fg=tc, border=mix_hex(row_bg, tc, 0.55),
                outer_bg=row_bg, font_size=7, bold=True, padx=6, pady=1, radius=5,
            )
            pill_lbl.pack(side="left", padx=(6, 0))
            widgets.append(pill_lbl)
        if subtitle:
            sub = tk.Label(
                left, text=subtitle, bg=row_bg, fg=theme.muted,
                font=("Segoe UI", 8), anchor="w", justify="left", cursor="hand2",
            )
            sub.pack(fill="x", pady=(1, 0))
            widgets.append(sub)
        for w in widgets:
            w.bind("<Button-1>", self.pill._toggle)


class _SegButtonProxy:
    def __init__(self, seg: "SegmentedControl", value: str):
        self._seg = seg
        self._value = value

    def invoke(self):
        self._seg._select(self._value)

    def configure(self, **_kw):
        pass

    config = configure


class SegmentedControl(tk.Canvas):
    """Zero-alloc 60fps sliding segmented control using persistent canvas polygons (obeys rounded/square corners)."""

    def __init__(
        self,
        parent: tk.Misc,
        variable: tk.StringVar,
        options: tuple[tuple[str, str], ...],
        theme: AppTheme,
        *,
        command=None,
        disabled_values: frozenset[str] = frozenset(),
        compact: bool = False,
        equal_width: bool = True,
        primary_active: bool = False,
        bg: str | None = None,
        outer_bg: str | None = None,
    ):
        self._theme = theme
        self._var = variable
        self._seg_options = tuple(options)
        self._command = command
        self._disabled = set(disabled_values)
        self._compact = bool(compact)
        self._equal_width = bool(equal_width)
        self._primary_active = bool(primary_active)
        self._track_bg = bg or theme.panel_2
        self._outer_bg = outer_bg or parent.cget("bg")
        self._font_size = 8 if compact else 9
        self._height = 28 if compact else 32
        self._hovered_idx = -1
        self._track_photo = None
        self._track_item = None
        self._hover_item = None
        self._pill_item = None
        self._label_items: list[int] = []
        self._last_w = 0
        self._anim_job = None
        self._last_t = 0.0

        idx = self._active_index()
        self._cur_idx = float(idx)
        self._target_idx = float(idx)
        self._seg_bounds: list[tuple[float, float]] = []
        self._buttons = {val: _SegButtonProxy(self, val) for val, _ in self._seg_options}

        super().__init__(
            parent, width=self._compute_req_width(parent), height=self._height, bg=self._outer_bg,
            bd=0, highlightthickness=0, cursor="hand2", takefocus=True,
        )
        self._hires = False
        self._last_cfg_w = 0
        self.bind("<Configure>", self._on_configure)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self._trace_id = self._var.trace_add("write", lambda *_: self._on_var_changed())
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._rebuild_geometry()

    def _on_configure(self, event=None):
        w = event.width if event is not None else self.winfo_width()
        if w != self._last_cfg_w:
            self._last_cfg_w = w
            self._rebuild_geometry()

    def refresh_corners(self):
        self._geom_key = None
        if self.winfo_exists():
            self._rebuild_geometry()

    def _compute_req_width(self, master: tk.Misc | None = None) -> int:
        f = _get_font("Segoe UI", self._font_size, "bold", master=master if master is not None else self)
        pad = 16 if self._compact else 22
        if self._equal_width:
            max_w = max((f.measure(lbl) + pad for _, lbl in self._seg_options), default=56)
            return max_w * len(self._seg_options) + 8
        return sum(f.measure(lbl) + pad for _, lbl in self._seg_options) + 8

    def _active_index(self) -> int:
        cur = self._var.get()
        for i, (val, _) in enumerate(self._seg_options):
            if val == cur:
                return i
        return 0

    def _set_hires(self, active: bool):
        if active == self._hires:
            return
        self._hires = active
        if active:
            acquire_hires_timer()
        else:
            release_hires_timer()

    def _on_destroy(self, event):
        if event.widget is self:
            if self._anim_job is not None:
                try:
                    self.after_cancel(self._anim_job)
                except tk.TclError:
                    pass
                self._anim_job = None
            self._set_hires(False)
            if self._trace_id:
                try:
                    self._var.trace_remove("write", self._trace_id)
                except tk.TclError:
                    pass
                self._trace_id = None

    def _on_var_changed(self):
        self._target_idx = float(self._active_index())
        if not self.winfo_exists():
            return
        if not self.winfo_ismapped():
            self._cur_idx = self._target_idx
            self._update_pill()
            return
        if self._anim_job is None:
            self._set_hires(True)
            self._last_t = time.perf_counter()
            self._anim_job = self.after(8, self._step_anim)

    def _step_anim(self):
        self._anim_job = None
        if not self.winfo_exists():
            self._set_hires(False)
            return
        now = time.perf_counter()
        dt = max(0.004, min(0.05, now - self._last_t))
        self._last_t = now
        diff = self._target_idx - self._cur_idx
        if abs(diff) <= 0.012:
            self._cur_idx = self._target_idx
            self._update_pill()
            self._set_hires(False)
            return
        self._cur_idx += diff * min(1.0, 1.0 - math.exp(-dt * 24.0))
        self._update_pill()
        self._anim_job = self.after(8, self._step_anim)

    def _index_at_x(self, x: float) -> int:
        for i, (x0, x1) in enumerate(self._seg_bounds):
            if x0 <= x <= x1:
                return i
        return -1

    def _on_motion(self, event):
        idx = self._index_at_x(event.x)
        if idx != self._hovered_idx:
            self._hovered_idx = idx
            val = self._seg_options[idx][0] if 0 <= idx < len(self._seg_options) else None
            self.configure(cursor="" if (val in self._disabled or idx < 0) else "hand2")
            self._update_pill()

    def _on_leave(self, _event):
        if self._hovered_idx != -1:
            self._hovered_idx = -1
            self._update_pill()

    def _on_click(self, event):
        idx = self._index_at_x(event.x)
        if 0 <= idx < len(self._seg_options):
            self._select(self._seg_options[idx][0])

    def _select(self, value: str):
        if value in self._disabled:
            return
        if self._var.get() != value:
            self._var.set(value)
        else:
            self._on_var_changed()
        if callable(self._command):
            self._command()

    def _sync(self):
        self._on_var_changed()

    def _rebuild_geometry(self):
        if not self.winfo_exists() or not self._seg_options:
            return
        w = max(int(self["width"]), self.winfo_width() if self.winfo_width() > 2 else int(self["width"]))
        geom_key = (w, _UI_CORNERS)
        if getattr(self, "_geom_key", None) == geom_key and self._pill_item is not None:
            return
        self._last_w = w
        self._geom_key = geom_key
        h = self._height
        n = len(self._seg_options)
        inner_pad = 3
        usable_w = max(10, w - inner_pad * 2)

        bounds = []
        if self._equal_width:
            seg_w = usable_w / n
            for i in range(n):
                bounds.append((inner_pad + i * seg_w, inner_pad + (i + 1) * seg_w))
        else:
            f = _get_font("Segoe UI", self._font_size, "bold", master=self)
            widths = [f.measure(lbl) + (16 if self._compact else 22) for _, lbl in self._seg_options]
            tot = max(1, sum(widths))
            cx = float(inner_pad)
            for bw in widths:
                sw_i = usable_w * (bw / tot)
                bounds.append((cx, cx + sw_i))
                cx += sw_i
        self._seg_bounds = bounds

        t = self._theme
        self.delete("all")
        self._label_items.clear()
        self._pill_photos = {}
        self._hov_photos = {}
        self._pill_img_key = None
        self._hov_img_key = None
        hov_fill = mix_hex(self._track_bg, t.panel_3, 0.55)
        pill_fill = t.primary if self._primary_active else t.panel_3
        pill_rim = mix_hex(t.primary, t.primary_border, 0.72) if self._primary_active else t.panel_border
        if ImageTk is not None:
            ph = ImageTk.PhotoImage(_render_rounded_box_img(w, h, self._outer_bg, self._track_bg, t.line, 8, 1), master=self)
            self._track_photo = ph
            self._track_item = self.create_image(0, 0, image=ph, anchor="nw")
            self._hover_item = self.create_image(inner_pad, inner_pad, anchor="nw", state="hidden")
            self._pill_item = self.create_image(inner_pad, inner_pad, anchor="nw")
        else:
            self._track_item = self.create_rectangle(1, 1, w - 2, h - 2, fill=self._track_bg, outline=t.line)
            self._hover_item = self.create_rectangle(0, 0, 2, 2, fill=hov_fill, outline="", state="hidden")
            self._pill_item = self.create_rectangle(inner_pad, inner_pad, inner_pad + 10, h - inner_pad, fill=pill_fill, outline=pill_rim, width=1)
        for i, (_val, label) in enumerate(self._seg_options):
            x0, x1 = bounds[i]
            tid = self.create_text((x0 + x1) / 2.0, h / 2.0, text=label, fill=t.muted, font=("Segoe UI", self._font_size, "bold"))
            self._label_items.append(tid)
        self._update_pill()

    def _update_pill(self):
        if not self.winfo_exists() or not self._seg_bounds or self._pill_item is None:
            return
        h = self._height
        n = len(self._seg_options)
        inner_pad = 3
        ph_h = max(4, h - inner_pad * 2)
        i0 = max(0, min(n - 1, int(math.floor(self._cur_idx))))
        i1 = max(0, min(n - 1, int(math.ceil(self._cur_idx))))
        frac = self._cur_idx - i0
        px0 = self._seg_bounds[i0][0] + (self._seg_bounds[i1][0] - self._seg_bounds[i0][0]) * frac
        px1 = self._seg_bounds[i0][1] + (self._seg_bounds[i1][1] - self._seg_bounds[i0][1]) * frac
        t = self._theme
        hov_fill = mix_hex(self._track_bg, t.panel_3, 0.55)
        pill_fill = t.primary if self._primary_active else t.panel_3
        pill_rim = mix_hex(t.primary, t.primary_border, 0.72) if self._primary_active else t.panel_border

        if 0 <= self._hovered_idx < n and self._seg_options[self._hovered_idx][0] not in self._disabled:
            hx0, hx1 = self._seg_bounds[self._hovered_idx]
            if ImageTk is not None:
                hw = max(4, round(hx1 - hx0))
                hkey = (hw, ph_h, _UI_CORNERS)
                if self._hov_img_key != hkey:
                    hph = self._hov_photos.get(hkey)
                    if hph is None:
                        hph = ImageTk.PhotoImage(
                            _render_rounded_box_img(hw, ph_h, self._track_bg, hov_fill, hov_fill, 6, 1),
                            master=self,
                        )
                        self._hov_photos[hkey] = hph
                    self.itemconfigure(self._hover_item, image=hph)
                    self._hov_img_key = hkey
                self.coords(self._hover_item, round(hx0), inner_pad)
            else:
                self.coords(self._hover_item, hx0, inner_pad, hx1, h - inner_pad)
            self.itemconfigure(self._hover_item, state="normal")
        else:
            self.itemconfigure(self._hover_item, state="hidden")

        if ImageTk is not None:
            pw = max(4, round(px1 - px0))
            pkey = (pw, ph_h, _UI_CORNERS)
            if self._pill_img_key != pkey:
                pph = self._pill_photos.get(pkey)
                if pph is None:
                    pph = ImageTk.PhotoImage(
                        _render_rounded_box_img(pw, ph_h, self._track_bg, pill_fill, pill_rim, 6, 1),
                        master=self,
                    )
                    self._pill_photos[pkey] = pph
                self.itemconfigure(self._pill_item, image=pph)
                self._pill_img_key = pkey
            self.coords(self._pill_item, round(px0), inner_pad)
        else:
            self.coords(self._pill_item, px0, inner_pad, px1, h - inner_pad)

        active_fg = t.primary_fg if self._primary_active else (t.accent_hi if t.name != "Modern" else t.text)
        for i, (val, _label) in enumerate(self._seg_options):
            weight = max(0.0, 1.0 - abs(self._cur_idx - i))
            if val in self._disabled:
                fg = mix_hex(self._track_bg, t.muted, 0.55)
            else:
                base_fg = t.text if i == self._hovered_idx else t.muted
                fg = mix_hex(base_fg, active_fg, weight)
            self.itemconfigure(self._label_items[i], fill=fg)


class ThemeSwatchStrip(tk.Frame):
    """5-theme horizontal pill selector showing each theme's static eye/emblem logo (zero-alloc hover swap)."""

    def __init__(
        self,
        parent: tk.Misc,
        variable: tk.StringVar,
        theme: AppTheme,
        *,
        command=None,
        bg: str | None = None,
        horizontal: bool = True,
    ):
        self._theme = theme
        self._var = variable
        self._command = command
        self._horizontal = bool(horizontal)
        strip_bg = bg or parent.cget("bg")
        super().__init__(parent, bg=strip_bg)
        self._tiles: dict[str, tk.Canvas] = {}
        self._hovered: dict[str, bool] = {n: False for n in APP_THEME_NAMES}
        self._photos: dict[tuple, object] = {}
        self._tile_items: dict[str, tuple[int, int]] = {}
        self._tile_sizes: dict[str, tuple[int, int, str]] = {}
        self._tile_jobs: dict[str, str] = {}

        tile_h = 36 if horizontal else 52
        f = _get_font("Segoe UI", 8, "bold", master=self)
        for col, name in enumerate(APP_THEME_NAMES):
            req_w = (f.measure(name) + 40) if horizontal else 78
            if horizontal:
                self.columnconfigure(col, weight=req_w)
            else:
                self.columnconfigure(col, weight=1, uniform="vb_theme_swatch")
            c = tk.Canvas(
                self, height=tile_h, width=req_w, bg=strip_bg,
                bd=0, highlightthickness=0, cursor="hand2",
            )
            c.grid(row=0, column=col, sticky="ew", padx=(0, 6) if col < len(APP_THEME_NAMES) - 1 else 0)
            c.bind("<Configure>", lambda e, n=name: self._on_tile_cfg(n, e))
            c.bind("<Button-1>", lambda _e, n=name: self._choose(n))
            c.bind("<Enter>", lambda _e, n=name: self._set_hover(n, True))
            c.bind("<Leave>", lambda _e, n=name: self._set_hover(n, False))
            self._tiles[name] = c

        self._trace_id = self._var.trace_add("write", lambda *_: self._render_all())
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._render_all()

    def _on_destroy(self, event):
        if event.widget is self:
            for name, job in list(self._tile_jobs.items()):
                c = self._tiles.get(name)
                if c is not None and c.winfo_exists():
                    try:
                        c.after_cancel(job)
                    except tk.TclError:
                        pass
            self._tile_jobs.clear()
            if self._trace_id:
                try:
                    self._var.trace_remove("write", self._trace_id)
                except tk.TclError:
                    pass
                self._trace_id = None

    def _on_tile_cfg(self, name: str, event):
        sig = (event.width, event.height, _UI_CORNERS)
        if self._tile_sizes.get(name) == sig:
            return
        c = self._tiles.get(name)
        if c is None or not c.winfo_exists():
            return
        if name not in self._tile_items or not c.winfo_viewable():
            self._render_tile(name, rebuild=True)
            return
        prev = self._tile_jobs.pop(name, None)
        if prev is not None:
            try:
                c.after_cancel(prev)
            except tk.TclError:
                pass
        self._tile_jobs[name] = c.after(50, lambda n=name: (self._tile_jobs.pop(n, None), self._render_tile(n, rebuild=True)))

    def refresh_corners(self):
        self._tile_sizes.clear()
        self._photos.clear()
        if self.winfo_exists():
            for name in APP_THEME_NAMES:
                self._render_tile(name, rebuild=True)

    def _set_hover(self, name: str, hovered: bool):
        if self._hovered.get(name) != hovered:
            self._hovered[name] = hovered
            self._render_tile(name)

    def _choose(self, name: str):
        if self._var.get() != name:
            self._var.set(name)
            if callable(self._command):
                self._command(name)
        else:
            self._render_all()

    def _render_all(self):
        for name in APP_THEME_NAMES:
            self._render_tile(name)

    def _render_tile(self, name: str, *, rebuild: bool = False):
        c = self._tiles.get(name)
        if c is None or not c.winfo_exists():
            return
        w = max(54, c.winfo_width() if c.winfo_width() > 4 else int(c["width"]))
        h = int(c["height"])
        sig = (w, h, _UI_CORNERS)
        if rebuild or self._tile_sizes.get(name) != sig or name not in self._tile_items:
            self._tile_sizes[name] = sig
            c.delete("all")
            if ImageTk is not None:
                bg_id = c.create_image(0, 0, anchor="nw")
            else:
                bg_id = c.create_rectangle(1, 1, w - 2, h - 2, fill=self._theme.panel_2, outline=self._theme.line)
            logo_sz = 18 if self._horizontal else 22
            logo_img = load_theme_logo_icon(name, logo_sz)
            if self._horizontal:
                f = _get_font("Segoe UI", 8, "bold", master=c)
                tw = f.measure(name)
                total_w = (logo_sz + 5 if logo_img is not None else 0) + tw
                x0 = max(5, (w - total_w) / 2.0)
                cy = h / 2.0
                if logo_img is not None and ImageTk is not None:
                    lkey = ("logo", name, logo_sz)
                    lph = self._photos.get(lkey)
                    if lph is None:
                        lph = ImageTk.PhotoImage(logo_img, master=c)
                        self._photos[lkey] = lph
                    c.create_image(round(x0), round(cy), image=lph, anchor="w")
                    x0 += logo_sz + 5
                txt_id = c.create_text(round(x0), round(cy), text=name, fill=self._theme.muted, font=("Segoe UI", 8, "bold"), anchor="w")
            else:
                if logo_img is not None and ImageTk is not None:
                    lkey = ("logo", name, logo_sz)
                    lph = self._photos.get(lkey)
                    if lph is None:
                        lph = ImageTk.PhotoImage(logo_img, master=c)
                        self._photos[lkey] = lph
                    c.create_image(w // 2, 18, image=lph, anchor="center")
                txt_id = c.create_text(w // 2, h - 10, text=name, fill=self._theme.muted, font=("Segoe UI", 8, "bold"))
            self._tile_items[name] = (bg_id, txt_id)

        bg_id, txt_id = self._tile_items[name]
        t = self._theme
        spec = APP_THEMES[name]
        active = self._var.get() == name
        hov = bool(self._hovered.get(name, False))
        outer_bg = c.cget("bg")
        hov_f = 1.0 if hov else 0.0
        base_bg = mix_hex(t.panel_2, spec.primary, 0.24) if active else t.panel_2
        fill = mix_hex(base_bg, t.panel_3, 0.45 * hov_f if not active else 0.18 * hov_f)
        rim = spec.accent_hi if active else mix_hex(t.line, spec.accent, 0.65 * hov_f)
        fg = t.accent_hi if (active and t.name != "Modern") else (t.text if active else mix_hex(t.muted, t.text, hov_f))
        if ImageTk is not None:
            pkey = ("bg", name, w, h, _UI_CORNERS, active, hov)
            ph = self._photos.get(pkey)
            if ph is None:
                if len(self._photos) > 48:
                    self._photos = {k: v for k, v in self._photos.items() if k[0] == "logo"}
                ph = ImageTk.PhotoImage(_render_rounded_box_img(w, h, outer_bg, fill, rim, 8, 2 if active else 1), master=c)
                self._photos[pkey] = ph
            c.itemconfigure(bg_id, image=ph)
        else:
            c.itemconfigure(bg_id, fill=fill, outline=rim)
        c.itemconfigure(txt_id, fill=fg)


class RoundedPillLabel(tk.Canvas):
    """Crisp 4x-rounded/square pill badge label supporting dynamic .configure(text=..., fg=..., bg=..., border=...)."""

    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        *,
        bg: str,
        fg: str,
        border: str,
        outer_bg: str | None = None,
        font_size: int = 8,
        bold: bool = True,
        padx: int = 8,
        pady: int = 2,
        radius: int = 6,
        capsule: bool = False,
        icon: str | None = None,
        prefix_text: str | None = None,
        prefix_fg: str | None = None,
    ):
        self._text = str(text)
        self._fill = bg
        self._fg = fg
        self._border = border
        self._outer_bg = outer_bg or parent.cget("bg")
        self._font_size = int(font_size)
        self._bold = bool(bold)
        self._padx = int(padx)
        self._pady = int(pady)
        self._radius = int(radius)
        self._capsule = bool(capsule)
        self._icon = icon
        self._prefix_text = prefix_text
        self._prefix_fg = prefix_fg
        self._pill_photo = None
        self._icon_photo = None
        w, h = self._measure(parent)
        super().__init__(parent, width=w, height=h, bg=self._outer_bg, bd=0, highlightthickness=0)
        self._render()

    def _measure(self, master: tk.Misc | None = None) -> tuple[int, int]:
        weight = "bold" if self._bold else "normal"
        f = _get_font("Segoe UI", self._font_size, weight, master=master if master is not None else self)
        tw = f.measure(self._text) if self._text else 12
        pw = (f.measure(self._prefix_text) + 4) if self._prefix_text else 0
        th = f.metrics("linespace")
        extra = 16 if self._icon else 0
        return max(18, pw + tw + self._padx * 2 + extra), max(16, th + self._pady * 2)

    def _render(self):
        if not self.winfo_exists():
            return
        w, h = self._measure()
        super().configure(width=w, height=h)
        rad = ui_radius((h // 2) if self._capsule else self._radius)
        self.delete("all")
        if ImageTk is not None:
            ph = ImageTk.PhotoImage(_render_rounded_box_img(w, h, self._outer_bg, self._fill, self._border, rad, 1), master=self)
            self._pill_photo = ph
            self.create_image(0, 0, image=ph, anchor="nw")
        else:
            self.create_rectangle(1, 1, w - 2, h - 2, fill=self._fill, outline=self._border)
        weight = "bold" if self._bold else "normal"
        if self._prefix_text:
            f = _get_font("Segoe UI", self._font_size, weight, master=self)
            pw = f.measure(self._prefix_text)
            self.create_text(self._padx, h / 2.0, text=self._prefix_text, fill=self._prefix_fg or self._fg, font=("Segoe UI", self._font_size, weight), anchor="w")
            self.create_text(self._padx + pw + 4, h / 2.0, text=self._text, fill=self._fg, font=("Segoe UI", self._font_size, weight), anchor="w")
        elif self._icon and ImageTk is not None:
            ic = render_vector_icon(self._icon, 12, self._fg)
            iph = ImageTk.PhotoImage(ic, master=self)
            self._icon_photo = iph
            self.create_image(self._padx, h // 2, image=iph, anchor="w")
            self.create_text(self._padx + 15, h / 2.0, text=self._text, fill=self._fg, font=("Segoe UI", self._font_size, weight), anchor="w")
        else:
            self.create_text(w / 2.0, h / 2.0, text=self._text, fill=self._fg, font=("Segoe UI", self._font_size, weight))

    def refresh_corners(self):
        if self.winfo_exists():
            self._render()

    def configure(self, cnf=None, **kw):
        changed = False
        if "text" in kw:
            self._text = str(kw.pop("text"))
            changed = True
        if "fg" in kw:
            self._fg = kw.pop("fg")
            changed = True
        if "bg" in kw:
            self._fill = kw.pop("bg")
            changed = True
        if "border" in kw:
            self._border = kw.pop("border")
            changed = True
        if "icon" in kw:
            self._icon = kw.pop("icon")
            changed = True
        if "highlightbackground" in kw:
            self._border = kw.pop("highlightbackground")
            changed = True
        res = super().configure(cnf, **kw) if (cnf or kw) else None
        if changed:
            self._render()
        return res

    config = configure

    def cget(self, key: str):
        if key == "text":
            return self._text
        if key in ("fg", "foreground"):
            return self._fg
        if key in ("bg", "background"):
            return self._fill
        return super().cget(key)


def make_rounded_pill_label(
    parent: tk.Misc,
    text: str,
    *,
    bg: str,
    fg: str,
    border: str,
    outer_bg: str | None = None,
    font_size: int = 8,
    bold: bool = True,
    padx: int = 8,
    pady: int = 2,
    radius: int = 6,
    capsule: bool = False,
    icon: str | None = None,
    prefix_text: str | None = None,
    prefix_fg: str | None = None,
) -> RoundedPillLabel:
    """Render a crisp 4x-rounded (or square) pill badge label."""
    return RoundedPillLabel(
        parent, text, bg=bg, fg=fg, border=border, outer_bg=outer_bg,
        font_size=font_size, bold=bold, padx=padx, pady=pady,
        radius=radius, capsule=capsule, icon=icon,
        prefix_text=prefix_text, prefix_fg=prefix_fg,
    )


def make_keycap(
    parent: tk.Misc,
    text: str,
    theme: AppTheme,
    *,
    bg: str | None = None,
    fg: str | None = None,
    border: str | None = None,
) -> RoundedPillLabel:
    """Create a tactile rounded/square <kbd> keycap badge (e.g. F7, F8, 1-4)."""
    return RoundedPillLabel(
        parent, text,
        bg=bg or theme.panel_3, fg=fg or theme.text, border=border or theme.panel_border,
        outer_bg=parent.cget("bg"), font_size=8, bold=True, padx=7, pady=2, radius=5,
    )


def refresh_ui_corners(root: tk.Misc | None) -> None:
    """Repaint global rounded/square corners across existing widgets in-place (zero rebuild)."""
    if root is None or not root.winfo_exists():
        return
    stack = [root]
    while stack:
        w = stack.pop()
        fn = getattr(w, "refresh_corners", None)
        if callable(fn):
            try:
                fn()
            except tk.TclError:
                pass
        try:
            stack.extend(w.winfo_children())
        except tk.TclError:
            pass
