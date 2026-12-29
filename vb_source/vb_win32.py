"""Win32 screen capture, PoE2 window detection, click-through overlay style, and global hotkeys."""

from __future__ import annotations

import ctypes
import os
import queue
import sys
import threading
import time
from typing import Callable

import cv2
import mss
import numpy as np

if sys.platform == "win32":
    from ctypes import wintypes

    _USER32 = ctypes.windll.user32
    _USER32.GetForegroundWindow.argtypes = []
    _USER32.GetForegroundWindow.restype = wintypes.HWND
    _USER32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _USER32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _USER32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _USER32.GetWindowTextLengthW.restype = ctypes.c_int
    _USER32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _USER32.GetWindowTextW.restype = ctypes.c_int
    _USER32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _USER32.GetClassNameW.restype = ctypes.c_int
    _USER32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _USER32.FindWindowW.restype = wintypes.HWND
    _USER32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _USER32.GetWindowRect.restype = wintypes.BOOL
    _USER32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _USER32.GetClientRect.restype = wintypes.BOOL
    _USER32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    _USER32.ClientToScreen.restype = wintypes.BOOL
    _USER32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _USER32.GetAncestor.restype = wintypes.HWND
    _USER32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _USER32.GetWindowLongW.restype = ctypes.c_long
    _USER32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    _USER32.SetWindowLongW.restype = ctypes.c_long
    _USER32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    _USER32.SetWindowPos.restype = wintypes.BOOL
    _USER32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _USER32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    _USER32.GetDC.argtypes = [wintypes.HWND]
    _USER32.GetDC.restype = wintypes.HDC
    _USER32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _USER32.ReleaseDC.restype = ctypes.c_int
    _USER32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    _USER32.PrintWindow.restype = wintypes.BOOL
    _USER32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _USER32.ShowWindow.restype = wintypes.BOOL
    _USER32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _USER32.SetForegroundWindow.restype = wintypes.BOOL
    _USER32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    _USER32.RegisterHotKey.restype = wintypes.BOOL
    _USER32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    _USER32.UnregisterHotKey.restype = wintypes.BOOL
    _USER32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _USER32.GetAsyncKeyState.restype = ctypes.c_short
    _USER32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _USER32.PostThreadMessageW.restype = wintypes.BOOL
    _KERNEL32 = ctypes.windll.kernel32
    _KERNEL32.GetCurrentThreadId.argtypes = []
    _KERNEL32.GetCurrentThreadId.restype = wintypes.DWORD
    _KERNEL32.GetCurrentProcess.argtypes = []
    _KERNEL32.GetCurrentProcess.restype = wintypes.HANDLE
    _KERNEL32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _KERNEL32.SetPriorityClass.restype = wintypes.BOOL
    _KERNEL32.GetCurrentThread.argtypes = []
    _KERNEL32.GetCurrentThread.restype = wintypes.HANDLE
    _KERNEL32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    _KERNEL32.SetThreadPriority.restype = wintypes.BOOL
    _GDI32 = ctypes.windll.gdi32
    _GDI32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _GDI32.CreateCompatibleDC.restype = wintypes.HDC
    _GDI32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    _GDI32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    _GDI32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _GDI32.SelectObject.restype = wintypes.HGDIOBJ
    _GDI32.GetDIBits.argtypes = [
        wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
    ]
    _GDI32.GetDIBits.restype = ctypes.c_int
    _GDI32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _GDI32.DeleteObject.restype = wintypes.BOOL
    _GDI32.DeleteDC.argtypes = [wintypes.HDC]
    _GDI32.DeleteDC.restype = wintypes.BOOL
    try:
        _DWMAPI = ctypes.windll.dwmapi
        _DWMAPI.DwmFlush.argtypes = []
        _DWMAPI.DwmFlush.restype = ctypes.c_long
    except Exception:
        _DWMAPI = None
else:
    wintypes = None
    _USER32 = None
    _KERNEL32 = None
    _GDI32 = None
    _DWMAPI = None

_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
_THREAD_PRIORITY_BELOW_NORMAL = -1
_REAL_MSS_FACTORY = mss.mss
_MSS_LOCAL = threading.local()
_FG_POE2_CACHE: tuple[int, float, bool] = (0, 0.0, False)
_FG_APP_OR_POE2_CACHE: tuple[int, float, bool] = (0, 0.0, True)
_MON_CACHE: tuple[float, int | None, dict[str, int] | None] = (0.0, None, None)


def lower_process_priority() -> bool:
    """Keep VaalBattles below normal priority on Windows so PoE2 never gets preempted mid-battle."""
    if _KERNEL32 is None:
        return False
    try:
        return bool(_KERNEL32.SetPriorityClass(_KERNEL32.GetCurrentProcess(), _BELOW_NORMAL_PRIORITY_CLASS))
    except Exception:
        return False


def lower_current_thread_priority() -> bool:
    """Lower the current worker thread priority so background OCR/Monte Carlo yields to PoE2."""
    if _KERNEL32 is None:
        return False
    try:
        return bool(_KERNEL32.SetThreadPriority(_KERNEL32.GetCurrentThread(), _THREAD_PRIORITY_BELOW_NORMAL))
    except Exception:
        return False

_POE2_TITLES = frozenset(("path of exile 2", "path of exile"))
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012
_MOD_NOREPEAT = 0x4000
_MOD_MAP = {"Alt": 0x0001, "Ctrl": 0x0002, "Shift": 0x0004}
_VK_MAP: dict[str, int] = {
    **{c: ord(c) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"},
    **{f"F{i}": 0x6F + i for i in range(1, 25)},
    **{f"NUMPAD{i}": 0x60 + i for i in range(10)},
    "NUMPAD+": 0x6B,
    "NUMPAD-": 0x6D,
    "NUMPAD*": 0x6A,
    "NUMPAD/": 0x6F,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    "HOME": 0x24,
    "END": 0x23,
    "PAGEUP": 0x21,
    "PAGEDOWN": 0x22,
    "PAUSE": 0x13,
    "SPACE": 0x20,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "ESCAPE": 0x1B,
    "BACKSPACE": 0x08,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
}
_CANONICAL_KEY_NAMES: dict[str, str] = {
    **{c: c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"},
    **{f"F{i}": f"F{i}" for i in range(1, 25)},
    **{f"NUMPAD{i}": f"Numpad{i}" for i in range(10)},
    **{f"NUM{i}": f"Numpad{i}" for i in range(10)},
    **{f"KP_{i}": f"Numpad{i}" for i in range(10)},
    "NUMPAD+": "Numpad+", "KP_ADD": "Numpad+",
    "NUMPAD-": "Numpad-", "KP_SUBTRACT": "Numpad-",
    "NUMPAD*": "Numpad*", "KP_MULTIPLY": "Numpad*",
    "NUMPAD/": "Numpad/", "KP_DIVIDE": "Numpad/",
    "INSERT": "Insert", "INS": "Insert",
    "DELETE": "Delete", "DEL": "Delete",
    "HOME": "Home", "END": "End",
    "PAGEUP": "PageUp", "PRIOR": "PageUp", "PGUP": "PageUp",
    "PAGEDOWN": "PageDown", "NEXT": "PageDown", "PGDN": "PageDown",
    "PAUSE": "Pause",
    "SPACE": "Space",
    "TAB": "Tab",
    "ENTER": "Enter", "RETURN": "Enter",
    "ESCAPE": "Escape", "ESC": "Escape",
    "BACKSPACE": "Backspace",
    "-": "-", "MINUS": "-",
    "=": "=", "EQUAL": "=",
    "[": "[", "BRACKETLEFT": "[",
    "]": "]", "BRACKETRIGHT": "]",
    "\\": "\\", "BACKSLASH": "\\",
    ";": ";", "SEMICOLON": ";",
    "'": "'", "APOSTROPHE": "'", "QUOTERIGHT": "'",
    ",": ",", "COMMA": ",",
    ".": ".", "PERIOD": ".",
    "/": "/", "SLASH": "/",
    "`": "`", "GRAVE": "`",
}
_VK_TO_CANONICAL: dict[int, str] = {vk: _CANONICAL_KEY_NAMES[k] for k, vk in _VK_MAP.items()}
_MODIFIER_KEYSYMS = frozenset((
    "Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R",
    "Super_L", "Super_R", "Win_L", "Win_R", "Meta_L", "Meta_R", "Caps_Lock", "Num_Lock", "Scroll_Lock",
))

GLOBAL_HOTKEY_ACTIONS: tuple[str, ...] = ("scan", "toggle_overlay", "edit_overlay", "show_window")
CATAPULT_HOTKEY_ACTIONS: tuple[str, ...] = ("catapult_b1", "catapult_b2", "catapult_b3", "catapult_b4")
ALL_HOTKEY_ACTIONS: tuple[str, ...] = GLOBAL_HOTKEY_ACTIONS + CATAPULT_HOTKEY_ACTIONS

HOTKEY_LABELS: dict[str, str] = {
    "scan": "Smart Scan",
    "toggle_overlay": "Toggle Overlay",
    "edit_overlay": "Edit Overlay Layout",
    "show_window": "Show Window",
    "catapult_b1": "Catapult \u2192 B1",
    "catapult_b2": "Catapult \u2192 B2",
    "catapult_b3": "Catapult \u2192 B3",
    "catapult_b4": "Catapult \u2192 B4",
}

DEFAULT_HOTKEYS: dict[str, str] = {
    "scan": "F7",
    "toggle_overlay": "F8",
    "edit_overlay": "F6",
    "show_window": "F9",
    "catapult_b1": "1",
    "catapult_b2": "2",
    "catapult_b3": "3",
    "catapult_b4": "4",
}

# Default Path of Exile 2 keybinds (plus critical OS shortcuts) blocked from VaalBattles rebinding
POE2_BLOCKED_KEYBINDS: dict[str, str] = {
    # Movement, combat & skill bar
    "W": "Move Up / Skill Slot 5",
    "A": "Move Left",
    "S": "Move Down",
    "D": "Move Right / Detonate",
    "Space": "Dodge Roll / Close UI",
    "Q": "Skill Slot 4",
    "E": "Skill Slot 6",
    "R": "Skill Slot 7",
    "T": "Skill Slot 8",
    "F": "Skill Bar",
    "X": "Weapon Swap",
    "'": "Direct Minions / League Panel",
    # Extended Ctrl skill bar, Shift attack-in-place combat chords & Atlas passive tree
    "Ctrl+Q": "Extended Skill Bar",
    "Ctrl+W": "Extended Skill Bar",
    "Ctrl+E": "Extended Skill Bar",
    "Ctrl+R": "Extended Skill Bar",
    "Ctrl+T": "Extended Skill Bar",
    "Ctrl+F": "Extended Skill Bar",
    "Ctrl+U": "Atlas Passive Tree",
    "Shift+W": "Attack in Place + Movement/Skill",
    "Shift+A": "Attack in Place + Movement",
    "Shift+S": "Attack in Place + Movement",
    "Shift+D": "Attack in Place + Movement/Detonate",
    "Shift+Q": "Attack in Place + Skill Slot 4",
    "Shift+E": "Attack in Place + Skill Slot 6",
    "Shift+R": "Attack in Place + Skill Slot 7",
    "Shift+T": "Attack in Place + Skill Slot 8",
    "Shift+F": "Attack in Place + Skill Bar",
    "Shift+Space": "Attack in Place + Dodge Roll",
    "Shift+1": "Attack in Place + Life Flask",
    "Shift+2": "Attack in Place + Mana Flask",
    # Flasks & temporary bound skills (1-2 are allowed ONLY on Battlefield-prep Catapult slots)
    "1": "Life Flask (Slot 1)",
    "2": "Mana Flask (Slot 2)",
    "6": "Temp Bound Skill 1",
    "7": "Temp Bound Skill 2",
    # UI panels & menus
    "I": "Inventory",
    "P": "Passive Skill Tree",
    "U": "World Map",
    "G": "Skills Panel",
    "C": "Character Screen",
    "J": "Social Screen",
    "L": "Ladder",
    "H": "Challenges",
    "K": "Cosmetics",
    "M": "Microtransaction Shop",
    "N": "Microtransaction List",
    "B": "Events / PvP Panel",
    "V": "League Interface",
    "O": "Options Menu",
    "Z": "Toggle Item Highlighting",
    ";": "Help Panel",
    "/": "Chat Command",
    "Tab": "Overlay Minimap",
    "Enter": "Open Chat",
    "Escape": "Game Menu / Cancel",
    "Backspace": "Chat Input",
    # Camera & performance HUD
    "F1": "Performance Graph",
    "PageUp": "Camera Zoom In",
    "PageDown": "Camera Zoom Out",
    # Windows / clipboard safety
    "Alt+F4": "Windows Close Window",
    "Alt+Tab": "Windows App Switcher",
    "Alt+Space": "Windows System Menu",
    "Ctrl+C": "Copy Item / Clipboard",
    "Ctrl+V": "Paste / Clipboard",
    "Ctrl+X": "Cut / Clipboard",
    "Ctrl+A": "Select All",
    "Ctrl+Z": "Undo",
}
_CATAPULT_ALLOWED_PREP_KEYS = frozenset(("1", "2", "3", "4"))


def find_poe2_hwnd() -> int | None:
    if _USER32 is None:
        return None
    for cls, title in (("POEWindowClass", None), (None, "Path of Exile 2")):
        hwnd = _USER32.FindWindowW(cls, title)
        if hwnd:
            return int(hwnd)
    return None


def find_poe2_client_rect() -> tuple[int, int, int, int] | None:
    """Return (left, top, right, bottom) screen coordinates of PoE2's client area, or None."""
    hwnd = find_poe2_hwnd()
    if not hwnd or _USER32 is None or wintypes is None:
        return None
    rc = wintypes.RECT()
    pt = wintypes.POINT(0, 0)
    if not _USER32.GetClientRect(hwnd, ctypes.byref(rc)):
        return None
    if rc.right <= rc.left or rc.bottom <= rc.top:
        return None
    if not _USER32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    return (int(pt.x), int(pt.y), int(pt.x + rc.right), int(pt.y + rc.bottom))


def find_poe2_window_rect() -> tuple[int, int, int, int] | None:
    """Return (left, top, right, bottom) of Path of Exile 2 window, or None if not running."""
    hwnd = find_poe2_hwnd()
    if not hwnd or _USER32 is None:
        return None
    rc = wintypes.RECT()
    if not _USER32.GetWindowRect(hwnd, ctypes.byref(rc)):
        return None
    if rc.right <= rc.left or rc.bottom <= rc.top:
        return None
    return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))


def is_poe2_in_foreground() -> bool:
    global _FG_POE2_CACHE
    if _USER32 is None:
        return False
    hwnd = int(_USER32.GetForegroundWindow() or 0)
    if not hwnd:
        return False
    now = time.monotonic()
    c_hwnd, c_ts, c_res = _FG_POE2_CACHE
    if hwnd == c_hwnd and (now - c_ts) < 0.25:
        return c_res
    cls_buf = ctypes.create_unicode_buffer(64)
    if _USER32.GetClassNameW(hwnd, cls_buf, len(cls_buf)) and cls_buf.value == "POEWindowClass":
        result = True
    else:
        length = _USER32.GetWindowTextLengthW(hwnd)
        if length:
            buf = ctypes.create_unicode_buffer(length + 1)
            _USER32.GetWindowTextW(hwnd, buf, len(buf))
            result = buf.value.strip().lower() in _POE2_TITLES
        else:
            result = False
    _FG_POE2_CACHE = (hwnd, now, result)
    return result


def is_app_or_poe2_in_foreground() -> bool:
    global _FG_APP_OR_POE2_CACHE
    if _USER32 is None:
        return True
    hwnd = int(_USER32.GetForegroundWindow() or 0)
    if not hwnd:
        return False
    now = time.monotonic()
    c_hwnd, c_ts, c_res = _FG_APP_OR_POE2_CACHE
    if hwnd == c_hwnd and (now - c_ts) < 0.25:
        return c_res
    pid = wintypes.DWORD()
    if _USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) and pid.value == os.getpid():
        result = True
    else:
        result = is_poe2_in_foreground()
    _FG_APP_OR_POE2_CACHE = (hwnd, now, result)
    return result


def activate_main_window(window) -> None:
    """Restore and bring a Tk top-level window to the Win32 foreground."""
    if _USER32 is None or window is None:
        return
    try:
        window.update_idletasks()
        hwnd = _USER32.GetAncestor(window.winfo_id(), 2) or window.winfo_id()
        _USER32.ShowWindow(hwnd, 9)  # SW_RESTORE
        _USER32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _get_thread_mss():
    sct = getattr(_MSS_LOCAL, "sct", None)
    if sct is None:
        sct = _REAL_MSS_FACTORY()
        _MSS_LOCAL.sct = sct
    return sct


def _grab_mss_region(region: dict[str, int]) -> np.ndarray:
    if mss.mss is _REAL_MSS_FACTORY:
        sct = _get_thread_mss()
        try:
            return np.asarray(sct.grab(region), dtype=np.uint8)
        except Exception:
            try:
                sct.close()
            except Exception:
                pass
            _MSS_LOCAL.sct = None
            sct = _get_thread_mss()
            return np.asarray(sct.grab(region), dtype=np.uint8)
    with mss.mss() as sct:
        return np.asarray(sct.grab(region), dtype=np.uint8)


def get_poe2_monitor_rect(*, max_age: float = 2.0) -> dict[str, int]:
    """Return the mss monitor dict covering Path of Exile 2 (or primary monitor fallback)."""
    global _MON_CACHE
    poe_hwnd = find_poe2_hwnd()
    now = time.monotonic()
    c_ts, c_hwnd, c_mon = _MON_CACHE
    if (
        max_age > 0.0
        and c_mon is not None
        and c_hwnd == poe_hwnd
        and (now - c_ts) < max_age
        and mss.mss is _REAL_MSS_FACTORY
    ):
        return dict(c_mon)

    poe_rc = find_poe2_window_rect()
    if mss.mss is _REAL_MSS_FACTORY:
        monitors = _get_thread_mss().monitors
        monitors = monitors[1:] or monitors
    else:
        with mss.mss() as sct:
            monitors = sct.monitors[1:] or sct.monitors
    result = dict(monitors[0])
    if poe_rc is not None:
        rl, rt, rr, rb = poe_rc
        cx = (rl + rr) * 0.5
        cy = (rt + rb) * 0.5
        best_mon = None
        best_area = 0
        for mon in monitors:
            ml, mt = int(mon["left"]), int(mon["top"])
            mr, mb = ml + int(mon["width"]), mt + int(mon["height"])
            if ml <= cx < mr and mt <= cy < mb:
                result = dict(mon)
                best_mon = None
                break
            area = max(0, min(rr, mr) - max(rl, ml)) * max(0, min(rb, mb) - max(rt, mt))
            if area > best_area:
                best_area = area
                best_mon = mon
        if best_mon is not None:
            result = dict(best_mon)
        # If PoE2 runs in Windowed mode (client area strictly smaller than its monitor), align capture and
        # overlay directly to the game client area so overlay widgets never land in wrong spots on screen.
        client_rc = find_poe2_client_rect()
        if client_rc is not None:
            cl, ct, cr, cb = client_rc
            cw, ch = cr - cl, cb - ct
            ml, mt = int(result["left"]), int(result["top"])
            mw, mh = int(result["width"]), int(result["height"])
            if cw >= 640 and ch >= 360 and (cw < mw - 4 or ch < mh - 4):
                il = max(ml, cl)
                it = max(mt, ct)
                ir = min(ml + mw, cr)
                ib = min(mt + mh, cb)
                if ir - il >= 640 and ib - it >= 360:
                    result = {"left": il, "top": it, "width": ir - il, "height": ib - it}
    _MON_CACHE = (now, poe_hwnd, dict(result))
    return result


def _grab_dxcam_monitor_bgr(mon: dict[str, int]) -> np.ndarray | None:
    """Fallback single-frame DXcam grab matching exact DXGI DesktopCoordinates for dual-monitor setups."""
    if sys.platform != "win32":
        return None
    try:
        import dxcam
    except ImportError:
        return None
    target_l = int(mon.get("left", 0))
    target_t = int(mon.get("top", 0))
    target_w = int(mon.get("width", 0))
    target_h = int(mon.get("height", 0))
    target_rect = (target_l, target_t, target_l + target_w, target_t + target_h)
    candidates: list[tuple[int, int]] = []
    try:
        factory = getattr(dxcam, "__factory", None)
        outputs_by_dev = getattr(factory, "outputs", ()) if factory is not None else ()
        for dev_idx, outputs in enumerate(outputs_by_dev):
            for out_idx, out in enumerate(outputs):
                rc = getattr(getattr(out, "desc", None), "DesktopCoordinates", None)
                if rc is not None and (rc.left, rc.top, rc.right, rc.bottom) == target_rect:
                    candidates.append((dev_idx, out_idx))
    except Exception:
        pass
    if not candidates:
        candidates.append((0, 0))
    for dev_idx, out_idx in candidates:
        cam = None
        try:
            cam = dxcam.create(device_idx=dev_idx, output_idx=out_idx, output_color="BGR")
            if cam is not None and int(cam.width) == target_w and int(cam.height) == target_h:
                frame = cam.grab()
                if frame is None:
                    frame = cam.grab()
                if frame is not None and frame.any():
                    return np.asarray(frame, dtype=np.uint8)
        except Exception:
            pass
        finally:
            if cam is not None:
                try:
                    del cam
                except Exception:
                    pass
    return None


def capture_game_region(mon: dict[str, int], box: tuple[int, int, int, int]) -> np.ndarray:
    """Grab only a small monitor-relative (x0, y0, x1, y1) ROI to avoid full-screen BitBlt stalls."""
    mw = int(mon.get("width", 0))
    mh = int(mon.get("height", 0))
    x0 = max(0, min(mw, int(box[0])))
    y0 = max(0, min(mh, int(box[1])))
    x1 = max(x0, min(mw, int(box[2])))
    y1 = max(y0, min(mh, int(box[3])))
    if x1 <= x0 or y1 <= y0:
        return np.empty((0, 0, 3), dtype=np.uint8)
    region = {
        "left": int(mon.get("left", 0)) + x0,
        "top": int(mon.get("top", 0)) + y0,
        "width": x1 - x0,
        "height": y1 - y0,
    }
    bgra = _grab_mss_region(region)
    if bgra.size == 0:
        return np.empty((0, 0, 3), dtype=np.uint8)
    return cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)


def capture_game_frame() -> tuple[np.ndarray, dict[str, int]]:
    """Capture the PoE2 monitor (or primary monitor) as a BGR numpy array plus monitor geometry."""
    mon = get_poe2_monitor_rect(max_age=0.0)
    bgra = _grab_mss_region(mon)
    bgr = cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)
    if not bgr[::16, ::16].any() and not bgr.any():
        # Exclusive Fullscreen / MPO can make MSS BitBlt return an all-black frame while DXcam succeeds.
        cam_bgr = _grab_dxcam_monitor_bgr(mon)
        if cam_bgr is not None:
            return cam_bgr, mon
    return bgr, mon


def flush_dwm() -> None:
    """Wait one DWM compositor frame after hiding overlays so screen grabs never catch a ghost frame."""
    if _DWMAPI is None:
        return
    try:
        _DWMAPI.DwmFlush()
    except Exception:
        pass


def capture_poe2_window_frame(mon: dict[str, int]) -> np.ndarray | None:
    """Capture PoE2's own window surface without topmost overlays (lets overlays stay recordable)."""
    if _USER32 is None or _GDI32 is None:
        return None
    hwnd = find_poe2_hwnd()
    if not hwnd:
        return None
    client_rc = find_poe2_client_rect()
    if client_rc is None:
        return None
    cl, ct, cr, cb = client_rc
    cw, ch = cr - cl, cb - ct
    ml, mt = int(mon.get("left", 0)), int(mon.get("top", 0))
    mw, mh = int(mon.get("width", 0)), int(mon.get("height", 0))
    if cw < 640 or ch < 360 or mw <= 0 or mh <= 0:
        return None
    ox, oy = ml - cl, mt - ct
    if ox < 0 or oy < 0 or ox + mw > cw or oy + mh > ch:
        return None

    sdc = mdc = bmp = old = None
    try:
        sdc = _USER32.GetDC(0)
        if not sdc:
            return None
        mdc = _GDI32.CreateCompatibleDC(sdc)
        if not mdc:
            return None
        bmp = _GDI32.CreateCompatibleBitmap(sdc, cw, ch)
        if not bmp:
            return None
        old = _GDI32.SelectObject(mdc, bmp)
        # PW_CLIENTONLY (1) | PW_RENDERFULLCONTENT (2) grabs PoE2's DWM surface underneath overlays.
        if not _USER32.PrintWindow(hwnd, mdc, 3):
            return None
        buf = np.empty((ch, cw, 4), dtype=np.uint8)
        bmi = (ctypes.c_int32 * 10)(40, cw, -ch, (32 << 16) | 1)
        if not _GDI32.GetDIBits(mdc, bmp, 0, ch, buf.ctypes.data_as(ctypes.c_void_p), bmi, 0):
            return None
        bgr = buf[oy:oy + mh, ox:ox + mw, :3]
        if bgr.shape != (mh, mw, 3) or (not bgr[::16, ::16].any() and not bgr.any()):
            return None
        return np.ascontiguousarray(bgr)
    except Exception:
        return None
    finally:
        if mdc and old:
            try:
                _GDI32.SelectObject(mdc, old)
            except Exception:
                pass
        if bmp:
            try:
                _GDI32.DeleteObject(bmp)
            except Exception:
                pass
        if mdc:
            try:
                _GDI32.DeleteDC(mdc)
            except Exception:
                pass
        if sdc:
            try:
                _USER32.ReleaseDC(0, sdc)
            except Exception:
                pass


def exclude_hwnd_from_capture(hwnd: int | None) -> bool:
    """Best-effort Win32 WDA_EXCLUDEFROMCAPTURE when a caller explicitly opts out of capture."""
    if _USER32 is None or not hwnd:
        return False
    try:
        return bool(_USER32.SetWindowDisplayAffinity(int(hwnd), 0x00000011))
    except Exception:
        return False


def make_click_through(window, *, no_activate: bool = True, exclude_from_capture: bool = False):
    """Configure a Tk Toplevel as a transparent click-through topmost Win32 overlay (recordable by default)."""
    if _USER32 is None:
        return
    try:
        window.update_idletasks()
        hwnd = _USER32.GetAncestor(window.winfo_id(), 2) or window.winfo_id()
        style = _USER32.GetWindowLongW(hwnd, -20)
        # WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        style |= 0x00080000 | 0x00000020 | 0x00000080 | 0x00000008
        if no_activate:
            style |= 0x08000000  # WS_EX_NOACTIVATE
        _USER32.SetWindowLongW(hwnd, -20, style)
        _USER32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040)
        if exclude_from_capture:
            exclude_hwnd_from_capture(int(hwnd))
    except Exception:
        pass


def make_draggable_overlay(window, *, no_activate: bool = True):
    """Configure a tight Tk Toplevel as a topmost, recordable, draggable overlay (not click-through)."""
    if _USER32 is None:
        return
    try:
        window.update_idletasks()
        hwnd = _USER32.GetAncestor(window.winfo_id(), 2) or window.winfo_id()
        style = _USER32.GetWindowLongW(hwnd, -20)
        # WS_EX_TOOLWINDOW | WS_EX_TOPMOST (clear WS_EX_TRANSPARENT so clicks drag the card directly)
        style = (style | 0x00000080 | 0x00000008) & ~0x00000020
        if no_activate:
            style |= 0x08000000  # WS_EX_NOACTIVATE
        _USER32.SetWindowLongW(hwnd, -20, style)
        _USER32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040)
    except Exception:
        pass


def normalize_hotkey(binding: str) -> str | None:
    """Canonicalize a hotkey binding like 'ctrl + shift + f7' -> 'Ctrl+Shift+F7', or None if invalid."""
    if not binding or not isinstance(binding, str):
        return None
    raw_parts = [p.strip() for p in binding.split("+")]
    # Preserve trailing '+' when binding Numpad+ (e.g. 'Ctrl+Numpad+')
    parts: list[str] = []
    i = 0
    while i < len(raw_parts):
        tok = raw_parts[i]
        if tok.upper() == "NUMPAD" and i + 1 < len(raw_parts) and raw_parts[i + 1] == "":
            parts.append("Numpad+")
            i += 2
            continue
        if tok:
            parts.append(tok)
        i += 1
    if not parts:
        return None

    key_canon = _CANONICAL_KEY_NAMES.get(parts[-1].upper())
    if key_canon is None or key_canon.upper() not in _VK_MAP:
        return None

    mods_set: set[str] = set()
    for mod in parts[:-1]:
        mt = mod.title()
        if mt == "Control":
            mt = "Ctrl"
        if mt not in _MOD_MAP:
            return None
        mods_set.add(mt)

    ordered_mods = [m for m in ("Ctrl", "Alt", "Shift") if m in mods_set]
    return "+".join(ordered_mods + [key_canon])


def validate_hotkey_binding(
    binding: str,
    *,
    action: str,
    current_hotkeys: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Validate a candidate keybind against PoE2's default controls and duplicate assignments.

    Returns (True, canonical_binding) on success, or (False, plain_english_reason) if blocked.
    """
    norm = normalize_hotkey(binding)
    if norm is None:
        return False, "Unsupported key. Try F2-F12, Numpad, Insert, Home, End, or a Ctrl/Alt combo."

    # Check PoE2 default bindings (1–4 remain allowed on Battlefield-prep Catapult slots where flasks are hidden)
    if not (action in CATAPULT_HOTKEY_ACTIONS and norm in _CATAPULT_ALLOWED_PREP_KEYS):
        poe_reason = POE2_BLOCKED_KEYBINDS.get(norm)
        if poe_reason is not None:
            return False, f"Blocked: PoE2 normally uses {norm} for {poe_reason}."

    # Prevent duplicate assignments across VaalBattles actions
    if current_hotkeys:
        for other_act, other_bind in current_hotkeys.items():
            if other_act == action:
                continue
            other_norm = normalize_hotkey(other_bind)
            if other_norm == norm:
                other_lbl = HOTKEY_LABELS.get(other_act, other_act)
                return False, f"{norm} is already assigned to {other_lbl}."

    return True, norm


def sanitize_hotkeys(raw_hotkeys: dict[str, str] | None) -> dict[str, str]:
    """Merge saved hotkeys with defaults, rejecting any invalid, duplicate, or PoE2-blocked bindings."""
    out = dict(DEFAULT_HOTKEYS)
    if not isinstance(raw_hotkeys, dict):
        return out
    chosen: dict[str, str] = {}
    for act in ALL_HOTKEY_ACTIONS:
        cand = raw_hotkeys.get(act)
        if isinstance(cand, str):
            ok, res = validate_hotkey_binding(cand, action=act, current_hotkeys=chosen)
            if ok:
                chosen[act] = res
                continue
        # Fall back to default, or the first unclaimed safe key if another action already took the default
        default_bind = DEFAULT_HOTKEYS[act]
        ok_d, res_d = validate_hotkey_binding(default_bind, action=act, current_hotkeys=chosen)
        if ok_d:
            chosen[act] = res_d
            continue
        fallback = default_bind
        for alt in ("F6", "F10", "F11", "F12", "Shift+Alt+B", "Ctrl+Alt+B"):
            ok_a, res_a = validate_hotkey_binding(alt, action=act, current_hotkeys=chosen)
            if ok_a:
                fallback = res_a
                break
        chosen[act] = fallback
    out.update(chosen)
    return out


def format_catapult_keys_hint(hotkeys: dict[str, str] | None) -> str:
    """Short display summary for Battlefield catapult hotkeys (e.g. '1–4' or 'Numpad1–Numpad4')."""
    hk = hotkeys or DEFAULT_HOTKEYS
    vals = [hk.get(act, DEFAULT_HOTKEYS[act]) for act in CATAPULT_HOTKEY_ACTIONS]
    if vals == ["1", "2", "3", "4"]:
        return "1\u20134"
    if vals == ["Numpad1", "Numpad2", "Numpad3", "Numpad4"]:
        return "Num1\u20134"
    short = [v.replace("Numpad", "Num") for v in vals]
    return "/".join(short)


def tk_event_to_hotkey(event) -> str | None:
    """Convert a Tk KeyPress event into a canonical hotkey string (ignoring standalone modifiers)."""
    keysym = str(getattr(event, "keysym", "") or "")
    if not keysym or keysym in _MODIFIER_KEYSYMS:
        return None

    key_canon: str | None = None
    # On Windows, event.keycode is the exact Win32 VK code (handles Shift+1 / Ctrl+Q accurately)
    keycode = int(getattr(event, "keycode", 0) or 0)
    if sys.platform == "win32" and keycode in _VK_TO_CANONICAL:
        # Distinguish top-row vs numpad cleanly via keysym when Tk reports KP_*
        if keysym.startswith("KP_") and keysym.upper() in _CANONICAL_KEY_NAMES:
            key_canon = _CANONICAL_KEY_NAMES[keysym.upper()]
        else:
            key_canon = _VK_TO_CANONICAL[keycode]
    if key_canon is None:
        key_canon = _CANONICAL_KEY_NAMES.get(keysym.upper())
    if key_canon is None:
        return None

    state = int(getattr(event, "state", 0) or 0)
    ctrl = bool(state & 0x0004)
    shift = bool(state & 0x0001)
    alt = bool(state & 0x20000) or bool(state & 0x0008)
    if _USER32 is not None:
        ctrl = ctrl or bool(_USER32.GetAsyncKeyState(0x11) & 0x8000)
        alt = alt or bool(_USER32.GetAsyncKeyState(0x12) & 0x8000)
        shift = shift or bool(_USER32.GetAsyncKeyState(0x10) & 0x8000)

    mods: list[str] = []
    if ctrl:
        mods.append("Ctrl")
    if alt:
        mods.append("Alt")
    if shift:
        mods.append("Shift")
    return normalize_hotkey("+".join(mods + [key_canon]))


def parse_hotkey(binding: str) -> tuple[int, int] | None:
    """Parse 'Ctrl+Shift+F7' or 'Numpad1' into (win_modifiers, vk_code)."""
    norm = normalize_hotkey(binding)
    if norm is None:
        return None
    parts = norm.split("+")
    if len(parts) >= 2 and parts[-1] == "" and parts[-2] == "Numpad":
        parts = parts[:-2] + ["Numpad+"]
    vk = _VK_MAP.get(parts[-1].upper())
    if vk is None:
        return None
    mods = _MOD_NOREPEAT
    for mod in parts[:-1]:
        mval = _MOD_MAP.get(mod)
        if mval is None:
            return None
        mods |= mval
    return mods, vk


class GlobalHotkeyManager:
    """Background Win32 RegisterHotKey dispatcher polled safely on the Tk main thread."""

    def __init__(self, bindings: dict[str, str]):
        self._bindings = {k: v for k, v in bindings.items() if k in GLOBAL_HOTKEY_ACTIONS}
        self._events: queue.Queue[str] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._registered: dict[str, bool] = {}

    def update_bindings(self, bindings: dict[str, str]):
        """Hot-reload global Win32 hotkey registrations cleanly without restarting the app."""
        self.stop()
        self._bindings = {k: v for k, v in bindings.items() if k in GLOBAL_HOTKEY_ACTIONS}
        while True:
            try:
                self._events.get_nowait()
            except queue.Empty:
                break
        self.start()

    def start(self):
        if _USER32 is None or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="vb-hotkeys")
        self._thread.start()

    def stop(self):
        if _USER32 is not None and self._thread_id:
            try:
                _USER32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=0.5)
            self._thread = None
            self._thread_id = None

    def poll(self) -> list[str]:
        out: list[str] = []
        while True:
            try:
                out.append(self._events.get_nowait())
            except queue.Empty:
                break
        return out

    def _run(self):
        self._thread_id = int(_KERNEL32.GetCurrentThreadId())
        id_to_action: dict[int, str] = {}
        next_id = 1
        for action, binding in self._bindings.items():
            parsed = parse_hotkey(binding)
            if parsed is None:
                self._registered[action] = False
                continue
            mods, vk = parsed
            ok = bool(_USER32.RegisterHotKey(None, next_id, mods, vk))
            self._registered[action] = ok
            if ok:
                id_to_action[next_id] = action
                next_id += 1

        msg = wintypes.MSG()
        while _USER32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == _WM_HOTKEY:
                action = id_to_action.get(int(msg.wParam))
                if action:
                    self._events.put(action)

        for hk_id in id_to_action:
            try:
                _USER32.UnregisterHotKey(None, hk_id)
            except Exception:
                pass


class BattlefieldKeyWatcher:
    """Passive, non-intercepting edge detector for rebindable Battlefield Catapult lane keys (B1-B4).

    Uses Win32 GetAsyncKeyState without RegisterHotKey so keys are never swallowed from PoE2 or other apps.
    """

    def __init__(self, bindings: dict[str, str] | None = None):
        self._compiled: list[tuple[int, int, tuple[int, ...]]] = []  # (lane_digit 1..4, mods_bits, vks)
        self._prev_down: dict[int, bool] = {1: False, 2: False, 3: False, 4: False}
        self.update_bindings(bindings or DEFAULT_HOTKEYS)

    def update_bindings(self, bindings: dict[str, str]):
        claimed = {
            normalize_hotkey(v)
            for v in bindings.values()
            if isinstance(v, str) and normalize_hotkey(v) is not None
        }
        compiled: list[tuple[int, int, tuple[int, ...]]] = []
        for idx, act in enumerate(CATAPULT_HOTKEY_ACTIONS, start=1):
            bind_str = bindings.get(act, DEFAULT_HOTKEYS[act])
            norm = normalize_hotkey(bind_str)
            parsed = parse_hotkey(bind_str)
            if parsed is not None:
                mods, vk = parsed
                mod_bits = mods & 0x0007
                vks: tuple[int, ...] = (vk,)
                # When bound to plain '1'..'4', also accept unclaimed Numpad 1..4 for convenience
                if mod_bits == 0 and norm in _CATAPULT_ALLOWED_PREP_KEYS and f"Numpad{norm}" not in claimed:
                    vks = (vk, 0x60 + int(norm))
                compiled.append((idx, mod_bits, vks))
        self._compiled = compiled
        self.reset()

    def reset(self):
        for d in (1, 2, 3, 4):
            self._prev_down[d] = False

    def poll(self) -> list[int]:
        """Return catapult lanes (1..4) whose configured hotkey was freshly pressed since last poll."""
        if _USER32 is None:
            return []
        cur_mods = 0
        if bool(_USER32.GetAsyncKeyState(0x12) & 0x8000):
            cur_mods |= 0x0001  # Alt
        if bool(_USER32.GetAsyncKeyState(0x11) & 0x8000):
            cur_mods |= 0x0002  # Ctrl
        if bool(_USER32.GetAsyncKeyState(0x10) & 0x8000):
            cur_mods |= 0x0004  # Shift

        pressed: list[int] = []
        for digit, need_mods, vks in self._compiled:
            down = (cur_mods == need_mods) and any(bool(_USER32.GetAsyncKeyState(vk) & 0x8000) for vk in vks)
            if down and not self._prev_down[digit]:
                pressed.append(digit)
            self._prev_down[digit] = down
        return pressed


class DigitKeyWatcher(BattlefieldKeyWatcher):
    """Backwards-compatible default 1-4 watcher (also accepts Numpad 1-4 when using defaults)."""

    def __init__(self):
        super().__init__(DEFAULT_HOTKEYS)
