"""牵挂账本：今天她想起你几次、因为什么（本地扩展，2026-11-13）

为什么要它
----------
现在的主动说话是「冷却到了 + 沉默够久 + 概率命中」三个条件凑出来的独立事件，
每次都像重新掷一次骰子。这里把「想起他」这件事记成账：今天想了几次、分别因为什么，
跨天累积成一种轻量的惦记感（会衰减，不会越攒越沉）。

它只做三件事
------------
1. note(kind, reason, text)  记一笔「想起你」
2. today_count() / streak_days()  今天几次、连着几天都有想起
3. as_hint()  给主动说话的提示：今天已经想过 N 次，心里有数就行，不用说出来

存储
----
`data/plugin_data/astrbot_plugin_fish_heart/yearning.json`
{"events": [{t, kind, reason, text}], "weight": float, "last_ts": float}

weight 是「惦记感」，每记一笔 +1，按 3 天半衰期衰减；
它只用来给主动说话调味，不参与任何情绪判定（情绪归 fish_heart 的九维）。
"""

from __future__ import annotations


def _dfy_box_runtime():
    import importlib.util, os, sys
    from pathlib import Path as _P
    mod = sys.modules.get("_dfy_box_runtime")
    if mod is not None:
        return mod
    here = _P(__file__).resolve()
    cands = []
    env_r = os.environ.get("DAFEIYU_BOX_ROOT", "").strip()
    if env_r:
        cands.append(_P(env_r) / "engine" / "plugins" / "shared" / "box_runtime.py")
    for p in [here.parent, *here.parents]:
        cands.append(p / "shared" / "box_runtime.py")
        cands.append(p / "engine" / "plugins" / "shared" / "box_runtime.py")
    for c in cands:
        if c.is_file():
            spec = importlib.util.spec_from_file_location("_dfy_box_runtime", str(c))
            if spec and spec.loader:
                m = importlib.util.module_from_spec(spec)
                sys.modules["_dfy_box_runtime"] = m
                spec.loader.exec_module(m)
                return m
    raise RuntimeError("DaFeiYu-Box box_runtime.py not found")

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

_STATE = _dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_fish_heart/yearning.json"

_HALF_LIFE_DAYS = 3.0
_MAX_EVENTS = 120

KIND_LABEL = {
    "proactive": "主动开口",
    "thread": "想起他提过的事",
    "browse": "看到他会喜欢的东西",
    "replay": "翻到以前的话",
}


def _now() -> float:
    return time.time()


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _load() -> dict:
    try:
        raw = json.loads(_STATE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw.setdefault("events", [])
            raw.setdefault("weight", 0.0)
            raw.setdefault("last_ts", 0.0)
            return raw
    except Exception:
        pass
    return {"events": [], "weight": 0.0, "last_ts": 0.0}


def _save(state: dict) -> None:
    try:
        _STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(_STATE)
    except Exception:
        pass


def _decay(state: dict) -> dict:
    """按半衰期把「惦记感」往下拉，并顺手剪掉太老的记录。"""
    now = _now()
    last = float(state.get("last_ts") or 0)
    if last > 0:
        hours = max(0.0, (now - last) / 3600.0)
        if hours > 0:
            factor = 0.5 ** (hours / (_HALF_LIFE_DAYS * 24.0))
            state["weight"] = round(float(state.get("weight") or 0.0) * factor, 3)
    state["last_ts"] = now
    cutoff = now - 30 * 86400
    events = [e for e in (state.get("events") or []) if isinstance(e, dict) and float(e.get("t") or 0) >= cutoff]
    state["events"] = events[-_MAX_EVENTS:]
    return state


def note(kind: str, reason: str = "", text: str = "") -> None:
    """记一笔「想起你」。kind 见 KIND_LABEL。"""
    state = _decay(_load())
    events = list(state.get("events") or [])
    events.append(
        {
            "t": _now(),
            "kind": str(kind or "proactive"),
            "reason": (reason or "").strip()[:80],
            "text": (text or "").strip()[:120],
        }
    )
    state["events"] = events[-_MAX_EVENTS:]
    state["weight"] = round(float(state.get("weight") or 0.0) + 1.0, 3)
    state["last_ts"] = _now()
    _save(state)


def today_count() -> int:
    day = _today()
    n = 0
    for e in (_load().get("events") or []):
        try:
            if datetime.fromtimestamp(float(e.get("t") or 0)).strftime("%Y-%m-%d") == day:
                n += 1
        except (TypeError, ValueError, OSError):
            continue
    return n


def streak_days() -> int:
    """连着几天都有「想起你」的记录（中间断一天就归零）。"""
    days = set()
    for e in (_load().get("events") or []):
        try:
            days.add(datetime.fromtimestamp(float(e.get("t") or 0)).strftime("%Y-%m-%d"))
        except (TypeError, ValueError, OSError):
            continue
    if not days:
        return 0
    streak = 0
    cursor = datetime.now()
    for _ in range(60):
        key = cursor.strftime("%Y-%m-%d")
        if key in days:
            streak += 1
            cursor = cursor - timedelta(days=1)
        else:
            break
    return streak


def recent_lines(n: int = 3) -> list[str]:
    out: list[str] = []
    for e in reversed((_load().get("events") or [])[-12:]):
        reason = str(e.get("reason") or e.get("text") or "").strip()
        if not reason:
            continue
        label = KIND_LABEL.get(str(e.get("kind")), "想起你")
        out.append(f"{label}：{reason}")
        if len(out) >= n:
            break
    return out


def as_hint() -> str:
    """给主动说话的一句底味：心里有数就行，别念出来。"""
    n = today_count()
    if n < 2:
        return ""
    lines = recent_lines(2)
    tail = "；".join(lines)
    days = streak_days()
    extra = f"，已经连着 {days} 天都会想起他" if days >= 3 else ""
    return (
        f"【今天你已经想起他 {n} 次{extra}】最近是因为：{tail}\n"
        "（这只是让你自己心里有数：你不是每次开口都从零开始。别把次数说出来，也别刻意变得黏人。）"
    )


def summary() -> dict:
    state = _decay(_load())
    _save(state)
    return {
        "today": today_count(),
        "streak_days": streak_days(),
        "weight": state.get("weight", 0.0),
        "recent": recent_lines(5),
    }
