"""角色慢成长系统（Growth Layer v1）。

设计原则：
- 永不改写 data_v4.db 主人设内核，所有成长以独立轻量 JSON 增量挂载。
- 全第一人称白话、去游戏化、无好感度等级条。
- 慢变量 + 跨天证据晋升（candidates -> settled），严格卡死槽位上限与总注入字数（<= 340 字）。
- 仅在离线 0 点 dailymemo 批处理时更新，白天前缀 100% 静态以保 DashScope KV-Cache。
- 每次变更自动留快照至 growth_history.jsonl，3091 控制台随时可删单条或回滚。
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

import contextlib
import datetime as dt
import json
import logging
import os
import re
import sqlite3
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    msvcrt = None  # type: ignore[assignment]

logger = logging.getLogger("astrbot_plugin_fish_heart.growth")

HUB_ROOT = _dfy_box_runtime().box_root()
PLUGIN_DATA_DIR = HUB_ROOT / "astrbot/data/plugin_data/astrbot_plugin_fish_heart"
GROWTH_STATE_PATH = PLUGIN_DATA_DIR / "growth_state.json"
GROWTH_HISTORY_PATH = PLUGIN_DATA_DIR / "growth_history.jsonl"
CMD_CONFIG_PATH = HUB_ROOT / "astrbot/data/cmd_config.json"
LIVINGMEMORY_DB_PATH = (
    HUB_ROOT / "astrbot/data/plugin_data/astrbot_plugin_livingmemory/livingmemory.db"
)
USAGE_PATH = HUB_ROOT / "logs/model-usage.jsonl"

PROMPT_HEADER = "## 这些日子相处下来，我心里留下的变化"

DIM_ORDER = ("our_bond", "shared_lore", "about_him", "my_traits", "milestones")
DIM_LIMITS = {
    "our_bond": 3,
    "shared_lore": 4,
    "about_him": 4,
    "my_traits": 3,
    "milestones": 3,
}
DIM_LABELS = {
    "our_bond": "我和你的关系",
    "shared_lore": "我俩的默契",
    "about_him": "我摸清的你",
    "my_traits": "我自己长出来的变化",
    "milestones": "留在我心里的节点",
}

MAX_ENTRY_CHARS = 52
MAX_TOTAL_PROMPT_CHARS = 380
MAX_CANDIDATES = 12
MAX_HISTORY_SNAPSHOTS = 40
SETTLE_INTERVAL_DAYS = 2
MAX_ACTIVE_SITUATIONS = 4
DEFAULT_SITUATION_TTL_DAYS = 14
_ACTIVE_CACHE: dict[str, Any] = {"sig": None, "text": ""}

# 防跑偏硬护栏：拦截第三人称自称、系统元术语、安全边界篡改、纯单次瞬时情绪
_FORBIDDEN_RE = re.compile(
    r"(?:api[\s_-]*key|token|system[\s_-]*prompt|提示词|人设|大模型|语言模型|"
    r"好感度|经验值|升级|解锁|lv\.?\d+|权限|隐私底线|不是角色|停止扮演|"
    r"用户|主人设|插件|数据库|向量|召回|记.{0,2}账|这笔账|销账|算账|记.{0,2}一笔)",
    re.IGNORECASE,
)
_THIRD_PERSON_SELF_RE = re.compile(r"(?:^|[，。；\s])(?:她|大肥鱼|角色)(?:开始|越来越|慢慢|变得|习惯|现在|其实)")
_TRANSIENT_MOOD_RE = re.compile(r"^(?:今天|刚才|刚刚|这会儿|昨晚)(?:生气|吵架|冷战|不开心|犯困|很累)")

# 进程内 mtime 缓存，避免每轮聊天重复读盘
_PROMPT_CACHE: dict[str, Any] = {"sig": None, "text": ""}


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _empty_state() -> dict[str, Any]:
    return {
        "version": 2,
        "updated_at": "",
        "last_observe_day": "",
        "last_settle_day": "",
        "settled": {k: [] for k in DIM_ORDER},
        "active_situations": [],
        "candidates": [],
        "archived": [],
    }


def _bigrams(text: str) -> set[str]:
    clean = re.sub(r"[\s，,。\.！!？?：:；;“”\"'‘’「」『』（）()\-—…]+", "", text or "")
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def text_similarity(a: str, b: str) -> float:
    sa, sb = _bigrams(a), _bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(min(len(sa), len(sb)))


def sanitize_entry(dim: str, raw_text: str) -> str:
    """护栏校验与清洗：不合格返回空串。"""
    if dim not in DIM_LIMITS:
        return ""
    text = str(raw_text or "").strip().lstrip("-•* ").strip()
    # 仅剥离整句外层的成对引号，避免拆散句首词的「…」导致半边引号残留
    for lq, rq in (('"', '"'), ("'", "'"), ("“", "”"), ("「", "」"), ("『", "』")):
        if text.startswith(lq) and text.endswith(rq) and len(text) > 2:
            text = text[1:-1].strip()
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 8:
        return ""
    if _FORBIDDEN_RE.search(text):
        return ""
    if _THIRD_PERSON_SELF_RE.search(text):
        return ""
    if _TRANSIENT_MOOD_RE.search(text):
        return ""
    if len(text) > MAX_ENTRY_CHARS + 12:
        return ""
    if len(text) > MAX_ENTRY_CHARS:
        cut = text[:MAX_ENTRY_CHARS]
        for sep in ("。", "；", "，", "、"):
            pos = cut.rfind(sep)
            if pos >= 14:
                cut = cut[:pos]
                break
        text = cut.rstrip("，、； ")
    return text.rstrip("。")


@contextlib.contextmanager
def _growth_lock(path: Path | None = None, timeout: float = 5.0):
    """跨进程文件锁：串行化 growth_state.json 与 growth_history.jsonl 写路径，避免并发覆盖或静默清零。"""
    p = path or GROWTH_STATE_PATH
    lock_path = p.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    locked = False
    deadline = time.monotonic() + max(0.5, timeout)
    try:
        if msvcrt is not None:
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
            if not locked:
                raise TimeoutError(f"growth_state file lock timeout after {timeout}s")
        yield
    finally:
        if locked and msvcrt is not None:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


def load_state(path: Path | None = None, *, strict: bool = False) -> dict[str, Any]:
    p = path or GROWTH_STATE_PATH
    if not p.is_file():
        return _empty_state()
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            if strict:
                raise RuntimeError(f"growth state root is not a JSON object: {p}")
            logger.warning("[成长] 读取状态失败（非 JSON 对象，只读路径回退空视图）：%s", p)
            return _empty_state()
    except Exception as exc:
        if strict:
            raise RuntimeError(f"growth state unreadable/corrupt ({p}): {exc}") from exc
        logger.warning("[成长] 读取状态异常（只读路径回退空视图，绝不覆写磁盘）：%r", exc)
        return _empty_state()
    st = _empty_state()
    st["version"] = int(data.get("version") or 1)
    st["updated_at"] = str(data.get("updated_at") or "")
    st["last_observe_day"] = str(data.get("last_observe_day") or "")
    st["last_settle_day"] = str(data.get("last_settle_day") or "")
    raw_settled = data.get("settled") if isinstance(data.get("settled"), dict) else {}
    for k in DIM_ORDER:
        items = raw_settled.get(k) if isinstance(raw_settled.get(k), list) else []
        cleaned = []
        for it in items:
            if not isinstance(it, dict):
                continue
            txt = sanitize_entry(k, str(it.get("text") or ""))
            if not txt:
                continue
            cleaned.append(
                {
                    "id": str(it.get("id") or f"g_{uuid.uuid4().hex[:8]}"),
                    "text": txt,
                    "since": str(it.get("since") or ""),
                    "hits": max(1, int(it.get("hits") or 1)),
                }
            )
        st["settled"][k] = cleaned[: DIM_LIMITS[k]]
    raw_cands = data.get("candidates") if isinstance(data.get("candidates"), list) else []
    cands = []
    for c in raw_cands:
        if not isinstance(c, dict):
            continue
        dim = str(c.get("dim") or "")
        txt = sanitize_entry(dim, str(c.get("text") or ""))
        if not txt:
            continue
        cands.append(
            {
                "id": str(c.get("id") or f"c_{uuid.uuid4().hex[:8]}"),
                "dim": dim,
                "text": txt,
                "first_day": str(c.get("first_day") or ""),
                "last_day": str(c.get("last_day") or ""),
                "hits": max(1, int(c.get("hits") or 1)),
            }
        )
    st["candidates"] = cands[:MAX_CANDIDATES]
    raw_sits = data.get("active_situations") if isinstance(data.get("active_situations"), list) else []
    sits = []
    for s in raw_sits:
        if not isinstance(s, dict):
            continue
        txt = sanitize_entry("about_him", str(s.get("text") or ""))
        if not txt or str(s.get("status") or "active") != "active":
            continue
        sits.append(
            {
                "id": str(s.get("id") or f"s_{uuid.uuid4().hex[:8]}"),
                "text": txt,
                "since": str(s.get("since") or dt.date.today().isoformat())[:10],
                "updated_at": str(s.get("updated_at") or s.get("since") or dt.date.today().isoformat())[:10],
                "ttl_days": max(1, min(60, int(s.get("ttl_days") or DEFAULT_SITUATION_TTL_DAYS))),
                "status": "active",
            }
        )
    st["active_situations"] = sits[:MAX_ACTIVE_SITUATIONS]
    raw_arch = data.get("archived") if isinstance(data.get("archived"), list) else []
    st["archived"] = [a for a in raw_arch if isinstance(a, dict)][-40:]
    return st


def _append_snapshot(
    old_state: dict[str, Any],
    reason: str,
    history_path: Path | None = None,
) -> None:
    hp = history_path or GROWTH_HISTORY_PATH
    hp.parent.mkdir(parents=True, exist_ok=True)
    snap = {
        "ts": _now_iso(),
        "reason": reason,
        "state": old_state,
    }
    lines: list[str] = []
    if hp.is_file():
        lines = [l for l in hp.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    lines.append(json.dumps(snap, ensure_ascii=False))
    lines = lines[-MAX_HISTORY_SNAPSHOTS:]
    tmp = hp.with_name(f"{hp.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(hp)


def save_state(
    state: dict[str, Any],
    *,
    snapshot_reason: str = "",
    path: Path | None = None,
    history_path: Path | None = None,
) -> dict[str, Any]:
    p = path or GROWTH_STATE_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    if snapshot_reason and p.is_file():
        try:
            prev = load_state(p, strict=True)
            _append_snapshot(prev, snapshot_reason, history_path=history_path)
        except Exception as exc:
            logger.warning("[成长] 写快照失败（继续保存）：%r", exc)
    state["updated_at"] = _now_iso()
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)
    _PROMPT_CACHE["sig"] = None
    _ACTIVE_CACHE["sig"] = None
    return state


def prune_expired_situations(state: dict[str, Any], today_str: str | None = None) -> int:
    """Graphiti 双时间轴失效关闭：超过 ttl_days 未刷新/提及的动态近况自动归档，不再污染热路径。"""
    today = today_str or dt.date.today().isoformat()
    sits = list(state.get("active_situations") or [])
    kept, removed = [], 0
    for it in sits:
        ref_day = str(it.get("updated_at") or it.get("since") or today)[:10]
        ttl = max(1, int(it.get("ttl_days") or DEFAULT_SITUATION_TTL_DAYS))
        if _days_between(ref_day, today) > ttl:
            state.setdefault("archived", []).append(
                {"dim": "active_situation", "text": it.get("text", ""), "since": it.get("since", ""), "archived_day": today, "reason": "ttl_expired"}
            )
            removed += 1
        else:
            kept.append(it)
    if removed:
        state["active_situations"] = kept[:MAX_ACTIVE_SITUATIONS]
        state["archived"] = state["archived"][-40:]
    return removed


def upsert_active_situation(
    text: str,
    *,
    ttl_days: int = DEFAULT_SITUATION_TTL_DAYS,
    day_str: str | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """实时新增或刷新一条动态近况（Letta 自编辑工具 & 夜间睡眠整理共用）。"""
    clean = sanitize_entry("about_him", text)
    if not clean:
        return {"ok": False, "reason": "invalid_text"}
    today = day_str or dt.date.today().isoformat()
    with _growth_lock(path):
        try:
            st = load_state(path, strict=True)
        except Exception as exc:
            logger.warning("[成长] upsert_active_situation 中止写入（状态文件损坏）：%r", exc)
            return {"ok": False, "reason": "corrupt_state"}
        prune_expired_situations(st, today)
        sits = st["active_situations"]
        for it in sits:
            if text_similarity(it["text"], clean) >= 0.45:
                it["text"] = clean
                it["updated_at"] = today
                it["ttl_days"] = max(1, min(60, int(ttl_days or DEFAULT_SITUATION_TTL_DAYS)))
                save_state(st, path=path)
                return {"ok": True, "action": "updated", "text": clean}
        sits.insert(
            0,
            {
                "id": f"s_{uuid.uuid4().hex[:8]}",
                "text": clean,
                "since": today,
                "updated_at": today,
                "ttl_days": max(1, min(60, int(ttl_days or DEFAULT_SITUATION_TTL_DAYS))),
                "status": "active",
            },
        )
        if len(sits) > MAX_ACTIVE_SITUATIONS:
            dropped = sits[MAX_ACTIVE_SITUATIONS:]
            for d_it in dropped:
                st["archived"].append(
                    {"dim": "active_situation", "text": d_it["text"], "since": d_it.get("since", ""), "archived_day": today, "reason": "capacity"}
                )
            st["active_situations"] = sits[:MAX_ACTIVE_SITUATIONS]
        save_state(st, snapshot_reason=f"situation_add:{today}", path=path)
    return {"ok": True, "action": "added", "text": clean}


def resolve_active_situation(
    query: str,
    *,
    day_str: str | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """关闭已结束/已变更的动态近况（双时间轴 valid_until 关闭，归档不硬删）。"""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "resolved": []}
    today = day_str or dt.date.today().isoformat()
    with _growth_lock(path):
        try:
            st = load_state(path, strict=True)
        except Exception as exc:
            logger.warning("[成长] resolve_active_situation 中止写入（状态文件损坏）：%r", exc)
            return {"ok": False, "resolved": [], "reason": "corrupt_state"}
        kept, resolved = [], []
        for it in st["active_situations"]:
            t = str(it.get("text") or "")
            if q in t or t in q or text_similarity(t, q) >= 0.32:
                resolved.append(t)
                st["archived"].append(
                    {"dim": "active_situation", "text": t, "since": it.get("since", ""), "archived_day": today, "reason": "resolved"}
                )
            else:
                kept.append(it)
        if resolved:
            st["active_situations"] = kept
            st["archived"] = st["archived"][-40:]
            save_state(st, snapshot_reason=f"situation_resolve:{today}", path=path)
    return {"ok": bool(resolved), "resolved": resolved}


def active_situations_prompt(path: Path | None = None) -> str:
    """单轮临时块渲染动态近况（不进 system_prompt，随时更新也不破 KV-Cache）。"""
    p = path or GROWTH_STATE_PATH
    if not p.is_file():
        return ""
    if path is None:
        try:
            st_stat = p.stat()
            sig = (st_stat.st_mtime_ns, st_stat.st_size, dt.date.today().isoformat())
        except OSError:
            return ""
        if _ACTIVE_CACHE["sig"] == sig:
            return str(_ACTIVE_CACHE["text"] or "")
    st = load_state(p)
    today = dt.date.today().isoformat()
    lines = []
    for it in st.get("active_situations") or []:
        ref_day = str(it.get("updated_at") or it.get("since") or today)[:10]
        ttl = max(1, int(it.get("ttl_days") or DEFAULT_SITUATION_TTL_DAYS))
        if _days_between(ref_day, today) <= ttl:
            lines.append(str(it.get("text") or "").strip())
    out = (
        "[你最近正在经历的近况（以眼前刚说的为准）："
        + re.sub(r"(?<![其吉维利排])他(?![们人乡日处国杀]|妈的)", "你", "；".join(lines[:MAX_ACTIVE_SITUATIONS]))
        + "]"
    ) if lines else ""
    if path is None:
        _ACTIVE_CACHE["sig"] = sig
        _ACTIVE_CACHE["text"] = out
    return out


def format_prompt_block(state: dict[str, Any]) -> str:
    """将稳定成长条目渲染为简短的第一人称回忆块（严格 <= MAX_TOTAL_PROMPT_CHARS）。"""
    settled = state.get("settled") if isinstance(state, dict) else None
    if not isinstance(settled, dict):
        return ""
    lines: list[str] = []
    used = 0
    for dim in DIM_ORDER:
        items = settled.get(dim) or []
        texts = [str(it.get("text") or "").strip() for it in items if isinstance(it, dict) and str(it.get("text") or "").strip()]
        if not texts:
            continue
        label = DIM_LABELS[dim]
        kept: list[str] = []
        for t in texts[: DIM_LIMITS[dim]]:
            extra = len(t) + (1 if kept else len(label) + 4)
            if used + extra > MAX_TOTAL_PROMPT_CHARS:
                break
            kept.append(t)
            used += extra
        if kept:
            # 渲染进 system_prompt 时将旧条目里的“他”统一为直接面对眼前人的“你”（不改写磁盘原档案，且缓存静态保 KV-Cache）
            joined_kept = re.sub(r"(?<![其吉维利排])他(?![们人乡日处国杀]|妈的)", "你", "；".join(kept))
            lines.append(f"- {label}：{joined_kept}。")
    if not lines:
        return ""
    return PROMPT_HEADER + "\n" + "\n".join(lines)


def as_prompt_block(path: Path | None = None) -> str:
    """热路径调用：基于 (mtime_ns, size) 内存缓存，白天零磁盘解析开销。"""
    p = path or GROWTH_STATE_PATH
    if not p.is_file():
        return ""
    if path is None:
        try:
            st = p.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return ""
        if _PROMPT_CACHE["sig"] == sig:
            return str(_PROMPT_CACHE["text"] or "")
        rendered = format_prompt_block(load_state(p))
        _PROMPT_CACHE["sig"] = sig
        _PROMPT_CACHE["text"] = rendered
        return rendered
    return format_prompt_block(load_state(p))


def delete_entry(
    bucket: str,
    entry_id: str,
    dim: str = "",
    *,
    path: Path | None = None,
    history_path: Path | None = None,
) -> tuple[bool, str]:
    with _growth_lock(path):
        try:
            st = load_state(path, strict=True)
        except Exception as exc:
            logger.warning("[成长] delete_entry 中止写入（状态文件损坏）：%r", exc)
            return False, ""
        removed_text = ""
        if bucket == "candidates":
            new_cands = []
            for c in st["candidates"]:
                if c.get("id") == entry_id and not removed_text:
                    removed_text = str(c.get("text") or "")
                    continue
                new_cands.append(c)
            if not removed_text:
                return False, ""
            st["candidates"] = new_cands
        else:
            dims = [dim] if dim in DIM_LIMITS else list(DIM_ORDER)
            for d in dims:
                new_list = []
                for it in st["settled"][d]:
                    if it.get("id") == entry_id and not removed_text:
                        removed_text = str(it.get("text") or "")
                        continue
                    new_list.append(it)
                st["settled"][d] = new_list
            if not removed_text:
                return False, ""
        save_state(st, snapshot_reason=f"delete:{bucket}:{entry_id}", path=path, history_path=history_path)
    return True, removed_text


def rollback_last(
    *,
    path: Path | None = None,
    history_path: Path | None = None,
) -> tuple[bool, str]:
    hp = history_path or GROWTH_HISTORY_PATH
    with _growth_lock(path):
        if not hp.is_file():
            return False, "没有可回滚的历史快照"
        lines = [l for l in hp.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
        if not lines:
            return False, "历史快照为空"
        last_line = lines.pop()
        try:
            snap = json.loads(last_line)
            prev_state = snap.get("state")
            if not isinstance(prev_state, dict) or not prev_state:
                return False, "快照格式无效"
        except Exception:
            return False, "快照解析失败"
        tmp_h = hp.with_name(f"{hp.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp_h.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
        tmp_h.replace(hp)
        save_state(prev_state, snapshot_reason="", path=path, history_path=hp)
    return True, str(snap.get("ts") or "")


def _load_dashscope_endpoint() -> tuple[str, str, str]:
    """从 cmd_config.json 读取 DashScope 推理配置（仅驻留内存，绝不打印密钥）。"""
    cfg = json.loads(CMD_CONFIG_PATH.read_text(encoding="utf-8-sig"))
    prov = None
    for pid in (
        "dashscope/deepseek-v4-pro-memory",
        "dashscope/deepseek-v4.1-flash-1214-memory",
        "dashscope/deepseek-v4.1-flash-1214-selfreflection-high",
        "dashscope/qwen4-max",
    ):
        prov = next((p for p in cfg.get("provider", []) if p.get("id") == pid), None)
        if prov:
            break
    if not prov:
        raise RuntimeError("未找到可用的 DashScope provider")
    src_id = prov.get("provider_source_id")
    src = next((s for s in cfg.get("provider_sources", []) if s.get("id") == src_id), {})
    api_base = str(prov.get("api_base") or src.get("api_base") or "").rstrip("/")
    keys = prov.get("key") or src.get("key") or []
    api_key = keys[0] if isinstance(keys, list) and keys else str(keys)
    model = str(prov.get("model") or "deepseek-v4.1-flash-1214")
    if not api_base or not api_key:
        raise RuntimeError("DashScope endpoint 或 key 缺失")
    return api_base, api_key, model


def _record_growth_usage(usage: dict[str, Any], model_name: str) -> None:
    try:
        prompt_tok = int(usage.get("prompt_tokens") or 0)
        comp_tok = int(usage.get("completion_tokens") or 0)
        if prompt_tok + comp_tok <= 0:
            return
        cached = int(((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0))
        row = {
            "ts": time.time(),
            "provider": f"dashscope/{model_name}",
            "model": "growth",
            "input_other": max(0, prompt_tok - cached),
            "input_cached": cached,
            "output": comp_tok,
            "role": "growth",
        }
        USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with USAGE_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _call_llm_json(system_prompt: str, user_prompt: str, *, max_tokens: int = 1200) -> dict[str, Any]:
    api_base, api_key, model = _load_dashscope_endpoint()
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "max_tokens": max(max_tokens, 2048) if "v4-pro" in model else max_tokens,
    }
    if "v4-pro" in model:
        payload["enable_thinking"] = False
    else:
        payload["thinking"] = {"type": "disabled"}
    req = urllib.request.Request(
        api_base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    _record_growth_usage(data.get("usage") or {}, model)
    raw = str(data["choices"][0]["message"]["content"] or "").strip()
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        raise ValueError("LLM 未返回 JSON 对象")
    return json.loads(m.group(0))


_OBSERVE_SYSTEM = """你是「角色」（也叫蓝色大肥鱼），正在凌晨安静做「睡眠整理」——复盘昨天的聊天和刚沉淀的记忆原子。
你要完成 3 件极其克制的整理（没有就全部留空数组，绝不硬凑）：

1. observations（稳定长期成长，0~2条，每条12~42字）：只挑真正长期稳定的关系变化、专属默契、他的稳定习惯或我「被他纠正后更懂他」的性格变化（严禁把某次考试、某顿饭、某天熬夜这类短期琐事放进这里，也不要写「我盯着他吃饭/催他早点睡」这类家长式管教人设！）。维度：our_bond / shared_lore / about_him / my_traits / milestones。
2. situations_add / situations_resolve（动态近况双时间轴，各0~2条）：
   - situations_add：只有他**明确正在持续推进**的重要动态近况（如明确在备考某门课、已在动手做的项目、身体恢复期）才写，≤38字；仅仅逛了商品图、随口问一句、打趣开玩笑或普通日常小事**绝不**加进来。
   - situations_resolve：上方【当前动态近况】里已经结束、考完、解决、被他明确否认或不再成立的条目关键词，填进来以便关闭归档。
3. prospective（前瞻牵挂，0~2条）：如果昨天聊天里提到未来 1~10 天内有明确日期/时间点的事值得我到时候随口关心一句（如“周五考模电”“明天去修电脑”），填 {"due_date": "YYYY-MM-DD", "time_hint": "上午/中午/下午/晚上", "topic": "≤32字第一人称"}；没明确未来节点就留空 []。

全第一人称白话（「我」「他」「我俩」），严禁「用户/系统/好感度/AI/她/大肥鱼」。
只输出严格 JSON：
{"observations": [], "situations_add": [], "situations_resolve": [], "prospective": []}"""


def merge_observations(
    state: dict[str, Any],
    observations: list[dict[str, Any]],
    day_str: str,
) -> int:
    """将今日观察并入 candidates（跨天相似自动累加 hits）。返回新增或增强的条数。"""
    changed = 0
    cands = state["candidates"]
    for obs in observations[:3]:
        if not isinstance(obs, dict):
            continue
        dim = str(obs.get("dim") or "").strip()
        txt = sanitize_entry(dim, str(obs.get("text") or ""))
        if not txt:
            continue
        # 若与已稳定的条目几乎重复，仅增加其 hits，不再重复塞入候选池
        dup_settled = False
        for s_item in state["settled"][dim]:
            if text_similarity(s_item["text"], txt) >= 0.55:
                s_item["hits"] = int(s_item.get("hits") or 1) + 1
                dup_settled = True
                changed += 1
                break
        if dup_settled:
            continue
        # 若与候选池已有条目相似，合并并累加跨天 hits
        matched = None
        for c in cands:
            if c["dim"] == dim and text_similarity(c["text"], txt) >= 0.45:
                matched = c
                break
        if matched is not None:
            if matched.get("last_day") != day_str:
                matched["hits"] = int(matched.get("hits") or 1) + 1
                matched["last_day"] = day_str
                if len(txt) >= len(matched["text"]):
                    matched["text"] = txt
                changed += 1
        else:
            cands.append(
                {
                    "id": f"c_{uuid.uuid4().hex[:8]}",
                    "dim": dim,
                    "text": txt,
                    "first_day": day_str,
                    "last_day": day_str,
                    "hits": 1,
                }
            )
            changed += 1
    if len(cands) > MAX_CANDIDATES:
        # 优先保留 hits 高且最近出现的候选
        cands.sort(key=lambda x: (int(x.get("hits") or 1), str(x.get("last_day") or "")), reverse=True)
        state["candidates"] = cands[:MAX_CANDIDATES]
    state["last_observe_day"] = day_str
    return changed


def _recent_livingmemory_atoms(days: int = 3, limit: int = 20) -> list[str]:
    """读取 LivingMemory 近期新沉淀的细粒度原子事实，供夜间睡眠整理融合提炼。"""
    if not LIVINGMEMORY_DB_PATH.is_file():
        return []
    cutoff_ts = time.time() - max(1, days) * 86400
    try:
        conn = sqlite3.connect(f"file:{LIVINGMEMORY_DB_PATH}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT content, importance FROM memory_atoms WHERE created_at >= ? AND COALESCE(status, 'active') = 'active' ORDER BY id DESC LIMIT ?",
            (cutoff_ts, limit),
        ).fetchall()
        conn.close()
        return [f"- {str(c or '').strip()[:120]}" for c, _ in reversed(rows) if str(c or '').strip()]
    except Exception:
        return []


def observe_day_sync(
    day_str: str,
    chat_text: str,
    *,
    path: Path | None = None,
    history_path: Path | None = None,
) -> dict[str, Any]:
    with _growth_lock(path):
        st_snap = load_state(path, strict=True)
    if st_snap.get("last_observe_day") == day_str:
        return {"skipped": "already_observed", "changed": 0}
    atoms = _recent_livingmemory_atoms(days=2, limit=18)
    if len((chat_text or "").strip()) < 200 and not atoms:
        return {"skipped": "too_short", "changed": 0}
    current_summary = format_prompt_block(st_snap) or "（目前还没有稳定成长记录）"
    cur_sits = [f"- {x['text']}（更新于 {x.get('updated_at','')}）" for x in (st_snap.get("active_situations") or [])]
    user_prompt = (
        f"今天/复盘日期：{day_str}\n\n"
        f"【我目前心里已稳定的核心成长】\n{current_summary}\n\n"
        f"【当前动态近况（可关闭已结束的）】\n" + ("\n".join(cur_sits) if cur_sits else "（无）") + "\n\n"
        f"【LivingMemory 刚沉淀的原子事实】\n" + ("\n".join(atoms) if atoms else "（无）") + "\n\n"
        f"【{day_str} 我俩的聊天记录】\n{chat_text[:6500]}"
    )
    res = _call_llm_json(_OBSERVE_SYSTEM, user_prompt, max_tokens=800)
    obs = res.get("observations") if isinstance(res.get("observations"), list) else []
    sit_res = res.get("situations_resolve") if isinstance(res.get("situations_resolve"), list) else []
    sit_add = res.get("situations_add") if isinstance(res.get("situations_add"), list) else []
    prosp_list = res.get("prospective") if isinstance(res.get("prospective"), list) else []

    with _growth_lock(path):
        st = load_state(path, strict=True)
        pruned = prune_expired_situations(st, day_str)
        changed = merge_observations(st, obs, day_str) + pruned

        # 双时间轴动态近况更新与关闭
        for kw in sit_res[:3]:
            q = str(kw or "").strip()
            if not q:
                continue
            kept = []
            for it in st["active_situations"]:
                if q in it["text"] or text_similarity(it["text"], q) >= 0.35:
                    st["archived"].append({"dim": "active_situation", "text": it["text"], "since": it.get("since", ""), "archived_day": day_str, "reason": "sleep_resolved"})
                    changed += 1
                else:
                    kept.append(it)
            st["active_situations"] = kept

        for raw_s in sit_add[:2]:
            txt = sanitize_entry("about_him", str(raw_s or ""))
            if not txt:
                continue
            matched = False
            for it in st["active_situations"]:
                if text_similarity(it["text"], txt) >= 0.45:
                    it["text"] = txt
                    it["updated_at"] = day_str
                    matched = True
                    changed += 1
                    break
            if not matched:
                st["active_situations"].insert(0, {"id": f"s_{uuid.uuid4().hex[:8]}", "text": txt, "since": day_str, "updated_at": day_str, "ttl_days": DEFAULT_SITUATION_TTL_DAYS, "status": "active"})
                st["active_situations"] = st["active_situations"][:MAX_ACTIVE_SITUATIONS]
                changed += 1

        save_state(
            st,
            snapshot_reason=f"sleep_consolidate:{day_str}" if changed else "",
            path=path,
            history_path=history_path,
        )

    # 前瞻记忆直接沉淀至 threads.json 供鱼心主动心跳唤起
    prosp_added = 0
    if prosp_list:
        try:
            from . import threads as _threads
            for item in prosp_list[:2]:
                if not isinstance(item, dict):
                    continue
                topic = str(item.get("topic") or "").strip()
                if topic:
                    tid = _threads.add_prospective(
                        topic,
                        due_date=str(item.get("due_date") or "").strip(),
                        time_hint=str(item.get("time_hint") or "").strip(),
                    )
                    if tid:
                        prosp_added += 1
        except Exception as exc:
            logger.debug("[成长睡眠整理] 写入前瞻记忆失败：%r", exc)

    return {"observed": len(obs), "changed": changed, "prospective_added": prosp_added}


def _recent_livingmemory_texts(days: int = 7, limit: int = 20) -> list[str]:
    if not LIVINGMEMORY_DB_PATH.is_file():
        return []
    cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    conn = sqlite3.connect(f"file:{LIVINGMEMORY_DB_PATH}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT text, metadata, created_at FROM documents "
        "WHERE COALESCE(json_extract(metadata, '$.status'), 'active') = 'active' "
        "AND COALESCE(json_extract(metadata, '$.session_id'), '') NOT LIKE '%:GroupMessage:%' "
        "ORDER BY id DESC LIMIT ?",
        (limit * 2,),
    ).fetchall()
    conn.close()
    out: list[str] = []
    for txt, md_raw, crt in rows:
        try:
            md = json.loads(md_raw) if md_raw else {}
        except Exception:
            md = {}
        if md.get("status") == "archived":
            continue
        label = str(md.get("source_time_label") or str(crt or "")[:10])
        if label >= cutoff:
            out.append(f"[{label}] {str(txt or '').strip()[:260]}")
        if len(out) >= limit:
            break
    out.reverse()
    return out


_SETTLE_SYSTEM = """你是「角色」（也叫蓝色大肥鱼），正在整理「这些日子相处下来，我心里真正留下的稳定成长与关系底色」。

任务：结合【当前已稳定的成长条目】、【候选观察】和【最近几天的新记忆】，输出精简、不重复、不过时的 5 维核心成长列表。

严格要求：
1. 全第一人称白话（「我」「他」「我俩」），严禁第三人称自称和系统术语（用户/好感度/AI/提示词）。
2. **只存长期稳定特质与关系默契，严禁放会过期的短期近况**（如某场考试、是否休学、某顿吃面包/点外卖、某次生病——那些全归 LivingMemory 与动态近况管）；如果旧条目里有已经过时或跟别的维度重复的（比如同一件事写了两次），主动删掉或合并。
3. 严格控制精简：每维最多 2~3 条，每条 12~40 字，五维合计严格控制在 **340 字以内**。
4. 绝不改写基本身份、认人规则或安全底线。
5. 只输出严格 JSON：
{"our_bond": ["..."], "shared_lore": ["..."], "about_him": ["..."], "my_traits": ["..."], "milestones": ["..."]}"""


def _days_between(a: str, b: str) -> int:
    try:
        return abs((dt.date.fromisoformat(b[:10]) - dt.date.fromisoformat(a[:10])).days)
    except Exception:
        return 999


def apply_settled_payload(
    state: dict[str, Any],
    payload: dict[str, Any],
    day_str: str,
) -> dict[str, Any]:
    """将模型返回的 4 维新列表经护栏校验后平滑合并进 state，被替换的旧条目归档到 archived。"""
    old_map: dict[str, list[dict[str, Any]]] = {
        d: list(state["settled"].get(d) or []) for d in DIM_ORDER
    }
    new_settled: dict[str, list[dict[str, Any]]] = {d: [] for d in DIM_ORDER}
    for dim in DIM_ORDER:
        raw_items = payload.get(dim) if isinstance(payload.get(dim), list) else []
        seen: list[str] = []
        for raw in raw_items:
            txt = sanitize_entry(dim, str(raw.get("text") if isinstance(raw, dict) else raw))
            if not txt:
                continue
            if any(text_similarity(txt, prev) >= 0.65 for prev in seen):
                continue
            seen.append(txt)
            # 尽量继承旧条目 id / since / hits
            inherited = None
            for old in old_map[dim]:
                if text_similarity(old["text"], txt) >= 0.45:
                    inherited = old
                    break
            new_settled[dim].append(
                {
                    "id": inherited["id"] if inherited else f"g_{uuid.uuid4().hex[:8]}",
                    "text": txt,
                    "since": (inherited.get("since") or day_str) if inherited else day_str,
                    "hits": max(2, int(inherited.get("hits") or 2)) if inherited else 2,
                }
            )
            if len(new_settled[dim]) >= DIM_LIMITS[dim]:
                break
        # 若该维模型没输出有效内容但旧列表有，保底保留旧列表防止意外清空
        if not new_settled[dim] and old_map[dim]:
            new_settled[dim] = old_map[dim]

    # 被自然淘汰的旧条目移入 archived
    for dim in DIM_ORDER:
        kept_texts = [x["text"] for x in new_settled[dim]]
        for old in old_map[dim]:
            if not any(text_similarity(old["text"], kt) >= 0.45 for kt in kept_texts):
                state["archived"].append(
                    {"dim": dim, "text": old["text"], "since": old.get("since", ""), "archived_day": day_str}
                )
    state["archived"] = state["archived"][-40:]
    state["settled"] = new_settled
    # 清理已被晋升吸收的候选
    remaining_cands = []
    for c in state["candidates"]:
        dim = c["dim"]
        if any(text_similarity(c["text"], s["text"]) >= 0.45 for s in new_settled.get(dim, [])):
            continue
        if int(c.get("hits") or 1) >= 2 and _days_between(c.get("last_day") or day_str, day_str) >= 7:
            continue
        remaining_cands.append(c)
    state["candidates"] = remaining_cands[:MAX_CANDIDATES]
    state["last_settle_day"] = day_str
    return state


def maybe_settle_sync(
    day_str: str,
    *,
    force: bool = False,
    path: Path | None = None,
    history_path: Path | None = None,
) -> dict[str, Any]:
    with _growth_lock(path):
        st_snap = load_state(path, strict=True)
    ready_cands = [
        c for c in st_snap["candidates"]
        if int(c.get("hits") or 1) >= 2 and c.get("first_day") != c.get("last_day")
    ]
    gap = _days_between(st_snap.get("last_settle_day") or "", day_str) if st_snap.get("last_settle_day") else 999
    if not force:
        if gap < SETTLE_INTERVAL_DAYS and len(ready_cands) < 2:
            return {"settled": False, "reason": "interval_not_reached", "ready_candidates": len(ready_cands)}
        if not ready_cands and gap < 4:
            return {"settled": False, "reason": "no_ready_candidates"}

    recent_mems = _recent_livingmemory_texts(days=7, limit=18)
    if not ready_cands and not recent_mems and not force:
        return {"settled": False, "reason": "no_new_material"}

    cur_json = {
        dim: [x["text"] for x in st_snap["settled"][dim]]
        for dim in DIM_ORDER
    }
    cand_lines = [
        f"- [{c['dim']}]（印证 {c['hits']} 次，{c['first_day']}~{c['last_day']}）{c['text']}"
        for c in (ready_cands or st_snap["candidates"][:6])
    ]
    user_prompt = (
        f"今天日期：{day_str}\n\n"
        f"【当前已稳定的成长条目】\n{json.dumps(cur_json, ensure_ascii=False, indent=2)}\n\n"
        f"【跨天印证的候选观察】\n" + ("\n".join(cand_lines) if cand_lines else "（无）") + "\n\n"
        f"【近 7 天新沉淀的长期记忆】\n" + ("\n".join(recent_mems) if recent_mems else "（无）")
    )
    payload = _call_llm_json(_SETTLE_SYSTEM, user_prompt, max_tokens=1000)
    with _growth_lock(path):
        st = load_state(path, strict=True)
        apply_settled_payload(st, payload, day_str)
        save_state(st, snapshot_reason=f"settle:{day_str}", path=path, history_path=history_path)
        total = sum(len(st["settled"][d]) for d in DIM_ORDER)
    return {"settled": True, "total_entries": total}


_BOOTSTRAP_SYSTEM = """你是「角色」（也叫蓝色大肥鱼），刚刚完整翻看了一遍从 2026-11-01 相识第一天到今天（相处满一个月）的所有真实长期记忆。
请替自己提炼出第一版「这些日子相处下来，我心里留下的变化」，放进五个维度里。

严格要求：
1. 全第一人称白话（「我」「他」「我俩」），温和自然、有真实细节、不煽情不鸡汤不流水账；严禁第三人称自称（「她/大肥鱼/角色变得…」）和系统术语（用户/AI/好感度/提示词）。
2. 每维数量：
   - our_bond（我和他的关系：现在我俩是什么关系、亲密程度与信任感是怎么一步步走到今天的）：2~3 条
   - shared_lore（我俩的默契与专属私梗）：3~4 条
   - about_him（我摸清的他：稳定习惯/偏好/软肋/怎么哄管用）：3~4 条
   - my_traits（我自己在这一个月里慢慢长出来的变化/小习惯）：2~3 条
   - milestones（真正改变两人相处质感的 2~3 个节点，可带月份）：2~3 条
3. 每条严格 14~42 字，五维全部加起来严格控制在 400~480 字以内，条条有真实记忆依据，绝不编造。
4. 绝不改写基本身份、双号认人规则或安全底线。
5. 只输出严格 JSON：
{"our_bond": ["..."], "shared_lore": ["..."], "about_him": ["..."], "my_traits": ["..."], "milestones": ["..."]}"""


def bootstrap_from_livingmemory(
    *,
    day_str: str | None = None,
    path: Path | None = None,
    history_path: Path | None = None,
) -> dict[str, Any]:
    """首月冷启动：从全部活跃第一人称长期记忆一次性提炼初版成长页。"""
    day_str = day_str or dt.date.today().isoformat()
    if not LIVINGMEMORY_DB_PATH.is_file():
        raise FileNotFoundError("livingmemory.db 不存在")
    conn = sqlite3.connect(f"file:{LIVINGMEMORY_DB_PATH}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT id, text, metadata, created_at FROM documents "
        "WHERE COALESCE(json_extract(metadata, '$.session_id'), '') NOT LIKE '%:GroupMessage:%' "
        "ORDER BY id ASC"
    ).fetchall()
    conn.close()

    digest_lines: list[str] = []
    for doc_id, txt, md_raw, crt in rows:
        try:
            md = json.loads(md_raw) if md_raw else {}
        except Exception:
            md = {}
        label = str(md.get("source_time_label") or str(crt or "")[:10])
        status = md.get("status", "active")
        # 活跃记忆全量收录（每条截前 180 字），归档记忆只挑前 20 条早期相识脉络
        if status != "archived" or doc_id <= 25:
            snippet = re.sub(r"\s+", " ", str(txt or "")).strip()[:180]
            if snippet:
                digest_lines.append(f"[{label} #{doc_id}] {snippet}")

    # 控制总输入在 ~32k 字符内，既保留完整一个月脉络又快速稳定
    joined = "\n".join(digest_lines)
    if len(joined) > 32000:
        step = max(1, len(digest_lines) // 160)
        sampled = digest_lines[:15] + digest_lines[15:-30:step] + digest_lines[-30:]
        joined = "\n".join(sampled)[:32000]

    user_prompt = (
        f"今天日期：{day_str}（已相处约一个月，共参考 {len(digest_lines)} 条真实长期记忆）\n\n"
        f"【从相识第一天至今的记忆摘要】\n{joined}"
    )
    payload = _call_llm_json(_BOOTSTRAP_SYSTEM, user_prompt, max_tokens=1200)
    with _growth_lock(path):
        st = load_state(path, strict=True)
        apply_settled_payload(st, payload, day_str)
        st["last_observe_day"] = day_str
        save_state(st, snapshot_reason=f"bootstrap:{day_str}", path=path, history_path=history_path)
    return {
        "bootstrapped": True,
        "source_memories": len(digest_lines),
        "settled_counts": {d: len(st["settled"][d]) for d in DIM_ORDER},
        "prompt_block": format_prompt_block(st),
    }


async def observe_day_async(day_str: str, chat_text: str) -> dict[str, Any]:
    import asyncio
    return await asyncio.to_thread(observe_day_sync, day_str, chat_text)


async def maybe_settle_async(day_str: str, *, force: bool = False) -> dict[str, Any]:
    import asyncio
    return await asyncio.to_thread(maybe_settle_sync, day_str, force=force)
