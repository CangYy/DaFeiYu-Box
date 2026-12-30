# -*- coding: utf-8 -*-
"""记忆健康：写入空窗哨兵 + 配置结构体检。

两个都是「事后才发现」的坑：

1. 白名单（access_control.allowed_ids）被粘成一整个字符串，于是解析出来
   只有一条超长 id，召回 / 反思 / 写入全部静默跳过 —— 断档三天才从日志里
   捞出来。这里在加载配置时做一次结构校验，粘住了就直接拆开并喊一声。

2. 某天开始一条新记忆也没入库（模型挂了、白名单坏了、每日记忆没跑），
   没有任何人会知道。这里每 N 分钟看一眼 documents 表的最新 created_at，
   超过 gap_hours 没有新写入、且单个会话或配置的共享会话组确实积累够了
   消息，才提醒主人。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

# 一张卡片 / 一条私聊的 id 长这样：平台名:MessageType:数字
# 被粘起来的时候就是「...000000001大肥鱼:GroupMessage:687926353」这种。
ID_SPAN = re.compile(
    r"[^\s:\d]{1,40}:(?:Friend|Group|Temp|Guild)Message:\d+"
)
MESSAGE_TYPE_HINTS = ("FriendMessage:", "GroupMessage:", "TempMessage:", "GuildMessage:")

MAX_SANE_ID_LEN = 80


def _split_glued(text: str) -> list[str]:
    """把「多条 id 粘成一条」的字符串按 id 边界拆开；拆不干净就返回空。"""
    found = [m.group(0) for m in ID_SPAN.finditer(text)]
    if len(found) < 2:
        return []
    rest = ID_SPAN.sub("", text).strip(" ,;\n")
    if len(rest) > 4:  # 有认不出的碎片，宁可不动，别把 id 改坏
        return []
    return list(dict.fromkeys(found))


def _split_any_list(value: Any) -> list[str]:
    """兼容 list / 逗号 / 分号 / 换行，并且把「粘在一起的」再拆一次。"""
    if isinstance(value, list):
        items = [str(item or "") for item in value]
    else:
        items = re.split(r"[,;\n]", str(value or ""))
    out: list[str] = []
    for item in items:
        item = item.strip()
        if not item:
            continue
        if looks_glued(item):
            pieces = _split_glued(item) or [item]
            for piece in pieces:
                if piece and piece not in out:
                    out.append(piece)
        elif item not in out:
            out.append(item)
    return out


def looks_glued(entry: str) -> bool:
    """这一条 id 是不是其实就是好几条粘在一起。"""
    text = str(entry or "").strip()
    hits = sum(text.count(hint) for hint in MESSAGE_TYPE_HINTS)
    if hits >= 2:
        return True
    return len(text) > MAX_SANE_ID_LEN and text.count(":") >= 4


def _fmt_ids(items: list[str]) -> str:
    return "\n".join(items)


def _split_glued_aliases(raw: str, known_platforms: list[str]) -> tuple[bool, list[str]]:
    """检测并拆分粘在一起的 identity_aliases（如 '大肥鱼:1=主人大肥鱼:2=主人'）。"""
    glued = False
    out: list[str] = []
    platforms = list(dict.fromkeys(p for p in known_platforms if p))
    for line in str(raw or "").splitlines():
        item = line.strip()
        if not item:
            continue
        if item.count("=") < 2:
            out.append(item)
            continue
        glued = True
        head = item.partition("=")[0].partition(":")[0].strip()
        candidates = list(dict.fromkeys(([head] if head else []) + platforms))
        pieces: list[str] = []
        if candidates:
            pat = "|".join(re.escape(p) for p in sorted(candidates, key=len, reverse=True))
            split_re = re.compile(rf"(?=(?:{pat}):[^=\s:]+?=)")
            parts = [p.strip() for p in split_re.split(item) if p.strip()]
            if len(parts) >= 2 and all(p.count("=") == 1 for p in parts):
                pieces = parts
        if pieces:
            out.extend(pieces)
        else:
            out.append(item)
    deduped = list(dict.fromkeys(out))
    return glued, deduped


def validate_config(get: Callable[[str, Any], Any]) -> tuple[list[str], dict[str, Any]]:
    """启动时体检，返回 (问题列表, 建议写回的修正项)。

    只碰「一错就全哑」的项，不碰调参。修正项交给 ConfigManager.apply_updates。
    """
    problems: list[str] = []
    repairs: dict[str, Any] = {}

    whitelist_on = bool(get("access_control.whitelist_enabled", False))
    raw_allowed = get("access_control.allowed_ids", "")
    allowed = _split_any_list(raw_allowed)
    repaired_allowed = _fmt_ids(allowed) if allowed else ""
    # 只有在「真的粘在一起」时才改配置：换行 / 逗号分隔本来就是合法写法，
    # 老版本就是这么存的，别每次启动都报一次「已修正」。
    glued_allowed = any(
        looks_glued(item) for item in re.split(r"[,;\n]", str(raw_allowed or ""))
    )
    if glued_allowed and repaired_allowed:
        problems.append(f"allowed_ids 看着像 {len(allowed)} 条 id 粘在一起 → 已拆开")
        repairs["access_control.allowed_ids"] = repaired_allowed
        if whitelist_on and not allowed:
            problems.append("拆分后仍然拿不到任何 id，请手动补回白名单")

    if whitelist_on and not allowed:
        problems.append(
            "access_control.whitelist_enabled 开着但 allowed_ids 为空 → "
            "召回/写入/反思会全部被拒"
        )

    raw_isolated = get("filtering_settings.isolated_sessions", "")
    isolated = _split_any_list(raw_isolated)
    glued_isolated = any(
        looks_glued(item) for item in re.split(r"[,;\n]", str(raw_isolated or ""))
    )
    if glued_isolated and isolated:
        problems.append(
            "filtering_settings.isolated_sessions 也有粘在一起的 id，已拆开"
        )
        repairs["filtering_settings.isolated_sessions"] = _fmt_ids(isolated)

    raw_aliases = str(get("access_control.identity_aliases", "") or "")
    known_platforms = [
        item.partition(":")[0].strip()
        for item in allowed + isolated
        if ":" in item
    ]
    glued_aliases, repaired_aliases = _split_glued_aliases(raw_aliases, known_platforms)
    if glued_aliases:
        repaired_text = _fmt_ids(repaired_aliases)
        if repaired_text and repaired_text != raw_aliases.strip() and all(
            line.count("=") == 1 for line in repaired_aliases
        ):
            problems.append(
                f"access_control.identity_aliases 看着像 {len(repaired_aliases)} 条映射粘在一起 → 已拆开"
            )
            repairs["access_control.identity_aliases"] = repaired_text
        else:
            problems.append(
                "access_control.identity_aliases 存在单行多个 '='，请手动按换行拆开"
            )

    return problems, repairs


def _parse_created(text: str) -> datetime | None:
    """documents.created_at 存的是**本机时间**（不带时区），所以按本地时间解析。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = raw.replace("T", " ").replace("Z", "")
    raw = re.sub(r"\.\d+", "", raw)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[: len(fmt) + 4], fmt)
        except ValueError:
            continue
    return None


class WriteGapSentinel:
    """盯着 documents 表：太久没有新记忆入库就喊人。"""

    def __init__(
        self,
        db_path: str,
        state_path: str,
        get: Callable[[str, Any], Any],
        notify: Callable[[str], Awaitable[bool]],
        logger: Any,
    ) -> None:
        self.db_path = db_path
        self.state_path = state_path
        self._get = get
        self._notify = notify
        self._log = logger
        self._task: asyncio.Task | None = None

    # ---- 配置 ----
    def _cfg(self, key: str, default: Any) -> Any:
        try:
            return self._get(f"health_gap.{key}", default)
        except Exception:
            return default

    @property
    def enabled(self) -> bool:
        return bool(self._cfg("enabled", True))

    @property
    def interval_minutes(self) -> float:
        return max(5.0, float(self._cfg("interval_minutes", 30)))

    @property
    def gap_hours(self) -> float:
        return max(1.0, float(self._cfg("gap_hours", 24)))

    @property
    def repeat_hours(self) -> float:
        return max(1.0, float(self._cfg("repeat_hours", 6)))

    @property
    def summary_trigger_rounds(self) -> int:
        try:
            return max(1, int(self._get("reflection_engine.summary_trigger_rounds", 30)))
        except Exception:
            return 30

    # ---- 状态 ----
    def _load_state(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8-sig") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_state(self, state: dict) -> None:
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_path)
        except Exception as exc:
            self._log.warning("[记忆体检] 状态写不进去: %s", exc)

    def _latest_write(self) -> tuple[datetime | None, int]:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT MAX(created_at) AS latest, COUNT(*) AS n FROM documents "
                "WHERE COALESCE(json_extract(metadata, '$.status'), 'active') = 'active' "
                "AND COALESCE(json_extract(metadata, '$.session_id'), '') NOT LIKE '%:GroupMessage:%'"
            ).fetchone()
        finally:
            conn.close()
        latest = _parse_created(row[0]) if row and row[0] else None
        total = int(row[1]) if row and row[1] is not None else 0
        return latest, total

    def _max_new_user_messages(self, since_ts: float) -> int | None:
        """统计私聊新增用户消息；配置了共享触发组时按组合并计数。

        未配置组合的会话仍各自计数；同一组会话先求和，再与其它单会话取
        最大值，避免既漏报共同触发的真实写入，又跨无关会话语义相加。
        """
        path = os.path.join(os.path.dirname(self.db_path), "conversations.db")
        if not os.path.exists(path):
            return None
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                """
                SELECT session_id, COUNT(*) AS n
                FROM messages
                WHERE timestamp > ?
                  AND role = 'user'
                  AND session_id NOT LIKE '%:GroupMessage:%'
                GROUP BY session_id
                """,
                (since_ts,),
            ).fetchall()
        except Exception:
            return None
        finally:
            conn.close()
        counts = {str(row[0]): int(row[1]) for row in rows}
        raw_groups = self._get(
            "reflection_engine.combined_session_groups", []
        )
        candidates: list[int] = []
        grouped_sessions: set[str] = set()
        if isinstance(raw_groups, list):
            for raw_group in raw_groups:
                if isinstance(raw_group, str):
                    pieces = re.split(r"[|,;\n]", raw_group)
                elif isinstance(raw_group, list):
                    pieces = raw_group
                else:
                    continue
                group = {
                    str(item).strip()
                    for item in pieces
                    if str(item).strip()
                }
                if len(group) <= 1:
                    continue
                grouped_sessions.update(group)
                candidates.append(sum(counts.get(session_id, 0) for session_id in group))
        candidates.extend(
            count
            for session_id, count in counts.items()
            if session_id not in grouped_sessions
        )
        return max(candidates, default=0)

    async def _check_once(self) -> None:
        latest, total = await asyncio.to_thread(self._latest_write)
        now = datetime.now()  # 和 created_at 同为本机时间
        state = self._load_state()
        if latest is None:
            self._log.warning("[记忆体检] documents 表读不到任何写入时间（共 %d 条）", total)
            return
        gap = (now - latest).total_seconds() / 3600.0
        state["last_seen"] = latest.strftime("%Y-%m-%d %H:%M:%S")
        state["total"] = total
        last_alert = float(state.get("last_alert_ts") or 0)
        alerted_before = bool(state.get("alert_open"))
        new_messages = await asyncio.to_thread(
            self._max_new_user_messages, latest.timestamp()
        )
        # 健康计数已按共享会话组求和，门槛与真实反思触发轮数保持一致。
        required_messages = self.summary_trigger_rounds
        if new_messages is not None and new_messages < required_messages:
            # 聊天还不够触发一轮反思，这段时间本来就不会写记忆。
            if alerted_before:
                self._log.info(
                    "[记忆体检] 单个私聊会话新增用户消息 %d 条，"
                    "少于提醒门槛 %d，不提醒",
                    new_messages,
                    required_messages,
                )
                state["alert_open"] = False
                state["last_alert_gap"] = 0
            self._save_state(state)
            return

        if gap >= self.gap_hours:
            if (
                not alerted_before
                or (now.timestamp() - last_alert) >= self.repeat_hours * 3600
            ):
                local = latest.strftime("%m-%d %H:%M")
                text = (
                    f"⚠️ 记忆写入断了：已经 {gap:.1f} 小时没有新记忆入库"
                    f"（最后一条 {local}，库里有 {total} 条）。\n"
                    "常见原因：白名单配错、召回/写入被跳过、每日记忆没跑、"
                    "模型调不通。日志在 <BOX_ROOT>\\logs\\astrbot.out.log。"
                )
                self._log.error(
                    "[记忆体检] 写入空窗 %.1f 小时（最后一条 %s，共 %d 条）",
                    gap,
                    state["last_seen"],
                    total,
                )
                ok = False
                try:
                    ok = await self._notify(text)
                except Exception as exc:
                    self._log.warning("[记忆体检] 通知发送异常: %s", exc)
                if ok:
                    state["alert_open"] = True
                    state["last_alert_ts"] = now.timestamp()
                    state["last_alert_gap"] = round(gap, 2)
                else:
                    self._log.warning("[记忆体检] 提醒没能发出去，下个周期重试")
        else:
            if alerted_before:
                self._log.info(
                    "[记忆体检] 写入恢复（空窗曾 %.1f 小时，最后一条 %s）",
                    float(state.get("last_alert_gap") or 0),
                    state["last_seen"],
                )
                state["alert_open"] = False
                state["last_alert_gap"] = 0
        self._save_state(state)

    async def run(self) -> None:
        if not self.enabled:
            self._log.info("[记忆体检] 写入空窗哨兵未启用")
            return
        await asyncio.sleep(120)  # 别和插件初始化抢数据库
        self._log.info(
            "[记忆体检] 写入空窗哨兵已启动：每 %.0f 分钟看一眼，"
            "超过 %.0f 小时没写入就提醒",
            self.interval_minutes,
            self.gap_hours,
        )
        while True:
            try:
                await self._check_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning("[记忆体检] 检查失败: %s", exc)
            await asyncio.sleep(self.interval_minutes * 60)
