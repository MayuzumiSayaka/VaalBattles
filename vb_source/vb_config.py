"""Application metadata, runtime directories, and settings path for VaalBattles."""

from __future__ import annotations

import os
from pathlib import Path
import sys

APP_NAME = "VaalBattles"
APP_VERSION = "0.4.0"
APP_USER_MODEL_ID = "VaalBattles.Poe2BattleSolver.Runtime"
DEPS_FINGERPRINT = "py312-torch-easyocr-cv-dml-v1"


def _resolve_runtime_dirs() -> tuple[str, str]:
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        return exe_dir, exe_dir
    mod_file = globals().get("__file__")
    if mod_file:
        base = os.path.dirname(os.path.abspath(mod_file))
        if os.path.basename(base) == "vb_source" and os.path.isfile(os.path.join(base, "vb_battles.py")):
            root = os.path.dirname(base)
            return root, root
        # Installed compiled native layout: app/vb_config.cp312-win_amd64.pyd
        return base, base
    cwd = os.getcwd()
    return cwd, cwd


APP_DIR, DATA_DIR = _resolve_runtime_dirs()
SETTINGS_PATH = os.path.join(DATA_DIR, "vb_settings.json")
