"""聊天原文永久归档。

每条进入 LLM 的用户消息、每条发出去的机器人回复，原文整段写入 SQLite。
不裁剪、不轮转、不自动删除；数据库默认 <BOX_ROOT>\\archive\\chat_archive.db。

注意：这是“原文账本”，不是记忆库。livingmemory 的摘要/原子仍按它自己的策略维护，
这里只保证聊天原文不丢。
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

import asyncio
import json
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

DEFAULT_DB = _dfy_box_runtime().db_dir() / "chat_archive.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    ts_epoch REAL NOT NULL,
    umo TEXT NOT NULL,
    platform TEXT,
    self_id TEXT,
    sender_id TEXT,
    sender_name TEXT,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    message_id TEXT,
    meta TEXT
);
CREATE INDEX IF NOT EXISTS idx_chat_ts ON chat_messages(ts_epoch);
CREATE INDEX IF NOT EXISTS idx_chat_umo_ts ON chat_messages(umo, ts_epoch);
CREATE VIRTUAL TABLE IF NOT EXISTS chat_messages_fts USING fts5(
    msg_id UNINDEXED,
    content
);
"""

_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_.-]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")


def _fts_tokenize(text: str) -> str:
    """将中英文原话切分为 ASCII 词 + 中文单字与相邻二元组，支持 FTS5 多词精准翻旧账。"""
    s = str(text or "").strip()
    if not s:
        return ""
    toks: list[str] = []
    for w in _ASCII_WORD_RE.findall(s):
        toks.append(w.lower())
    for run in _CJK_RUN_RE.findall(s):
        n = len(run)
        if n == 1:
            toks.append(run)
        else:
            for i in range(n):
                toks.append(run[i])
                if i + 1 < n:
                    toks.append(run[i : i + 2])
    return " ".join(toks)


def _build_fts_match(terms: list[str]) -> str:
    """将用户输入的多关键词安全构造为 FTS5 AND 查询串（转义所有标点防语法错误）。"""
    parts: list[str] = []
    for term in terms:
        t = str(term or "").strip()
        if not t:
            continue
        sub_toks: list[str] = []
        for w in _ASCII_WORD_RE.findall(t):
            sub_toks.append(w.lower())
        for run in _CJK_RUN_RE.findall(t):
            if len(run) == 1:
                sub_toks.append(run)
            else:
                for i in range(len(run) - 1):
                    sub_toks.append(run[i : i + 2])
        if not sub_toks:
            continue
        for tok in dict.fromkeys(sub_toks):
            safe = tok.replace('"', "")
            if safe:
                parts.append(f'"{safe}"')
    return " AND ".join(parts)


_WRITE_LOCK = threading.Lock()
_WRITE_CONNS: dict[str, sqlite3.Connection] = {}


def _sync_fts_missing(conn: sqlite3.Connection) -> None:
    """无损补齐历史原文到 chat_messages_fts（仅在存在缺失行时执行一次）。"""
    try:
        total = int(conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0])
        indexed = int(conn.execute("SELECT COUNT(*) FROM chat_messages_fts").fetchone()[0])
        if indexed >= total:
            return
        rows = conn.execute(
            "SELECT m.id, m.text FROM chat_messages m "
            "WHERE NOT EXISTS (SELECT 1 FROM chat_messages_fts f WHERE f.msg_id = m.id) "
            "ORDER BY m.id"
        ).fetchall()
        if rows:
            conn.executemany(
                "INSERT INTO chat_messages_fts(msg_id, content) VALUES (?, ?)",
                [(int(r[0]), _fts_tokenize(str(r[1] or ""))) for r in rows],
            )
            conn.commit()
    except sqlite3.Error as exc:
        logger.warning("[聊天归档] FTS5 历史补齐跳过：%r", exc)


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    _sync_fts_missing(conn)
    return conn


def _get_write_conn(path: Path) -> sqlite3.Connection:
    key = str(path.resolve())
    conn = _WRITE_CONNS.get(key)
    if conn is None:
        conn = _connect(path)
        _WRITE_CONNS[key] = conn
    return conn


def _write(path: Path, record: dict) -> None:
    params = (
        record["ts"],
        record["ts_epoch"],
        record["umo"],
        record.get("platform", ""),
        record.get("self_id", ""),
        record.get("sender_id", ""),
        record.get("sender_name", ""),
        record["role"],
        record["text"],
        record.get("message_id", ""),
        json.dumps(record.get("meta") or {}, ensure_ascii=False),
    )
    sql = """
        INSERT INTO chat_messages
            (ts, ts_epoch, umo, platform, self_id, sender_id, sender_name,
             role, text, message_id, meta)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    with _WRITE_LOCK:
        for attempt in range(2):
            conn = _get_write_conn(path)
            try:
                cur = conn.execute(sql, params)
                row_id = int(cur.lastrowid or 0)
                if row_id > 0:
                    conn.execute(
                        "INSERT INTO chat_messages_fts(msg_id, content) VALUES (?, ?)",
                        (row_id, _fts_tokenize(record["text"])),
                    )
                conn.commit()
                return
            except sqlite3.Error:
                key = str(path.resolve())
                _WRITE_CONNS.pop(key, None)
                try:
                    conn.close()
                except Exception:
                    pass
                if attempt == 1:
                    raise


def _init_db(path: Path) -> None:
    with _WRITE_LOCK:
        _get_write_conn(path)


def _day_bounds(since: str, until: str) -> tuple[float, float]:
    start = 0.0
    end = time.time()
    try:
        if since:
            start = datetime.strptime(since[:10], "%Y-%m-%d").timestamp()
    except ValueError:
        start = 0.0
    try:
        if until:
            end = datetime.strptime(until[:10], "%Y-%m-%d").timestamp() + 86400.0
    except ValueError:
        end = time.time()
    return start, end


def query_archive(
    path: Path,
    query: str,
    allowed_umos: list[str],
    since: str = "",
    until: str = "",
    limit: int = 5,
) -> list[dict]:
    """只读查询原文账本；调用方必须先把 allowed_umos 限定好。"""
    if not allowed_umos or not path.exists():
        return []
    terms = [part for part in str(query or "").split() if part]
    if not terms:
        return []
    try:
        limit = max(1, min(10, int(limit)))
    except (TypeError, ValueError):
        limit = 5
    start, end = _day_bounds(since, until)
    placeholders = ",".join("?" for _ in allowed_umos)
    rows: list[dict] = []
    try:
        conn = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10
        )
        conn.row_factory = sqlite3.Row
        try:
            fts_q = _build_fts_match(terms)
            if fts_q:
                try:
                    fts_sql = (
                        "SELECT m.ts, m.role, m.sender_name, m.text "
                        "FROM chat_messages_fts f "
                        "JOIN chat_messages m ON m.id = f.msg_id "
                        f"WHERE f.content MATCH ? AND m.umo IN ({placeholders}) "
                        "AND m.ts_epoch >= ? AND m.ts_epoch <= ? "
                        "ORDER BY bm25(chat_messages_fts) ASC, m.ts_epoch DESC LIMIT ?"
                    )
                    fts_params = [fts_q, *allowed_umos, start, end, limit]
                    rows = [dict(row) for row in conn.execute(fts_sql, fts_params).fetchall()]
                except sqlite3.Error:
                    rows = []
            if not rows:
                where = [f"umo IN ({placeholders})", "ts_epoch >= ?", "ts_epoch <= ?"]
                params: list = [*allowed_umos, start, end]
                for term in terms:
                    where.append("instr(lower(text), lower(?)) > 0")
                    params.append(term)
                sql = (
                    "SELECT ts, role, sender_name, text FROM chat_messages "
                    "WHERE " + " AND ".join(where) + " "
                    "ORDER BY ts_epoch DESC LIMIT ?"
                )
                params.append(limit)
                rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()
    except sqlite3.Error:
        return []

    out = []
    for row in reversed(rows):
        text = " ".join(str(row.get("text") or "").split())
        pos = min(
            [text.find(term) for term in terms if text.find(term) >= 0] or [0]
        )
        left = max(0, pos - 80)
        right = min(len(text), pos + 220)
        snippet = text[left:right]
        if left:
            snippet = "…" + snippet
        if right < len(text):
            snippet += "…"
        out.append(
            {
                "ts": str(row.get("ts") or ""),
                "role": str(row.get("role") or ""),
                "sender_name": str(row.get("sender_name") or ""),
                "snippet": snippet,
            }
        )
    return out


def _component_text(comp) -> str:
    text = getattr(comp, "text", None)
    if isinstance(text, str) and text.strip():
        return text
    name = type(comp).__name__.lower()
    if "image" in name or "face" in name:
        return "[图片]"
    if "record" in name or "voice" in name:
        return "[语音]"
    if "video" in name:
        return "[视频]"
    if "file" in name:
        return "[文件]"
    return ""


def _chain_text(chain) -> str:
    parts: list[str] = []
    for comp in chain or []:
        piece = _component_text(comp)
        if piece.strip():
            parts.append(piece.strip())
    return "\n".join(parts).strip()


class ChatArchive(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.conf = config or {}
        self.db_path = Path(
            str(self.conf.get("db_path", DEFAULT_DB) or DEFAULT_DB)
        )
        self.enabled = bool(self.conf.get("enabled", True))
        self.archive_groups = bool(self.conf.get("archive_groups", True))
        self.tool_enabled = bool(self.conf.get("tool_enabled", True))
        raw_owners = self.conf.get("owner_umos") or []
        if isinstance(raw_owners, str):
            raw_owners = [line.strip() for line in raw_owners.splitlines()]
        self.owner_umos = [
            str(item).strip()
            for item in raw_owners
            if str(item).strip()
        ]

    async def initialize(self) -> None:
        if not self.enabled:
            logger.info("[聊天归档] 已关闭，不写原文账本")
            return
        try:
            await asyncio.to_thread(_init_db, self.db_path)
            logger.info("[聊天归档] 原文永久账本：%s", self.db_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[聊天归档] 初始化失败：%r", exc)

    async def terminate(self) -> None:
        with _WRITE_LOCK:
            for conn in list(_WRITE_CONNS.values()):
                try:
                    conn.close()
                except Exception:
                    pass
            _WRITE_CONNS.clear()

    def _skip(self, umo: str) -> bool:
        return not self.enabled or (
            not self.archive_groups and ":GroupMessage:" in umo
        )

    async def _insert(self, event: AstrMessageEvent, role: str, text: str) -> None:
        if not text.strip():
            return
        umo = str(event.unified_msg_origin or "")
        if self._skip(umo):
            return
        try:
            sender_id = str(event.get_sender_id() or "")
        except Exception:
            sender_id = ""
        try:
            sender_name = str(event.get_sender_name() or "")
        except Exception:
            sender_name = ""
        try:
            platform = str(event.get_platform_id() or "")
        except Exception:
            platform = ""
        try:
            self_id = str(event.get_self_id() or "")
        except Exception:
            self_id = ""
        message_obj = getattr(event, "message_obj", None)
        raw_mid = str(getattr(message_obj, "message_id", "") or "")
        message_id = raw_mid if role == "user" else (f"{raw_mid}:reply" if raw_mid else "")
        now = datetime.now().astimezone()
        record = {
            "ts": now.isoformat(timespec="seconds"),
            "ts_epoch": time.time(),
            "umo": umo,
            "platform": platform,
            "self_id": self_id,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "role": role,
            "text": text,
            "message_id": message_id,
            "meta": {
                "message_type": type(message_obj).__name__,
                "components": [
                    type(comp).__name__
                    for comp in (getattr(message_obj, "message", None) or [])
                ],
            },
        }
        try:
            await asyncio.to_thread(_write, self.db_path, record)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[聊天归档] 写入失败（%s）：%r", role, exc)

    @filter.on_llm_request(priority=1000000)
    async def archive_user(self, event: AstrMessageEvent, req) -> None:
        if event.get_extra("_chat_archive_user"):
            return
        event.set_extra("_chat_archive_user", True)
        text = str(getattr(event, "message_str", "") or "").strip()
        if not text:
            text = _chain_text(getattr(event.message_obj, "message", None))
        await self._insert(event, "user", text)

    @filter.after_message_sent()
    async def archive_assistant(self, event: AstrMessageEvent) -> None:
        result = event.get_result()
        if not result or not getattr(result, "chain", None):
            return
        if hasattr(result, "is_llm_result") and not result.is_llm_result():
            return
        text = _chain_text(result.chain)
        if text:
            await self._insert(event, "assistant", text)

    def _tool_scope(self, event: AstrMessageEvent) -> list[str]:
        """工具只允许主人私聊；可带同人的另一个主人号。"""
        if not self.tool_enabled:
            return []
        umo = str(event.unified_msg_origin or "")
        if ":FriendMessage:" not in umo:
            return []
        try:
            is_admin = bool(event.is_admin())
        except Exception:
            is_admin = False
        if not is_admin and umo not in self.owner_umos:
            return []
        allowed: list[str] = []
        for item in [umo, *self.owner_umos]:
            value = str(item or "").strip()
            if ":FriendMessage:" in value and value not in allowed:
                allowed.append(value)
        return allowed

    @filter.llm_tool(name="search_chat_archive")
    async def search_chat_archive(
        self,
        event: AstrMessageEvent,
        query: str,
        since: str = "",
        until: str = "",
        limit: int = 5,
    ) -> str:
        '''翻我和他过去聊过的原话，核对具体说过什么、哪天说的（只在他私聊里用）。

        Args:
            query(string): 关键词，比如「游泳课」「蛋白粉」；不要传整段长句
            since(string): 可选，起始日期 YYYY-MM-DD
            until(string): 可选，结束日期 YYYY-MM-DD
            limit(number): 最多翻几条，默认 5，最多 10
        '''
        query = str(query or "").strip()
        if not query:
            return "要给一个关键词，我才知道翻哪段。"
        allowed = self._tool_scope(event)
        if not allowed:
            return "这个工具只能在主人私聊里用。不要提工具和设置，直接按你知道的回答。"
        try:
            lim = max(1, min(10, int(limit or 5)))
        except (TypeError, ValueError):
            lim = 5
        rows = await asyncio.to_thread(
            query_archive,
            self.db_path,
            query,
            allowed,
            str(since or ""),
            str(until or ""),
            lim,
        )
        logger.info(
            "[聊天归档] 翻旧对话：%r -> %s 条（%s）",
            query,
            len(rows),
            "、".join(u.rsplit(":", 1)[-1] for u in allowed),
        )
        if not rows:
            return f"没找到和「{query}」相关的旧原话。"
        lines = []
        for row in rows:
            who = "他" if row["role"] == "user" else "我"
            stamp = row["ts"][:16].replace("T", " ")
            lines.append(f"[{stamp}] {who}：{row['snippet']}")
        return "\n".join(lines)
