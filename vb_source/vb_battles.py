"""Launch VaalBattles: Conquerors of Wraeclast Battle Solver & Overlay."""

from __future__ import annotations

import atexit
import ctypes
import faulthandler
import json
import multiprocessing
import os
from pathlib import Path
import re
import sys
import threading
import time
import tkinter as tk
import traceback

for _blas_var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_blas_var, "1")

_MOD_FILE = globals().get("__file__")
if _MOD_FILE:
    _SRC_DIR = os.path.dirname(os.path.abspath(_MOD_FILE))
    if _SRC_DIR not in sys.path:
        sys.path.insert(0, _SRC_DIR)

from vb_config import APP_DIR, APP_USER_MODEL_ID, APP_VERSION, DATA_DIR

_CRASH_LOG_FH = None
_CRASH_LOG_PATH = None
_CRASH_LOCK = threading.Lock()
_PYTHON_CRASH_MAX_BYTES = 256_000


class _NullStream:
    """Safe no-op stream for windowed pythonw/frozen builds where stdout/stderr are None."""

    encoding = "utf-8"

    def write(self, data):
        return len(data) if data else 0

    def flush(self):
        pass

    def isatty(self):
        return False


def _ensure_stdio():
    if sys.stdout is None:
        sys.stdout = _NullStream()
    if sys.stderr is None:
        sys.stderr = _NullStream()


def _redact_home_path(text: str) -> str:
    home = str(Path.home())
    if not home:
        return text
    if sys.platform == "win32":
        pattern = re.escape(home).replace(r"\\", r"[\\/]")
        return re.sub(pattern, "<home>", text, flags=re.IGNORECASE)
    return text.replace(home, "<home>")


def _write_crash_traceback(header, exc_type, exc_value, exc_tb):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    trace = traceback.TracebackException(exc_type, exc_value, exc_tb, limit=-24)
    text = _redact_home_path("".join(trace.format(chain=False)))
    record = f"\n[{stamp}] {header}\n{text[-24_000:]}\n".encode("utf-8", errors="replace")
    with _CRASH_LOCK:
        fh = _CRASH_LOG_FH
        if fh is None or fh.closed:
            return
        try:
            if fh.tell() + len(record) > _PYTHON_CRASH_MAX_BYTES:
                fh.seek(0)
                fh.truncate()
            fh.write(record)
        except OSError:
            pass


def _close_crash_log():
    global _CRASH_LOG_FH
    with _CRASH_LOCK:
        fh = _CRASH_LOG_FH
        _CRASH_LOG_FH = None
        if fh is None:
            return
        try:
            faulthandler.disable()
        except Exception:
            pass
        try:
            empty = fh.tell() == 0
            fh.close()
            if empty and _CRASH_LOG_PATH:
                os.unlink(_CRASH_LOG_PATH)
        except OSError:
            pass


def _install_crash_handlers():
    global _CRASH_LOG_FH, _CRASH_LOG_PATH
    if _CRASH_LOG_FH is not None and not _CRASH_LOG_FH.closed:
        return _CRASH_LOG_PATH
    if sys.platform == "win32":
        state_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "VaalBattles"
    else:
        state_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "vaalbattles"
    log_dir = state_dir / "logs"
    log_path = os.path.join(log_dir, "vaalbattles_crash.log")
    prev_path = os.path.join(log_dir, "vaalbattles_crash.prev.log")
    try:
        os.makedirs(log_dir, exist_ok=True)
        if os.path.isfile(log_path) and os.path.getsize(log_path) > 0:
            os.replace(log_path, prev_path)
        fh = open(log_path, "wb", buffering=0)
        _CRASH_LOG_FH = fh
        _CRASH_LOG_PATH = log_path
        faulthandler.enable(file=fh, all_threads=True)
        atexit.register(_close_crash_log)
    except OSError:
        return None

    orig_excepthook = sys.excepthook

    def _sys_hook(exc_type, exc_value, exc_tb):
        _write_crash_traceback("Unhandled exception:", exc_type, exc_value, exc_tb)
        orig_excepthook(exc_type, exc_value, exc_tb)

    sys.excepthook = _sys_hook

    if hasattr(threading, "excepthook"):
        orig_thread_hook = threading.excepthook

        def _thread_hook(args):
            _write_crash_traceback(
                f"Unhandled thread exception ({getattr(args.thread, 'name', 'unknown')}):",
                args.exc_type, args.exc_value, args.exc_traceback,
            )
            orig_thread_hook(args)

        threading.excepthook = _thread_hook
    return log_path


def _enable_dpi_awareness():
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _run_smoke_test(report_path: str):
    def _emit(payload):
        text = json.dumps(payload, indent=2)
        if report_path and report_path != "-":
            Path(report_path).write_text(text, encoding="utf-8")
        else:
            print(text)

    root = None
    app = None
    try:
        import cv2
        import mss
        import torch
        try:
            import dxcam
        except ImportError:
            dxcam = None

        from vb_assets import asset_exists, has_packed_assets, resolve_asset
        from vb_scanner import BattlefieldScanner
        from vb_solver import Squad, solve_battle
        from vb_theme import load_artwork
        from vb_troops import TROOPS_REL_PATH, load_catalog
        from vb_ui import VaalBattlesApp

        cat = load_catalog()
        scanner = BattlefieldScanner(cat)
        ocr_reader = scanner._ocr._ensure_reader()
        ocr_ready = ocr_reader is not None and getattr(ocr_reader, "recognizer", None) is not None

        sq = Squad(cat.troops[0], 10)
        rep = solve_battle([sq], [sq, None, None, None, None, None, None, None])

        root = tk.Tk()
        root.withdraw()
        app = VaalBattlesApp(root)
        root.update_idletasks()
        logo = load_artwork(app.theme.logo_file)
        wm = load_artwork(app.theme.wordmark_file)

        report = {
            "ok": True,
            "version": APP_VERSION,
            "compiled_native": str(globals().get("__file__", "")).endswith((".pyd", ".so")),
            "frozen": bool(getattr(sys, "frozen", False)),
            "packed_assets": has_packed_assets(),
            "executable": sys.executable,
            "app_dir": APP_DIR,
            "data_dir": DATA_DIR,
            "troops_json_exists": asset_exists(resolve_asset(TROOPS_REL_PATH, APP_DIR, DATA_DIR)),
            "troop_count": len(cat.troops),
            "small_template_count": len(scanner._small_templates),
            "medium_template_count": len(scanner._medium_templates),
            "logo_size": list(logo.size) if logo is not None else None,
            "wordmark_size": list(wm.size) if wm is not None else None,
            "solver_evaluated": rep.evaluated_total,
            "torch_version": getattr(torch, "__version__", ""),
            "cuda_available": bool(torch.cuda.is_available()),
            "cv2_version": getattr(cv2, "__version__", ""),
            "dxcam_loaded": dxcam is not None,
            "mss_loaded": mss is not None,
            "ocr_reader_ready": ocr_ready,
            "window_title": root.title(),
        }
        _emit(report)
    except Exception:
        _emit({"ok": False, "error": traceback.format_exc()})
        sys.exit(1)
    finally:
        if app is not None:
            try:
                app._on_close()
            except Exception:
                pass
        elif root is not None:
            try:
                root.destroy()
            except Exception:
                pass


def main(argv: list[str] | None = None):
    multiprocessing.freeze_support()
    _ensure_stdio()
    _enable_dpi_awareness()
    try:
        import cv2
        cv2.setNumThreads(1)
    except Exception:
        pass
    try:
        from vb_win32 import lower_process_priority
        lower_process_priority()
    except Exception:
        pass

    raw_args = sys.argv[1:] if argv is None else list(argv)
    cleaned_argv = [sys.argv[0]]
    for arg in raw_args:
        if arg == "--smoke-test":
            _run_smoke_test("-")
            return 0
        if arg.startswith("--smoke-test="):
            _run_smoke_test(arg.split("=", 1)[1])
            return 0
        cleaned_argv.append(arg)
    sys.argv[:] = cleaned_argv

    from vb_tray import SingleInstanceGuard

    instance_guard = SingleInstanceGuard("VaalBattles")
    if not instance_guard.acquire():
        instance_guard.notify_existing()
        return 0

    try:
        crash_path = _install_crash_handlers()
        from vb_ui import VaalBattlesApp

        root = tk.Tk()
        orig_tk_exc = root.report_callback_exception
        app_ref: list = []

        def _tk_exc(exc, val, tb):
            _write_crash_traceback("Unhandled Tk callback exception:", exc, val, tb)
            if app_ref and hasattr(app_ref[0], "session_log"):
                app_ref[0].session_log.record_exception("Unhandled Tk callback exception", exc, val, tb)
            orig_tk_exc(exc, val, tb)

        root.report_callback_exception = _tk_exc
        root.withdraw()
        app = VaalBattlesApp(root)
        app._crash_log_path = crash_path
        app._instance_guard = instance_guard
        app_ref.append(app)

        def _wake_main_window():
            try:
                root.after(0, app._show_main_window)
            except Exception:
                pass

        instance_guard.listen(_wake_main_window)
        root.deiconify()
        root.mainloop()
    finally:
        instance_guard.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
