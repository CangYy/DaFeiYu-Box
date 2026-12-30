"""大肥鱼统一出站队列。

所有独立补发的主动消息、表情和媒体都经过这里：
- 每个会话一个 FIFO/优先级队列，不会两个插件同时往同一会话发；
- 同会话冷却、同内容去重、分 lane 限频；
- 发送结果写入 JSONL，控制台可直接读最近失败原因。

主回复中的文字和 TTS 本来就在 AstrBot 的同一条 MessageChain 里，不能拆成
两个队列项；它们由本队列记录会话占用，独立补发项会排在其后。
"""

from __future__ import annotations

try:
    from . import box_runtime as _dfy_br
except ImportError:
    import importlib.util as _ilu, pathlib as _pl
    _br_spec = _ilu.spec_from_file_location("_dfy_box_runtime_shared", str(_pl.Path(__file__).resolve().with_name("box_runtime.py")))
    _dfy_br = _ilu.module_from_spec(_br_spec)
    _br_spec.loader.exec_module(_dfy_br)

import asyncio
import hashlib
import heapq
import itertools
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


CONFIG_PATH = _dfy_br.userdata_dir() / "config" / "outbound_queue.json"
LOG_PATH = _dfy_br.logs_dir() / "outbound-queue.jsonl"
_ITEMS = itertools.count()
_HUBS: dict[int, "OutboundHub"] = {}


def _chain_text(chain: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    components = getattr(chain, "chain", chain)
    if not isinstance(components, (list, tuple)):
        components = [components]
    for component in components:
        try:
            kind = component.__class__.__name__
            payload: dict[str, str] = {"type": kind}
            for name in ("text", "file", "url", "path"):
                value = getattr(component, name, None)
                if isinstance(value, str) and value:
                    payload[name] = value[:300]
            items.append(payload)
        except Exception:
            items.append({"type": "unknown"})
    return items


def _fingerprint(items: list[dict[str, str]]) -> str:
    raw = json.dumps(items, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _append_log(record: dict[str, Any]) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "module": "sendqueue",
            **record,
        }
        with LOG_PATH.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        pass


@dataclass(order=True)
class Delivery:
    priority: int
    sequence: int
    lane: str = field(compare=False)
    umo: str = field(compare=False)
    chain: Any = field(compare=False)
    dedupe_key: str = field(compare=False)
    cooldown_seconds: float = field(compare=False)
    created: float = field(compare=False, default_factory=time.time)
    future: asyncio.Future = field(compare=False, default=None)


class SessionQueue:
    def __init__(self, hub: "OutboundHub", umo: str) -> None:
        self.hub = hub
        self.umo = umo
        self.heap: list[Delivery] = []
        self.wakeup = asyncio.Event()
        self.last_sent = 0.0
        self.lane_sent: dict[str, float] = {}
        self.recent: dict[str, float] = {}
        self.task = asyncio.create_task(self._run(), name=f"dafeiyu-outbound:{umo}")

    def put(self, delivery: Delivery) -> None:
        heapq.heappush(self.heap, delivery)
        self.wakeup.set()

    async def _run(self) -> None:
        while True:
            if not self.heap:
                self.wakeup.clear()
                await self.wakeup.wait()
                # 让同一事件循环里同时在入队的多个插件先落堆，再按优先级取。
                await asyncio.sleep(0.02)
            while self.heap:
                delivery = heapq.heappop(self.heap)
                if delivery.future.done():
                    continue
                now = time.time()
                wait = max(
                    0.0,
                    self.hub.same_session_gap - (now - self.last_sent),
                    self.lane_sent.get(delivery.lane, 0.0)
                    + delivery.cooldown_seconds
                    - now,
                )
                if wait > 0:
                    heapq.heappush(self.heap, delivery)
                    try:
                        await asyncio.wait_for(self.wakeup.wait(), timeout=wait)
                        self.wakeup.clear()
                    except asyncio.TimeoutError:
                        pass
                    continue
                started = time.time()
                try:
                    ok = bool(await self.hub.context.send_message(delivery.umo, delivery.chain))
                except asyncio.CancelledError:
                    if not delivery.future.done():
                        delivery.future.set_result(False)
                    raise
                except Exception as exc:
                    ok = False
                    _append_log(
                        {
                            "event": "error",
                            "session": delivery.umo,
                            "lane": delivery.lane,
                            "dedupe": delivery.dedupe_key,
                            "elapsed_ms": round((time.time() - started) * 1000, 1),
                            "error": f"{type(exc).__name__}: {exc}"[:400],
                        }
                    )
                self.last_sent = time.time()
                self.lane_sent[delivery.lane] = self.last_sent
                if not delivery.future.done():
                    delivery.future.set_result(ok)
                _append_log(
                    {
                        "event": "sent" if ok else "failed",
                        "session": delivery.umo,
                        "lane": delivery.lane,
                        "dedupe": delivery.dedupe_key,
                        "priority": delivery.priority,
                        "elapsed_ms": round((time.time() - started) * 1000, 1),
                        "queue_wait_ms": round((started - delivery.created) * 1000, 1),
                    }
                )


class OutboundHub:
    def __init__(self, context: Any) -> None:
        self.context = context
        self.same_session_gap = 1.2
        self.dedupe_ttl = 300.0
        self.lane_cfg: dict[str, dict[str, float]] = {}
        self.sessions: dict[str, SessionQueue] = {}
        self.max_sessions = 128
        self._load_config()

    def _prune_sessions(self, now: float, exclude_umo: str = "") -> None:
        if len(self.sessions) <= self.max_sessions:
            return
        idle = [
            (s.last_sent, u)
            for u, s in self.sessions.items()
            if u != exclude_umo
            and s.last_sent > 0
            and not s.heap
            and (now - s.last_sent) > max(self.dedupe_ttl, 600.0)
        ]
        idle.sort()
        for _, u in idle:
            if len(self.sessions) <= self.max_sessions:
                break
            sess = self.sessions.pop(u, None)
            if sess is not None and sess.task and not sess.task.done():
                sess.task.cancel()

    async def close(self) -> None:
        for sess in list(self.sessions.values()):
            if sess.task and not sess.task.done():
                sess.task.cancel()
        if self.sessions:
            await asyncio.gather(
                *(s.task for s in self.sessions.values() if s.task),
                return_exceptions=True,
            )
        self.sessions.clear()

    def _load_config(self) -> None:
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            self.same_session_gap = max(
                0.0, float(raw.get("same_session_gap_seconds", 1.2))
            )
            self.dedupe_ttl = max(0.0, float(raw.get("dedupe_ttl_seconds", 300)))
            queues = raw.get("queues")
            if isinstance(queues, dict):
                self.lane_cfg = {
                    str(key): value
                    for key, value in queues.items()
                    if isinstance(value, dict)
                }
        except Exception:
            pass

    def _lane(self, lane: str) -> tuple[int, float]:
        cfg = self.lane_cfg.get(lane) or {}
        try:
            priority = int(cfg.get("priority", 50))
        except (TypeError, ValueError):
            priority = 50
        try:
            cooldown = max(0.0, float(cfg.get("cooldown_seconds", 0)))
        except (TypeError, ValueError):
            cooldown = 0.0
        return priority, cooldown

    async def submit(
        self,
        umo: str,
        chain: Any,
        *,
        lane: str = "reply",
        priority: int | None = None,
        dedupe_key: str = "",
        cooldown_seconds: float | None = None,
    ) -> bool:
        umo = str(umo or "").strip()
        if not umo:
            return False
        items = _chain_text(chain)
        fingerprint = _fingerprint(items)
        dedupe = str(dedupe_key or fingerprint)
        session = self.sessions.get(umo)
        if session is None:
            session = SessionQueue(self, umo)
            self.sessions[umo] = session
        now = time.time()
        self._prune_sessions(now, exclude_umo=umo)
        stale = [key for key, at in session.recent.items() if now - at > self.dedupe_ttl]
        for key in stale:
            session.recent.pop(key, None)
        recent_key = f"{lane}:{dedupe}"
        if recent_key in session.recent:
            _append_log(
                {
                    "event": "deduped",
                    "session": umo,
                    "lane": lane,
                    "dedupe": dedupe,
                }
            )
            return False
        session.recent[recent_key] = now
        lane_priority, lane_cooldown = self._lane(lane)
        if priority is None:
            priority = lane_priority
        if cooldown_seconds is None:
            cooldown_seconds = lane_cooldown
        future = asyncio.get_running_loop().create_future()
        delivery = Delivery(
            int(priority),
            next(_ITEMS),
            lane,
            umo,
            chain,
            dedupe,
            float(cooldown_seconds),
            future=future,
        )
        session.put(delivery)
        _append_log(
            {
                "event": "enqueue",
                "session": umo,
                "lane": lane,
                "dedupe": dedupe,
                "priority": int(priority),
                "components": items,
            }
        )
        return bool(await future)

    async def send(self, umo: str, chain: Any, **kwargs: Any) -> bool:
        return await self.submit(umo, chain, **kwargs)

    def note_external_send(
        self,
        umo: str,
        chain: Any,
        *,
        lane: str = "tts_reply",
        dedupe_key: str = "",
    ) -> None:
        """记录 AstrBot 主管线刚发完的文字/TTS，后续补发项从此刻起排队。"""
        umo = str(umo or "").strip()
        if not umo:
            return
        session = self.sessions.get(umo)
        if session is None:
            session = SessionQueue(self, umo)
            self.sessions[umo] = session
        now = time.time()
        self._prune_sessions(now, exclude_umo=umo)
        stale = [key for key, at in session.recent.items() if now - at > self.dedupe_ttl]
        for key in stale:
            session.recent.pop(key, None)
        session.last_sent = now
        session.lane_sent[lane] = now
        fingerprint = dedupe_key or _fingerprint(_chain_text(chain))
        session.recent[f"{lane}:{fingerprint}"] = now

    def snapshot(self) -> dict[str, Any]:
        return {
            "sessions": {
                umo: {
                    "queued": len(session.heap),
                    "last_sent": session.last_sent,
                    "lanes": dict(session.lane_sent),
                }
                for umo, session in self.sessions.items()
            }
        }


def get_hub(context: Any) -> OutboundHub:
    key = id(context)
    hub = _HUBS.get(key)
    if hub is None:
        hub = OutboundHub(context)
        _HUBS[key] = hub
    return hub


def load_shared_module() -> "type":
    """让不同 AstrBot 插件拿到同一个模块实例。"""
    name = "dafeiyu_outbound_queue"
    if name in sys.modules:
        return sys.modules[name]
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, Path(__file__))
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载统一发送队列")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
