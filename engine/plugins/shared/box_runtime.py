"""Universal relative-path & live hot-reload runtime helper for DaFeiYu-Box plugins."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

_CFG_CACHE: dict[str, Any] = {}
_CFG_MTIME: float = -1.0
_CFG_LAST_CHECK: float = 0.0


def box_root() -> Path:
    env = os.environ.get("DAFEIYU_BOX_ROOT", "").strip()
    if env:
        return Path(env).resolve()
    here = Path(__file__).resolve()
    # Walk up looking for engine/ or userdata/ or runtime/
    for parent in [here.parent, *here.parents]:
        if (parent / "engine").is_dir() or (parent / "userdata").is_dir():
            return parent
    return here.parents[3]


def userdata_dir() -> Path:
    env = os.environ.get("DAFEIYU_BOX_USERDATA", "").strip()
    if env:
        return Path(env).resolve()
    return box_root() / "userdata"


def runtime_dir() -> Path:
    return box_root() / "runtime"


def astrbot_data_dir() -> Path:
    cand = runtime_dir() / "astrbot" / "data"
    if cand.exists():
        return cand
    # Fallback when running inside an external AstrBot checkout
    env = os.environ.get("ASTRBOT_DATA_DIR", "").strip()
    if env:
        return Path(env).resolve()
    return cand


def plugin_data_dir(plugin_name: str = "") -> Path:
    base = astrbot_data_dir() / "plugin_data"
    return base / plugin_name if plugin_name else base


def config_dir() -> Path:
    return astrbot_data_dir() / "config"


def logs_dir() -> Path:
    return userdata_dir() / "logs"


def db_dir() -> Path:
    return userdata_dir() / "db"


def shared_dir() -> Path:
    cand = box_root() / "engine" / "plugins" / "shared"
    if cand.is_dir():
        return cand
    return Path(__file__).resolve().parent


def ffmpeg_bin_dir() -> Path:
    return runtime_dir() / "ffmpeg" / "bin"


def snowluma_dir() -> Path:
    return runtime_dir() / "snowluma"


def python_exe() -> str:
    return sys.executable


def user_home_dir() -> Path:
    return Path.home()


def load_clean_config(force: bool = False) -> dict[str, Any]:
    """Read compiled dafeiyu_clean JSON config with lightweight mtime caching (hot-reload)."""
    global _CFG_CACHE, _CFG_MTIME, _CFG_LAST_CHECK
    now = time.monotonic()
    if not force and (now - _CFG_LAST_CHECK) < 2.0 and _CFG_CACHE:
        return _CFG_CACHE
    _CFG_LAST_CHECK = now
    cfg_path = config_dir() / "astrbot_plugin_dafeiyu_clean_config.json"
    if not cfg_path.is_file():
        return _CFG_CACHE
    try:
        mt = cfg_path.stat().st_mtime
        if force or mt != _CFG_MTIME:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig", errors="replace"))
            if isinstance(raw, dict):
                _CFG_CACHE = raw
                _CFG_MTIME = mt
    except Exception:
        pass
    return _CFG_CACHE


def character_name(default: str = "AI伙伴") -> str:
    val = str(load_clean_config().get("character_name") or "").strip()
    return val or default


def owner_address(default: str = "你") -> str:
    val = str(load_clean_config().get("owner_address") or "").strip()
    return val or default


def short_bio(default: str = "") -> str:
    val = str(load_clean_config().get("short_bio") or "").strip()
    return val or default


def bot_qq(default: str = "") -> str:
    return str(load_clean_config().get("bot_qq") or default).strip()


def owner_qqs() -> list[str]:
    vals = load_clean_config().get("owner_qqs") or []
    return [str(x).strip() for x in vals if str(x).strip()]


def owner_umos() -> list[str]:
    vals = load_clean_config().get("owner_umos") or []
    return [str(x).strip() for x in vals if str(x).strip()]


def snowluma_messages_db() -> Path | None:
    """Return SnowLuma messages.db path only when managed_snowluma mode is active and DB exists."""
    cfg = load_clean_config()
    if cfg.get("protocol_mode", "managed_snowluma") != "managed_snowluma":
        return None
    if not cfg.get("replay_missed_on_restart", True):
        return None
    raw = str(cfg.get("snowluma_messages_db") or "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_file() else None
    bqq = bot_qq()
    if not bqq:
        return None
    p = snowluma_dir() / "data" / bqq / "messages.db"
    return p if p.is_file() else None
