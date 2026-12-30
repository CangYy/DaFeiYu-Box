"""Bounded SSE event bus for live UI updates and external pet/client subscriptions."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from datetime import datetime
from typing import Any, AsyncGenerator


class EventBus:
    def __init__(self, max_clients: int = 16, history_size: int = 80):
        self.max_clients = max(2, int(max_clients))
        self._queues: set[asyncio.Queue[dict[str, Any]]] = set()
        self._history: deque[dict[str, Any]] = deque(maxlen=history_size)

    def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        ev = {
            "type": str(event_type or "status"),
            "ts": datetime.now().isoformat(timespec="seconds"),
            "data": payload or {},
        }
        self._history.append(ev)
        for q in list(self._queues):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(ev)
                except Exception:
                    pass
        return ev

    def recent(self, limit: int = 30) -> list[dict[str, Any]]:
        items = list(self._history)
        return items[-max(1, min(limit, 80)) :]

    @property
    def client_count(self) -> int:
        return len(self._queues)

    async def subscribe(self) -> AsyncGenerator[str, None]:
        if len(self._queues) >= self.max_clients:
            yield f"event: error\ndata: {json.dumps({'detail': 'SSE client limit reached'})}\n\n"
            return
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._queues.add(q)
        try:
            hello = {"type": "connected", "ts": datetime.now().isoformat(timespec="seconds"), "data": {"clients": len(self._queues)}}
            yield f"event: connected\ndata: {json.dumps(hello, ensure_ascii=False)}\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self._queues.discard(q)
