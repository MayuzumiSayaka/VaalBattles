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
else:
    wintypes = None
    _USER32 = None
    _KERNEL32 = None

_POE2_TITLES = frozenset(("path of exile 2", "path of exile"))
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012
_MOD_NOREPEAT = 0x4000
_MOD_MAP = {"Alt": 0x0001, "Ctrl": 0x0002, "Shift": 0x0004}
_VK_MAP = {
    **{c: ord(c) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"},
    **{f"F{i}": 0x6F + i for i in range(1, 25)},
}

DEFAULT_HOTKEYS = {
    "scan": "F7",
    "toggle_overlay": "F8",
    "show_window": "F9",
}


def find_poe2_hwnd() -> int | None:
    if _USER32 is None:
        return None
    for cls, title in (("POEWindowClass", None), (None, "Path of Exile 2")):
        hwnd = _USER32.FindWindowW(cls, title)
        if hwnd:
            return int(hwnd)
    return None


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
    if _USER32 is None:
        return False
    hwnd = _USER32.GetForegroundWindow()
    if not hwnd:
        return False
    cls_buf = ctypes.create_unicode_buffer(64)
    if _USER32.GetClassNameW(hwnd, cls_buf, len(cls_buf)) and cls_buf.value == "POEWindowClass":
        return True
    length = _USER32.GetWindowTextLengthW(hwnd)
    if length:
        buf = ctypes.create_unicode_buffer(length + 1)
        _USER32.GetWindowTextW(hwnd, buf, len(buf))
        return buf.value.strip().lower() in _POE2_TITLES
    return False


def is_app_or_poe2_in_foreground() -> bool:
    if _USER32 is None:
        return True
    hwnd = _USER32.GetForegroundWindow()
    if not hwnd:
        return False
    pid = wintypes.DWORD()
    if _USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) and pid.value == os.getpid():
        return True
    return is_poe2_in_foreground()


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


def get_poe2_monitor_rect() -> dict[str, int]:
    """Return the mss monitor dict covering Path of Exile 2 (or primary monitor fallback)."""
    poe_rc = find_poe2_window_rect()
    with mss.mss() as sct:
        monitors = sct.monitors[1:] or sct.monitors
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
                    return dict(mon)
                area = max(0, min(rr, mr) - max(rl, ml)) * max(0, min(rb, mb) - max(rt, mt))
                if area > best_area:
                    best_area = area
                    best_mon = mon
            if best_mon is not None:
                return dict(best_mon)
        return dict(monitors[0])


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


def capture_game_frame() -> tuple[np.ndarray, dict[str, int]]:
    """Capture the PoE2 monitor (or primary monitor) as a BGR numpy array plus monitor geometry."""
    mon = get_poe2_monitor_rect()
    with mss.mss() as sct:
        raw = sct.grab(mon)
        bgra = np.asarray(raw, dtype=np.uint8)
        bgr = cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)
    if not bgr.any():
        # Exclusive Fullscreen / MPO can make MSS BitBlt return an all-black frame while DXcam succeeds.
        cam_bgr = _grab_dxcam_monitor_bgr(mon)
        if cam_bgr is not None:
            return cam_bgr, mon
    return bgr, mon


def make_click_through(window, *, no_activate: bool = True):
    """Configure a Tk Toplevel as a transparent click-through topmost Win32 overlay."""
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
    except Exception:
        pass


def parse_hotkey(binding: str) -> tuple[int, int] | None:
    """Parse 'Ctrl+Shift+F7' or 'F7' into (win_modifiers, vk_code)."""
    if not binding:
        return None
    parts = [p.strip() for p in binding.split("+") if p.strip()]
    if not parts:
        return None
    key = parts[-1].upper()
    vk = _VK_MAP.get(key)
    if vk is None:
        return None
    mods = _MOD_NOREPEAT
    for mod in parts[:-1]:
        mval = _MOD_MAP.get(mod.title())
        if mval is None:
            return None
        mods |= mval
    return mods, vk


class GlobalHotkeyManager:
    """Background Win32 RegisterHotKey dispatcher polled safely on the Tk main thread."""

    def __init__(self, bindings: dict[str, str]):
        self._bindings = dict(bindings)
        self._events: queue.Queue[str] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._registered: dict[str, bool] = {}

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


class DigitKeyWatcher:
    """Passive, non-intercepting edge detector for keys 1-4 (top row + numpad) during Battlefield setup.

    Uses Win32 GetAsyncKeyState without RegisterHotKey so keys 1-4 are never swallowed from PoE2 or other apps.
    """

    _DIGIT_VKS: tuple[tuple[int, tuple[int, int]], ...] = (
        (1, (0x31, 0x61)),
        (2, (0x32, 0x62)),
        (3, (0x33, 0x63)),
        (4, (0x34, 0x64)),
    )

    def __init__(self):
        self._prev_down: dict[int, bool] = {1: False, 2: False, 3: False, 4: False}

    def reset(self):
        for d in (1, 2, 3, 4):
            self._prev_down[d] = False

    def poll(self) -> list[int]:
        """Return digits in 1..4 pressed since last poll (ignoring Ctrl/Alt/Shift combinations)."""
        if _USER32 is None:
            return []
        # Skip modifier chords (Ctrl+1, Alt+1, Shift+1) so normal shortcuts never trigger catapult remaps
        if any(bool(_USER32.GetAsyncKeyState(mvk) & 0x8000) for mvk in (0x10, 0x11, 0x12)):
            self.reset()
            return []
        pressed: list[int] = []
        for digit, vks in self._DIGIT_VKS:
            down = any(bool(_USER32.GetAsyncKeyState(vk) & 0x8000) for vk in vks)
            if down and not self._prev_down[digit]:
                pressed.append(digit)
            self._prev_down[digit] = down
        return pressed
