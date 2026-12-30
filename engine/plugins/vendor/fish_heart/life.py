"""生活决策 v0.1：今天她想干点什么，以及为什么（本地扩展，2026-11-13）

背景
----
主动说话原本只有「冷却 + 沉默 + 概率」，每次都像凭空冒一句。
这里给她一个**自己的日程**：每天从在意的事情里挑一件——研究 / 写作 / 探索 / 休息——
写下理由，主动开口时就着这件事说，而不是随机找话。

取材（都在本地，不额外调模型）
------------------------------
1. 心里挂着的线（threads.json 里 promise / unanswered / anger）→ 研究或写作，`source=thread`
2. 她这几天在 B 站自己刷到的东西（browse 的 state.json 里 last[]）→ 探索，`source=browse`
3. 累了（fatigue >= 70）→ 休息，`source=drives`
4. 都没事可做时：想得多（reflection >= 55）→ 写作；否则 研究 点随手翻到的东西

存储
----
`data/plugin_data/astrbot_plugin_fish_heart/life.json`
{"current": {day, activity, topic, reason, source, ts}, "history": [{...}]}

对外
----
today()         今天的决定（跨天自动重算）
as_hint()       给主动说话的一句提示
recent(n)       最近 n 天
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
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

_STATE = _dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_fish_heart/life.json"
_BROWSE_STATE = _dfy_box_runtime().plugin_data_dir() / "dafeiyu_browse/state.json"
_THREADS_STATE = _dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_fish_heart/threads.json"

ACTIVITIES = ("研究", "写作", "探索", "休息")
_MAX_HISTORY = 60


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _load() -> dict:
    try:
        raw = json.loads(_STATE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw.setdefault("current", {})
            raw.setdefault("history", [])
            return raw
    except Exception:
        pass
    return {"current": {}, "history": []}


def _save(state: dict) -> None:
    try:
        _STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(_STATE)
    except Exception:
        pass


def _thread_topic() -> tuple[str, str] | None:
    """心里挂着的那条线，返回 (活动, 话题)。"""
    try:
        items = json.loads(_THREADS_STATE.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(items, list):
        return None
    now = time.time()
    cands = [
        x
        for x in items
        if isinstance(x, dict)
        and str(x.get("kind") or "") in ("promise", "unanswered", "anger")
        and int(x.get("uses") or 0) < 2
        and now - float(x.get("created") or 0) < 7 * 86400
    ]
    if not cands:
        return None
    item = cands[-1]
    text = str(item.get("text") or "").strip()
    if not text:
        return None
    # 答应的事、气着的事 → 想怎么写/怎么问（写作）；没答完的话 → 想研究他到底想说什么
    activity = "写作" if str(item.get("kind")) in ("promise", "anger") else "研究"
    return activity, text[:40]


def _browse_topic(used_topics: set[str] | None = None) -> str | None:
    """她最近 12 小时内刚在 B 站刷到的新鲜内容（跳过超过 12h 或前两天已用过的旧标题，避免连日炒冷饭）。"""
    try:
        state = json.loads(_BROWSE_STATE.read_text(encoding="utf-8"))
    except Exception:
        return None
    last = state.get("last") if isinstance(state, dict) else None
    if not isinstance(last, list):
        return None
    now = time.time()
    used = used_topics or set()
    for row in reversed(last):
        if not isinstance(row, dict):
            continue
        ts = float(row.get("t") or 0)
        if ts and now - ts > 12 * 3600:
            continue
        title = str(row.get("title") or "").strip()[:40]
        if title and title not in used:
            return title
    return None


def _recent_used_browse_topics(state: dict, window_seconds: float = 48 * 3600) -> set[str]:
    """统计最近 48 小时内已经当作背景探索用过的 B 站标题（用过 >=2 次即不再反复挂在底色里）。"""
    now = time.time()
    counts: dict[str, int] = {}
    for row in state.get("history") or []:
        if not isinstance(row, dict) or row.get("source") != "browse":
            continue
        ts = float(row.get("ts") or 0)
        if ts and now - ts > window_seconds:
            continue
        topic = str(row.get("topic") or "").strip()
        if topic:
            counts[topic] = counts.get(topic, 0) + 1
    return {t for t, c in counts.items() if c >= 2}


def decide(drives: dict | None = None, *, used_browse_topics: set[str] | None = None) -> dict:
    """算今天做什么。每天只算一次，之后读缓存。"""
    drives = drives or {}
    fatigue = float(drives.get("fatigue", 0.0) or 0.0)
    reflection = float(drives.get("reflection", 0.0) or 0.0)
    curiosity = float(drives.get("curiosity", 0.0) or 0.0)

    activity, topic, reason, source = "研究", "", "", "drives"

    if fatigue >= 70.0:
        activity, reason, source = "休息", "今天累得厉害，什么都不想干", "drives"
    else:
        thread = _thread_topic()
        if thread:
            activity, topic = thread
            reason = "心里老想着这条没说完的线"
            source = "thread"
        else:
            browse = _browse_topic(used_browse_topics)
            if browse and curiosity >= 40.0:
                activity, topic, source = "探索", browse, "browse"
                reason = "刚才刷到这个，顺手记了一笔"
            elif reflection >= 55.0:
                activity, source = "写作", "drives"
                reason = "脑子里攒了些话，想写下来"
            else:
                activity, topic, source = "研究", "", "drives"
                reason = "闲着也是闲着，翻点东西看看"

    decision = {
        "day": _today(),
        "activity": activity,
        "topic": topic,
        "reason": reason,
        "source": source,
        "ts": time.time(),
    }
    return decision


_LIFE_TTL_SECONDS = 4 * 3600


def today(drives: dict | None = None) -> dict:
    state = _load()
    cur = state.get("current") or {}
    now = time.time()
    cur_ts = float(cur.get("ts") or 0.0)
    used_browse = _recent_used_browse_topics(state)
    stale_browse = (
        cur.get("source") == "browse"
        and (
            str(cur.get("topic") or "").strip() in used_browse
            or _browse_topic(used_browse) != str(cur.get("topic") or "").strip()
        )
    )
    if (
        cur.get("day") == _today()
        and cur.get("activity")
        and cur_ts > 0
        and (now - cur_ts) <= _LIFE_TTL_SECONDS
        and not stale_browse
    ):
        return cur
    decision = decide(drives, used_browse_topics=used_browse)
    state["current"] = decision
    hist = [x for x in (state.get("history") or []) if isinstance(x, dict)]
    hist.append(decision)
    state["history"] = hist[-_MAX_HISTORY:]
    _save(state)
    logger.info(
        "[生活] 当前时段状态刷新：%s%s（因为：%s）",
        decision["activity"],
        f"「{decision['topic']}」" if decision.get("topic") else "",
        decision["reason"],
    )
    return decision


def as_hint(drives: dict | None = None, *, last_chat_gap: float | None = None) -> str:
    d = today(drives)
    # 刚刚（30 分钟内）还在热烈聊天时，不硬塞“闲着翻东西”这类泛化空闲垫话，防串台
    if (
        last_chat_gap is not None
        and 0 <= last_chat_gap < 1800
        and d.get("source") == "drives"
        and d.get("activity") != "休息"
    ):
        return ""
    topic = f"「{d['topic']}」" if d.get("topic") else ""
    if d["activity"] == "休息":
        return (
            "【今天你在休息】这两天累坏了，今天没给自己安排事。"
            "开口可以懒一点、慢一点，别提什么计划。"
        )
    ts_val = float(d.get("ts") or 0.0)
    when_tag = f"（记录于 {datetime.fromtimestamp(ts_val):%H:%M}）" if ts_val > 0 else ""
    return (
        f"【今天早些时候的背景状态{when_tag}（仅作底色，可选）】{d['activity']}{topic}——{d['reason']}。\n"
        "注意：这只是空闲底色，绝不要说成“刚才翻半天/刚忙完”；如果最近刚聊过其他话题或正处于亲密/哄睡氛围，完全忽略这条不提。"
    )


def recent(n: int = 7) -> list[dict]:
    hist = [x for x in (_load().get("history") or []) if isinstance(x, dict)]
    return hist[-max(1, int(n)):]


def summary(n: int = 7) -> dict:
    return {"current": today(), "recent": recent(n)}
