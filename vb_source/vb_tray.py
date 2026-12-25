"""Lightweight native Windows system tray icon and single-instance guard for VaalBattles."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

from PIL import ImageEnhance

from vb_assets import open_asset_image, resolve_asset
from vb_config import APP_DIR, DATA_DIR


def tray_supported() -> bool:
    return sys.platform == "win32"


if sys.platform == "win32":
    from ctypes import wintypes

    _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    _SHELL32 = ctypes.WinDLL("shell32", use_last_error=True)
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _LRESULT = ctypes.c_ssize_t
    _WPARAM = ctypes.c_size_t
    _LPARAM = ctypes.c_ssize_t
    _WNDPROCTYPE = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM)

    _WM_NULL = 0x0000
    _WM_DESTROY = 0x0002
    _WM_CLOSE = 0x0010
    _WM_USER = 0x0400
    _WM_APP = 0x8000
    _WM_TRAY = _WM_USER + 20
    _WM_ACTIVATE_INSTANCE = _WM_APP + 1
    _WM_LBUTTONUP = 0x0202
    _WM_LBUTTONDBLCLK = 0x0203
    _WM_RBUTTONUP = 0x0205
    _WM_CONTEXTMENU = 0x007B

    _NIM_ADD = 0x00000000
    _NIM_MODIFY = 0x00000001
    _NIM_DELETE = 0x00000002
    _NIF_MESSAGE = 0x00000001
    _NIF_ICON = 0x00000002
    _NIF_TIP = 0x00000004

    _MF_STRING = 0x00000000
    _MF_SEPARATOR = 0x00000800
    _TPM_RIGHTALIGN = 0x0008
    _TPM_BOTTOMALIGN = 0x0020
    _TPM_NONOTIFY = 0x0080
    _TPM_RETURNCMD = 0x0100

    _IMAGE_ICON = 1
    _LR_LOADFROMFILE = 0x00000010
    _IDI_APPLICATION = 32512
    _SM_CXSMICON = 49
    _SM_CYSMICON = 50
    _ERROR_ALREADY_EXISTS = 183

    _CMD_OPEN = 1001
    _CMD_SCAN = 1002
    _CMD_OVERLAY = 1003
    _CMD_EXIT = 1004

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROCTYPE),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class _NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uTimeoutOrVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", _GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    _USER32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
    _USER32.DefWindowProcW.restype = _LRESULT
    _USER32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
    _USER32.RegisterClassW.restype = wintypes.ATOM
    _USER32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    _USER32.UnregisterClassW.restype = wintypes.BOOL
    _USER32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _USER32.FindWindowW.restype = wintypes.HWND
    _USER32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _USER32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _USER32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    _USER32.AllowSetForegroundWindow.restype = wintypes.BOOL
    _USER32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _USER32.GetSystemMetrics.restype = ctypes.c_int
    _USER32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    _USER32.CreateWindowExW.restype = wintypes.HWND
    _USER32.DestroyWindow.argtypes = [wintypes.HWND]
    _USER32.DestroyWindow.restype = wintypes.BOOL
    _USER32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
    _USER32.PostMessageW.restype = wintypes.BOOL
    _USER32.PostQuitMessage.argtypes = [ctypes.c_int]
    _USER32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _USER32.GetMessageW.restype = wintypes.BOOL
    _USER32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _USER32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _USER32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    _USER32.LoadImageW.restype = wintypes.HANDLE
    _USER32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    _USER32.LoadIconW.restype = wintypes.HICON
    _USER32.DestroyIcon.argtypes = [wintypes.HICON]
    _USER32.CreatePopupMenu.argtypes = []
    _USER32.CreatePopupMenu.restype = wintypes.HMENU
    _USER32.DestroyMenu.argtypes = [wintypes.HMENU]
    _USER32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    _USER32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
    _USER32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _USER32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _USER32.TrackPopupMenuEx.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
    _USER32.TrackPopupMenuEx.restype = wintypes.BOOL
    _USER32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    _USER32.RegisterWindowMessageW.restype = wintypes.UINT
    _SHELL32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
    _SHELL32.Shell_NotifyIconW.restype = wintypes.BOOL
    _KERNEL32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _KERNEL32.GetModuleHandleW.restype = wintypes.HMODULE
    _KERNEL32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    _KERNEL32.CreateMutexW.restype = wintypes.HANDLE
    _KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _KERNEL32.CloseHandle.restype = wintypes.BOOL


_CLASS_SEQ = 0
_DEFAULT_TRAY_ASSET = "vb_assets/artwork/vaalauras_logo.png"


def _build_temp_ico(asset_path: str | None) -> str | None:
    resolved = resolve_asset(asset_path, APP_DIR, DATA_DIR) if asset_path else None
    if not resolved and asset_path != _DEFAULT_TRAY_ASSET:
        resolved = resolve_asset(_DEFAULT_TRAY_ASSET, APP_DIR, DATA_DIR)
    target = resolved or asset_path
    if not target:
        return None
    try:
        with open_asset_image(target) as raw:
            img = ImageEnhance.Brightness(raw.convert("RGBA")).enhance(1.20)
            fd, path = tempfile.mkstemp(prefix="vaalbattles_tray_", suffix=".ico")
            os.close(fd)
            img.save(path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48)])
            return path
    except Exception:
        return None


class SystemTrayIcon:
    """Background Win32 taskbar tray icon dispatching actions onto a thread-safe callback."""

    def __init__(self, *, icon_asset: str | None, dispatch, on_open, on_scan, on_toggle_overlay, on_exit, get_state):
        self._icon_asset = icon_asset
        self._dispatch = dispatch
        self._on_open = on_open
        self._on_scan = on_scan
        self._on_toggle_overlay = on_toggle_overlay
        self._on_exit = on_exit
        self._get_state = get_state
        self._tooltip = "VaalBattles"
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._hwnd = None
        self._hicon = None
        self._owns_hicon = False
        self._ico_path: str | None = None
        self._wndproc = None
        self._running = False

    @property
    def active(self) -> bool:
        return bool(self._running and self._thread is not None and self._thread.is_alive())

    def start(self) -> bool:
        if not tray_supported():
            return False
        with self._lock:
            if self.active:
                return True
            self._running = True
            self._ready.clear()
            self._thread = threading.Thread(target=self._run_loop, daemon=True, name="vb-tray")
            self._thread.start()
        self._ready.wait(timeout=2.0)
        return bool(self._hwnd)

    def stop(self) -> None:
        if not tray_supported():
            return
        with self._lock:
            hwnd = self._hwnd
            thread = self._thread
            self._running = False
        if hwnd:
            try:
                _USER32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        with self._lock:
            self._thread = None
            self._hwnd = None
        self._cleanup_ico()

    def set_tooltip(self, text: str) -> None:
        clean = str(text or "VaalBattles")[:127]
        if clean == self._tooltip:
            return
        self._tooltip = clean
        if not tray_supported() or not self._hwnd:
            return
        try:
            nid = self._make_nid(_NIF_TIP)
            _SHELL32.Shell_NotifyIconW(_NIM_MODIFY, ctypes.byref(nid))
        except Exception:
            pass

    def set_icon(self, asset_path: str | None) -> None:
        self._icon_asset = asset_path
        if not tray_supported() or not self._hwnd:
            return
        old_hicon, old_owned, old_path = self._hicon, self._owns_hicon, self._ico_path
        self._ico_path = None
        new_hicon = self._load_hicon()
        if not new_hicon:
            self._ico_path = old_path
            return
        self._hicon = new_hicon
        try:
            nid = self._make_nid(_NIF_ICON)
            _SHELL32.Shell_NotifyIconW(_NIM_MODIFY, ctypes.byref(nid))
        except Exception:
            pass
        if old_hicon and old_owned and old_hicon != new_hicon:
            try:
                _USER32.DestroyIcon(old_hicon)
            except Exception:
                pass
        if old_path and old_path != self._ico_path:
            try:
                os.unlink(old_path)
            except OSError:
                pass

    def _cleanup_ico(self) -> None:
        path = self._ico_path
        self._ico_path = None
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _make_nid(self, flags: int):
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = _WM_TRAY
        if self._hicon:
            nid.hIcon = self._hicon
        nid.szTip = self._tooltip[:127]
        return nid

    def _load_hicon(self):
        self._ico_path = _build_temp_ico(self._icon_asset)
        if self._ico_path:
            cx = _USER32.GetSystemMetrics(_SM_CXSMICON) or 16
            cy = _USER32.GetSystemMetrics(_SM_CYSMICON) or 16
            hicon = _USER32.LoadImageW(None, self._ico_path, _IMAGE_ICON, cx, cy, _LR_LOADFROMFILE)
            if not hicon:
                hicon = _USER32.LoadImageW(None, self._ico_path, _IMAGE_ICON, 32, 32, _LR_LOADFROMFILE)
            if hicon:
                self._owns_hicon = True
                return hicon
        self._owns_hicon = False
        return _USER32.LoadIconW(None, ctypes.cast(ctypes.c_void_p(_IDI_APPLICATION), wintypes.LPCWSTR))

    def _show_context_menu(self, hwnd):
        try:
            state = self._get_state() or {}
        except Exception:
            state = {}
        ov_on = bool(state.get("overlay_visible", False))

        menu = _USER32.CreatePopupMenu()
        if not menu:
            return
        try:
            _USER32.AppendMenuW(menu, _MF_STRING, _CMD_OPEN, "Open VaalBattles")
            _USER32.SetMenuDefaultItem(menu, _CMD_OPEN, 0)
            _USER32.AppendMenuW(menu, _MF_STRING, _CMD_SCAN, "Scan Battlefield (F7)")
            _USER32.AppendMenuW(menu, _MF_STRING, _CMD_OVERLAY, "Hide Overlay (F8)" if ov_on else "Show Overlay (F8)")
            _USER32.AppendMenuW(menu, _MF_SEPARATOR, 0, None)
            _USER32.AppendMenuW(menu, _MF_STRING, _CMD_EXIT, "Exit VaalBattles")

            pt = wintypes.POINT()
            _USER32.GetCursorPos(ctypes.byref(pt))
            _USER32.SetForegroundWindow(hwnd)
            cmd = _USER32.TrackPopupMenuEx(
                menu, _TPM_RIGHTALIGN | _TPM_BOTTOMALIGN | _TPM_RETURNCMD | _TPM_NONOTIFY,
                pt.x, pt.y, hwnd, None,
            )
            _USER32.PostMessageW(hwnd, _WM_NULL, 0, 0)
        finally:
            _USER32.DestroyMenu(menu)

        if cmd == _CMD_OPEN:
            self._dispatch(self._on_open)
        elif cmd == _CMD_SCAN:
            self._dispatch(self._on_scan)
        elif cmd == _CMD_OVERLAY:
            self._dispatch(self._on_toggle_overlay)
        elif cmd == _CMD_EXIT:
            self._dispatch(self._on_exit)

    def _run_loop(self):
        global _CLASS_SEQ
        _CLASS_SEQ += 1
        class_name = f"VaalBattlesTrayWindow_{os.getpid()}_{_CLASS_SEQ}"
        hinstance = _KERNEL32.GetModuleHandleW(None)
        taskbar_created = _USER32.RegisterWindowMessageW("TaskbarCreated")

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == _WM_TRAY:
                ev = lparam & 0xFFFF
                if ev in (_WM_LBUTTONUP, _WM_LBUTTONDBLCLK):
                    self._dispatch(self._on_open)
                    return 0
                if ev in (_WM_RBUTTONUP, _WM_CONTEXTMENU):
                    self._show_context_menu(hwnd)
                    return 0
            elif taskbar_created and msg == taskbar_created:
                try:
                    nid = self._make_nid(_NIF_MESSAGE | _NIF_ICON | _NIF_TIP)
                    _SHELL32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid))
                except Exception:
                    pass
                return 0
            elif msg == _WM_CLOSE:
                _USER32.DestroyWindow(hwnd)
                return 0
            elif msg == _WM_DESTROY:
                try:
                    nid = self._make_nid(0)
                    _SHELL32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
                except Exception:
                    pass
                _USER32.PostQuitMessage(0)
                return 0
            return _USER32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc = _WNDPROCTYPE(wndproc)
        wc = _WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        _USER32.RegisterClassW(ctypes.byref(wc))

        hwnd = _USER32.CreateWindowExW(
            0, class_name, "VaalBattlesTray", 0, 0, 0, 0, 0, None, None, hinstance, None,
        )
        if not hwnd:
            self._running = False
            self._ready.set()
            return

        self._hwnd = hwnd
        self._hicon = self._load_hicon()
        nid = self._make_nid(_NIF_MESSAGE | _NIF_ICON | _NIF_TIP)
        _SHELL32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid))
        self._ready.set()

        msg = wintypes.MSG()
        while _USER32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _USER32.TranslateMessage(ctypes.byref(msg))
            _USER32.DispatchMessageW(ctypes.byref(msg))

        if self._hicon and self._owns_hicon:
            try:
                _USER32.DestroyIcon(self._hicon)
            except Exception:
                pass
        self._hicon = None
        self._hwnd = None
        self._running = False
        self._cleanup_ico()
        try:
            _USER32.UnregisterClassW(class_name, hinstance)
        except Exception:
            pass


class SingleInstanceGuard:
    """Ensure only one VaalBattles process runs at a time and wake/restore it on relaunch."""

    def __init__(self, name: str = "VaalBattles"):
        self._name = str(name or "VaalBattles")
        self._mutex_name = f"Local\\{self._name}_SingleInstance_Mutex"
        self._wake_class = f"{self._name}_SingleInstance_Wake"
        self._mutex = None
        self._lock_fh = None
        self._hwnd = None
        self._thread: threading.Thread | None = None
        self._wndproc = None
        self._on_activate = None
        self._ready = threading.Event()
        self._lock = threading.Lock()

    def acquire(self, *, wait_timeout: float = 0.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(wait_timeout or 0.0))
        if sys.platform == "win32":
            while True:
                handle = _KERNEL32.CreateMutexW(None, False, self._mutex_name)
                err = ctypes.get_last_error()
                if handle and err != _ERROR_ALREADY_EXISTS:
                    with self._lock:
                        self._mutex = handle
                    return True
                if handle:
                    _KERNEL32.CloseHandle(handle)
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
        try:
            import fcntl
            state_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "vaalbattles"
            state_dir.mkdir(parents=True, exist_ok=True)
            lock_path = state_dir / f"{self._name.lower()}.lock"
            while True:
                fh = open(lock_path, "a+")
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with self._lock:
                        self._lock_fh = fh
                    return True
                except BlockingIOError:
                    fh.close()
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(0.05)
        except Exception:
            return True

    def notify_existing(self, *, timeout: float = 0.3) -> bool:
        if sys.platform != "win32":
            return False
        deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
        while True:
            hwnd = _USER32.FindWindowW(self._wake_class, None)
            if hwnd:
                pid = wintypes.DWORD(0)
                _USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    try:
                        _USER32.AllowSetForegroundWindow(pid.value)
                    except Exception:
                        pass
                return bool(_USER32.PostMessageW(hwnd, _WM_ACTIVATE_INSTANCE, 0, 0))
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.03)

    def listen(self, on_activate) -> bool:
        if sys.platform != "win32":
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._on_activate = on_activate
                return True
            self._on_activate = on_activate
            self._ready.clear()
            self._thread = threading.Thread(target=self._run_wake_loop, name=f"{self._name}Wake", daemon=True)
            self._thread.start()
        self._ready.wait(timeout=2.0)
        return self._hwnd is not None

    def _run_wake_loop(self):
        hinstance = _KERNEL32.GetModuleHandleW(None)
        class_name = self._wake_class

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == _WM_ACTIVATE_INSTANCE:
                cb = self._on_activate
                if callable(cb):
                    try:
                        cb()
                    except Exception:
                        pass
                return 0
            if msg == _WM_CLOSE:
                _USER32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                _USER32.PostQuitMessage(0)
                return 0
            return _USER32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc = _WNDPROCTYPE(wndproc)
        wc = _WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        _USER32.RegisterClassW(ctypes.byref(wc))

        hwnd = _USER32.CreateWindowExW(
            0, class_name, class_name, 0, 0, 0, 0, 0, None, None, hinstance, None,
        )
        if not hwnd:
            self._ready.set()
            return
        self._hwnd = hwnd
        self._ready.set()

        msg = wintypes.MSG()
        while _USER32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _USER32.TranslateMessage(ctypes.byref(msg))
            _USER32.DispatchMessageW(ctypes.byref(msg))

        self._hwnd = None
        try:
            _USER32.UnregisterClassW(class_name, hinstance)
        except Exception:
            pass

    def release(self) -> None:
        with self._lock:
            hwnd = self._hwnd
            thread = self._thread
            mutex = self._mutex
            lock_fh = self._lock_fh
            self._mutex = None
            self._lock_fh = None
            self._on_activate = None
        if sys.platform == "win32" and hwnd:
            try:
                _USER32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        with self._lock:
            self._thread = None
            self._hwnd = None
        if sys.platform == "win32" and mutex:
            try:
                _KERNEL32.CloseHandle(mutex)
            except Exception:
                pass
        if lock_fh is not None:
            try:
                lock_fh.close()
            except OSError:
                pass
