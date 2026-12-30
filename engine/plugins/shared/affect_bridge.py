"""Read-only bridge for 大肥鱼's fish_heart state."""

from __future__ import annotations

try:
    from . import box_runtime as _dfy_br
except ImportError:
    import importlib.util as _ilu, pathlib as _pl
    _br_spec = _ilu.spec_from_file_location("_dfy_box_runtime_shared", str(_pl.Path(__file__).resolve().with_name("box_runtime.py")))
    _dfy_br = _ilu.module_from_spec(_br_spec)
    _br_spec.loader.exec_module(_dfy_br)

import json
import threading
import time
from pathlib import Path
from typing import Any


DEFAULT_STATE = _dfy_br.plugin_data_dir("astrbot_plugin_fish_heart") / "state.json"
DRIVE_BASE = {
    "attachment": 48.0,
    "curiosity": 55.0,
    "reflection": 50.0,
    "duty": 50.0,
    "social": 45.0,
    "fatigue": 20.0,
    "intimacy": 40.0,
    "stress": 15.0,
    "joy": 50.0,
}
HOT_DRIVES = ("joy", "stress", "intimacy", "attachment", "social")
MODE_WEIGHTS = {
    "angry": 1.0,
    "anger": 1.0,
    "生气": 1.0,
    "afraid": 1.0,
    "fear": 1.0,
    "害怕": 1.0,
    "griev": 0.8,
    "sad": 0.8,
    "wronged": 0.8,
    "委屈": 0.8,
    "happy": 0.6,
    "joy": 0.6,
    "开心": 0.6,
    "avoid": 0.5,
    "shut": 0.5,
    "回避": 0.5,
}

_cache_lock = threading.Lock()
_cache: dict[tuple[str, float], tuple[float, dict[str, Any]]] = {}


def _mode_weight(mode: str) -> float:
    normalized = mode.lower()
    for key, value in MODE_WEIGHTS.items():
        if key in normalized:
            return value
    return 0.0


def _empty() -> dict[str, Any]:
    return {"ok": False, "v": 1, "mode": "", "drives": {}}


def snapshot(path: str | Path | None = None, ttl: float = 5.0) -> dict[str, Any]:
    state_path = Path(path or DEFAULT_STATE)
    key = (str(state_path), float(ttl))
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] <= ttl:
            return dict(hit[1])

    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        drives = {
            name: float(raw.get("drives", {}).get(name, DRIVE_BASE[name]))
            for name in DRIVE_BASE
        }
        mode = str(raw.get("mode") or "")
        deviations = [
            abs(drives[name] - DRIVE_BASE[name]) / 30.0 for name in HOT_DRIVES
        ]
        deviation = max(0.0, min(1.0, sum(deviations) / len(deviations)))
        arousal = max(0.0, min(1.0, 0.6 * deviation + 0.4 * _mode_weight(mode)))
        result = {
            "ok": True,
            "v": 1,
            "mode": mode,
            "mode_cn": mode,
            "drives": drives,
            "arousal": round(arousal, 5),
            "bond": float(raw.get("desire", 0.0)),
            "desire": float(raw.get("desire", 0.0)),
            "blame": float(raw.get("blame_pressure", 0.0)),
            "expectation": float(raw.get("expectation", 0.0)),
            "fatigue": drives["fatigue"],
            "stress": drives["stress"],
            "joy": drives["joy"],
            "intimacy": drives["intimacy"],
            "tense": _mode_weight(mode) >= 0.8 or drives["stress"] >= 60,
            "tired": drives["fatigue"] >= 70,
            "last_woken_ts": float(raw.get("last_woken_ts", 0.0) or 0.0),
            "drowsy": (
                float(raw.get("last_woken_ts", 0.0) or 0.0) > 0
                and 0 <= now - float(raw.get("last_woken_ts", 0.0) or 0.0) < 300
            ),
            "cheerful": (
                drives["joy"] >= 78
                and drives["intimacy"] >= 55
                and _mode_weight(mode) == 0.0
            ),
        }
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        result = _empty()

    with _cache_lock:
        _cache[key] = (now, result)
    return dict(result)
