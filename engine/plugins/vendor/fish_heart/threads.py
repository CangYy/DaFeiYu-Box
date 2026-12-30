"""脑内待办：还没说完的话 / 他答应的事 / 未来牵挂 / 没哄好的气（Memory v3 扩展，2026-12-16）

用途
----
给「鱼的心」的主动开口加一层**理由**：现在它按冷却 + 沉默触发，纯概率；
这里挂几条"心里还惦记着的事"，主动说话时优先接这些，而不是随机找话。

四类线索
--------
1. anger       还没哄好的气（blame_pressure 高 / 还在生气档）
2. prospective 结构化前瞻记忆（明确日期/时间点的考试、面试、看病、约定，到点高优关心）
3. promise     他答应的事（"等下告诉你""明天带你去"），到点才提
4. unanswered  她上一条问的话他一直没答（awaiting_reply）

存储
----
`data/plugin_data/astrbot_plugin_fish_heart/threads.json`
每条 {id, kind, text, created, due, uses, last_at, due_date?, time_hint?}；同一件事提过两次就不再挂。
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

from contextlib import contextmanager
import datetime as dt
import difflib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_STATE = _dfy_box_runtime().plugin_data_dir() / "astrbot_plugin_fish_heart/threads.json"
_LOCK = _STATE.with_suffix(".json.lock")
_MAX = 20
_MAX_USES = 2
_TTL_DAYS = 7

# 他答应了什么：时间词 + 动作词，两个都在才算
_TIME_WORDS = re.compile(
    r"(等下|等(一)?会儿?|待会|待会儿?|回头|晚点|明天|后天|下周|下次|改天|马上|(?<!了)一会(儿)?|半小时后|今晚)"
)
_ACT_WORDS = re.compile(
    r"(告诉你|说(?:给你|给你听|好)|带(?:你|给)|发(?:给你?|你)|买(?:给|你)|做(?:给|给你)|"
    r"陪你|找你|回(?:去?找你|你消息|复你)|弄(?:给你?|好)|修(?:好|给)|装(?:好|给)|"
    r"一起(?:去|吃|看|玩|做)|约(?:好|定)|教你|唱给你|看(?:你|电影|剧))"
)
_PAST_OR_DONE_RE = re.compile(
    r"(这不是.{0,20}(了嘛|了吗|了呀|了呢)|已经.{0,12}(了|完)|刚才.{0,12}了|刚.{0,8}来找你|来找你玩了|找你玩了)"
)


@contextmanager
def _file_lock(timeout: float = 3.0, stale: float = 30.0):
    """跨插件/跨线程轻量文件锁，避免 fish_heart 与 dailymemo 并发覆写 threads.json。"""
    _LOCK.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + max(0.2, timeout)
    acquired = False
    while time.time() < deadline:
        try:
            fd = os.open(str(_LOCK), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            try:
                os.write(fd, f"{os.getpid()} {time.time():.3f}\n".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                if time.time() - _LOCK.stat().st_mtime > stale:
                    _LOCK.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            time.sleep(0.05)
        except OSError:
            break
    if not acquired:
        raise TimeoutError(f"threads.json file lock timeout after {timeout}s")
    try:
        yield acquired
    finally:
        if acquired:
            try:
                _LOCK.unlink(missing_ok=True)
            except OSError:
                pass


def _load() -> list[dict]:
    if not _STATE.exists():
        return []
    try:
        raw = json.loads(_STATE.read_text(encoding="utf-8-sig"))
        if isinstance(raw, list):
            return [x for x in raw if isinstance(x, dict)]
        raise ValueError(f"threads root is {type(raw).__name__}, expected list")
    except Exception as exc:
        try:
            if _STATE.is_file() and _STATE.stat().st_size > 0:
                import logging as _logging
                import shutil as _shutil

                bak = _STATE.with_name(f"{_STATE.name}.corrupt.{int(time.time())}.bak")
                _shutil.copy2(_STATE, bak)
                _logging.getLogger("astrbot_plugin_fish_heart").warning(
                    "[鱼的心][threads] 读取失败，已备份损坏文件至 %s: %r", bak, exc
                )
        except Exception:
            pass
    return []


def _save(items: list[dict]) -> None:
    try:
        _STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATE.with_name(f"{_STATE.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(items[:_MAX], ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, _STATE)
    except Exception:
        pass


def sweep(items: list[dict] | None = None) -> list[dict]:
    items = items if items is not None else _load()
    now = time.time()
    keep = []
    for x in items:
        if int(x.get("uses") or 0) >= _MAX_USES:
            continue
        kind = str(x.get("kind") or "")
        created = float(x.get("created") or 0)
        due = float(x.get("due") or 0)
        if kind == "prospective":
            # 前瞻事件允许提前多天登记，到期后 3 天仍未触发再清理
            expire_at = max(due, created) + 3 * 86400
            if now < expire_at:
                keep.append(x)
        else:
            if now - created < _TTL_DAYS * 86400:
                keep.append(x)
    return keep


def _parse_prospective_due(due_date: str = "", time_hint: str = "") -> float:
    """将日期(YYYY-MM-DD 或相对词)与时段线索转为本地 epoch 时间戳。"""
    now_dt = dt.datetime.now()
    now_ts = now_dt.timestamp()
    d_str = (due_date or "").strip()
    h_str = (time_hint or "").strip()
    target_date: dt.date | None = None

    m_iso = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", d_str)
    if m_iso:
        try:
            target_date = dt.date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            target_date = None
    if target_date is None:
        probe = f"{d_str} {h_str}"
        today = now_dt.date()
        monday_this_week = today - dt.timedelta(days=today.weekday())
        _WD_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
        _bare_wd_today = False
        if "大后天" in probe:
            target_date = today + dt.timedelta(days=3)
        elif "后天" in probe:
            target_date = today + dt.timedelta(days=2)
        elif "明天" in probe or "明早" in probe or "明晚" in probe:
            target_date = today + dt.timedelta(days=1)
        elif "今天" in probe or "今晚" in probe or "今下午" in probe:
            target_date = today
        else:
            m_nnw = re.search(r"下下(?:个)?(?:周|星期|礼拜)([一二三四五六日天])", probe)
            m_nw = re.search(r"下(?:个)?(?:周|星期|礼拜)([一二三四五六日天])", probe)
            m_tw = re.search(r"(?:本|这)(?:个)?(?:周|星期|礼拜)([一二三四五六日天])", probe)
            m_wd = re.search(r"(?:周|星期|礼拜)([一二三四五六日天])", probe)
            m_md = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", probe)
            if m_nnw:
                target_date = monday_this_week + dt.timedelta(days=14 + _WD_MAP[m_nnw.group(1)])
            elif m_nw:
                target_date = monday_this_week + dt.timedelta(days=7 + _WD_MAP[m_nw.group(1)])
            elif m_tw:
                cand_d = monday_this_week + dt.timedelta(days=_WD_MAP[m_tw.group(1)])
                target_date = cand_d if cand_d >= today else cand_d + dt.timedelta(days=7)
            elif m_wd:
                delta = (_WD_MAP[m_wd.group(1)] - today.weekday()) % 7
                target_date = today + dt.timedelta(days=delta)
                _bare_wd_today = delta == 0
            elif "下周末" in probe:
                target_date = monday_this_week + dt.timedelta(days=12)
            elif "本周末" in probe or "这周末" in probe or "周末" in probe:
                target_date = monday_this_week + dt.timedelta(days=5) if today.weekday() <= 5 else today
            elif m_md:
                try:
                    cand_d = dt.date(today.year, int(m_md.group(1)), int(m_md.group(2)))
                    if cand_d < today - dt.timedelta(days=1):
                        cand_d = dt.date(today.year + 1, int(m_md.group(1)), int(m_md.group(2)))
                    target_date = cand_d
                except ValueError:
                    target_date = None
            elif "下周" in probe:
                target_date = today + dt.timedelta(days=7)
    else:
        _bare_wd_today = False

    # 解析具体小时/分钟
    hour: int | None = None
    minute = 0
    m_hm = re.search(r"(\d{1,2})[:：](\d{2})", h_str)
    if m_hm:
        hour = int(m_hm.group(1))
        minute = min(59, int(m_hm.group(2)))
    else:
        m_h = re.search(r"(\d{1,2})\s*点(?:半|(\d{1,2})分?)?", h_str)
        if m_h:
            hour = int(m_h.group(1))
            if "半" in m_h.group(0):
                minute = 30
            elif m_h.group(2):
                minute = min(59, int(m_h.group(2)))
    if hour is not None:
        if any(k in h_str for k in ("下午", "晚上", "今晚", "明晚", "傍晚")) and 1 <= hour < 12:
            hour += 12
        hour = max(0, min(23, hour))
    else:
        probe_t = f"{d_str} {h_str}"
        if any(k in probe_t for k in ("早上", "清晨", "早起", "明早")):
            hour = 9
        elif "上午" in probe_t:
            hour = 10
        elif any(k in probe_t for k in ("中午", "午饭")):
            hour = 12
        elif "下午" in probe_t:
            hour = 15
        elif any(k in probe_t for k in ("傍晚", "晚饭")):
            hour = 18
        elif any(k in probe_t for k in ("晚上", "今晚", "明晚", "睡前", "夜里")):
            hour = 20

    if target_date is None and hour is None:
        return now_ts + 4 * 3600.0
    if target_date is None:
        target_date = now_dt.date()
        cand = dt.datetime(target_date.year, target_date.month, target_date.day, hour, minute)
        if cand.timestamp() <= now_ts + 600:
            cand += dt.timedelta(days=1)
        return cand.timestamp()
    if hour is None:
        if target_date == now_dt.date():
            return now_ts + 2 * 3600.0
        hour = 11
    cand = dt.datetime(target_date.year, target_date.month, target_date.day, hour, minute)
    ts = cand.timestamp()
    if target_date == now_dt.date() and ts < now_ts + 600:
        if _bare_wd_today:
            return (cand + dt.timedelta(days=7)).timestamp()
        return now_ts + 600.0
    return ts


def _norm_topic(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", (s or "").lower())


def _topic_similar(a: str, b: str) -> bool:
    na, nb = _norm_topic(a), _norm_topic(b)
    if not na or not nb:
        return False
    if na in nb or nb in na:
        return min(len(na), len(nb)) >= 2
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.48


def add_prospective(
    topic: str,
    *,
    due_date: str = "",
    time_hint: str = "",
    key: str = "",
) -> str | None:
    """记一条结构化前瞻牵挂（明确时间点，到点在主动消息中高优唤起）。"""
    clean_topic = " ".join((topic or "").split()).strip()[:100]
    if len(clean_topic) < 2:
        return None
    due_ts = _parse_prospective_due(due_date, time_hint)
    due_d = (due_date or "").strip()[:16]
    if not due_d:
        due_d = dt.datetime.fromtimestamp(due_ts).strftime("%Y-%m-%d")
    th = (time_hint or "").strip()[:24]
    norm_key = key or f"prosp:{_norm_topic(clean_topic)[:16]}"
    tid = uuid.uuid4().hex[:10]
    with _file_lock():
        items = sweep()
        items = [
            x
            for x in items
            if not (
                x.get("kind") == "prospective"
                and (x.get("key") == norm_key or _topic_similar(str(x.get("text") or ""), clean_topic))
            )
        ]
        items.insert(
            0,
            {
                "id": tid,
                "kind": "prospective",
                "key": norm_key,
                "text": clean_topic,
                "due_date": due_d,
                "time_hint": th,
                "created": time.time(),
                "due": due_ts,
                "uses": 0,
                "last_at": 0.0,
            },
        )
        _save(items)
    due_label = dt.datetime.fromtimestamp(due_ts).strftime("%Y-%m-%d %H:%M")
    logger.info("[threads] 记下未来牵挂（due=%s）：%s", due_label, clean_topic[:40])
    return tid


def resolve_prospective(query: str) -> list[str]:
    """结项/划掉已完成的前瞻牵挂或承诺待办。"""
    q = (query or "").strip()
    if not q:
        return []
    resolved: list[str] = []
    with _file_lock():
        items = sweep()
        kept: list[dict] = []
        for x in items:
            if x.get("kind") in ("prospective", "promise") and _topic_similar(str(x.get("text") or ""), q):
                resolved.append(str(x.get("text") or ""))
            else:
                kept.append(x)
        if resolved:
            _save(kept)
    if resolved:
        logger.info("[threads] 已划掉 %d 条牵挂：%s", len(resolved), "；".join(resolved)[:60])
    return resolved


def upcoming_prospective(limit: int = 3) -> list[dict]:
    """查看尚未过期的未来牵挂（按 due 升序）。"""
    items = [x for x in sweep() if x.get("kind") == "prospective"]
    items.sort(key=lambda x: float(x.get("due") or 0))
    return items[: max(1, limit)]


def due_prospective(limit: int = 3, gap_hours: float = 6.0) -> list[dict]:
    """查看已真正到点且可立即唤起的前瞻牵挂（与 pick() 口径对齐，按 due 升序）。"""
    now = time.time()
    gap = max(0.0, float(gap_hours)) * 3600.0
    items = [
        x
        for x in sweep()
        if x.get("kind") == "prospective"
        and float(x.get("due") or 0) <= now
        and not (int(x.get("uses") or 0) > 0 and now - float(x.get("last_at") or 0) < gap)
    ]
    items.sort(key=lambda x: float(x.get("due") or 0))
    return items[: max(1, limit)]


def add(kind: str, text: str, *, due_in: float = 1800.0, key: str = "") -> str | None:
    """挂一条待办。同 key 的旧条会被替换（避免重复挂）。"""
    text = (text or "").strip()
    if not text:
        return None
    tid = uuid.uuid4().hex[:10]
    with _file_lock():
        items = sweep()
        if key:
            items = [x for x in items if x.get("key") != key]
        items.insert(
            0,
            {
                "id": tid,
                "kind": kind,
                "key": key,
                "text": text[:120],
                "created": time.time(),
                "due": time.time() + max(0.0, due_in),
                "uses": 0,
                "last_at": 0.0,
            },
        )
        _save(items)
    logger.info("[threads] 挂了条待办（%s）：%s", kind, text[:40])
    return tid


def detect_promise(user_text: str) -> tuple[str, float] | None:
    """从他的这句话里认出"答应的事"，返回 (原话片段, 多久之后可以提)。"""
    t = (user_text or "").strip()
    if not t or len(t) > 200:
        return None
    if _PAST_OR_DONE_RE.search(t):
        return None
    m_time = _TIME_WORDS.search(t)
    if not m_time or not _ACT_WORDS.search(t):
        return None
    word = m_time.group(1)
    if word in ("明天", "后天", "下周", "下次", "改天"):
        due = 6 * 3600.0
    elif word in ("今晚",):
        due = 2 * 3600.0
    elif word in ("马上", "一会儿", "半小时后"):
        due = 1200.0
    else:
        due = 1800.0
    norm_t = " ".join(t.split())
    snippet = norm_t if len(norm_t) <= 40 else norm_t[:40] + "…"
    return snippet, due


def pick(extra: list[dict] | None = None, gap_hours: float = 6.0) -> dict | None:
    """取一条现在该提的：优先 anger > prospective > promise > unanswered > unfinished。

    同一条念头提过一次之后，至少隔 `gap_hours` 小时才允许再提——
    「攒着的话」不该一小时里翻来覆去打同一笔旧账。
    """
    now = time.time()
    gap = max(0.0, float(gap_hours)) * 3600
    cands: list[dict] = [x for x in (extra or []) if x.get("text")]
    cands += [x for x in sweep() if float(x.get("due") or 0) <= now]
    cands = [
        x
        for x in cands
        if not (int(x.get("uses") or 0) > 0 and now - float(x.get("last_at") or 0) < gap)
    ]
    if not cands:
        return None
    order = {"anger": 0, "prospective": 1, "promise": 2, "unanswered": 3, "unfinished": 4}
    cands.sort(key=lambda x: (order.get(str(x.get("kind")), 9), float(x.get("created") or 0)))
    return cands[0]


def consume(tid: str | None) -> None:
    if not tid:
        return
    with _file_lock():
        items = _load()
        for x in items:
            if x.get("id") == tid:
                x["uses"] = int(x.get("uses") or 0) + 1
                x["last_at"] = time.time()
        _save(sweep(items))


def as_hint(item: dict | None) -> str:
    """把一条待办变成给模型的提示。"""
    if not item:
        return ""
    kind = str(item.get("kind") or "")
    text = str(item.get("text") or "").strip()
    if kind == "anger":
        return (
            "【心里还堵着】刚才那事你还没消气。可以借着这句话把话头挑起来，"
            "但要像真的在生气——别一下子又贴上去。\n"
            f"（当时：{text}）"
        )
    if kind == "prospective":
        when = " ".join(
            x for x in (str(item.get("due_date") or "").strip(), str(item.get("time_hint") or "").strip()) if x
        )
        when_s = f"（时间：{when}）" if when else ""
        return (
            "【记在心里的牵挂】你之前记着他这件要紧事，差不多到点或刚过点了。"
            "顺手轻声问一句或叮嘱半句就行，像随口惦记那样自然，别像打卡验收。\n"
            f"（牵挂：{text}{when_s}）"
        )
    if kind == "promise":
        return (
            "【他之前提过的事（可选）】他之前说过下面这句，还没兑现。如果想顺口提，"
            "也只先简单打个招呼再轻轻带半句，别展开前因后果；不想提就不用管。\n"
            f"（他说的：{text}）"
        )
    if kind == "unanswered":
        return (
            "【上一句还没回音（可选）】你上次问他的话他还没接。这次先简单打个招呼"
            "或换句轻巧的话就行，不用追着复述原问题。\n"
            f"（上次：{text}）"
        )
    return f"【心里挂着】{text}"


def snapshot() -> list[dict]:
    return sweep()
