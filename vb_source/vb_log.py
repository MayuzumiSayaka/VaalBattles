"""Session diagnostic logging and player battle history for VaalBattles."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import sys
from tempfile import NamedTemporaryFile
import threading
import time
import traceback
from typing import Any

from vb_config import APP_VERSION
from vb_solver import NUM_COLS, NUM_SLOTS, SHORT_SLOT_LABELS, LiveBattleUpdate, SolveReport, Squad

DEFAULT_BATTLE_LOG_LIMIT = 5
MIN_BATTLE_LOG_LIMIT = 1
MAX_BATTLE_LOG_LIMIT = 10
_SESSION_EVENTS_MAX = 3000
_LIVE_TIMELINE_MAX = 60
SESSION_LOG_MAX_BYTES = 8_000_000
_USER_HOME = str(Path.home())


def clamp_battle_log_limit(value: Any) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return DEFAULT_BATTLE_LOG_LIMIT
    return max(MIN_BATTLE_LOG_LIMIT, min(MAX_BATTLE_LOG_LIMIT, n))


def redact_home(text: str) -> str:
    if not text or not _USER_HOME:
        return text
    if sys.platform == "win32":
        pattern = re.escape(_USER_HOME).replace(r"\\", r"[\\/]")
        return re.sub(pattern, "<home>", text, flags=re.IGNORECASE)
    return text.replace(_USER_HOME, "<home>")


def exception_details(exc_type, value, tb) -> dict[str, Any]:
    frames = traceback.extract_tb(tb, limit=-24) if tb is not None else []
    return {
        "exception": getattr(exc_type, "__name__", str(exc_type)),
        "error": redact_home(str(value))[:1000],
        "frames": [[Path(f.filename).name, f.lineno, f.name] for f in frames],
    }


def _grid_snapshot(grid, outcomes: dict | None = None, *, is_enemy: bool = False) -> list[dict[str, Any]]:
    prefix = "E" if is_enemy else ""
    out: list[dict[str, Any]] = []
    for idx, sq in enumerate(grid or ()):
        if sq is None or sq.count <= 0:
            continue
        lbl = f"{prefix}{SHORT_SLOT_LABELS[idx]}" if idx < len(SHORT_SLOT_LABELS) else str(idx)
        entry: dict[str, Any] = {
            "slot": lbl,
            "slot_index": int(idx),
            "troop": sq.troop.name,
            "count": int(sq.count),
            "tier": int(sq.tier),
            "power": int(sq.total_power),
        }
        if outcomes and idx in outcomes:
            oc = outcomes[idx]
            entry["pred_surv"] = int(oc.surviving_count)
            entry["pred_lost"] = int(oc.permanent_losses)
            if oc.buff_notes:
                entry["buffs"] = list(oc.buff_notes)
            if oc.debuff_notes:
                entry["debuffs"] = list(oc.debuff_notes)
        out.append(entry)
    return out


def build_battle_entry(
    report: SolveReport,
    *,
    source: str,
    objective: str,
    mc_simulations: int,
    scan: Any = None,
    gate_override: str | None = None,
    required_power: int = 0,
    benched: list[Squad] | tuple[Squad, ...] = (),
    mission_name: str = "",
) -> dict[str, Any]:
    """Create a structured battle log record for player history and session diagnostics."""
    best = report.best
    mc = report.monte_carlo
    now_local = datetime.now()
    siege_slot = int(best.siege_slot)
    gate_label = (
        SHORT_SLOT_LABELS[siege_slot]
        if NUM_COLS <= siege_slot < NUM_SLOTS
        else (gate_override if gate_override and gate_override != "Auto" else None)
    )
    det_loss_pct = (
        round(100.0 * best.player_lost_power / max(1, best.player_initial_power), 1)
        if best.player_initial_power > 0
        else 0.0
    )
    pred_win_pct = round(mc.win_rate * 100.0, 1) if mc is not None else (100.0 if best.victory else 0.0)
    pred_loss_p50 = int(mc.losses_p50) if mc is not None else int(best.player_permanent_losses)
    pred_loss_p10 = int(mc.losses_p10) if mc is not None else int(best.player_permanent_losses)
    pred_loss_p90 = int(mc.losses_p90) if mc is not None else int(best.player_permanent_losses)
    pred_lost_pwr_p50 = int(mc.lost_power_p50) if mc is not None else int(best.player_lost_power)
    pred_lost_pwr_p90 = int(mc.lost_power_p90) if mc is not None else int(best.player_lost_power)
    pred_loss_pct = (
        round(100.0 * pred_lost_pwr_p50 / max(1, best.player_initial_power), 1)
        if best.player_initial_power > 0
        else det_loss_pct
    )

    warnings = list(getattr(scan, "warnings", ()) or ()) if scan is not None else []
    detected_gate = None
    if scan is not None and getattr(scan, "gate_slot", None) is not None:
        gs = int(scan.gate_slot)
        if NUM_COLS <= gs < NUM_SLOTS:
            detected_gate = SHORT_SLOT_LABELS[gs]

    resolved_mission = str(mission_name or (getattr(scan, "mission_name", "") if scan is not None else "") or "").strip()
    return {
        "id": now_local.strftime("%Y%m%d_%H%M%S_%f")[:19],
        "timestamp": now_local.strftime("%Y-%m-%d %H:%M:%S"),
        "mission_name": resolved_mission,
        "source": str(source),
        "objective": str(objective),
        "mc_simulations": int(mc.simulations if mc is not None else mc_simulations),
        "siege": bool(siege_slot >= NUM_COLS),
        "gate_slot": gate_label,
        "detected_gate_slot": detected_gate,
        "checkpoint_box": list(scan.checkpoint_box) if (scan is not None and getattr(scan, "checkpoint_box", None)) else None,
        "player_power": int(best.player_initial_power),
        "enemy_power": int(best.enemy_initial_power),
        "required_power": int(required_power or 0),
        "predicted": {
            "victory": bool(best.victory),
            "win_pct": pred_win_pct,
            "ci99_pct": round(mc.ci99_half_width * 100.0, 2) if mc is not None else 0.0,
            "losses_p10": pred_loss_p10,
            "losses_p50": pred_loss_p50,
            "losses_p90": pred_loss_p90,
            "lost_power_p50": pred_lost_pwr_p50,
            "lost_power_p90": pred_lost_pwr_p90,
            "loss_pct": pred_loss_pct,
            "siege_safe_pct": round(mc.siege_safe_rate * 100.0, 1) if mc is not None else 100.0,
            "focus_target": (
                f"E{SHORT_SLOT_LABELS[mc.focus_slot]} {mc.focus_troop_name}"
                if (mc is not None and 0 <= mc.focus_slot < NUM_SLOTS and mc.focus_troop_name)
                else ""
            ),
        },
        "actual": {
            "status": "not_tracked",
            "metric": "power",
            "player_start": 0,
            "player_end": 0,
            "enemy_start": 0,
            "enemy_end": 0,
            "player_loss_pct": None,
            "enemy_loss_pct": None,
            "timeline": [],
        },
        "player_grid": _grid_snapshot(best.player_grid, best.player_outcomes, is_enemy=False),
        "enemy_grid": _grid_snapshot(best.enemy_grid, best.enemy_outcomes, is_enemy=True),
        "benched": [
            {"troop": sq.troop.name, "count": int(sq.count), "tier": int(sq.tier), "power": int(sq.total_power)}
            for sq in benched
            if sq is not None and sq.count > 0
        ],
        "warnings": warnings,
    }


def serialize_scan_details(scan: Any, elapsed_s: float | None = None, monitor: dict | None = None) -> dict[str, Any]:
    """Build a compact diagnostic summary of what BattlefieldScanner detected on a frame."""
    if scan is None:
        return {}

    def _slot_map(slots: dict, *, is_enemy: bool = False) -> list[dict[str, Any]]:
        prefix = "E" if is_enemy else ""
        items = []
        for idx, det in sorted((slots or {}).items()):
            lbl = f"{prefix}{SHORT_SLOT_LABELS[idx]}" if idx < len(SHORT_SLOT_LABELS) else str(idx)
            items.append({
                "slot": lbl,
                "idx": int(idx),
                "troop": det.troop.name,
                "count": int(det.count),
                "tier": int(det.tier),
                "conf": round(float(det.confidence), 3),
                "inferred": bool(getattr(det, "inferred", False)),
            })
        return items

    gate_s = getattr(scan, "gate_slot", None)
    return {
        "screen_type": str(getattr(scan, "screen_type", "none")),
        "battlefield_detected": bool(getattr(scan, "battlefield_detected", False)),
        "elapsed_s": round(float(elapsed_s), 3) if elapsed_s is not None else None,
        "frame_size": list(getattr(scan, "frame_size", (0, 0))),
        "monitor": dict(monitor) if isinstance(monitor, dict) else None,
        "roster_total_power": getattr(scan, "roster_total_power", None),
        "player_deployed_power": getattr(scan, "player_deployed_power", None),
        "enemy_total_power": getattr(scan, "enemy_total_power", None),
        "required_power": getattr(scan, "required_power", None),
        "has_siege_weapon": bool(getattr(scan, "has_siege_weapon", False)),
        "requires_siege": bool(getattr(scan, "requires_siege", False)),
        "gate_slot": SHORT_SLOT_LABELS[gate_s] if (gate_s is not None and NUM_COLS <= gate_s < NUM_SLOTS) else None,
        "checkpoint_box": list(scan.checkpoint_box) if getattr(scan, "checkpoint_box", None) else None,
        "roster_slots": _slot_map(getattr(scan, "roster_slots", {})),
        "reserve_count": len(getattr(scan, "reserve_slots", {}) or {}),
        "enemy_slots": _slot_map(getattr(scan, "enemy_slots", {}), is_enemy=True),
        "player_slots": _slot_map(getattr(scan, "player_slots", {})),
        "warnings": list(getattr(scan, "warnings", ()) or ()),
    }


def _encode_session_report(report: dict[str, Any]) -> bytes:
    def encode() -> bytes:
        return json.dumps(report, indent=2, default=str).encode("utf-8")

    data = encode()
    if len(data) <= SESSION_LOG_MAX_BYTES:
        return data

    dropped = report["export_dropped"] = {}
    events = report.get("events", [])
    while events and len(data) > SESSION_LOG_MAX_BYTES:
        cut = (len(events) + 1) // 2
        del events[:cut]
        dropped["events"] = dropped.get("events", 0) + cut
        data = encode()
    if len(data) > SESSION_LOG_MAX_BYTES:
        data = json.dumps(report, separators=(",", ":"), default=str).encode("utf-8")
    if len(data) > SESSION_LOG_MAX_BYTES:
        raise OSError("Session report exceeded its size limit")
    return data


class SessionLogger:
    """In-memory diagnostic event log + persistent player battle history (1-10 battles)."""

    def __init__(self, *, battle_limit: int = DEFAULT_BATTLE_LOG_LIMIT, initial_battles: list[dict] | None = None):
        self._lock = threading.Lock()
        self._started_mono = time.monotonic()
        self._started_utc = datetime.now(timezone.utc).isoformat()
        self.events: deque[dict[str, Any]] = deque(maxlen=_SESSION_EVENTS_MAX)
        self.battle_limit: int = clamp_battle_log_limit(battle_limit)
        self.battles: list[dict[str, Any]] = []
        self._active_battle_id: str | None = None
        self._active_battle_start_mono: float = 0.0
        if isinstance(initial_battles, list):
            clean = [b for b in initial_battles if isinstance(b, dict) and "timestamp" in b]
            self.battles = clean[-self.battle_limit:]

    def record(self, kind: str, message: str, **details: Any) -> None:
        now = time.monotonic()
        entry: dict[str, Any] = {
            "ts": datetime.now().strftime("%H:%M:%S.%f")[:-3],
            "uptime_s": round(now - self._started_mono, 2),
            "kind": str(kind),
            "message": redact_home(str(message)),
        }
        if details:
            entry["details"] = details
        with self._lock:
            self.events.append(entry)

    def record_exception(self, header: str, exc_type, value, tb) -> None:
        self.record("exception", header, **exception_details(exc_type, value, tb))

    def set_battle_limit(self, limit: int) -> int:
        with self._lock:
            self.battle_limit = clamp_battle_log_limit(limit)
            if len(self.battles) > self.battle_limit:
                self.battles = self.battles[-self.battle_limit:]
            return self.battle_limit

    def add_battle(self, entry: dict[str, Any], *, replace_active: bool = False) -> dict[str, Any]:
        with self._lock:
            if replace_active and self._active_battle_id and self.battles and self.battles[-1].get("id") == self._active_battle_id:
                prev_actual = self.battles[-1].get("actual")
                entry["id"] = self._active_battle_id
                if isinstance(prev_actual, dict) and prev_actual.get("status") not in (None, "not_tracked"):
                    entry["actual"] = prev_actual
                self.battles[-1] = entry
            else:
                self.battles.append(entry)
                if len(self.battles) > self.battle_limit:
                    self.battles = self.battles[-self.battle_limit:]
                self._active_battle_id = str(entry.get("id", ""))
                self._active_battle_start_mono = 0.0
            return entry

    def mark_live_battle_start(self, *, metric: str, p_init: int, e_init: int) -> None:
        with self._lock:
            self._active_battle_start_mono = time.monotonic()
            b = self._active_battle_locked()
            if b is None:
                return
            actual = b.setdefault("actual", {})
            actual["status"] = "fighting"
            actual["metric"] = str(metric)
            actual["player_start"] = int(p_init)
            actual["player_end"] = int(p_init)
            actual["enemy_start"] = int(e_init)
            actual["enemy_end"] = int(e_init)
            actual["player_loss_pct"] = 0.0
            actual["enemy_loss_pct"] = 0.0
            actual["timeline"] = [[0.0, int(p_init), int(e_init), None]]

    def update_live_battle(self, update: LiveBattleUpdate, *, metric: str = "power") -> None:
        with self._lock:
            b = self._active_battle_locked()
            if b is None:
                return
            actual = b.setdefault("actual", {})
            p_start = max(1, int(actual.get("player_start") or update.player_power_init or 1))
            e_start = max(1, int(actual.get("enemy_start") or update.enemy_power_init or 1))
            p_now = max(0, int(update.player_power_now))
            e_now = max(0, int(update.enemy_power_now))
            actual["metric"] = str(metric)
            actual["status"] = str(update.status)
            actual["player_start"] = p_start
            actual["player_end"] = p_now
            actual["enemy_start"] = e_start
            actual["enemy_end"] = e_now
            actual["player_loss_pct"] = round(100.0 * max(0, p_start - p_now) / p_start, 1)
            actual["enemy_loss_pct"] = round(100.0 * max(0, e_start - e_now) / e_start, 1)
            tl = actual.setdefault("timeline", [])
            t_s = round(time.monotonic() - self._active_battle_start_mono, 1) if self._active_battle_start_mono > 0 else 0.0
            win_pct = round(update.win_rate * 100.0, 1)
            if not tl or tl[-1][1] != p_now or tl[-1][2] != e_now:
                if len(tl) >= _LIVE_TIMELINE_MAX:
                    # Keep first, every even sample, and latest
                    tl[:] = [tl[0]] + tl[2::2]
                tl.append([t_s, p_now, e_now, win_pct])

    def finish_live_battle(self, *, status: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            b = self._active_battle_locked()
            if b is None:
                return None
            actual = b.setdefault("actual", {})
            if status:
                actual["status"] = str(status)
            elif actual.get("status") == "fighting":
                p_end = int(actual.get("player_end", 0))
                e_end = int(actual.get("enemy_end", 0))
                e_start = max(1, int(actual.get("enemy_start", 0)))
                if p_end > 0 and (e_end <= 0 or e_end <= int(e_start * 0.12)):
                    actual["status"] = "victory"
                elif p_end <= 0 and e_end > 0:
                    actual["status"] = "defeat"
                else:
                    actual["status"] = "ended"
            return dict(b)

    def clear_battles(self) -> None:
        with self._lock:
            self.battles.clear()
            self._active_battle_id = None

    def get_battles(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.battles)

    def _active_battle_locked(self) -> dict[str, Any] | None:
        if self._active_battle_id and self.battles and self.battles[-1].get("id") == self._active_battle_id:
            return self.battles[-1]
        return None

    def build_session_report(
        self,
        *,
        settings: dict[str, Any] | None = None,
        status: str = "",
        crash_log: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            events_copy = list(self.events)
            battles_copy = list(self.battles)
            limit = self.battle_limit
            uptime_s = round(time.monotonic() - self._started_mono, 2)

        env: dict[str, Any] = {
            "os": platform.platform(),
            "python": sys.version.split()[0],
            "frozen": bool(getattr(sys, "frozen", False)),
        }
        try:
            import torch

            env["torch"] = getattr(torch, "__version__", "")
            env["cuda_available"] = bool(torch.cuda.is_available())
        except Exception:
            pass

        sanitized_settings = {}
        if isinstance(settings, dict):
            for k, v in settings.items():
                if k == "battle_history":
                    continue
                if k == "saved_pool" and isinstance(v, list):
                    sanitized_settings["saved_pool_count"] = len(v)
                else:
                    sanitized_settings[k] = v

        report: dict[str, Any] = {
            "app": "VaalBattles",
            "version": APP_VERSION,
            "started_utc": self._started_utc,
            "saved_utc": datetime.now(timezone.utc).isoformat(),
            "uptime_s": uptime_s,
            "status": redact_home(str(status)),
            "environment": env,
            "battle_log_limit": limit,
            "settings": sanitized_settings,
            "battle_history": battles_copy,
            "event_count": len(events_copy),
            "events": events_copy,
        }
        if crash_log:
            report["current_run_crash_log"] = redact_home(crash_log)[:128_000]
        return report

    def save_session_log(
        self,
        path: str | os.PathLike,
        *,
        settings: dict[str, Any] | None = None,
        status: str = "",
        crash_log: str | None = None,
    ) -> Path:
        """Atomically save the full VaalBattles diagnostic + battle session log JSON."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        report = self.build_session_report(settings=settings, status=status, crash_log=crash_log)
        data = _encode_session_report(report)
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(mode="wb", dir=target.parent, delete=False, suffix=".tmp") as handle:
                temporary = Path(handle.name)
                handle.write(data)
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.record("session", f"Saved session log to {target.name}")
        return target
