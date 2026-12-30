"""情绪作为记忆权重（本地扩展，2026-11-13）

作用
----
从「鱼的心」(astrbot_plugin_fish_heart) 的 state.json 读她此刻的心境，
换算成 0..1 的唤醒度 arousal，然后用四处：

  1) 写入   importance 抬高 + metadata["emotion"] 打标（mode/arousal/快照）
  2) 寿命   TTL 乘 (1 + ttl_gain * arousal)，高唤醒的事记得更久
  3) 召回   分数乘 (1 + recall_gain * arousal)，带情绪的记忆更容易被想起来
  4) 注入   给这类记忆加一句「（这件事当时……）」，让她说话的口气接得上

全部行为由插件配置里 emotion_weight 段控制；把 enabled 改 false 即完全恢复原逻辑。
所有函数都吞掉异常（读不到状态文件就当 arousal=0），绝不阻塞记忆读写。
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
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_HERE = Path(__file__).resolve().parent
_CONFIG = _HERE.parent / "data" / "config" / "astrbot_plugin_livingmemory_config.json"
# 兜底：按 AstrBot 的默认数据目录推
if not _CONFIG.exists():
    _CONFIG = _dfy_box_runtime().config_dir() / "astrbot_plugin_livingmemory_config.json"

_DEFAULTS = {
    "enabled": True,
    "state_path": str(_dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_fish_heart/state.json"),
    "write_gain": 0.15,      # importance += write_gain * arousal
    "ttl_gain": 1.5,         # ttl *= 1 + ttl_gain * arousal（最多 2.5 倍）
    "recall_gain": 0.8,      # score *= 1 + recall_gain * arousal
    "hint_in_prompt": True,  # 注入时加一句情绪提示
    "min_arousal": 0.25,     # 低于这个唤醒度不打标、不加权（避免日常琐事都变"重要"）
    "cache_seconds": 20,
    "recall_decay": 0.6,        # 每被召回一次，权重乘这个数
    "recall_recover_days": 7.0,  # 停止被提之后，多少天恢复一半
    "recall_state_path": str(_dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_livingmemory/emotion_recall.json"),
}

# 鱼的心：九维的「平静基线」与参与唤醒计算的维度
_DRIVE_BASE = {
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
_HOT_DRIVES = ("joy", "stress", "intimacy", "attachment", "social")

# 五档状态对唤醒度的直接贡献（日常=0）
_MODE_WEIGHT = (
    ("angry", 1.0, "生气"),
    ("anger", 1.0, "生气"),
    ("afraid", 1.0, "害怕"),
    ("fear", 1.0, "害怕"),
    ("griev", 0.8, "委屈"),
    ("sad", 0.8, "委屈"),
    ("wronged", 0.8, "委屈"),
    ("happy", 0.6, "开心"),
    ("joy", 0.6, "开心"),
    ("avoid", 0.5, "躲着"),
    ("shut", 0.5, "躲着"),
)

_RECALL_LOCK = threading.Lock()

_cfg_cache: tuple[float, dict] = (0.0, {})
_affect_cache: tuple[float, Any] = (0.0, None)
_BRIDGE_MOD: Any = None


# ---------------------------------------------------------------- 配置 / 心境

def _cfg() -> dict:
    global _cfg_cache
    now = time.time()
    if now - _cfg_cache[0] < 30 and _cfg_cache[1]:
        return _cfg_cache[1]
    data = dict(_DEFAULTS)
    try:
        raw = json.loads(_CONFIG.read_text(encoding="utf-8-sig"))
        seg = raw.get("emotion_weight")
        if isinstance(seg, dict):
            data.update({k: v for k, v in seg.items() if k in _DEFAULTS})
    except Exception:
        pass
    _cfg_cache = (now, data)
    return data


def enabled() -> bool:
    return bool(_cfg().get("enabled", True))


def _bridge():
    """情绪只读桥（<BOX_ROOT>/tools/affect_bridge.py）：读不到就返回 None 走老路。"""
    global _BRIDGE_MOD
    if _BRIDGE_MOD is not None:
        return _BRIDGE_MOD if _BRIDGE_MOD is not False else None
    _BRIDGE_MOD = False
    try:
        import importlib.util as _u

        target = _dfy_box_runtime().shared_dir() / "affect_bridge.py"
        if target.exists():
            spec = _u.spec_from_file_location("dafeiyu_affect_bridge", target)
            module = _u.module_from_spec(spec)
            spec.loader.exec_module(module)
            _BRIDGE_MOD = module
            return module
    except Exception as exc:  # noqa: BLE001
        logger.warning("[情绪权重] 只读桥加载失败：%s（改用自带读法）", exc)
    return None


def read_affect() -> dict | None:
    """读鱼的心 state.json（20 秒缓存）。读不到返回 None。

    优先走只读桥（单一真源 + 统一字段名）；桥不可用时退回本文件的老读法。
    """
    global _affect_cache
    now = time.time()
    if now - _affect_cache[0] < float(_cfg().get("cache_seconds", 20)):
        return _affect_cache[1]

    out = None
    bridge = _bridge()
    if bridge is not None:
        snap = bridge.snapshot(
            str(_cfg().get("state_path")),
            ttl=float(_cfg().get("cache_seconds", 20)),
        )
        if snap.get("ok"):
            out = {
                "mode": snap.get("mode") or "",
                "drives": snap.get("drives") or {},
                "expectation": snap.get("expectation"),
                "blame_pressure": snap.get("blame"),
                "arousal": snap.get("arousal"),
            }
    if out is None:
        try:
            path = Path(str(_cfg().get("state_path")))
            raw = json.loads(path.read_text(encoding="utf-8"))
            drives = raw.get("drives") or {}
            out = {
                "mode": str(raw.get("mode") or ""),
                "drives": {k: float(v) for k, v in drives.items() if isinstance(v, (int, float))},
                "expectation": raw.get("expectation"),
                "blame_pressure": raw.get("blame_pressure"),
            }
        except Exception:
            out = None
    _affect_cache = (now, out)
    return out


def _mode_weight(mode: str) -> tuple[float, str]:
    m = (mode or "").lower()
    for key, weight, label in _MODE_WEIGHT:
        if key in m:
            return weight, label
    return 0.0, ""


def arousal_now(affect: dict | None = None) -> float:
    """0..1 的唤醒度 = 0.6*情绪偏离 + 0.4*状态档位。"""
    if not enabled():
        return 0.0
    affect = affect or read_affect()
    if not affect:
        return 0.0

    drives = affect.get("drives") or {}
    devs = [
        abs(float(drives.get(name, _DRIVE_BASE[name])) - _DRIVE_BASE[name]) / 30.0
        for name in _HOT_DRIVES
        if name in drives
    ]
    dev = sum(devs) / len(devs) if devs else 0.0
    dev = max(0.0, min(1.0, dev))

    mode_w, _ = _mode_weight(str(affect.get("mode") or ""))
    score = 0.6 * dev + 0.4 * mode_w
    return max(0.0, min(1.0, score))


def emotion_meta(affect: dict | None = None) -> dict | None:
    """要写进记忆 metadata 的情绪标签；唤醒度太低时返回 None。"""
    if not enabled():
        return None
    affect = affect or read_affect()
    if not affect:
        return None
    a = arousal_now(affect)
    if a < float(_cfg().get("min_arousal", 0.25)):
        return None
    _, label = _mode_weight(str(affect.get("mode") or ""))
    return {
        "arousal": round(a, 3),
        "mode": affect.get("mode") or "",
        "label": label or ("心情起伏" if a >= 0.5 else "有点情绪"),
        "drives": {k: round(v, 1) for k, v in (affect.get("drives") or {}).items()},
        "at": int(time.time()),
    }


# ---------------------------------------------------------------- 四处接入

def apply_write(importance: float, metadata: dict | None) -> tuple[float, dict]:
    """写入侧：抬高 importance + 打情绪标签。"""
    meta = dict(metadata or {})
    try:
        if not enabled() or "emotion" in meta:
            return importance, meta
        tag = emotion_meta()
        if not tag:
            return importance, meta
        gain = float(_cfg().get("write_gain", 0.15))
        new_importance = min(0.98, max(0.0, float(importance) + gain * tag["arousal"]))
        meta["emotion"] = tag
        logger.info(
            "[emotion] 写入打标：importance %.2f→%.2f（arousal %.2f / %s）",
            float(importance), new_importance, tag["arousal"], tag.get("label"),
        )
        return new_importance, meta
    except Exception:
        return importance, meta


def boost_importance(importance: float) -> float:
    """只抬重要度、不写日志（给 atom 分类这种高频调用用）。"""
    try:
        if not enabled():
            return float(importance)
        tag = emotion_meta()
        if not tag:
            return float(importance)
        gain = float(_cfg().get("write_gain", 0.15))
        return min(0.98, max(0.0, float(importance) + gain * tag["arousal"]))
    except Exception:
        return float(importance)


def ttl_multiplier(arousal: float | None = None) -> float:
    """寿命侧：高唤醒的记忆活得更久。"""
    try:
        if not enabled():
            return 1.0
        a = arousal_now() if arousal is None else float(arousal)
        return 1.0 + max(0.0, min(1.0, a)) * float(_cfg().get("ttl_gain", 1.5))
    except Exception:
        return 1.0


_RECALL_CACHE: dict[str, dict] | None = None


def _recall_state() -> dict[str, dict]:
    global _RECALL_CACHE
    if _RECALL_CACHE is not None:
        return _RECALL_CACHE
    data: dict[str, dict] = {}
    try:
        path = Path(str(_cfg().get("recall_state_path")))
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        data = {}
    _RECALL_CACHE = data
    return data


def _save_recall_state() -> None:
    try:
        path = Path(str(_cfg().get("recall_state_path")))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(_RECALL_CACHE or {}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _key_of(key: Any) -> str:
    return "" if key is None else str(key)


def effective_arousal(metadata: dict | None, key: Any = None) -> float:
    """原始 arousal 乘上「被提过的衰减」和「时间回升」。"""
    try:
        tag = (metadata or {}).get("emotion")
        if not isinstance(tag, dict):
            return 0.0
        base = max(0.0, min(1.0, float(tag.get("arousal") or 0.0)))
        k = _key_of(key)
        if not k:
            return base
        rec = _recall_state().get(k)
        if not rec:
            return base

        decay = float(_cfg().get("recall_decay", 0.6))
        recover_days = max(1.0, float(_cfg().get("recall_recover_days", 7.0)))
        n = float(rec.get("n") or 0.0)
        last = float(rec.get("t") or 0.0)
        hours = max(0.0, (time.time() - last) / 3600.0)
        # 时间越久，被抹掉的次数越少（7 天回来一半）
        n_eff = n * (0.5 ** (hours / (recover_days * 24.0)))
        eff = base * (decay ** n_eff)
        return max(0.0, min(1.0, eff))
    except Exception:
        return 0.0


def note_recalls(keys: list[Any]) -> None:
    """批量记录本轮召回并单次落盘，避免热路径循环覆写 emotion_recall.json。"""
    try:
        if not enabled() or not keys:
            return
        now = time.time()
        with _RECALL_LOCK:
            state = _recall_state()
            changed = False
            for key in keys:
                k = _key_of(key)
                if not k:
                    continue
                rec = state.get(k) or {"n": 0.0, "t": 0.0}
                rec["n"] = float(rec.get("n") or 0.0) + 1.0
                rec["t"] = now
                state[k] = rec
                changed = True
            if changed:
                _save_recall_state()
    except Exception:
        pass


def note_recall(key: Any) -> None:
    """记一次召回：次数 +1 并落盘。"""
    note_recalls([key])


def recall_boost(metadata: dict | None, key: Any = None) -> float:
    """召回侧：带情绪标签的记忆加权（被提过的会变淡）。"""
    try:
        if not enabled() or not isinstance(metadata, dict):
            return 1.0
        if not isinstance(metadata.get("emotion"), dict):
            return 1.0
        a = effective_arousal(metadata, key)
        return 1.0 + a * float(_cfg().get("recall_gain", 0.8))
    except Exception:
        return 1.0


def hint(metadata: dict | None, key: Any = None) -> str:
    """注入侧：一句情绪提示，帮她接上当时的口气。"""
    try:
        if not enabled() or not bool(_cfg().get("hint_in_prompt", True)):
            return ""
        tag = (metadata or {}).get("emotion")
        if not isinstance(tag, dict):
            return ""
        label = str(tag.get("label") or "").strip()
        a = effective_arousal(metadata, key)
        if not label or a < float(_cfg().get("min_arousal", 0.25)):
            return ""
        if a >= 0.7:
            return f"（这件事当时你{label}得厉害）"
        if a >= 0.45:
            return f"（这件事当时你有点{label}）"
        return f"（这件事当时你{label}过）"
    except Exception:
        return ""


__all__ = [
    "enabled",
    "read_affect",
    "arousal_now",
    "emotion_meta",
    "apply_write",
    "ttl_multiplier",
    "recall_boost",
    "hint",
    "note_recall",
    "effective_arousal",
]
